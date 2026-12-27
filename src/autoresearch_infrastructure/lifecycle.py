"""Evaluation of a saved candidate over its tasks, conditions and repeats.

A *cell* is one (task, condition, repeat). Each attempt to measure a cell is a
*trial start*. Starts are reserved for the whole requested panel before any cell
runs, charged when a cell actually begins, and never refunded.

With a ``retry`` function, a start without a finished measurement is saved with
that function's decision, and only a decision to retry leads to another start of
the cell. Decisions are saved before anything acts on them, so a resumed run
keeps to them.

A controller subclasses ``EvaluationLifecycle`` and supplies ``_session``,
``_conditions``, ``_reserve_evaluation``, ``_start_evaluation``,
``_load_trial_start_result`` and ``_complete_evidence``.
"""

from __future__ import annotations

import copy
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

from .api import RETRY_DECISIONS, EvaluationAttempt, _private_artifacts_path
from .file_limits import FileLimitError
from .ledger import StartLimitError, capacity
from .persistence import digest, write_json
from .source_tree import snapshot

PAUSED = "evaluation_paused"
ATTEMPTS_USED = "evaluation_attempts_used"
_MESSAGE_CHARACTERS = 2000


def fully_measured(evidence: dict) -> bool:
    """Whether every requested evaluation ended with a finished measurement, not a ``completed=False`` placeholder."""
    return evidence.get("evaluation") == "completed" and evidence.get("task_completed") is not False


def rejected_by_reviewer(evidence: dict) -> bool:
    """Whether a reviewer judged the candidate and rejected it, by its saved verdict."""
    validity = evidence.get("validity") or {}
    return validity.get("verdict") == "invalid" and validity.get("decided_by") == "reviewer" and (
        not validity.get("controller_error"))


def reviewer_rejections(session: dict, *, baseline: bool) -> list[str]:
    """The proposals a reviewer rejected before any evaluation started, in the order they were saved.

    The baseline is not a proposal, and neither is a candidate that ``ari import``
    took from another run.
    """
    return [
        candidate_id for number, (candidate_id, record) in enumerate(session["candidates"].items())
        for evidence in [record["evidence"].get(session["contract_hash"]) or {}]
        if not (baseline and number == 0) and "reevaluated_from" not in (record.get("proposal") or {})
        and rejected_by_reviewer(evidence)
        and not any(cell.get("trial_starts") for cell in (evidence.get("cells") or {}).values())
    ]


def candidate_budget(session: dict, *, limit: int, replacements: int, baseline: bool) -> dict:
    """Candidate slots and replacements, worked out from the saved verdicts alone.

    Nothing is counted separately, so reopening a run or checking a candidate
    again cannot grant the same replacement twice.
    """
    saved, rejected = session["new_proposals"], len(reviewer_rejections(session, baseline=baseline))
    replaced = min(rejected, replacements)
    return {
        "limit": limit,
        "used": saved - replaced,
        "remaining": max(0, limit - (saved - replaced)),
        "saved": saved,
        "reviewer_rejections": rejected,
        "replacements": {"limit": replacements, "used": replaced, "remaining": replacements - replaced},
    }


def evaluation_counts(evidence: dict) -> tuple[int, int]:
    """How many of a candidate's scheduled evaluations finished, and how many were scheduled."""
    cells = [cell for cell in (evidence.get("cells") or {}).values() if isinstance(cell, dict)]
    repeats = max(evidence.get("requested_total_repeats") or 0, evidence.get("total_repeats") or 0)
    tasks = {*(evidence.get("evaluation_panel") or {}).get("tasks", ()), *(cell.get("task_id") for cell in cells)}
    scheduled = len(tasks) * len({cell.get("condition") for cell in cells}) * repeats
    finished = sum(_is_finished(cell) for cell in cells if (cell.get("repeat") or 0) <= repeats)
    return finished, scheduled


def attempts_used(cell: dict) -> int:
    """Attempts that count against the limit: those the task called retryable.

    An interrupted attempt was not the evaluation's fault, and a person who
    settles a pause may allow one more, so neither counts.
    """
    return sum(start.get("decision") == "retry" and start.get("decided_by") == "task"
               and start.get("status") != "interrupted" for start in cell["trial_starts"])


def _is_finished(cell: dict) -> bool:
    return cell.get("status") == "completed" and (cell.get("result") or {}).get("completed") is True


def unfinished_reasons(evidence: dict) -> dict[str, str]:
    """Why each started evaluation of a candidate has no finished measurement, by the evaluation's key.

    ``paused`` waits for a person. ``attempts_used`` was retried as often as the
    settings allow. ``final`` may not be retried. ``no_budget`` may be, but no
    evaluation is left. ``waiting`` will be retried when the run goes on.
    ``interrupted`` and ``failed`` are undecided, as without a ``retry`` function,
    and ``not_completed`` is a kept ``completed=False`` result.
    """
    open_cells = {key: cell for key, cell in (evidence.get("cells") or {}).items()
                  if isinstance(cell, dict) and cell.get("trial_starts") and not _is_finished(cell)}
    error = evidence.get("error")
    most = max(map(attempts_used, open_cells.values()), default=0)

    def reason(cell):
        last = cell["trial_starts"][-1]
        decision = last.get("decision")
        if decision == "pause":
            return "paused"
        if decision == "final":
            return "final"
        if decision == "retry":
            if isinstance(error, str) and error.endswith("_start_limit"):
                return "no_budget"
            return "attempts_used" if error == ATTEMPTS_USED and attempts_used(cell) == most else "waiting"
        if cell.get("status") == "completed":
            return "not_completed"
        return "interrupted" if last.get("status") == "interrupted" else "failed"

    return {key: reason(cell) for key, cell in open_cells.items()}


def unfinished_text(evidence: dict) -> str:
    """The reasons as one line for people, such as ``1 failed after 3 attempts``. Empty when there is none to add."""
    cells, found = evidence.get("cells") or {}, Counter()
    for key, reason in unfinished_reasons(evidence).items():
        tries = len(cells[key]["trial_starts"])
        found[{
            "paused": "paused for your decision",
            "attempts_used": f"failed after {tries} attempt{'s' if tries != 1 else ''}",
            "final": "failed and not retried",
            "no_budget": "failed with no evaluations left to retry",
            "waiting": "waiting to be retried",
            "interrupted": "interrupted",
            "failed": "failed",
            "not_completed": None,  # the count of finished evaluations already says it
        }[reason]] += 1
    return ", ".join(f"{count} {text}" for text, count in found.items() if text)


class EvaluationLifecycle:
    retry = None  # a task's function deciding what follows an unfinished measurement

    def _run_external(self, operation, *args):
        """Run a slow operation with the state lock released, so other sessions can proceed."""
        self._lock.release()
        try:
            return operation(*args)
        finally:
            self._lock.acquire()

    @property
    def remaining_trial_starts(self) -> float:
        """Starts not yet charged: ``math.inf`` when they are unlimited."""
        return capacity(self.config.max_solver_trial_starts) - self.state["solver_trial_starts"]

    @property
    def reserved_trial_starts(self) -> int:
        return sum(
            len(item["remaining_cells"])
            for item in self.state.get("reservations", {}).values()
            if item["status"] == "active"
        )

    @property
    def available_trial_start_capacity(self) -> float:
        return self.remaining_trial_starts - self.reserved_trial_starts

    def _instance_id(self, session: dict) -> str:
        return session["spec"].get("instance_id") or session["spec"]["session_id"]

    def remaining_instance_trial_starts(self, session_id: str) -> float:
        session = self._session(session_id)
        instance = self.state["instances"][self._instance_id(session)]
        return capacity(instance["solver_trial_start_limit"]) - instance["solver_trial_starts"]

    def available_instance_trial_start_capacity(self, session_id: str) -> float:
        instance_id = self._instance_id(self._session(session_id))
        reserved = sum(
            len(item["remaining_cells"])
            for item in self.state.get("reservations", {}).values()
            if item["status"] == "active" and item.get("instance_id") == instance_id
        )
        instance = self.state["instances"][instance_id]
        return capacity(instance["solver_trial_start_limit"]) - instance["solver_trial_starts"] - reserved

    def _save_state(self) -> None:
        with self._lock:
            write_json(self.state_path, self.state)

    def _recover_interrupted_trial_starts(self) -> None:
        """Close what a stopped controller left open.

        Active reservations are released. A trial start left ``running`` is kept
        if its result was saved intact, and marked interrupted otherwise.
        """
        changed = False
        for reservation in self.state.get("reservations", {}).values():
            if reservation.get("status") == "active":
                reservation["status"] = "released"
                changed = True
        for session in self.state.get("sessions", {}).values():
            for evidence in session.get("baseline", {}).values():
                if self._recover_cells(evidence):
                    evidence.update(evaluation="incomplete", error="interrupted")
                    changed = True
            for candidate in session.get("candidates", {}).values():
                for evidence in candidate.get("evidence", {}).values():
                    changed |= self._recover_cells(evidence)
                    if evidence.get("evaluation") == "running":
                        evidence.update(evaluation="incomplete", error="interrupted")
                        changed = True
        if changed:
            self._save_state()

    def _recover_cells(self, evidence: dict) -> bool:
        recovered = False
        for cell in evidence.get("cells", {}).values():
            for trial_start in cell.get("trial_starts", []):
                if trial_start.get("status") != "running":
                    continue
                result = self._load_trial_start_result(
                    self.output / trial_start["result_path"],
                    cell["task_id"],
                    cell["condition"],
                    cell["repeat"],
                    evidence["contract_hash"],
                )
                if result is not None and self.retry is not None and not result["completed"]:
                    trial_start.update(status="incomplete", finished_at=time.time(), result=result)
                    cell["status"] = "missing"  # until the retry function decides
                elif result is not None:
                    trial_start.update(status="completed", finished_at=time.time(), result=result)
                    cell.update(status="completed", result=result)
                else:
                    trial_start.update(status="interrupted", finished_at=time.time())
                    cell["status"] = "missing"
                recovered = True
        return recovered

    def dispatch_record_candidate(self, session_id: str, arguments: dict, **options) -> dict:
        unknown = set(arguments) - {"candidate", "total_repeats", "parent_id", "proposal", "evaluation"}
        candidate = arguments.get("candidate")
        repeats = arguments.get("total_repeats", self.config.exploratory_repeats)
        parent_id = arguments.get("parent_id")
        proposal = arguments.get("proposal")
        candidate_pattern = r"candidate-[0-9]{4,12}"
        if (
            unknown
            or not isinstance(candidate, str)
            or (candidate != "workspace" and not re.fullmatch(candidate_pattern, candidate))
            or type(repeats) is not int
            or not 1 <= repeats <= self.config.max_repeats
            or (
                parent_id is not None
                and (
                    not isinstance(parent_id, str)
                    or (parent_id != "seed" and not re.fullmatch(candidate_pattern, parent_id))
                )
            )
        ):
            raise ValueError("Invalid record_candidate arguments")
        return self.record_candidate(
            session_id=session_id,
            candidate=candidate,
            total_repeats=repeats,
            parent_id=parent_id,
            proposal=proposal,
            evaluation=arguments.get("evaluation"),
            **options,
        )

    def _run_evaluator_panel(
        self, jobs: list[tuple], before_start=None
    ) -> list[tuple[dict | None, BaseException | None]]:
        """Run every job concurrently and return each (result, error) in job order."""
        if not jobs:
            return []

        def run(job: tuple) -> tuple[dict | None, BaseException | None]:
            try:
                if before_start is not None:
                    before_start(job)
                self._evaluation_progress("evaluating", job, len(jobs))
                result = self.evaluator(*job)
                self._evaluation_progress("measured", job, len(jobs), result)
                return result, None
            except BaseException as exc:
                self._evaluation_progress("evaluation_error", job, len(jobs))
                return None, exc

        with ThreadPoolExecutor(
            max_workers=min(len(jobs), self.config.max_parallel_solver_trials),
            thread_name_prefix="research-evaluation",
        ) as executor:
            futures = [executor.submit(run, job) for job in jobs]
            return [future.result() for future in futures]

    def _run_reserved_evaluator_panel(self, prepared, start_evaluation):
        """Run reserved cells, charging each one when its worker begins.

        The start and its charge are saved together before the evaluator runs, so
        a cell that fails after starting stays charged even without a result file.
        A cell still queued keeps its reservation and has no start to recover.
        """
        by_result_path = {item[2]: item for item in prepared}

        def start(job):
            cell, trial_start, result_path, _ = by_result_path[job[-1]]
            with self._lock:
                trial_start.update(status="running", started_at=time.time())
                cell["trial_starts"].append(trial_start)
                cell["status"] = "running"
                start_evaluation(self._cell_key(cell["task_id"], cell["condition"], cell["repeat"]))
                self._save_state()
            result_path.parent.mkdir(parents=True, exist_ok=True)

        return self._run_evaluator_panel([item[3] for item in prepared], before_start=start)

    def _evaluation_progress(self, stage, job, total, result=None):
        """Display hook. The default shows nothing."""

    def _candidate_dir(self, session_id: str, candidate_id: str) -> Path:
        return self.output / "sessions" / session_id / "history" / "candidates" / candidate_id

    def _candidate_payload(self, session_id: str, candidate_id: str | None) -> dict[str, str]:
        if candidate_id in {None, "seed"}:
            return snapshot(self.output / "sessions" / session_id / "seed")
        session = self._session(session_id)
        if candidate_id not in session["candidates"]:
            raise ValueError("Parent candidate is not in this researcher's tree")
        payload = snapshot(self._candidate_dir(session_id, candidate_id) / "snapshot")
        if digest(payload) != session["candidates"][candidate_id].get("source_hash"):
            raise ValueError("Parent candidate snapshot changed")
        return payload

    @staticmethod
    def _freeze_tree(root: Path) -> None:
        for current, dirs, files in os.walk(root, topdown=False):
            for name in files:
                (Path(current) / name).chmod(0o444)
            for name in dirs:
                (Path(current) / name).chmod(0o555)
        root.chmod(0o555)

    def _verified_candidate_path(self, session_id: str, candidate_id: str) -> Path:
        path = self._candidate_dir(session_id, candidate_id) / "snapshot"
        record = self._session(session_id)["candidates"][candidate_id]
        if digest(snapshot(path)) != record["source_hash"]:
            raise ValueError("Saved candidate snapshot changed")
        return path

    @staticmethod
    def _cell_key(task_id: str, condition: str, repeat: int) -> str:
        return f"{task_id}/{condition}/{repeat}"

    def _settle(self, session_id: str, candidate_id: str, evidence: dict, keys: list[str]) -> str | None:
        """Decide what follows each requested cell's last unfinished attempt.

        Asks the retry function about attempts it has not decided, and again about
        paused ones, because the task may know more by now. Returns why the
        candidate may not be evaluated further, or None.
        """
        self._recover_cells(evidence)  # what an interrupted call in this process left open
        cells = [evidence["cells"][key] for key in keys
                 if evidence["cells"].get(key, {}).get("trial_starts")
                 and evidence["cells"][key]["status"] != "completed"]
        for cell in cells:
            start = cell["trial_starts"][-1]
            if start.get("decision") in (None, "pause"):
                decision, problem = self._run_external(self._ask_retry, session_id, candidate_id, cell, start)
                self._decide(cell, start, decision, "task", evidence["contract_hash"])
                start.pop("retry_error", None)
                if problem is not None:
                    start["retry_error"] = problem
                self._save_state()
        cells = [cell for cell in cells if cell["status"] != "completed"]
        decisions = {cell["trial_starts"][-1]["decision"] for cell in cells}
        if "pause" in decisions:
            return PAUSED
        if "final" in decisions:
            return "infrastructure_error"
        if any(cell["trial_starts"][-1].get("decided_by") == "task"
               and cell["trial_starts"][-1]["status"] != "interrupted"
               and attempts_used(cell) >= self.config.evaluation_attempts for cell in cells):
            return ATTEMPTS_USED
        return None

    def _ask_retry(self, session_id: str, candidate_id: str, cell: dict, start: dict) -> tuple[str, str | None]:
        """The task's decision on one attempt. A function that fails to decide pauses it."""
        result_path = self.output / start["result_path"]
        attempt = EvaluationAttempt(
            candidate_id=candidate_id,
            task=cell["task_id"],
            condition=cell["condition"],
            repeat=cell["repeat"],
            number=start["number"],
            outcome={"incomplete": "not_completed", "interrupted": "interrupted"}.get(start["status"], "error"),
            error=start.get("error"),
            message=start.get("message"),
            metadata=copy.deepcopy(start.get("result", {}).get("metadata", {})),
            candidate_hash=self._session(session_id)["candidates"][candidate_id]["source_hash"],
            artifacts=result_path.parent / "artifacts",
            private_artifacts=_private_artifacts_path(result_path),
        )
        try:
            decision = self.retry(attempt)
        except Exception as exc:
            return "pause", f"The retry function raised {type(exc).__name__}: {exc}"[:_MESSAGE_CHARACTERS]
        if decision not in RETRY_DECISIONS:
            return "pause", f"The retry function must return one of {RETRY_DECISIONS}, not {decision!r}"[
                :_MESSAGE_CHARACTERS]
        return decision, None

    def _decide(self, cell: dict, start: dict, decision: str, decided_by: str, contract_hash: str) -> None:
        """Attach a decision. A final ``completed=False`` becomes the cell's result, as without a retry function."""
        if decision == "final" and start["status"] == "incomplete":
            result = self._load_trial_start_result(
                self.output / start["result_path"], cell["task_id"], cell["condition"], cell["repeat"], contract_hash)
            if result is None or result != start["result"]:
                raise ValueError("Saved evaluation or artifacts changed")
            start["status"] = "completed"
            cell.update(status="completed", result=result)
        start.update(decision=decision, decided_by=decided_by)

    def _evaluate(
        self,
        session_id: str,
        candidate_id: str,
        spec,
        contract_hash: str,
        total_repeats: int,
        evaluation_tasks: tuple[str, ...] | None = None,
    ) -> None:
        session = self._session(session_id)
        record = session["candidates"][candidate_id]
        evidence = record["evidence"][contract_hash]
        requested_tasks = evaluation_tasks or tuple(record["scope"])
        evidence["requested_tasks"] = list(requested_tasks)
        evidence["requested_total_repeats"] = total_repeats
        evidence["evaluation_panel"] = {
            "tasks": list(requested_tasks),
            "total_repeats": total_repeats,
            "status": "incomplete",
            "exploratory": set(requested_tasks) != set(record["scope"]),
            "metrics": None,
        }
        requested = [
            (self._cell_key(task_id, condition, repeat), task_id, condition, repeat)
            for task_id in requested_tasks
            for repeat in range(1, total_repeats + 1)
            for condition in self._conditions(spec.role)
        ]
        # Whether this call only adds attempts to evaluations that failed before.
        retrying = self.retry is not None and any(
            evidence["cells"].get(item[0], {}).get("trial_starts") for item in requested)
        while True:
            if self.retry is not None:
                held = self._settle(session_id, candidate_id, evidence, [item[0] for item in requested])
                if held is not None:
                    evidence.update(evaluation="incomplete", error=held)
                    self._save_state()
                    return
            missing = [item for item in requested
                       if evidence["cells"].get(item[0], {}).get("status") != "completed"]
            if not missing:
                self._complete_evidence(session_id, candidate_id, contract_hash, total_repeats, requested_tasks)
                return
            try:
                finished = self._evaluate_missing(session_id, candidate_id, spec, contract_hash, total_repeats, missing)
            except StartLimitError:
                if not retrying:
                    raise
                # The evaluator's own ledger has no start left for a retry. The failure stays as it is.
                evidence.update(evaluation="incomplete", error="evaluator_start_limit")
                self._save_state()
                return
            if not finished and (self.retry is None or evidence["error"] != "infrastructure_error"):
                return
            retrying = True

    def _evaluate_missing(self, session_id: str, candidate_id: str, spec, contract_hash: str, total_repeats: int,
                          missing: list[tuple]) -> bool:
        """Start each missing cell once. Returns whether every one of them now has a result."""
        evidence = self._session(session_id)["candidates"][candidate_id]["evidence"][contract_hash]
        reservation_id, reservation_error = self._reserve_evaluation(
            session_id, candidate_id, contract_hash, spec, [item[0] for item in missing]
        )
        if reservation_error:
            evidence.update(
                evaluation="incomplete", error=reservation_error, requested_total_repeats=total_repeats
            )
            self._save_state()
            return False
        evidence["evaluation"] = "running"
        evidence["requested_total_repeats"] = total_repeats
        self._save_state()
        candidate_path = self._verified_candidate_path(session_id, candidate_id)
        prepared = []
        for key, task_id, condition, repeat in missing:
            cell = evidence["cells"].setdefault(
                key,
                {
                    "task_id": task_id,
                    "condition": condition,
                    "repeat": repeat,
                    "status": "missing",
                    "trial_starts": [],
                },
            )
            trial_start = {
                "number": len(cell["trial_starts"]) + 1,
            }
            trial_start_root = (
                self._candidate_dir(session_id, candidate_id)
                / "evaluations"
                / contract_hash
                / "cells"
                / key
                / f"trial-start-{trial_start['number']}"
            )
            result_path = trial_start_root / "result.json"
            trial_start["result_path"] = result_path.relative_to(self.output).as_posix()
            prepared.append(
                (
                    cell,
                    trial_start,
                    result_path,
                    (candidate_path, task_id, condition, repeat, contract_hash, result_path),
                )
            )
        self._save_state()
        outcomes = self._run_external(
            self._run_reserved_evaluator_panel,
            prepared,
            partial(self._start_evaluation, session_id, spec, reservation_id),
        )
        fatal = next(
            (error for _, error in outcomes if error is not None and not isinstance(error, Exception)),
            None,
        )
        if fatal is not None:
            raise fatal
        candidate_error: Exception | None = None
        try:
            self._verified_candidate_path(session_id, candidate_id)
        except Exception as exc:
            candidate_error = exc
        failed = False
        for (cell, trial_start, result_path, job), (returned, error) in zip(prepared, outcomes):
            _, task_id, condition, repeat, _, _ = job
            try:
                if candidate_error is not None:
                    raise candidate_error
                if error is not None:
                    raise error
                result = self._load_trial_start_result(result_path, task_id, condition, repeat, contract_hash)
                if result is None or returned != result:
                    raise ValueError("Evaluator did not durably persist the returned cell result")
                if self.retry is not None and not result["completed"]:
                    trial_start.update(status="incomplete", finished_at=time.time(), result=result)
                    cell["status"] = "missing"  # until the retry function decides
                    failed = True
                    continue
                trial_start.update(status="completed", finished_at=time.time(), result=result)
                cell.update(status="completed", result=result)
            except Exception as exc:
                trial_start.update(
                    status="infrastructure_error", finished_at=time.time(), error=type(exc).__name__
                )
                if isinstance(exc, FileLimitError):
                    # For the user. Researchers are shown ``error`` alone.
                    trial_start["detail"] = str(exc)
                if self.retry is not None:
                    trial_start["message"] = str(exc)[:_MESSAGE_CHARACTERS]
                    if candidate_error is not None:  # the saved files changed, so there is nothing to retry
                        trial_start.update(decision="final", decided_by="controller")
                cell["status"] = "missing"
                failed = True
        if failed:
            evidence.update(evaluation="incomplete", error="infrastructure_error")
            if reservation_id is not None:
                self._release_reservation(reservation_id)
            self._save_state()
            return False
        return True

    def _consume_reservation(self, reservation_id: str, cell: str) -> None:
        with self._lock:
            reservation = self.state["reservations"][reservation_id]
            if reservation["status"] != "active" or cell not in reservation["remaining_cells"]:
                raise ValueError("Solver reservation is not active for this cell")
            reservation["remaining_cells"].remove(cell)
            self.state["solver_trial_starts"] += 1
            self.state["instances"][reservation["instance_id"]]["solver_trial_starts"] += 1
            if not reservation["remaining_cells"]:
                reservation["status"] = "completed"
            self._save_state()

    def _release_reservation(self, reservation_id: str) -> None:
        with self._lock:
            reservation = self.state["reservations"].get(reservation_id)
            if reservation and reservation["status"] == "active":
                reservation["status"] = "released"
                self._save_state()

    def _create_reservation(self, session_id, candidate_id, contract_hash, cells):
        with self._lock:
            instance_id = self._instance_id(self._session(session_id))
            if len(cells) > self.available_trial_start_capacity:
                return None, "global_solver_trial_start_limit"
            if len(cells) > self.available_instance_trial_start_capacity(session_id):
                return None, "instance_solver_trial_start_limit"
            reservation_id = digest(
                {
                    "session": session_id,
                    "candidate": candidate_id,
                    "contract": contract_hash,
                    "cells": cells,
                    "time": time.time_ns(),
                }
            )
            self.state["reservations"][reservation_id] = {
                "session_id": session_id,
                "candidate_id": candidate_id,
                "contract_hash": contract_hash,
                "instance_id": instance_id,
                "remaining_cells": list(cells),
                "status": "active",
            }
            self._save_state()
            return reservation_id, None
