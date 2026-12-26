"""Opt-in debugging: the files a researcher had when its round began, and when it ended.

With ``[debug] workspace = true``, each round writes one record and the contents
it needs, under the experiment's own directory::

    debug/rounds/<invocation>.json   both file lists, what changed, the read-only mounts
    debug/objects/<sha256>           each distinct content once, however many rounds hold it

``/workspace`` is saved with its contents. ``/context`` and ``/history`` are only
listed, by name, size and hash: ARI has their originals. Nothing here is ever
mounted for an agent, and private evaluator files are in none of these places.
Files that look like credentials are listed without their content or hash.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .file_limits import size
from .ledger import UNLIMITED
from .persistence import write_json
from .source_tree import IGNORED_DIRS

MAX_LISTED_FILES = 5_000  # for each tree, changed files first; the rest are counted
_SECRET_NAME = re.compile(
    r".*\.env(\..*)?|\.(envrc|netrc|pgpass|npmrc|pypirc|git-credentials|htpasswd)|id_(rsa|dsa|ecdsa|ed25519)"
    r"|\.?((.*[-_.])?(credentials?|secrets?)|auth|tokens?|client[-_]?secret.*|service[-_]?account.*|(.*[-_.])?api[-_]?keys?)"
    r"(\.(json|toml|ya?ml|ini|txt|cfg))?|.*\.(pem|key|p12|pfx|jks|keystore)",
    re.IGNORECASE)
_SECRET_DIRS = frozenset({".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".gcloud"})
_SECRET_VARIABLE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)S?$", re.IGNORECASE)
_PRIVATE_KEY = b"PRIVATE KEY-----"
_CHUNK = 1_048_576
_PATH = re.compile(r"[\w.+@~/-]*\w[\w.+@~/-]*")


@dataclass(frozen=True)
class Debug:
    """The ``[debug]`` table of the run settings. Everything is off by default.

    ``workspace``
        Save each researcher's workspace at the start and end of its round.
    ``file_mb``
        A larger file is listed with its hash, but its content is not saved.
        ``"unlimited"`` saves every file.
    """

    workspace: bool = False
    file_mb: float | str = 10

    def __post_init__(self):
        if type(self.workspace) is not bool:
            raise ValueError("[debug] workspace must be true or false")
        if self.file_mb != UNLIMITED and (type(self.file_mb) not in (int, float) or not math.isfinite(self.file_mb)
                                          or self.file_mb <= 0):
            raise ValueError(f'[debug] file_mb must be a positive number of MB or "{UNLIMITED}"')

    @classmethod
    def parse(cls, table) -> Debug:
        names = sorted(cls.__dataclass_fields__)
        if not isinstance(table, dict) or set(table) - set(names):
            raise ValueError(f"[debug] accepts only {names}")
        return cls(**table)


class WorkspaceRound:
    """Saves one researcher round. A problem here is recorded and never fails the round."""

    def __init__(self, research, debug: Debug, *, invocation: str, number: int, parent_id: str,
                 readonly: dict[Path, str], candidate: str):
        self.root = research.root / "debug"
        self.workspace = research.root / "workspace"
        self.readonly, self.candidate = readonly, candidate
        self.most = math.inf if debug.file_mb == UNLIMITED else debug.file_mb * 1_000_000
        self.path = self.root / "rounds" / f"{invocation}.json"
        self.secrets: tuple[bytes, ...] = ()
        self._before: dict[str, _Tree] = {}
        self.record = {"invocation": invocation, "round": number, "parent_id": parent_id, "status": "started",
                       "started_at": time.time(), "start": None, "end": None, "changes": None, "mounts": {},
                       "candidate_at": candidate, "named_by_agent": [], "stored_bytes": 0, "errors": []}

    def begin(self) -> None:
        self._try(self._begin)

    def finish(self, status: str, trajectory: Path) -> None:
        self.record.update(status=status, finished_at=time.time())
        self._try(self._finish)
        self._try(lambda: self._named(trajectory))
        self._save()

    def _save(self) -> None:
        """Write the record with both sides listed. If that fails, still say that the round ended and why."""
        try:
            write_json(self.path, self.record)
        except Exception as error:
            self.record["errors"].append(f"{type(error).__name__}: {error}".encode("ascii", "backslashreplace").decode())
            self._try(lambda: write_json(self.path, {**self.record, "start": None, "end": None, "changes": None,
                                                     "mounts": {}, "named_by_agent": None}))

    def _try(self, step) -> None:
        try:
            step()
        except Exception as error:
            self.record["errors"].append(f"{type(error).__name__}: {error}")

    def _begin(self) -> None:
        self.secrets = tuple({os.fsencode(value) for name, value in os.environ.items()
                              if _SECRET_VARIABLE.search(name) and len(value) >= 12})
        self._before[""] = self._tree(self.workspace, keep=True)
        self.record["start"] = self._before[""].listed()
        for source, target in self.readonly.items():
            self._before[target] = self._tree(Path(source), keep=False)
            self.record["mounts"][target] = {**self._before[target].listed(), "changes": None}
        self._save()  # so an interrupted round still shows how it began

    def _finish(self) -> None:
        before, after = self._before[""], self._tree(self.workspace, keep=True)
        changes = _changes(before, after)
        self.record.update(start=before.listed(changes), end=after.listed(changes), changes=changes)
        for source, target in self.readonly.items():
            before, after = self._before[target], self._tree(Path(source), keep=False)
            changes = _changes(before, after)
            self.record["mounts"][target] = {**after.listed(changes), "changes": changes}

    def _tree(self, root: Path, *, keep: bool) -> _Tree:
        """What a directory holds. ``keep`` also saves the contents."""
        files, hashes, skipped, unreadable = {}, {}, [], []

        def missed(error):
            folder = Path(error.filename).relative_to(root).as_posix() + "/"
            unreadable.append(folder)
            files[_text(folder)] = {"not_saved": f"unreadable: {type(error).__name__}"}

        for current, directories, names in os.walk(root, followlinks=False, onerror=missed):
            relative = Path(current).relative_to(root)
            for name in sorted(directories):
                path = relative / name
                if (Path(current) / name).is_symlink():
                    files[_text(path.as_posix())] = {"not_saved": "a link"}
                elif keep and name in IGNORED_DIRS:
                    skipped.append(_text(path.as_posix()) + "/")
            directories[:] = sorted(name for name in directories if not (keep and name in IGNORED_DIRS)
                                    and not (Path(current) / name).is_symlink())
            for name in sorted(names):
                key = _text((relative / name).as_posix())
                files[key], hashes[key] = self._file(Path(current) / name, relative / name, keep)
        return _Tree(files, hashes, skipped, tuple(_text(folder) for folder in unreadable))

    def _file(self, path: Path, name: Path, keep: bool) -> tuple[dict, str]:
        if path.is_symlink() or not path.is_file():
            return {"not_saved": "a link" if path.is_symlink() else "a special file"}, "link"
        try:
            found, sha256, secret = self._read(path)
        except OSError as error:
            return {"not_saved": f"unreadable: {type(error).__name__}"}, "unreadable"
        if secret or _SECRET_NAME.fullmatch(name.name) or _SECRET_DIRS & set(name.parts):
            return {"bytes": found, "not_saved": "it looks like a credential"}, sha256
        entry = {"bytes": found, "sha256": sha256}
        if keep and found > self.most:
            entry["not_saved"] = f"over file_mb ({size(self.most)})"
        elif keep:
            try:
                self._store(path, sha256, found)
            except OSError as error:  # such as a full disk: the file is still listed
                entry["not_saved"] = f"it could not be stored: {type(error).__name__}"
        return entry, sha256

    def _read(self, path: Path) -> tuple[int, str, bool]:
        """A file's size, its hash, and whether it holds a private key or a credential of this process."""
        wanted = (_PRIVATE_KEY, *self.secrets)
        overlap, tail = max(map(len, wanted)), b""
        found, total, secret = hashlib.sha256(), 0, False
        with path.open("rb") as stream:
            while chunk := stream.read(_CHUNK):
                found.update(chunk)
                total += len(chunk)
                secret = secret or any(value in tail + chunk for value in wanted)
                tail = chunk[-overlap:]
        return total, found.hexdigest(), secret

    def _store(self, path: Path, sha256: str, count: int) -> None:
        target = self.root / "objects" / sha256
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{uuid4().hex}")
        shutil.copyfile(path, partial)
        os.replace(partial, target)
        self.record["stored_bytes"] += count

    def _named(self, trajectory: Path) -> None:
        """Note which files the agent's tool calls name. It may have read others, through ``cat *`` for instance."""
        if not trajectory.is_file():
            self.record["named_by_agent"] = None
            return
        listed = set()
        for tree in (self.record["start"], self.record["end"]):
            listed |= {container_path(name, self.candidate) for name in (tree or {}).get("files", {})}
        for target, mount in self.record["mounts"].items():
            listed |= {f"{target}/{name}" for name in mount["files"]}
        paths = _paths_in(json.loads(trajectory.read_text(encoding="utf-8")),
                          ["/workspace", self.candidate, *self.readonly.values()], listed)
        self.record["named_by_agent"] = sorted(paths)


def container_path(name: str, candidate: str) -> str:
    """Where the researcher saw a workspace file. With a candidate path of its own, ``scratch/`` is ``/workspace``."""
    if candidate != "/workspace/candidate":
        first, _, rest = name.partition("/")
        if first == "candidate" and rest:
            return f"{candidate.rstrip('/')}/{rest}"
        if first == "scratch" and rest:
            return f"/workspace/{rest}"
    return f"/workspace/{name}"


@dataclass(frozen=True)
class _Tree:
    """One directory at one moment. ``hashes`` has every file, credentials too, and stays in memory."""

    files: dict[str, dict]
    hashes: dict[str, str]
    skipped: list[str]
    unreadable: tuple[str, ...]

    def listed(self, changes: dict | None = None) -> dict:
        """What the record holds: every file, or on a very large tree the changed ones and then the first ones."""
        names = list(self.files)
        if len(names) > MAX_LISTED_FILES:
            altered = {name for group in (changes or {}).values() for name in group}
            names = sorted(names, key=lambda name: name not in altered)[:MAX_LISTED_FILES]
        left = len(self.files) - len(names)
        return {"files": {name: self.files[name] for name in names},
                **({"skipped": self.skipped} if self.skipped else {}), **({"unlisted": left} if left else {})}


def _changes(before: _Tree, after: _Tree) -> dict[str, list[str]]:
    """Compared by hash. Files below a directory that either side could not read are unknown, so left out."""
    old, new, unknown = before.hashes, after.hashes, before.unreadable + after.unreadable

    def known(names):
        return sorted(name for name in names if not (unknown and name.startswith(unknown)))

    return {"added": known(new.keys() - old.keys()), "deleted": known(old.keys() - new.keys()),
            "changed": known(name for name in old.keys() & new.keys() if old[name] != new[name])}


def _text(name: str) -> str:
    """A file name as text that JSON can hold. Linux allows names that are not UTF-8."""
    return os.fsencode(name).decode("utf-8", "backslashreplace")


def _paths_in(document, directories: list[str], listed: set[str]) -> set[str]:
    """The listed files whose path a trajectory's tool calls could mean, given the directories they may run in."""
    texts, pending = [], [call.get("arguments") for step in (document.get("steps") or []) if isinstance(step, dict)
                          for call in (step.get("tool_calls") or []) if isinstance(call, dict)]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, (dict, list)):
            pending.extend(value.values() if isinstance(value, dict) else value)
    names = {posixpath.basename(path) for path in listed}
    # A sentence may end right after a path.
    words = {form for text in texts for word in _PATH.findall(text) for form in (word, word.rstrip("."))
             if posixpath.basename(form) in names}
    entered = {word for text in texts for word in re.findall(r"\bcd\s+([^\s;&|'\"]+)", text)}
    places = set(directories)
    for word in entered:
        places |= {posixpath.normpath(posixpath.join(place, word)) for place in directories}
    return listed & {posixpath.normpath(posixpath.join(place, word)) for word in words for place in places}


def rounds(root: Path, warnings: list[str] | None = None) -> list[dict]:
    """The saved rounds of an experiment directory, oldest first. A damaged record is left out, with a warning."""
    found = []
    for path in sorted((root / "debug/rounds").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            found.append(((int(record["round"]), float(record["started_at"])), record))
        except (OSError, ValueError, KeyError, TypeError) as error:
            if warnings is None:
                raise
            warnings.append(f"A saved workspace round cannot be read: {path.name}: {type(error).__name__}")
    return [record for _, record in sorted(found, key=lambda item: item[0])]


def summary(research) -> dict:
    """What debugging has saved so far, and how much space it takes."""
    root = research.root / "debug"
    return {"rounds": len(list((root / "rounds").glob("*.json"))),
            "bytes": sum(path.stat().st_size for path in root.rglob("*") if path.is_file()), "path": str(root)}


def is_text(raw: bytes) -> bool:
    try:
        return "\0" not in raw.decode("utf-8")
    except UnicodeDecodeError:
        return False

