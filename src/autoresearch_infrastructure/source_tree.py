"""One bounded text-tree format for candidate snapshots and registered packages."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
import stat
from pathlib import Path

from .file_limits import FileLimits, check_tree, size
from .persistence import digest

IGNORED_DIRS = frozenset(
    {
        ".cache",
        ".git",
        ".hg",
        ".idea",
        ".mypy_cache",
        ".next",
        ".nox",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".tox",
        ".venv",
        ".vscode",
        "__pycache__",
        "build",
        "coverage",
        "dist",
        "htmlcov",
        "node_modules",
        "venv",
    }
)
IGNORED_FILES = frozenset(
    {
        ".DS_Store",
        ".coverage",
        "*.log",
        "*.pyc",
        "*.pyo",
        "*.swp",
        "*.swo",
        "*.temp",
        "*.tmp",
        "*~",
        "Thumbs.db",
        "coverage.xml",
        "npm-debug.log*",
        "pnpm-debug.log*",
        "yarn-debug.log*",
    }
)


def python_tree_hash(root: Path) -> str:
    """Hash regular Python source files below one trusted source root."""
    payload = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*.py"))
        if path.is_file() and not path.is_symlink()
    }
    if not payload:
        raise ValueError("Cannot bind an empty Python source tree")
    return digest(payload)


def snapshot(
    root: Path,
    ignored: list[str] | None = None,
    *,
    max_file_bytes: int = 2_000_000,
    max_total_bytes: int = 20_000_000,
    max_files: int = 2_000,
) -> dict[str, str]:
    """Read UTF-8 source with one ignore policy; reject links and oversized trees.

    Both submitted candidates and trusted package copies use these limits by default,
    so their content hashes cannot disagree about generated or editor clutter.
    """
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Source tree must be a regular directory: {root}")
    result: dict[str, str] = {}
    total = 0
    for current_value, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current = Path(current_value)
        kept = []
        for name in sorted(dirs):
            path = current / name
            relative = path.relative_to(root).as_posix()
            if name in IGNORED_DIRS:
                if ignored is not None:
                    ignored.append(relative + "/")
                continue
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError(f"Links and special files are forbidden: {relative}")
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            path = current / name
            relative = path.relative_to(root).as_posix()
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in IGNORED_FILES):
                if ignored is not None:
                    ignored.append(relative)
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Links and special files are forbidden: {relative}")
            total += info.st_size
            if info.st_size > max_file_bytes or total > max_total_bytes or len(result) >= max_files:
                raise ValueError("Source tree exceeds snapshot limits: " + _over(
                    relative, info.st_size, total, max_file_bytes, max_total_bytes, max_files))
            try:
                result[relative] = path.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Source file is not UTF-8 text: {relative}") from exc
    return result


def evidence_snapshot(
    root: Path,
    *,
    max_file_bytes: int = 8_000_000,
    max_total_bytes: int = 20_000_000,
    max_files: int = 2_000,
) -> dict[str, str]:
    """Read every regular UTF-8 evidence file without source ignore rules.

    Evidence includes complete ATIF transcripts, which are routinely larger than a
    candidate source file. The separate total and file-count bounds still cap the tree.
    """
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Evidence tree must be a regular directory: {root}")
    result: dict[str, str] = {}
    total = 0
    for current_value, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current = Path(current_value)
        for name in sorted(dirs):
            path = current / name
            relative = path.relative_to(root).as_posix()
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError(f"Links and special files are forbidden: {relative}")
        dirs[:] = sorted(dirs)
        for name in sorted(files):
            path = current / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Links and special files are forbidden: {relative}")
            total += info.st_size
            if info.st_size > max_file_bytes or total > max_total_bytes or len(result) >= max_files:
                raise ValueError("Evidence tree exceeds snapshot limits: " + _over(
                    relative, info.st_size, total, max_file_bytes, max_total_bytes, max_files))
            try:
                result[relative] = path.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Evidence file is not UTF-8 text: {relative}") from exc
    return result


def _over(name: str, count: int, total: int, max_file_bytes: int, max_total_bytes: int, max_files: int) -> str:
    if count > max_file_bytes:
        return f"{name} is {size(count)}, and one file may be {size(max_file_bytes)}"
    if total > max_total_bytes:
        return f"the files up to {name} come to {size(total)}, and all may be {size(max_total_bytes)}"
    return f"there are more than {max_files:,} files"


def evidence_digest(
    root: Path,
    *,
    max_file_bytes: float = 8_000_000,
    max_total_bytes: float = 20_000_000,
    max_files: float = 2_000,
    setting: str | None = None,
    named: bool = True,
    label: str | None = None,
) -> str:
    """Hash every bounded regular evidence file, including binary runtime artifacts.

    ``setting`` names the ``[files]`` limits to raise in an error, when the settings hold them.
    ``named=False`` keeps file names out of the error.
    """
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Evidence tree must be a regular directory: {root}")
    found: list[tuple[str, int]] = []
    for current_value, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current = Path(current_value)
        for name in sorted(dirs):
            path = current / name
            relative = path.relative_to(root).as_posix()
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError(f"Links and special files are forbidden: {relative if named else 'a private file'}")
        dirs[:] = sorted(dirs)
        for name in sorted(files):
            path = current / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Links and special files are forbidden: {relative if named else 'a private file'}")
            found.append((relative, info.st_size))
    # Every size is known before any file is read, so the error can give the whole total.
    check_tree(found, root, max_file_bytes=max_file_bytes, max_total_bytes=max_total_bytes, max_files=max_files,
               setting=setting, named=named, label=label)
    manifest: dict[str, dict[str, int | str]] = {}
    for relative, expected in found:
        file_hash = hashlib.sha256()
        read = 0
        with (root / relative).open("rb") as stream:
            while chunk := stream.read(1_048_576):
                read += len(chunk)
                file_hash.update(chunk)
        if read != expected:
            raise ValueError(f"Evidence file changed while hashing: {relative if named else 'a private file'}")
        manifest[relative] = {"bytes": read, "sha256": file_hash.hexdigest()}
    return digest(manifest)


def evaluation_evidence_digest(root: Path, *, limits: FileLimits = FileLimits(), private: bool = False) -> str:
    """Seal what one evaluation saved, including allowed ATIF and media. Errors never name a private file."""
    return evidence_digest(root, **limits.tree("evidence"), named=not private)


def task_context_digest(root: Path, limits: FileLimits = FileLimits(), *, label: str | None = None) -> str:
    """Seal the larger read-only files that agents are given. ``label`` names the tree in an error."""
    return evidence_digest(root, **limits.tree("context"), label=label)


def materialize(root: Path, payload: dict[str, str]) -> None:
    """Write a saved source tree into a fresh directory, rejecting unsafe paths."""
    paths = {}
    for name in payload:
        path = Path(name)
        if not path.parts or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"Unsafe snapshot path: {name}")
        paths[name] = path
    root.mkdir(parents=True, exist_ok=False)
    for name, value in sorted(payload.items()):
        path = root / paths[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")


def diff_trees(parent: dict[str, str], candidate: dict[str, str]) -> str:
    """Describe actual source changes, including additions and deletions."""
    return "".join(
        "".join(
            difflib.unified_diff(
                parent.get(name, "").splitlines(True),
                candidate.get(name, "").splitlines(True),
                fromfile="parent/" + name,
                tofile="candidate/" + name,
            )
        )
        for name in sorted(parent.keys() | candidate.keys())
        if parent.get(name) != candidate.get(name)
    )
