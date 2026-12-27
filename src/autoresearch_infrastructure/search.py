"""One researcher start: a charged agent session that submits one candidate, or several in a row."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections import Counter
from pathlib import Path
from string import Template
from uuid import uuid4

from .coding_agent import FinishedResearcherError, native_agent_cost
from .file_limits import NO_LIMITS
from .persistence import digest, sha256_file, write_json
from .probes import ProbeError
from .research import SEED, DuplicateCandidateError
from .source_tree import materialize, snapshot, task_context_digest
from .workspace_debug import Debug, WorkspaceRound

RESEARCHER_PROTOCOL = Template(Path(__file__).with_name("researcher-protocol.md").read_text())


CANDIDATE = "/workspace/candidate"


def candidate_path(start=None) -> str:
    """Where the researcher sees the candidate: the task's own path when it names one."""
    return getattr(start, "candidate_at", None) or CANDIDATE


def researcher_prompt(goal: str, *, parent_id: str, repeats: int, start=None) -> str:
    """The task's own instructions, followed by the file layout and how to submit.

    ``start`` is an ``inputs.Start``. Without one, or with the default memory,
    the text is the standard one: every candidate under ``/history``.
    """
    rows, evidence = "", f"Read its evidence at `/history/candidates/{parent_id}/` before editing."
    starting, copied = f"The unchanged baseline is `candidate-0001`. Your starting version is `{parent_id}`.", None
    if parent_id == SEED:
        starting = ("You start from the task's template. It is unfinished, so it was never reviewed or measured, "
                    "and no candidate is selected yet.")
        copied = "the task's template"
        evidence = "If `/history` lists earlier candidates, read why they were not selected before editing."
    elif start is not None and not start.baseline:
        starting = f"This run began from an unmeasured template. Your starting version is `{parent_id}`."
    if start is not None:
        if start.visible is not None:
            shown = "no earlier candidates" if not start.visible else (
                f"only {len(start.visible)} earlier candidate(s): " + ", ".join(f"`{c}`" for c in start.visible))
            evidence = (evidence if parent_id in (SEED, *start.visible) else
                        "Its record is not shown.") + f" In this run `/history` holds {shown}."
        if start.preloaded:
            rows += ("\n| `/history/preloaded/` | Read-only records from earlier experiments, for reference. "
                     "They are not candidates or results of this run. |")
        if start.log:
            rows += ("\n| `/history/log.md` | A research log written from the saved records "
                     "before each start: every candidate shown, its idea, verdict and score. |")
        if start.summary:
            rows += "\n| `/history/summary.md` | A summary of the candidates shown, written for this run. |"
        if start.conversations:
            rows += ("\n| `/history/conversations/` | The conversations of earlier researchers in this run, "
                     "as ATIF JSON, oldest first. |")
    submissions = 1 if start is None else start.submissions
    context = start is None or start.context
    history_row, evidence_guide = _ARCHIVE if start is not None and start.layout == "archive" else _COMPACT
    candidate = candidate_path(start)
    candidate_row = (f"| `{candidate}/` | Your editable solution, copied from {copied or f'`{parent_id}`'}. Only this directory "
                     "is submitted. |\n")
    if candidate != CANDIDATE:
        candidate_row += ("| `/workspace/` | Your working directory, for notes and scratch files. It is not "
                          "submitted. |\n")
    return goal.rstrip() + "\n\n" + RESEARCHER_PROTOCOL.substitute(
        candidate_row=candidate_row, history_row=history_row, evidence_guide=evidence_guide,
        probes=_probes(start.probes, candidate) if start is not None and start.probes else "",
        starting_version=starting, repeats=repeats, memory_rows=rows, parent_evidence=evidence,
        context_row="| `/context/` | Read-only task material. |\n" if context else "",
        readonly="`/context` and `/history` are" if context else "`/history` is",
        after_recording=_after_recording(submissions, candidate, start is not None and start.replacements > 0),
    )


def _after_recording(submissions: int | None, candidate: str, replacements: bool) -> str:
    """What the prompt says about a reply to a submission."""
    if submissions == 1:
        return _ONE_SUBMISSION if not replacements else _ONE_OR_A_REPLACEMENT.format(candidate=candidate)
    return _SEVERAL_SUBMISSIONS.format(
        candidate=candidate, replacing=_REPLACING.format(candidate=candidate) if replacements else "",
        limit="as many candidates as the run's budget allows" if submissions is None
        else f"up to {submissions} candidates")


def _probes(probes, candidate: str) -> str:
    """The prompt's section on the probes this task offers."""
    def cell(text):
        return " ".join((text or "").split()).replace("|", "\\|")

    rows = "\n".join(f"| `{probe['name']}` | {cell(probe['description']) or '-'} | {cell(probe['input']) or 'none'} "
                     f"| {probe['limit']} |" for probe in probes)
    return _PROBES.format(rows=rows, candidate=candidate, name=probes[0]["name"])


_PROBES = """\
## Check your work before you submit

A probe is a quick, low-fidelity check of the files now in `{candidate}/`. It is
not a submission: it uses no candidate and does not affect which one is
selected. Use probes to find out whether you are on the right track, and change your
files until you expect the full evaluation to go well. The full evaluation may still differ.

| Probe | What it does | Input file | Uses before each submission |
| --- | --- | --- | --- |
{rows}

Run one with the `run_probe` tool and `{{"probe": "{name}"}}`. If the probe takes an
input file, write it first and add its path: `"input_path": "input.json"`, relative to
`/workspace`. In a terminal harness, write these arguments to a JSON file and run
`python /opt/autoresearch/mcp_proxy.py --probe /tmp/probe.json`. The reply holds
the result, and `/history/probes/<probe id>/` keeps it with any files the probe
saved. A probe that is refused before it runs is not counted; one that runs and
fails is. In a terminal harness, wait for each reply with the longest wait it allows,
and put `timeout 60` before other commands that might hang.

"""


# How each memory layout is described: the row for one candidate, and how to find what happened in a trial.
_COMPACT = ("""\
| `/history/candidates/<id>/` | One earlier candidate: its files in `snapshot/`, its changes in `diff.patch`, \
whether it was accepted and what to fix in `validity.json`, and its results in `scores.json`. |""", """\
`scores.json` has one row for each evaluation, with its metrics. When the
evaluator published files, such as a log or a plot, `artifacts` lists them, and
`trajectory` names the native trajectory when one exists. Those paths are relative
to the candidate's directory. Use them to see what happened in a trial.""")
_ARCHIVE = ("""\
| `/history/candidates/<id>/` | One earlier candidate: its files in `snapshot/`, its changes in `diff.patch`, \
its review in `validity/`, and its results in `evaluations/`. |""", """\
The index links each trial's result, and its native trajectory when one exists,
under `attempts[].paths`. Those paths are relative to `/history`. Use the result
and native trajectory paths linked in `/history/index.json` to see what happened
in a trial.""")


_ONE_SUBMISSION = """\
- A reply containing `candidate_id` means your candidate was recorded. Stop
  there, even if it is invalid, its evaluation failed, or its score is poor.
  This attempt allows one submission.
- The reply may say `evaluating`: your candidate is saved and its
  evaluation finishes without you. Stop there too, and do not wait for it."""
_ONE_OR_A_REPLACEMENT = """\
- A reply containing `candidate_id` means your candidate was recorded. Read
  `next` in the reply. When it is null, stop, even if your candidate is invalid,
  its evaluation failed, or its score is poor.
- When `next` holds a `replaces`, the reviewer rejected your draft before it was
  evaluated and you may replace it. `{candidate}/` still holds
  your draft. Read the reasons under `validity`, fix the draft and submit it
  again in the same way. Fix every reason at once, because replacements are limited.
- The reply may say `evaluating`: your candidate is saved and its
  evaluation finishes without you. Stop there too, and do not wait for it.
- In a terminal harness, wait for each reply with the longest wait it allows, and
  put `timeout 60` before other commands that might hang."""
_REPLACING = """\
- When `next` holds a `replaces`, the reviewer rejected your draft before it was
  evaluated and you may replace it. `{candidate}/` still holds
  that draft, not a fresh copy. Read the reasons under `validity`, fix the draft
  and submit it again.
"""
_SEVERAL_SUBMISSIONS = """\
- A reply containing `candidate_id` means your candidate was recorded, even if
  it is invalid, its evaluation failed, or its score is poor. In this session
  you may record {limit}, one at a time.
- Read `next` in each reply. When it names a `parent_id`, `{candidate}/`
  now holds a fresh copy of that candidate, which is the best one so far and
  may not be the one you just submitted. `/history` has been updated. Read the
  new evidence, edit the files and submit again in the same way.
{replacing}- In a terminal harness, wait for each reply with the longest wait it allows, and
  put `timeout 60` before other commands that might hang.
- When `next` is null, stop: this session can record no more candidates."""


class SubmissionRecorder:
    """Lets one researcher start record candidates, each from the parent the controller chose.

    The controller, not the researcher, chooses the parent and the repeat count.
    By default a start records one candidate. With ``limit`` above one, or
    ``None`` for no limit of its own, the same session may record more:
    after each recording, ``advance()`` either returns the next parent, having
    put a fresh copy of it in the workspace, or raises ``StopIteration`` with
    the reason no further candidate fits. The reply's ``next`` tells the
    researcher which. ``probes`` is an ``ari.Probes``: the session may run each
    of them up to its limit before each submission. ``refresh()`` runs after every recording, so ``/history``
    includes the new candidate before the researcher reads the reply.

    While the experiment has ``reviewer_replacements`` left, a draft that its reviewer
    rejects does not count against ``limit``. The session goes on with the draft's
    files as they are, so the researcher can fix them, once ``advance(keep=True)``
    agrees that another candidate fits.

    ``waits`` says whether the session needs its results: it may submit again, or
    it has probes, or it may have to replace a rejected draft. ``on_saved`` tells a client that
    its candidate is safely saved while the review and evaluation go on, or only the
    evaluation when a rejection could be replaced; see ``tool_server.call_options``.
    """

    def __init__(self, research, parent_id, repeats, *, limit: int | None = 1, advance=None,
                 candidate: str = CANDIDATE, refresh=None, probes=None):
        self.probes, self.probed = probes, Counter()
        self.session = len(researcher_starts(research)) + 1 if probes is not None else None
        self.research, self.parent_id, self.repeats = research, parent_id, repeats
        self.limit, self.advance, self.candidate = limit, advance, candidate
        self.refresh = refresh
        self.attempts, self.replaced, self.closed, self.submissions = 0, 0, None, []
        self.replaces = self._may_replace()

    def _may_replace(self) -> bool:
        budget = getattr(self.research, "candidate_budget", None)
        return budget is not None and budget()["replacements"]["remaining"] > 0

    def _require_open(self):
        if self.limit == 1 and self.attempts > self.replaced:
            raise ValueError("This invocation already submitted its one candidate; stop")
        if self.closed:
            raise ValueError(f"This session can record no more candidates ({self.closed}); stop")

    @property
    def waits(self) -> bool:
        return self.limit != 1 or self.probes is not None or self.replaces

    @property
    def probe_tools(self) -> list[dict]:
        """The probes to offer in this session's tool."""
        return self.probes.describe() if self.probes is not None else []

    def dispatch_run_probe(self, session_id, arguments):
        """Run a probe on the current files. It is not a submission and never closes the session."""
        if self.probes is None:
            raise ValueError("Unknown tool")
        self._require_open()
        if not isinstance(arguments, dict) or not set(arguments) <= {"probe", "input"}:
            raise ValueError("A probe takes its name and, for some probes, an input file")
        name = arguments.get("probe")
        limit = self.probes.probes[name].limit if isinstance(name, str) and name in self.probes.probes else None
        if limit is not None and self.probed[name] >= limit:
            raise ValueError(f"All {limit} uses of the {name} probe before this submission are used. "
                             "Submit your candidate with record_candidate")
        try:
            result = self.probes.run(name, input=arguments.get("input"), session=self.session)
        except ProbeError as error:
            self.probed[name] += 1
            raise ProbeError(f"{error}. Uses left before you submit: {limit - self.probed[name]}") from error
        self.probed[name] += 1
        if self.refresh is not None:
            self.refresh()
        return {**result, "uses_left_before_submission": limit - self.probed[name]}

    def dispatch_record_candidate(self, session_id, arguments, on_saved=None):
        self._require_open()
        if not isinstance(arguments, dict) or arguments.get("candidate") != "workspace":
            raise ValueError("Submit a new workspace candidate; inspect saved history with native tools")
        if arguments.get("parent_id") not in (None, self.parent_id):
            raise ValueError("Every candidate starts from your starting version; leave out parent_id")
        if arguments.get("total_repeats", self.repeats) != self.repeats:
            raise ValueError("The repeat count is already set; leave out total_repeats")
        proposal = arguments.get("proposal")
        if not isinstance(proposal, dict) or any(
            not isinstance(proposal.get(key), str) or not proposal[key].strip()
            for key in ("hypothesis", "mechanism")
        ):
            raise ValueError("Record a nonempty hypothesis and mechanism")
        self.attempts += 1
        # A rejected draft may have to be replaced, so its client must not leave before the review.
        news = "on_accepted" if self._may_replace() else "on_saved"
        try:
            result = self.research.dispatch_record_candidate(
                session_id, {**arguments, "parent_id": self.parent_id, "total_repeats": self.repeats},
                **({news: on_saved} if on_saved is not None else {}),
            )
        except DuplicateCandidateError:
            self.attempts -= 1  # nothing was saved, so the researcher may edit and submit again
            raise
        entry = {"candidate_id": result.get("candidate_id"), "parent_id": self.parent_id, "next_parent_id": None}
        self.submissions.append(entry)
        if self.probes is not None:
            self.probed.clear()
            self.probes.submitted(self.session, entry["candidate_id"])
        if self.refresh is not None:
            self.refresh()
        if result.get("replaced"):
            return self._replace(result, entry)
        if self.limit == 1:
            return {**result, "next": None} if self.replaces else result
        if self.limit is not None and self.attempts - self.replaced >= self.limit:
            self.closed = "this session's candidates are used"
        else:
            try:
                self.parent_id = entry["next_parent_id"] = self.advance()
            except StopIteration as stop:
                self.closed = str(stop.value)
        if self.closed:
            return {**result, "next": None, "stopped": self.closed}
        best = ("the starting template, because no candidate is selected yet" if self.parent_id == SEED
                else f"{self.parent_id}, the best candidate so far")
        # Say plainly that the session goes on: a null count read as "none left" ended a real session early.
        following = {"parent_id": self.parent_id,
                     "note": f"This session continues. {self.candidate}/ now holds a fresh copy of "
                             f"{best}. Edit it and submit again; the reply to "
                             "that submission says whether another fits the budget."}
        if self.limit is not None:
            following["remaining_in_this_session"] = self.limit - (self.attempts - self.replaced)
        return {**result, "next": following}

    def _replace(self, result: dict, entry: dict) -> dict:
        """The reply to a rejected draft that used no candidate: this session goes on with the same files."""
        self.replaced += 1
        try:
            if self.advance is not None:
                self.advance(keep=True)
        except StopIteration as stop:
            self.closed = str(stop.value)
            return {**result, "next": None, "stopped": self.closed}
        entry["next_parent_id"] = self.parent_id
        return {**result, "next": {
            "parent_id": self.parent_id, "replaces": entry["candidate_id"],
            "note": f"This session continues. The reviewer rejected {entry['candidate_id']}, which used no candidate. "
                    f"{self.candidate}/ still holds its files. Fix every reason in the review and submit again.",
        }}


def reset_candidate(research, parent_id: str) -> None:
    """Replace the candidate files in place, so a running agent's working directory stays valid."""
    payload = snapshot(research.candidate_files(parent_id))
    for child in research.workspace.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for name, text in payload.items():
        path = research.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def propose(research, agent, prompt: str, *, parent_id: str, repeats: int, ledger, context: Path,
            history: Path | None = None, record: dict | None = None, retain: bool | None = None,
            submissions: int | None = 1, advance=None, candidate: str = CANDIDATE,
            refresh=None, probes=None, debug: Debug | None = None, carry_attempts: bool = False) -> dict:
    """Start one researcher on a copy of ``parent_id`` and report what it did.

    The start is charged to ``ledger`` before the agent runs and is never
    refunded. A researcher that fails is recorded and returned, not raised, so
    the caller can spend its remaining starts. Anything it submitted before
    failing stays recorded.

    ``history`` is the directory mounted at ``/history``, and ``refresh()``
    updates it after each recording. By default this start gets the view that
    the default ``Memory`` describes. ``record`` describes this start's inputs. It
    is saved with the exact prompt under ``agent/inputs/<invocation>/``.
    ``submissions`` is how many candidates this one session may record: one
    by default, a larger number, or ``None`` for no limit of its own. Beyond
    one, ``advance()`` is called after each recording; see ``SubmissionRecorder``.
    ``advance(keep=True)`` is called after a rejected draft that may be replaced,
    and must then leave the candidate files alone.
    ``candidate`` is the container path the researcher edits, named in replies.
    ``probes`` is an ``ari.Probes`` whose probes the session may run.
    ``debug`` is an ``ari.Debug``; with ``workspace=True`` the workspace is saved before and after the session.
    ``carry_attempts`` shows this start the logs and the latest draft of earlier
    sessions for the same proposal that ended without a candidate, and saves its
    own for the next one.
    ``retain`` makes what survives a start explicit. ``None`` leaves files
    outside the candidate as they are. ``True`` clears the workspace, restores
    the files the previous start exported, and after this start exports the
    files left outside ``candidate/`` as a sealed copy. ``False`` clears the
    workspace and exports nothing, so a start begins with only the candidate.
    """
    previous = researcher_retry_history(research, parent_id) if carry_attempts else []
    draft = previous[-1].get("draft") if previous else None
    previous_logs, draft_path = [], None
    for item in previous:
        log = item["retry_log"]
        source = research.root / log["path"]
        if task_context_digest(source, NO_LIMITS) != log["sha256"]:
            raise ValueError(f"Saved failed researcher log changed: {source}")
        previous_logs.append(source)
    if previous:
        paths = "\n".join(
            f"- Attempt {number}: `/previous-attempts/{number}/trajectory.json` when saved, "
            f"and `/previous-attempts/{number}/failure.json` for its ending."
            for number, _ in enumerate(previous, 1)
        )
        prompt += ("\n\nEarlier attempts at this same proposal ended without a candidate. "
                   "Their saved logs are available as read-only files:\n"
                   f"{paths}\nRead the relevant steps before continuing. Your editable candidate "
                   "is a fresh copy of your starting version. It does not include changes from earlier attempts.\n")
    if draft and draft.get("path"):
        draft_path = research.root / draft["path"]
        if digest(snapshot(draft_path)) != draft["sha256"]:
            raise ValueError(f"Saved failed researcher draft changed: {draft_path}")
        prompt += ("The latest attempt's draft is read-only at `/previous-draft/`. Use its changes "
                   "only if they are useful.\n")
    key = ledger.start("researcher", str(research.output))
    invocation = uuid4().hex
    evidence = research.root / "agent/invocations" / invocation
    inputs = research.root / "agent/inputs" / invocation
    own_view = research.root / "agent/view" if history is None else None
    if own_view is not None:
        from . import memory  # imported here because it reads earlier starts through this module
        history = own_view

        def refresh():
            memory.prepare(research, memory.Memory(), number=len(researcher_starts(research)) + 1,
                           parent_id=parent_id, repeats=repeats, preloaded=None, view=own_view)
    recorder = SubmissionRecorder(research, parent_id, repeats, limit=submissions, advance=advance,
                                  candidate=candidate, refresh=refresh, probes=probes)
    status, error, settled, retryable, attempt = "interrupted", None, False, False, {}
    # A task with no context files gets no /context, so the file table lists only what exists.
    readonly = {**({context: "/context"} if any(Path(context).iterdir()) else {}), history: "/history",
                **{source: f"/previous-attempts/{number}" for number, source in enumerate(previous_logs, 1)},
                **({draft_path: "/previous-draft"} if draft_path else {})}
    captured = None if debug is None or not debug.workspace else WorkspaceRound(
        research, debug, invocation=invocation, number=len(researcher_starts(research)) + 1, parent_id=parent_id,
        readonly=readonly, candidate=candidate)
    described = {
        **(record or {}),
        "parent_id": parent_id,
        "parent_hash": research.seed_hash if parent_id == SEED else research.candidates[parent_id]["source_hash"],
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        **({"previous_attempts": [{"invocation": item["invocation"],
                                   "trajectory_sha256": item.get("trajectory_sha256"),
                                   "retry_log": item.get("retry_log"),
                                   "draft": item.get("draft")}
                                  for item in previous]}
           if previous else {}),
    }
    try:
        restored = None
        if retain is not None:
            shutil.rmtree(research.root / "workspace")
            restored = _restore(research) if retain else None
            research.workspace.mkdir(parents=True, exist_ok=True)
        research.reset_workspace(parent_id)
        if own_view is not None:
            refresh()
        inputs.mkdir(parents=True)
        (inputs / "prompt.md").write_text(prompt, encoding="utf-8")
        described["restored"] = restored
        write_json(inputs / "inputs.json", described)  # saved before the agent runs, completed after
        if captured is not None:
            captured.begin()
        try:
            agent.run(
                prompt,
                workspace=research.root / "workspace",
                evidence=evidence,
                readonly=readonly,
                recorder=recorder,
                jobs_root=research.output / "harbor-jobs",
            )
            status = "completed"
            if carry_attempts and not recorder.attempts:
                status = "failed"
                error = "Researcher ended without submitting a candidate"
                write_json(evidence / "failure.json", {"type": "NoSubmission", "message": error})
                retryable = True
        except FinishedResearcherError as exc:
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
            write_json(evidence / "failure.json", {"type": type(exc).__name__, "message": str(exc)})
            retryable = recorder.attempts == 0
        except Exception as exc:
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
            write_json(evidence / "failure.json", {"type": type(exc).__name__, "message": str(exc)})
        settled = True
    finally:
        try:
            if captured is not None:
                captured.finish(status, evidence / "trajectory.json")
        finally:  # stopping the capture must not lose the start's accounting
            if status == "interrupted":
                status = "failed"
            if own_view is not None:
                memory.discard(own_view)
            # An interrupted start has no final cost, so it is recorded as unknown.
            cost = native_agent_cost(evidence) if settled else None
            ledger.finish(key, status=status, cost_usd=cost)
            _index_trajectory(research, evidence)
            if carry_attempts:
                attempt = {"retryable": retryable, "retry_log": None, "draft": None}
                if settled and not recorder.attempts:
                    attempt["draft"] = _save_failed_draft(research, invocation)
                if retryable:
                    try:
                        attempt["retry_log"] = _save_retry_log(research, invocation, evidence)
                    except (OSError, UnicodeError, ValueError) as exc:
                        attempt["retryable"] = False
                        error = f"{error}; its logs could not be saved for a retry: {type(exc).__name__}: {exc}"
            _log_start(research, invocation, evidence, status, _export(research, invocation) if retain else None,
                       parent_id=parent_id, submitted=recorder.attempts > 0, error=error, **attempt)
            if inputs.is_dir():
                write_json(inputs / "inputs.json", {**described, "submissions": recorder.submissions})
    return {"status": status, "submitted": recorder.attempts > 0, "error": error, "evidence": str(evidence),
            **attempt,
            "candidates": [entry["candidate_id"] for entry in recorder.submissions]}


def researcher_starts(research) -> list[dict]:
    """Earlier researcher starts of this experiment, oldest first."""
    path = research.root / "agent/researcher-starts.json"
    return json.loads(path.read_text())["starts"] if path.exists() else []


def researcher_retry_history(research, parent_id: str) -> list[dict]:
    """The finished sessions for this proposal that submitted nothing, oldest first.

    A session with an unconfirmed ending, such as one the user stopped, is not one of them.
    """
    previous = []
    for start in reversed(researcher_starts(research)):
        if start.get("parent_id") != parent_id or start.get("submitted") is not False:
            break
        if start.get("retryable"):
            previous.append(start)
    return previous[::-1]


def _log_start(research, invocation: str, evidence: Path, status: str, retained: dict | None, **outcome) -> None:
    trajectory = evidence / "trajectory.json"
    starts = researcher_starts(research)
    starts.append({
        "invocation": invocation,
        "status": status,
        "trajectory": trajectory.relative_to(research.root).as_posix() if trajectory.is_file() else None,
        "trajectory_sha256": sha256_file(trajectory) if trajectory.is_file() else None,
        "retained": retained,
        **outcome,
    })
    write_json(research.root / "agent/researcher-starts.json", {"starts": starts})


def _save_retry_log(research, invocation: str, evidence: Path) -> dict:
    """Seal only the transcript and ending for the next researcher's read-only mount."""
    target = research.root / "agent/retry-logs" / invocation
    target.mkdir(parents=True, exist_ok=False)
    for name in ("trajectory.json", "failure.json"):
        source = evidence / name
        if source.is_file():
            shutil.copyfile(source, target / name)
    if not (target / "failure.json").is_file():
        raise ValueError("Finished failed researcher has no failure.json")
    return {"path": target.relative_to(research.root).as_posix(),
            "sha256": task_context_digest(target, NO_LIMITS)}


def _save_failed_draft(research, invocation: str) -> dict:
    """Seal an unsubmitted draft for inspection without recording a candidate."""
    try:
        payload = snapshot(research.workspace)
        target = research.root / "agent/failed-drafts" / invocation
        materialize(target, payload)
        return {"path": target.relative_to(research.root).as_posix(),
                "sha256": digest(payload)}
    except (OSError, UnicodeError, ValueError) as exc:
        return {"path": None, "error": f"{type(exc).__name__}: {exc}"}


def _export(research, invocation: str) -> dict:
    """Seal the files a start left outside the candidate, for the next start to restore.

    Only regular files are kept; links and special files are listed as dropped.
    A tree beyond the context limits is not retained at all, and the reason is
    recorded, so the next start begins without it rather than with a partial copy.
    """
    workspace = research.root / "workspace"
    target = research.root / "agent/retained" / invocation
    dropped = []
    target.mkdir(parents=True)
    for current, dirs, files in os.walk(workspace, followlinks=False):
        relative = Path(current).relative_to(workspace)
        if relative.parts[:1] == ("candidate",):
            dirs[:] = []
            continue
        for name in list(dirs):
            if (Path(current) / name).is_symlink():
                dropped.append((relative / name).as_posix())
                dirs.remove(name)
        for name in files:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                dropped.append((relative / name).as_posix())
                continue
            (target / relative).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target / relative / name)
    try:
        sealed = task_context_digest(target, research.files)
    except ValueError as exc:
        shutil.rmtree(target)
        return {"path": None, "sha256": None, "dropped": dropped, "error": str(exc)}
    return {"path": target.relative_to(research.root).as_posix(), "sha256": sealed, "dropped": dropped}


def _restore(research) -> dict | None:
    """Copy the last export back into the workspace after checking its seal."""
    exported = next((start["retained"] for start in reversed(researcher_starts(research))
                     if start.get("retained") and start["retained"].get("path")), None)
    if exported is None:
        return None
    source = research.root / exported["path"]
    if task_context_digest(source, NO_LIMITS) != exported["sha256"]:
        raise ValueError(f"Retained workspace files changed after they were exported: {source}")
    shutil.copytree(source, research.root / "workspace", dirs_exist_ok=True)
    return {"path": exported["path"], "sha256": exported["sha256"]}


def _index_trajectory(research, evidence: Path) -> None:
    metadata = evidence / "trajectory-metadata.json"
    if not metadata.exists():
        return
    path = research.root / "agent/trajectory-index.json"
    index = json.loads(path.read_text()) if path.exists() else {"trajectories": []}
    index["trajectories"].append(json.loads(metadata.read_text()))
    write_json(path, index)
