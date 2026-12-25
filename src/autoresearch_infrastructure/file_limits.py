"""How large the files of a run may be, and the errors that say which file was too large."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from pathlib import Path

from .ledger import UNLIMITED


class FileLimitError(ValueError):
    """Files are over a limit. The message names them, so it is for the user, not for a researcher."""


@dataclass(frozen=True)
class FileLimits:
    """The ``[files]`` table of the run settings. Sizes are in MB (1,000,000 bytes).

    Any value may be ``"unlimited"``. ARI hashes and copies what these admit, so
    unlimited suits only a run whose task and evaluator you trust.

    ``evidence_file_mb``, ``evidence_total_mb``, ``evidence_files``
        What one evaluation may save in ``context.artifacts``, and separately in
        ``context.private_artifacts``. An evaluation over a limit fails.
    ``context_file_mb``, ``context_total_mb``, ``context_files``
        The files a researcher is given: the task's context, preloaded memory,
        Harbor environment files, and files kept between starts.
    ``history_file_mb``
        A larger evaluation file is listed in ``/history`` but not copied there,
        unless the evaluator names it in ``Evaluation.artifacts``.
    """

    evidence_file_mb: float | str = 50
    evidence_total_mb: float | str = 110
    evidence_files: int | str = 2_000
    context_file_mb: float | str = 268.435456  # 256 MiB
    context_total_mb: float | str = 536.870912  # 512 MiB
    context_files: int | str = 2_000
    history_file_mb: float | str = 10

    def __post_init__(self):
        for name, value in asdict(self).items():
            if value == UNLIMITED:
                continue
            count = name.endswith("_files")
            if type(value) not in ((int,) if count else (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f'[files] {name} must be a positive {"integer" if count else "number of MB"} '
                                 f'or "{UNLIMITED}"')

    @classmethod
    def parse(cls, table) -> FileLimits:
        names = sorted(cls.__dataclass_fields__)
        if not isinstance(table, dict) or set(table) - set(names):
            raise ValueError(f"[files] accepts only {names}")
        return cls(**table)

    def most(self, name: str) -> float:
        """A limit in bytes or files; infinite when unlimited."""
        value = getattr(self, name)
        if value == UNLIMITED:
            return math.inf
        return value if name.endswith("_files") else round(value * 1_000_000)

    def tree(self, kind: str) -> dict:
        """The three limits of ``"evidence"`` or ``"context"`` as arguments of ``evidence_digest``."""
        return {"max_file_bytes": self.most(f"{kind}_file_mb"), "max_total_bytes": self.most(f"{kind}_total_mb"),
                "max_files": self.most(f"{kind}_files"), "setting": kind}

    def describe(self) -> dict[str, str]:
        """The effective limits in words, for ``ari check``."""
        def tree(kind, of):
            return (f"{self._words(f'{kind}_file_mb')} a file, {self._words(f'{kind}_total_mb')} and "
                    f"{self._words(f'{kind}_files')} files {of}")

        return {
            "evidence": tree("evidence", "for each evaluation"),
            "context": tree("context", "in total"),
            "history": f"unnamed evaluation files are copied up to {self._words('history_file_mb')}",
        }

    def _words(self, name: str) -> str:
        value = getattr(self, name)
        if value == UNLIMITED:
            return UNLIMITED
        return f"{value:,}" if name.endswith("_files") else size(self.most(name))


# For hashing again what was already admitted under a run's own limits.
NO_LIMITS = FileLimits(**dict.fromkeys(FileLimits.__dataclass_fields__, UNLIMITED))


@dataclass(frozen=True)
class ExpectedEvidence:
    """What one evaluation will probably save, so that ``ari check`` can warn before anything is paid for.

    ``files`` is the number of files and ``file_mb`` the size of a typical one,
    such as ``ari.ExpectedEvidence(files=32, file_mb=3.5)`` for a panel of 32
    solver trajectories. It is a statement about the task and limits nothing.
    """

    files: int
    file_mb: float

    def __post_init__(self):
        if type(self.files) is not int or self.files < 1 or type(self.file_mb) not in (int, float) or not (
                math.isfinite(self.file_mb) and self.file_mb > 0):
            raise ValueError("ExpectedEvidence takes a positive number of files and a positive size in MB")

    def warnings(self, limits: FileLimits) -> list[str]:
        each, total = self.file_mb * 1_000_000, self.files * self.file_mb * 1_000_000
        planned = f"One evaluation is expected to save {self.files:,} files of about {size(each)}, {size(total)} in total"
        return [f"{planned}. That is over {name} = {getattr(limits, name)}, so it would fail after it ran. "
                f"Raise {name} under [files] in the run settings"
                for name, value in (("evidence_file_mb", each), ("evidence_total_mb", total),
                                    ("evidence_files", self.files))
                if value > limits.most(name)]


def size(count: float) -> str:
    """A byte count for people. Whole MB have no decimals."""
    if count < 1_000:
        return f"{count:,.0f} bytes"
    if count < 100_000:
        return f"{count / 1_000:,.1f} KB"
    return f"{count / 1_000_000:,.1f}".removesuffix(".0") + " MB"


def check_tree(found: list[tuple[str, int]], root: Path, *, max_file_bytes: float, max_total_bytes: float,
               max_files: float, setting: str | None = None, named: bool = True,
               label: str | None = None) -> None:
    """Raise ``FileLimitError`` naming the file or total that is over a limit, its size, and what to change."""
    if not found:
        return
    largest, most = max(found, key=lambda item: item[1])
    if not named:
        largest = "a file"
    total = sum(count for _, count in found)
    if most > max_file_bytes:
        name, problem = "file_mb", f"{largest} is {size(most)}, over the limit of {size(max_file_bytes)} for one file"
    elif total > max_total_bytes:
        name, problem = "total_mb", (f"its {len(found):,} files come to {size(total)}, over the limit of "
                                     f"{size(max_total_bytes)}. The largest is {largest} ({size(most)})")
    elif len(found) > max_files:
        name, problem = "files", f"it holds {len(found):,} files, over the limit of {max_files:,}"
    else:
        return
    remedy = "" if setting is None else (
        f'. Raise {setting}_{name} under [files] in the run settings, or write "{UNLIMITED}"')
    raise FileLimitError(f"{label or root.name}/ is too large: {problem}{remedy}")
