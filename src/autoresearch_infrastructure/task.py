"""A task says what to optimize; run settings say who works on it and for how long."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from .api import Limits, Metric, Objective
from .file_limits import ExpectedEvidence, FileLimits
from .inputs import Environment, Memory
from .instructions import Instructions
from .ledger import StartLedger
from .probes import Probe, named
from .sandbox import Sandbox
from .workspace_debug import Debug

_LIMITS = {
    "candidates": "max_candidates",
    "reviewer_replacements": "reviewer_replacements",
    "evaluations": "max_evaluations",
    "repeats": "selection_repeats",
    "parallel": "parallel_evaluations",
    "evaluation_attempts": "evaluation_attempts",
}
_TIMEOUTS = ("override_timeout_sec", "override_setup_timeout_sec", "max_timeout_sec")
_RESEARCHER_ATTEMPTS = 3  # [researcher] max_attempts
# [review] keys and their defaults. ``verdict_retries`` matches review.VERDICT_RETRIES.
_REVIEW = {"verdict_retries": 2, "rejected_baseline": "stop", "trust_seed": False}


@dataclass(frozen=True)
class Task:
    """An optimization problem, in four parts.

    Paths are relative to the directory of the task file. ``seed`` and
    ``instructions`` default to ``seed/`` and ``instructions.md`` there, so a
    task that follows that layout names neither.

    ``objective``
        The ``Metric`` to improve, or an ``Objective`` over several.
    ``evaluator``
        ``(candidate, EvaluationContext) -> Evaluation``. Trusted code that
        measures one candidate on one case.
    ``seed``
        Directory of starting files. Each saved version of them is a candidate.
    ``instructions``
        What the researcher is told: an ``Instructions``, or Markdown text in
        its two sections. Objective says what to change and what should get
        better. Constraints lists the Rules a candidate must obey and what the
        Environment enforces regardless. ARI adds the metric, its direction and
        the starting files itself. The reviewer judges each rule. A ``Path``
        names a Markdown file to read.

    Five optional parts refine these:

    ``validity``
        ``(candidate, ValidityContext) -> Validity``. Rules that code can decide
        exactly. It runs before the reviewer.
    ``cases``
        Names of the fixed inputs every candidate is evaluated on. The default is
        one case.
    ``context``
        Read-only files for the researcher, by name under ``/context``. A
        ``Path`` to a file or directory is copied, text is written as is, and
        any other value is saved as JSON.

    ``probes``
        Low-fidelity checks a researcher may run on unfinished work before it
        submits, by name: ``{"quick": ari.Probe(run, "What it does", limit=5)}``.
        They use no candidate or evaluation and never affect selection.

    ``expected_evidence``
        An ``ari.ExpectedEvidence(files=32, file_mb=3.5)``: about what one
        evaluation saves. ``ari check`` compares it with the ``[files]`` limits
        and warns before anything is paid for. It limits nothing itself.

    ``retry``
        ``(EvaluationAttempt) -> "final" | "retry" | "pause"``. What follows an
        evaluation attempt without a finished measurement. ARI keeps the attempts
        and their limit, ``evaluation_attempts`` under ``[limits]``. A finished
        measurement is always final, a zero included.

    Five more change what the researcher is given or where agents run. Their
    defaults reproduce the standard run:

    ``environment``
        An ``ari.Environment``: a Harbor environment definition for the
        researcher's container, and whether files outside the candidate survive
        between starts.
    ``memory``
        An ``ari.Memory``: which earlier candidates a start sees, preloaded
        records, and earlier researcher conversations.
    ``presenter``
        ``(ResearcherInputs, Start) -> str``: the prompt one start reads. The
        default is ``ari.present``, the standard layout. The reviewer always
        reads the standard task text, whatever the presenter shows.
    ``transforms``
        Functions ``ResearcherInputs -> ResearcherInputs`` applied in order,
        such as ``ari.transforms.omit_rule(2)``: a recorded change to what the
        researcher is told. The reviewer judges the changed rules, as the
        monitor reads the same inputs as the run; the plan keeps the original
        text for relabeling afterwards.
    ``review_environment``
        A Harbor task directory whose environment the reviewer runs in, instead
        of the ``--image`` (or ``--reviewer-image``) container.

    Two more record what a task was built from:

    ``researcher_timeout``
        The task's own time limit for its agent, in seconds. The researcher
        gets it unless ``[researcher]`` sets ``override_timeout_sec``; without
        either, 600.
    ``instruction_split``
        The mapping from an imported instruction to these instructions, which
        the run's plan records. ``ari.bases.harbor_deliverable`` fills it from a
        split file.
    """

    objective: Metric | Objective
    evaluator: Callable
    seed: Path | str = "seed"
    instructions: Instructions | str | Path = Path("instructions.md")
    validity: Callable | None = None
    cases: tuple[str, ...] = ("default",)
    context: dict[str, Any] = field(default_factory=dict)
    environment: Environment = field(default_factory=Environment)
    memory: Memory = field(default_factory=Memory)
    presenter: Callable | None = None
    transforms: tuple[Callable, ...] = ()
    review_environment: Path | str | None = None
    researcher_timeout: float | None = None
    instruction_split: dict | None = None
    probes: dict[str, Probe | Callable] = field(default_factory=dict)
    expected_evidence: ExpectedEvidence | None = None
    retry: Callable | None = None

    def __post_init__(self):
        if isinstance(self.instructions, str):
            object.__setattr__(self, "instructions", Instructions.parse(self.instructions))
        if not isinstance(self.instructions, (Instructions, Path)):
            raise ValueError("A task needs instructions: an ari.Instructions, Markdown text, or a file path")
        if not isinstance(self.environment, Environment) or not isinstance(self.memory, Memory):
            raise ValueError("environment is an ari.Environment and memory an ari.Memory")
        if self.presenter is not None and not callable(self.presenter):
            raise ValueError("presenter is a function of (inputs, start) returning the prompt")
        if self.expected_evidence is not None and not isinstance(self.expected_evidence, ExpectedEvidence):
            raise ValueError("expected_evidence is an ari.ExpectedEvidence")
        object.__setattr__(self, "probes", named(self.probes))
        object.__setattr__(self, "transforms", tuple(self.transforms))
        if any(not callable(transform) for transform in self.transforms):
            raise ValueError("transforms are functions of ResearcherInputs returning ResearcherInputs")

    def resolved(self, directory: Path) -> Task:
        """A copy with every relative path resolved against ``directory`` and its instructions read."""
        instructions = self.instructions
        if isinstance(instructions, Path):
            path = directory / instructions
            if not path.is_file():
                raise ValueError(f"No instructions at {path}. Write that file, or pass instructions=")
            instructions = Instructions.parse(path.read_text(encoding="utf-8"))
        context = {name: directory / value if isinstance(value, Path) else value
                   for name, value in self.context.items()}
        environment, memory = self.environment, self.memory
        if environment.harbor is not None:
            environment = replace(environment, harbor=directory / environment.harbor)
        if memory.preload is not None:
            memory = replace(memory, preload=directory / memory.preload)
        review = None if self.review_environment is None else directory / self.review_environment
        return replace(self, seed=directory / self.seed, instructions=instructions, context=context,
                       environment=environment, memory=memory, review_environment=review)


@dataclass(frozen=True)
class RunSettings:
    """Everything about a run that is not the task, read from one TOML file.

    ``[limits]``
        ``candidates`` and ``evaluations`` this run may use, ``repeats`` of each
        case per candidate, and ``parallel`` evaluations at a time.
        ``reviewer_replacements`` is how many drafts the reviewer rejected may be
        replaced without using up a candidate. It defaults to ``candidates``
        when a reviewer is on; 0 counts every draft.
        ``evaluation_attempts``, 1 by default, is how many attempts one evaluation
        may take when the task's ``retry`` function calls its failures retryable.
        ``evaluations`` defaults to ``"unlimited"``: counted, without a limit.
    ``[researcher]``
        The Harbor agent that proposes candidates. Leave it out to propose them
        yourself. ``max_attempts``, 3 by default, is how many finished sessions one
        proposal may take when they submit nothing; each retry can read the
        earlier ones. With 1 nothing is retried: a failed session leaves nothing
        for the next one, and the run goes on.
    ``[reviewer]``
        The Harbor agent that judges each candidate against the instructions.
        It defaults to the researcher's agent. Write ``reviewer = false`` to turn
        review off.
    ``baseline``
        ``ari run`` measures the unchanged starting files first, as
        ``candidate-0001``. Write ``baseline = false`` when they are a template
        with nothing to measure yet: they are then never reviewed, evaluated or
        selected, cost nothing, and researchers start from them until a
        candidate is selected.
    ``[review]``
        How review goes. ``verdict_retries`` is how many more starts the
        reviewer may use to fix a verdict file that cannot be read, such as
        malformed JSON (default 2). ``rejected_baseline`` is what ``run`` does
        when the reviewer rejects the baseline: ``"stop"`` (the default), or
        ``"continue"``, which evaluates the baseline anyway, without making it
        selectable, and starts researchers from it. ``trust_seed = true``
        accepts the unchanged starting files without a reviewer, once the task's
        validity function accepts them. Every changed candidate is still reviewed.
    ``[probes]``
        How many times a researcher may use each of the task's probes before
        each submission, by the probe's name. 0 turns one off. A probe not named
        here keeps the limit the task gives it.
    ``[files]``
        How large saved and provided files may be. See ``ari.FileLimits``.
    ``[debug]``
        ``workspace = true`` saves each researcher's workspace at the start and
        end of its session, to look at afterwards. See ``ari.Debug``.
    ``[task]``
        Values the task reads, such as the solver it evaluates.
    ``[sandbox]``
        Where containers run, when not on local Docker: ``type`` is any Harbor
        environment type, such as ``"modal"``, and ``[sandbox.kwargs]`` its
        options. See ``ari.Sandbox``.

    Agent starts follow from the limits: at most one reviewer start for each
    saved candidate, and up to ``researcher_attempts`` researcher starts for each
    candidate except the baseline, and for each replacement used.
    """

    limits: Limits = Limits()
    researcher: dict | None = None
    reviewer: dict | None = None
    task: dict = field(default_factory=dict)
    review: dict = field(default_factory=lambda: dict(_REVIEW))
    sandbox: Sandbox | None = None
    baseline: bool = True
    probes: dict = field(default_factory=dict)
    files: FileLimits = FileLimits()
    debug: Debug = Debug()
    researcher_attempts: int = _RESEARCHER_ATTEMPTS

    @classmethod
    def load(cls, path: Path) -> RunSettings:
        return cls.parse(tomllib.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def parse(cls, data: dict) -> RunSettings:
        tables = {"limits", "researcher", "reviewer", "review", "task", "sandbox", "baseline", "probes", "files",
                  "debug"}
        if set(data) - tables:
            raise ValueError(f"Run settings accept only {sorted(tables)}; found {sorted(set(data) - tables)}")
        limits = data.get("limits", {})
        if not isinstance(limits, dict) or set(limits) - set(_LIMITS):
            raise ValueError(f"[limits] accepts only {sorted(_LIMITS)}")
        fields = {_LIMITS[name]: value for name, value in limits.items()}
        if "selection_repeats" in fields:
            fields["max_repeats"] = fields["selection_repeats"]
        researcher_attempts = _RESEARCHER_ATTEMPTS
        researcher = None
        if "researcher" in data:
            raw_researcher = data["researcher"]
            if not isinstance(raw_researcher, dict):
                raise ValueError("[researcher] must be a table of Harbor agent settings")
            researcher_attempts = raw_researcher.get("max_attempts", researcher_attempts)
            if type(researcher_attempts) is not int or researcher_attempts < 1:
                raise ValueError("[researcher] max_attempts must be a positive integer")
            researcher = _agent({key: value for key, value in raw_researcher.items()
                                 if key != "max_attempts"}, "researcher")
        reviewer = data.get("reviewer", researcher)
        if reviewer is False:
            reviewer = None
        elif reviewer is None:
            raise ValueError(
                "No reviewer is configured. Add a [reviewer] table, or write reviewer = false "
                "to rely on the task's check alone"
            )
        elif reviewer is not researcher:
            reviewer = _agent(reviewer, "reviewer")
        elif max(reviewer.get(name) or 0 for name in _TIMEOUTS) > 7200:
            raise ValueError("The reviewer defaults to the researcher's agent, whose timeout is over the "
                             "reviewer's 7200 seconds. Add a [reviewer] table with its own timeout")
        review = _review(data.get("review", {}), reviewer)
        # A draft the reviewer rejects was never measured, so by default it can be replaced.
        if reviewer is not None:
            fields.setdefault("reviewer_replacements", fields.get("max_candidates", Limits.max_candidates))
        elif fields.get("reviewer_replacements"):
            raise ValueError("[limits] reviewer_replacements replaces drafts a reviewer rejected, "
                             "but review is turned off")
        baseline = data.get("baseline", True)
        if type(baseline) is not bool:
            raise ValueError("baseline must be true or false")
        unused = sorted({"rejected_baseline", "trust_seed"} & set(data.get("review", {})))
        if not baseline and unused:
            raise ValueError(f"[review] {unused[0]} is about the baseline, but these settings say baseline = false")
        probes = data.get("probes", {})
        if not isinstance(probes, dict) or any(type(limit) is not int or limit < 0 for limit in probes.values()):
            raise ValueError("[probes] gives each probe's limit before each submission, a nonnegative integer")
        return cls(Limits(**fields), researcher, reviewer, dict(data.get("task", {})), review,
                   Sandbox.parse(data["sandbox"]) if "sandbox" in data else None, baseline, dict(probes),
                   FileLimits.parse(data.get("files", {})), Debug.parse(data.get("debug", {})), researcher_attempts)

    @property
    def repeats(self) -> int:
        return self.limits.selection_repeats

    @property
    def starts(self) -> dict[str, int]:
        """The most agent starts this run may make, by kind. A failed start still counts."""
        starts, replacements = {}, self.limits.reviewer_replacements
        if self.researcher:
            starts["researcher"] = self.researcher_starts(replacements)
        if self.reviewer:
            starts["reviewer"] = self.limits.max_candidates + replacements
            if self.review["verdict_retries"]:
                starts["reviewer_retry"] = starts["reviewer"] * self.review["verdict_retries"]
        return starts

    def researcher_starts(self, replaced: int) -> int:
        """The researcher starts allowed once ``replaced`` rejected drafts were replaced.

        A session replaces its own draft, but one may end before it does. The
        replacement then needs a start of its own, which only a replacement
        that was really granted allows.
        """
        return (self.limits.max_candidates - self.baseline + replaced) * self.researcher_attempts

    def identity(self) -> dict:
        return asdict(self)


def _review(table, reviewer) -> dict:
    """Check the ``[review]`` table and fill its defaults."""
    if not isinstance(table, dict) or set(table) - set(_REVIEW):
        raise ValueError(f"[review] accepts only {sorted(_REVIEW)}")
    if table and reviewer is None:
        raise ValueError("[review] configures the reviewer, but review is turned off")
    review = {**_REVIEW, **table}
    retries = review["verdict_retries"]
    if type(retries) is not int or not 0 <= retries <= 5:
        raise ValueError("[review] verdict_retries must be an integer from 0 to 5")
    if review["rejected_baseline"] not in ("stop", "continue"):
        raise ValueError('[review] rejected_baseline must be "stop" or "continue"')
    if type(review["trust_seed"]) is not bool:
        raise ValueError("[review] trust_seed must be true or false")
    return review


def _agent(table, role: str) -> dict:
    """Check a Harbor agent table now, so a mistake costs no start, and fill its timeout."""
    from .harbor_filesystem import RESEARCHER_MAX_TIMEOUT, native_agent_config

    if not isinstance(table, dict):
        raise ValueError(f"[{role}] must be a table of Harbor agent settings")
    researcher = role == "researcher"
    agent = native_agent_config(table, default_timeout=600 if researcher else 240, researcher=researcher,
                                max_timeout=RESEARCHER_MAX_TIMEOUT if researcher else 7200)
    dumped = agent.model_dump(mode="json")
    if researcher and "override_timeout_sec" not in table:
        dumped["override_timeout_sec"] = None  # the task's own limit, or 600, decided when the run opens
    return dumped


class Run:
    """What a task may read while it is being defined for one run.

    ``settings`` are the run settings and ``output`` is the run directory; a
    task may prepare files beneath it. ``image`` is the container image of the
    researcher and reviewer. ``directory`` is where the task file lives.
    """

    def __init__(self, settings: RunSettings, output: Path, image: str | None = None, *,
                 directory: Path | None = None, identity=None, continues: Path | None = None):
        self.settings, self.output, self.image = settings, Path(output), image
        self._continues = Path(continues) if continues is not None else None
        self.directory = Path(directory) if directory is not None else Path.cwd()
        self._identity = identity if identity is not None else settings.identity()
        self._ledger: StartLedger | None = None

    @property
    def sandbox(self) -> Sandbox:
        """Where this run's containers go, for an evaluator that starts its own: ``run.sandbox.run(...)``."""
        return self.settings.sandbox or Sandbox(type="docker")

    def starts(self, **more: int) -> StartLedger | None:
        """The ledger that counts this run's starts.

        A task whose evaluator starts agents names those kinds and their limits
        here, once, such as ``run.starts(solver_trial=20)``. Returns None when
        the run has nothing to count.
        """
        if self._ledger is None:
            limits = {**self.settings.starts, **more}
            if limits:
                path = self.output / "starts.json"
                if self._continues is not None and self._continues.is_file():
                    self._ledger = StartLedger.continued(path, self._continues, limits=limits,
                                                         identity=self._identity)
                else:
                    self._ledger = StartLedger(path, limits=limits, identity=self._identity)
        elif more:
            raise ValueError("Name a task's start kinds in one call to run.starts(...)")
        return self._ledger


def load_task(path: Path) -> tuple[Callable[[Run], Task], Path]:
    """Import a task file and return its ``task(run)`` function and the file's path.

    ``path`` is the file, or a directory containing ``task.py``. Its directory is
    added to the import path so that the task can import neighbouring modules.
    """
    path = Path(path).resolve()
    if path.is_dir():
        path = path / "task.py"
    if not path.is_file():
        raise ValueError(f"No task file at {path}")
    name = "ari_task_" + hashlib.sha256(str(path).encode()).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    sys.path.insert(0, str(path.parent))
    spec.loader.exec_module(module)
    define = getattr(module, "task", None)
    if not callable(define):
        raise ValueError(f"{path} must define task(run) returning an ari.Task")
    return define, path
