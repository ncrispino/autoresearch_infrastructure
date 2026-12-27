"""The compact history a researcher reads: small JSON files, and the files evaluators published.

The controller's own records under ``history/candidates/<id>/validity`` and
``evaluations`` hold hashes, attempts and reviewer workspaces, for audit and
resume. This module writes, for each visible candidate, only what a researcher
needs::

    index.json
    candidates/<id>/
      snapshot/        the submitted files
      diff.patch       changes from the parent
      validity.json    whether it was accepted, and what to fix
      scores.json      one row per scheduled case, condition and repeat
      artifacts/       files evaluators published, only when there are any

Everything is derived from controller state, never read back by the controller,
and copied, so the view shares no files with the evidence.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path, PurePosixPath

from .persistence import write_json


def write_candidate(research, candidate_id: str, target: Path) -> None:
    """Write one candidate's directory of the compact view."""
    source = research.root / "history/candidates" / candidate_id
    target.mkdir(parents=True)
    if (source / "snapshot").is_dir():  # absent only when saving the candidate itself failed
        copy_tree(source / "snapshot", target / "snapshot")
    if (source / "diff.patch").is_file():
        shutil.copyfile(source / "diff.patch", target / "diff.patch")
    write_json(target / "validity.json", validity_summary(research, candidate_id))
    write_json(target / "scores.json", _scores(research, candidate_id, target))


def index(research, visible: list[str]) -> dict:
    """The compact ``index.json``, listing only the visible candidates."""
    return {
        "objective": research.objective.identity(),
        "selected_candidate": research.selected if research.selected in visible else None,
        **({"candidate_budget": research.candidate_budget()} if research.config.reviewer_replacements else {}),
        "candidates": [_index_entry(research, candidate_id) for candidate_id in visible],
    }


def _index_entry(research, candidate_id: str) -> dict:
    record, evidence = research.candidates[candidate_id], research.evidence(candidate_id)
    # A panel in which an evaluator reported an unfinished measurement has only placeholder means.
    completed = evidence.get("evaluation") == "completed" and evidence.get("task_completed") is True
    entry = {
        "id": candidate_id,
        "parent_id": record["parent_id"],
        "proposal": record["proposal"],
        "valid": validity_summary(research, candidate_id)["valid"],
        "evaluation_completed": completed,
        "score": evidence.get("score") if completed else None,
        "metrics": evidence.get("metrics") if completed else None,
        "feasible": evidence.get("feasible") if completed else None,
    }
    if candidate_id in research.replaced_candidates:
        entry["replaced"] = True  # rejected by the reviewer without using up a candidate
    if completed and evidence.get("constraint_failures"):
        entry["constraint_failures"] = evidence["constraint_failures"]
    if not completed and evidence.get("error"):
        entry["evaluation_error"] = evidence["error"]
    return entry


def validity_summary(research, candidate_id: str) -> dict:
    """Whether a candidate was accepted, from the controller's decision alone.

    ``valid`` is ``None`` while no decision exists: ``status`` then says whether
    the check is ``pending`` or ended in an ``error``, which says nothing about
    the candidate.
    """
    record = research.candidates[candidate_id]
    validity = research.evidence(candidate_id).get("validity")

    def plain(text: str) -> str:
        """Drop the prefixes of paths that a researcher cannot open."""
        snapshot = research.root / "history/candidates" / candidate_id / "snapshot"
        for prefix in (f"{snapshot}/", "/review/candidate/", f"{research.output}/"):
            text = text.replace(prefix, "")
        return text.strip()

    if validity is None:
        if record["status"] == "invalid":  # the candidate's own files could not be saved
            return {"valid": None, "status": "error", "error": plain("; ".join(record.get("reasons", [])))}
        return {"valid": None, "status": "pending"}
    if validity.get("controller_error"):
        return {"valid": None, "status": "error", "error": plain("; ".join(validity["reasons"]))}
    if validity["verdict"] == "valid":
        return {"valid": True}
    failed = [check for check in validity.get("checks") or () if check["status"] == "fail"]
    if failed and all(check.get("reason") for check in failed):
        # The verdict's own reasons summarize these checks, so listing both would repeat each problem.
        rules = getattr(research.validity, "criteria", {})
        reasons = [f"{check['reason'].strip()} (Rule: {rules.get(check['criterion'], check['criterion'])})"
                   for check in failed]
    else:
        reasons = validity["reasons"]
    return {"valid": False, "decided_by": validity["decided_by"],
            "reasons": list(dict.fromkeys(plain(reason) for reason in reasons))}


def _scores(research, candidate_id: str, target: Path) -> list[dict]:
    """One row per scheduled evaluation; empty when none was scheduled."""
    evidence = research.evidence(candidate_id)
    cells = evidence.get("cells", {})
    repeats = max([evidence.get("requested_total_repeats", 0), *(cell["repeat"] for cell in cells.values())])
    named_conditions = research.conditions != ("default",)
    rows = []
    for case in research.tasks:
        for condition in research.conditions:
            for repeat in range(1, repeats + 1):
                row = {"case": case, **({"condition": condition} if named_conditions else {}), "repeat": repeat}
                cell = cells.get(research._cell_key(case, condition, repeat), {})
                folder = PurePosixPath("artifacts", case, *([condition] if named_conditions else []),
                                       f"repeat-{repeat}")
                rows.append({**row, **_outcome(research, cell, target, folder)})
    return rows


def _outcome(research, cell: dict, target: Path, folder: PurePosixPath) -> dict:
    """What the controller's selected attempt measured, and the files it published."""
    attempts = cell.get("trial_starts", [])
    if not attempts:
        return {"completed": False, "metrics": None, "error": "not run"}
    # The controller appends attempts and stops at the first that completes, so the last one is its choice.
    attempt = attempts[-1]
    result = attempt.get("result", {}) if attempt["status"] in ("completed", "incomplete") else {}
    completed = result.get("completed") is True
    outcome = {"completed": completed, "metrics": result["metrics"] if completed else None}
    if not completed:
        outcome["error"] = (
            "the evaluator reported that the measurement did not finish" if result
            else ": ".join(filter(None, (attempt["status"].replace("_", " "), attempt.get("error")))))
    artifacts, trajectory, names, omitted = _chosen_files(research, attempt, result)
    published = []
    for name in names:
        destination = target / folder / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(artifacts / name, destination)
        published.append((folder / name).as_posix())
    if published:
        outcome["artifacts"] = published
    if trajectory is not None and (folder / trajectory).as_posix() in published:
        outcome["trajectory"] = (folder / trajectory).as_posix()
    if omitted:
        outcome["omitted_large_files"] = omitted
    return outcome


def _chosen_files(research, attempt: dict, result: dict) -> tuple[Path, str | None, list[str], list[dict]]:
    """What an attempt saved: its directory, its trajectory, the files researchers get, and those only listed.

    A file over ``history_file_mb`` is only listed, unless the evaluator named it in ``Evaluation.artifacts``.
    """
    artifacts = (research.output / attempt["result_path"]).parent / "artifacts"
    trajectory = _trajectory(research, result, artifacts)
    named, most = result.get("published_artifacts"), research.files.most("history_file_mb")
    names, omitted = [], []
    for name, size in _regular_files(artifacts):
        if named is not None and name not in named and name != trajectory:
            continue
        if named is None and name != trajectory and size > most:
            omitted.append({"name": name, "bytes": size})
        else:
            names.append(name)
    return artifacts, trajectory, names, omitted


def omitted_files(research) -> list[dict]:
    """Every evaluation file that researchers see listed but cannot read, because of its size."""
    found = []
    for candidate_id in research.candidates:
        for cell in research.evidence(candidate_id).get("cells", {}).values():
            for attempt in cell.get("trial_starts", [])[-1:]:
                result = attempt.get("result", {}) if attempt["status"] in ("completed", "incomplete") else {}
                if attempt["status"] != "started":
                    found += [{"candidate_id": candidate_id, "case": cell["task_id"], "repeat": cell["repeat"], **item}
                              for item in _chosen_files(research, attempt, result)[3]]
    return found


def _trajectory(research, result: dict, artifacts: Path) -> str | None:
    """The saved trajectory's path within the attempt's artifacts, when it names one there."""
    path = (result.get("trajectory") or {}).get("path")
    prefix = f"/{artifacts.relative_to(research.root).as_posix()}/"
    return path.removeprefix(prefix) if isinstance(path, str) and path.startswith(prefix) else None


def saved_files(research, attempt: dict) -> list[tuple[str, int]]:
    """Names and sizes of the files one evaluation attempt saved for researchers."""
    return _regular_files((research.output / attempt["result_path"]).parent / "artifacts")


def _regular_files(root: Path) -> list[tuple[str, int]]:
    """Names and sizes of the regular files below ``root``. Links are never followed or listed:
    a failed attempt's artifacts were not sealed, so they may hold anything."""
    found = []
    if root.is_symlink():
        return found
    for current, _, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(current) / name
            if path.is_file() and not path.is_symlink():
                found.append((path.relative_to(root).as_posix(), path.stat().st_size))
    return sorted(found)


def copy_tree(source: Path, target: Path) -> None:
    """Copy a tree as new, writable files, so the view never shares inodes with evidence."""
    for current, _, files in os.walk(source, followlinks=False):
        relative = Path(current).relative_to(source)
        (target / relative).mkdir(parents=True, exist_ok=True)
        for name in files:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Memory views copy regular files only: {path}")
            shutil.copyfile(path, target / relative / name)
