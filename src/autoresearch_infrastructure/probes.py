"""Probes: low-fidelity checks a researcher runs on work in progress, before it submits a candidate.

A task names its probes, each a trusted function with its own limit. A probe is
never a candidate: it uses no candidate, review or evaluation, and its result
never affects selection. Each one is recorded in the session's ``probes.json``,
with the files it saw under ``probes/<id>/``. What researchers may read of a
finished probe is published to ``history/probes/<id>/``, all at once.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from . import history_view
from .api import Evaluation, EvaluationContext, Metric, _number, _published, code_identity
from .file_limits import FileLimitError
from .persistence import digest, remove_tree, sha256_file, write_bytes, write_json
from .source_tree import evaluation_evidence_digest, materialize, snapshot

DEFAULT_LIMIT = 10
MAX_INPUT_BYTES = 1_000_000
MAX_RESULT_BYTES = 100_000
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
COMPARISON_NOTE = ("Researchers can test unfinished work with probes, which are not counted as evaluations. "
                   "Do not compare models, harnesses or runs by their number of evaluations alone.")


@dataclass(frozen=True)
class ProbeContext(EvaluationContext):
    """What a probe is told: an evaluator's context, and the researcher's input file.

    ``task`` is the first case and ``repeat`` is 1, so a probe may pass its
    context on to the task's evaluator, or change it with
    ``dataclasses.replace``. ``input`` is a copy of the file the researcher
    gave, or None. Researchers may read what is saved in ``artifacts``, never
    what is saved in ``private_artifacts``.
    """

    input: Path | None = None


@dataclass(frozen=True)
class Probe:
    """A low-fidelity check of a researcher's current files.

    ``run``
        ``(candidate, ProbeContext) -> Evaluation`` or a JSON object. Trusted
        code that looks at a copy of the current files, at the researcher's
        input file, or at both. An ``Evaluation`` may hold any metrics.
    ``description``
        What the researcher is told the probe does.
    ``limit``
        Times a researcher may use it before each submission. The default is 10
        and 0 turns it off. ``[probes]`` in the run settings can change it.
    ``input``
        What the researcher's input file must hold, for a probe that takes one.
        Without it, an input file is refused.
    ``check``
        ``(candidate, ProbeContext) -> None``, run before the probe. Raise an
        error to refuse a bad input: the researcher is shown the error and the
        use is not counted.
    """

    run: Callable
    description: str = ""
    limit: int = DEFAULT_LIMIT
    input: str | None = None
    check: Callable | None = None

    def __post_init__(self):
        if not callable(self.run) or (self.check is not None and not callable(self.check)):
            raise ValueError("A probe's run and check are functions of (candidate, context)")
        if type(self.limit) is not int or self.limit < 0:
            raise ValueError("A probe's limit must be a nonnegative integer")
        if not isinstance(self.description, str) or not isinstance(self.input, (str, type(None))):
            raise ValueError("A probe's description and input are text")

    def identity(self) -> dict:
        return {"run": code_identity(self.run), "description": self.description, "limit": self.limit,
                "input": self.input, "check": code_identity(self.check) if self.check else None}


class ProbeError(ValueError):
    """The probe ran and failed. The use counts."""


def named(probes) -> dict[str, Probe]:
    """A task's probes by name. A plain function is a probe with the defaults."""
    if not isinstance(probes, Mapping) or any(
            not isinstance(name, str) or not _NAME.fullmatch(name) for name in probes):
        raise ValueError("probes maps names of letters, digits, - and _ to ari.Probe values")
    return {name: probe if isinstance(probe, Probe) else Probe(probe) for name, probe in probes.items()}


def limited(probes: Mapping[str, Probe], limits: Mapping[str, int]) -> dict[str, Probe]:
    """The probes with the limits a run's settings give them, without those turned off."""
    unknown = sorted(set(limits) - set(probes))
    if unknown:
        raise ValueError(f"[probes] names {unknown}, but this task's probes are {sorted(probes)}")
    changed = {name: replace(probe, limit=limits.get(name, probe.limit)) for name, probe in probes.items()}
    return {name: probe for name, probe in changed.items() if probe.limit}


class Probes:
    """The probes of one experiment: runs them and keeps their records.

    Limits are applied by the researcher's session, not here.
    """

    def __init__(self, research, probes: Mapping[str, Probe]):
        self.research, self.probes = research, named(probes)
        self.path = research.root / "probes.json"
        self._history = research.root / "history/probes"
        records = self.records()
        stopped = [record for record in records if record["status"] == "started"]
        for record in stopped:  # the controller stopped during these
            record["status"] = "interrupted"
            if (self._history / record["id"]).exists():
                remove_tree(self._history / record["id"])
        if stopped:
            self._save(records)

    def describe(self) -> list[dict]:
        """What a researcher is told about each probe."""
        return [{"name": name, "description": probe.description, "limit": probe.limit, "input": probe.input}
                for name, probe in self.probes.items()]

    def records(self) -> list[dict]:
        """Every probe that started, oldest first."""
        return records(self.research)

    def summary(self) -> dict:
        saved = self.records()
        return {
            "limits_per_submission": {name: probe.limit for name, probe in self.probes.items()},
            "used": {name: sum(record["probe"] == name for record in saved) for name in self.probes},
            "failed": sum(record["status"] != "completed" for record in saved),
            "note": COMPARISON_NOTE,
        }

    def run(self, name: str, *, input: dict | None = None, session: int | None = None) -> dict:
        """Run one probe on the current workspace and return what the researcher sees.

        ``input`` is ``{"path": ..., "base64": ...}``, a file's name and
        contents. ``ProbeError`` means that the probe ran and failed. Any other
        error means that it was refused before it ran.
        """
        research = self.research
        research._require_owner()
        probe = self.probes.get(name) if isinstance(name, str) else None
        if probe is None:
            raise ValueError(f"Unknown probe; use one of {sorted(self.probes)}")
        source, data = _input(probe, name, input)
        with research._lock:
            if research._writer.closed:
                raise ValueError("Research controller is closed")
            if research._recording:
                raise ValueError("A candidate evaluation is already running")
            research._recording = True
        incoming = research.root / "probes" / f".incoming-{uuid4().hex}"
        try:
            payload = snapshot(research.workspace)
            candidate_hash = digest(payload)
            incoming.mkdir(parents=True)
            materialize(incoming / "candidate", payload)
            research._freeze_tree(incoming / "candidate")
            if data is not None:
                write_bytes(incoming / "input", data)
                (incoming / "input").chmod(0o444)
            if probe.check is not None:
                self._check(probe, incoming, candidate_hash)
            return self._run(probe, name, incoming, candidate_hash, source, session)
        finally:
            if incoming.exists():
                remove_tree(incoming)
            research._recording = False

    def submitted(self, session: int | None, candidate_id: str) -> None:
        """Say which candidate a session submitted after its latest probes."""
        saved = self.records()
        latest = [record for record in saved if record["session"] == session and record["submitted_as"] is None]
        for record in latest:
            record["submitted_as"] = candidate_id
        if latest:
            self._save(saved)

    def _context(self, work: Path, private: Path, candidate_hash: str) -> ProbeContext:
        research = self.research
        (work / "artifacts").mkdir()
        private.mkdir(parents=True)
        return ProbeContext(research.tasks[0], research.conditions[0], 1, candidate_hash, research.contract_hash,
                            work / "artifacts", private, work / "input" if (work / "input").exists() else None)

    def _check(self, probe: Probe, incoming: Path, candidate_hash: str) -> None:
        private = incoming / "private"
        try:
            probe.check(incoming / "candidate", self._context(incoming, private, candidate_hash))
        except Exception as error:
            raise ValueError(f"Refused before it ran, so nothing was used: {_text(error)}") from error
        remove_tree(incoming / "artifacts")
        remove_tree(private)

    def _run(self, probe, name, incoming, candidate_hash, source, session) -> dict:
        research, saved = self.research, self.records()
        probe_id = f"probe-{len(saved) + 1:04d}"
        work = research.root / "probes" / probe_id
        given = incoming / "input"
        record = {
            "id": probe_id, "probe": name, "session": session, "submitted_as": None, "status": "started",
            "candidate_hash": candidate_hash,
            "input": None if source is None else {
                "path": source, "bytes": given.stat().st_size, "sha256": sha256_file(given)},
            "identity": probe.identity(), "started_at": time.time(),
        }
        incoming.rename(work)
        self._save([*saved, record])  # saved before it runs, so a use is never lost
        try:
            context = self._context(work, research.root / "private/probes" / probe_id, candidate_hash)
            value = probe.run(work / "candidate", context)
            if digest(snapshot(work / "candidate")) != candidate_hash:
                raise ValueError("The probe changed the files it was given")
            result, metadata, chosen = _result(value, context.artifacts)
            record.update(
                artifacts_sha256=evaluation_evidence_digest(context.artifacts, limits=research.files),
                private_artifacts_sha256=evaluation_evidence_digest(context.private_artifacts,
                                                                    limits=research.files, private=True),
                metadata=metadata)
            shown = {"probe_id": probe_id, "probe": name, "result": result}
            self._publish(work, {**shown, "candidate_hash": candidate_hash, "input": record["input"]}, chosen)
            record.update(status="completed", finished_at=time.time(), result=result)
        except Exception as error:
            record.update(status="failed", finished_at=time.time(), error=_text(error))
            # A limit error is for the user and may name a file the probe did not publish.
            shown_error = "it saved files that are too large" if isinstance(error, FileLimitError) else record["error"]
            raise ProbeError(f"The probe failed: {shown_error}") from error
        except BaseException:
            record.update(status="interrupted", finished_at=time.time())
            raise
        finally:
            if record["status"] != "completed" and (self._history / probe_id).exists():
                remove_tree(self._history / probe_id)
            self._save([*saved, record])
        return {**shown, "history_relative_path": f"probes/{probe_id}/"}

    def _publish(self, work: Path, described: dict, chosen: list[str] | None) -> None:
        """Copy what researchers may read, and make it appear in history whole."""
        staged, artifacts, omitted = work / "published", [], []
        history_view.copy_tree(work / "candidate", staged / "candidate")
        if (work / "input").exists():
            shutil.copyfile(work / "input", staged / "input")
        for file, size in history_view._regular_files(work / "artifacts"):
            if chosen is not None and file not in chosen:
                continue
            if chosen is None and size > self.research.files.most("history_file_mb"):
                omitted.append({"name": file, "bytes": size})
                continue
            target = staged / "artifacts" / file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(work / "artifacts" / file, target)
            artifacts.append(f"artifacts/{file}")
        write_json(staged / "result.json", {**described, **({"artifacts": artifacts} if artifacts else {}),
                                            **({"omitted_large_files": omitted} if omitted else {})})
        self._history.mkdir(parents=True, exist_ok=True)
        os.rename(staged, self._history / described["probe_id"])

    def _save(self, saved: list[dict]) -> None:
        write_json(self.path, {"probes": saved})
        if self._history.is_dir():
            write_index(saved, self._history)


def records(research) -> list[dict]:
    path = research.root / "probes.json"
    return json.loads(path.read_text())["probes"] if path.is_file() else []


def write_index(saved: list[dict], directory: Path) -> None:
    """Write the list of finished probes that a researcher reads."""
    write_json(directory / "index.json", {"probes": [
        {"id": record["id"], "probe": record["probe"], "session": record["session"],
         "submitted_as": record["submitted_as"], "path": f"probes/{record['id']}/"}
        for record in saved if record["status"] == "completed"]})


def write_view(research, target: Path, *, session: int | None = None) -> list[str]:
    """Copy finished probes into a researcher's view: all of them, or one session's. Returns their IDs."""
    shown = [record for record in records(research) if record["status"] == "completed"
             and (session is None or record["session"] == session)]
    for record in shown:
        history_view.copy_tree(research.root / "history/probes" / record["id"], target / record["id"])
    if shown:
        write_index(shown, target)
    return [record["id"] for record in shown]


def _text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:2000]


def _input(probe: Probe, name: str, value) -> tuple[str | None, bytes | None]:
    """Check the file a researcher sent. Its path is only a label; the host never opens it."""
    if value is None:
        if probe.input is not None:
            raise ValueError(f"The {name} probe needs an input file: {probe.input}")
        return None, None
    if probe.input is None:
        raise ValueError(f"The {name} probe takes no input file")
    if not isinstance(value, dict) or set(value) != {"path", "base64"} or any(
            not isinstance(item, str) for item in value.values()) or len(value["path"]) > 1000:
        raise ValueError("A probe's input is one file's path and contents")
    if len(value["base64"]) > MAX_INPUT_BYTES * 4 // 3 + 4:
        raise ValueError(f"A probe's input file may hold at most {MAX_INPUT_BYTES} bytes")
    try:
        data = base64.b64decode(value["base64"], validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("A probe's input could not be decoded") from error
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"A probe's input file may hold at most {MAX_INPUT_BYTES} bytes")
    return value["path"], data


def _result(value, artifacts: Path) -> tuple[dict, dict | None, list[str] | None]:
    """What the researcher is shown, the evaluator's own metadata, and the artifacts it chose to show."""
    metadata = chosen = None
    if isinstance(value, Evaluation):
        if type(value.completed) is not bool or not isinstance(value.metrics, dict) or any(
                not isinstance(metric, Metric) for metric in value.metrics):
            raise ValueError("A probe's Evaluation needs Metric keys and a boolean completed")
        metrics = {metric.name: _number(number, f"Metric {metric.name}") for metric, number in value.metrics.items()}
        result = {"completed": value.completed, "metrics": metrics if value.completed else None}
        metadata = value.metadata
        if value.artifacts is not None:
            chosen = _published(value.artifacts, artifacts)
        if value.trajectory is not None:
            trajectory = Path(value.trajectory).relative_to(artifacts).as_posix()
            result["trajectory"] = f"artifacts/{trajectory}"
            if chosen is not None:
                chosen.append(trajectory)
    elif isinstance(value, dict):
        result = value
    else:
        raise ValueError("A probe returns an ari.Evaluation or a JSON object")
    json.dumps(metadata, allow_nan=False)  # refuse what the record cannot hold
    size = len(json.dumps(result, allow_nan=False).encode())
    if size > MAX_RESULT_BYTES:
        raise ValueError(f"A probe's result may hold at most {MAX_RESULT_BYTES} bytes; save the rest as artifacts")
    return json.loads(json.dumps(result)), metadata, chosen
