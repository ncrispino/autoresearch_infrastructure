"""Optimization experiments over saved candidates, with checked validity and measured results."""

from . import bases, transforms
from .api import (
    Evaluation,
    EvaluationAttempt,
    EvaluationContext,
    Limits,
    Metric,
    Objective,
    Validity,
    ValidityContext,
)
from .coding_agent import CodingAgent
from .continuations import (
    AgentContinuationAdapter,
    AgentContinuationCapabilities,
    ContinuationPoint,
    ContinuationRestoreError,
    EnvironmentContinuationAdapter,
    capture_continuation,
    load_continuation,
)
from .file_limits import ExpectedEvidence, FileLimits
from .inputs import Environment, Memory, ResearcherInputs, Start, present
from .instructions import Instructions
from .probes import Probe, ProbeContext, Probes
from .research import EvaluationArtifact, Research
from .review import LLMValidity
from .sandbox import Sandbox
from .task import Run, RunSettings, Task
from .workspace_debug import Debug

__all__ = [
    "bases",
    "transforms",
    "AgentContinuationAdapter",
    "AgentContinuationCapabilities",
    "CodingAgent",
    "ContinuationPoint",
    "ContinuationRestoreError",
    "Debug",
    "Environment",
    "Evaluation",
    "EvaluationArtifact",
    "EvaluationAttempt",
    "Instructions",
    "EvaluationContext",
    "EnvironmentContinuationAdapter",
    "ExpectedEvidence",
    "FileLimits",
    "Limits",
    "Memory",
    "LLMValidity",
    "Metric",
    "Objective",
    "Probe",
    "ProbeContext",
    "Probes",
    "Research",
    "ResearcherInputs",
    "Run",
    "Start",
    "RunSettings",
    "Sandbox",
    "Task",
    "Validity",
    "ValidityContext",
    "capture_continuation",
    "load_continuation",
    "present",
]
