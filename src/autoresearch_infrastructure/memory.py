"""What one researcher start sees of the experiment's records.

The canonical history under ``sessions/research/history`` is the controller's
evidence and is never edited for a researcher. Each start gets a separate view:
the visible candidates in the compact layout of ``history_view``, an index
listing only them, the preloaded records, the selected conversations, and a log
or summary when asked for. The view is deleted after the start; its manifest is
kept in the start's input record. With ``Memory(layout="archive")`` the view
has the controller's own layout instead, and a start that hides and adds nothing
mounts the canonical history directly.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from . import history_view, probes
from .inputs import Memory, Start
from .persistence import remove_tree, sha256_file, write_json
from .research import SEED
from .search import researcher_starts


def prepare(research, memory: Memory, *, number: int, parent_id: str, repeats: int,
            preloaded: Path | None, view: Path) -> tuple[Start, Path | None, dict]:
    """Choose what this start sees.

    Returns the ``Start`` for the presenter, the directory to mount at
    ``/history`` (``None`` for the canonical history), and the manifest to
    save with the start. Calling it again with the same ``view`` refreshes
    that directory in place, so a session that is still running sees the update.
    """
    canonical = research.root / "history"
    archive = memory.layout == "archive"
    index = json.loads((canonical / "index.json").read_text())
    order = [entry["id"] for entry in index["candidates"]]
    hashes = {cid: research.candidates[cid]["source_hash"] for cid in order}
    carried = _conversations(research, memory)
    manifest = {"conversations": carried}
    submissions = 1
    if memory.conversation_mode == "continue":
        submissions = None if memory.conversations == "all" else memory.conversations
    if (archive and memory.history == "all" and preloaded is None and not memory.log and memory.summarize is None
            and not carried):
        # Nothing is hidden or added under /history, so the canonical history is mounted as it is.
        manifest["history"] = {"view": "canonical", "candidates": hashes,
                               "layout": "archive", "index_sha256": sha256_file(canonical / "index.json")}
        return Start(number, parent_id, repeats, submissions=submissions, layout="archive"), None, manifest

    if memory.history == "all":
        visible = order
    elif memory.history == "none":
        visible = []
    else:
        visible = order[-memory.history:]
    view.mkdir(parents=True, exist_ok=True)
    for child in view.iterdir():  # emptied in place: a running session has this directory mounted
        remove_tree(child) if child.is_dir() else child.unlink()
    for cid in visible:
        if archive:
            history_view.copy_tree(canonical / "candidates" / cid, view / "candidates" / cid)
        else:
            history_view.write_candidate(research, cid, view / "candidates" / cid)
    index["candidates"] = [entry for entry in index["candidates"] if entry["id"] in visible]
    if index.get("selected_candidate") not in visible:
        index["selected_candidate"] = None
    shown = index if archive else history_view.index(research, visible)
    write_json(view / "index.json", shown)
    if memory.log:
        (view / "log.md").write_text(_log(index), encoding="utf-8")
    if memory.summarize is not None:
        summary = memory.summarize(json.loads(json.dumps(shown)))
        if not isinstance(summary, str):
            raise ValueError("Memory summarize must return text")
        (view / "summary.md").write_text(summary, encoding="utf-8")
        manifest["summary_sha256"] = sha256_file(view / "summary.md")
    # Later researchers see earlier probes only when they see every earlier candidate; a session sees its own.
    probed = probes.write_view(research, view / "probes", session=None if memory.history == "all" else number)
    if probed:
        manifest["probes"] = probed
    if preloaded is not None:
        history_view.copy_tree(preloaded, view / "preloaded")
    for position, entry in enumerate(carried, 1):
        source = research.root / entry["trajectory"]
        if sha256_file(source) != entry["sha256"]:
            raise ValueError(f"A saved researcher conversation changed: {source}")
        target = view / "conversations" / f"{position:04d}-{entry['invocation']}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    manifest["history"] = {"view": "full" if visible == order else "filtered",
                           "layout": memory.layout, "candidates": {cid: hashes[cid] for cid in visible},
                           "index_sha256": sha256_file(view / "index.json"), "preloaded": preloaded is not None}
    start = Start(
        number, parent_id, repeats,
        visible=None if memory.history == "all" else tuple(visible),
        preloaded=preloaded is not None,
        conversations=tuple(entry["invocation"] for entry in carried),
        log=memory.log,
        summary=memory.summarize is not None,
        submissions=submissions,
        layout=memory.layout,
    )
    return start, view, manifest


def _parent(parent_id: str | None) -> str:
    return "the starting files" if parent_id in (None, SEED) else parent_id


def _log(index: dict) -> str:
    """A research log written from the controller's own records, oldest candidate first."""
    lines = ["# Research log", "",
             "Written by the controller before this start from its records of the candidates shown here.", ""]
    for entry in index["candidates"]:
        proposal = entry.get("proposal") or {}
        evaluation = entry.get("evaluation") or {}
        validity = entry.get("validity") or {}
        lines += [
            f"## {entry['id']} (from {_parent(entry.get('parent_id'))})",
            "",
            f"- Hypothesis: {proposal.get('hypothesis', '-')}",
            f"- Mechanism: {proposal.get('mechanism', '-')}",
            f"- Verdict: {'not judged' if validity.get('controller_error') else validity.get('verdict') or entry.get('status')}"
            + (f" ({'; '.join(validity['reasons'])})" if validity.get("reasons") else ""),
            f"- Score: {evaluation.get('score') if evaluation.get('score') is not None else '-'}"
            f"; metrics: {json.dumps(evaluation.get('metrics')) if evaluation.get('metrics') else '-'}",
            "",
        ]
    if index.get("selected_candidate"):
        lines.append(f"Selected so far: {index['selected_candidate']}.")
    return "\n".join(lines) + "\n"


def discard(view: Path | None) -> None:
    if view is not None and view.exists():
        remove_tree(view)


def _conversations(research, memory: Memory) -> list[dict]:
    """In ``"files"`` mode, the conversations of the last ``k`` starts that saved one, oldest first."""
    if memory.conversations == 0 or memory.conversation_mode != "files":
        return []
    saved = [{"invocation": s["invocation"], "trajectory": s["trajectory"], "sha256": s["trajectory_sha256"]}
             for s in researcher_starts(research) if s.get("trajectory")]
    return saved if memory.conversations == "all" else saved[-memory.conversations:]
