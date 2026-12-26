"""Run one Harbor coding agent as a researcher.

This module starts a single agent and connects it to a candidate recorder. The
caller decides how many researchers to start and counts those starts.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from .harbor_filesystem import (
    RESEARCHER_MAX_TIMEOUT,
    immutable_image,
    native_agent_config,
    run_filesystem_agent,
)


class FinishedResearcherError(RuntimeError):
    """Harbor returned a finished researcher trial that did not complete normally."""


def native_agent_cost(evidence):
    """The cost an agent reported in its trajectory, or None when it reported none."""
    path = evidence / "trajectory.json"
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text()).get("final_metrics", {}).get("total_cost_usd")
    except (ValueError, OSError, AttributeError):
        return None
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


class CodingAgent:
    """A Harbor agent that edits a workspace and submits candidates through ``record_candidate``.

    ``agent`` is a Harbor ``AgentConfig`` or the equivalent dictionary. The agent
    must support MCP servers and write ATIF trajectories. ``image`` is the ID of a
    container image that has what the agent needs to run. ``environment`` is a
    ``HarborEnvironment`` to use instead of ``image``. ``candidate_at`` is a
    second container path at which the candidate directory is also mounted.
    ``sandbox`` is a ``Sandbox`` to run in instead of local Docker.
    """

    def __init__(self, *, agent, image=None, environment=None, candidate_at=None, sandbox=None):
        self.agent = native_agent_config(agent, default_timeout=600, researcher=True,
                                         max_timeout=RESEARCHER_MAX_TIMEOUT)
        if (image is None) == (environment is None):
            raise ValueError("A researcher runs in either an image or a Harbor environment")
        self.image = immutable_image(image, "A researcher") if image is not None else None
        self.environment = environment
        self.candidate_at = candidate_at
        self.sandbox = sandbox
        if sandbox is not None and self.image is not None:
            sandbox.require_image(self.image, "A researcher")

    def run(
        self,
        prompt: str,
        *,
        workspace: Path,
        evidence: Path,
        readonly=None,
        recorder=None,
        role="researcher",
        jobs_root: Path | None = None,
    ):
        if recorder is None:
            raise ValueError("A researcher requires a candidate recorder")
        if not callable(getattr(recorder, "dispatch_record_candidate", None)):
            raise ValueError("The candidate recorder must expose dispatch_record_candidate")
        workspace, evidence = Path(workspace), Path(evidence)
        workspace.mkdir(parents=True, exist_ok=True)
        evidence.mkdir(parents=True, exist_ok=False)
        trial = run_filesystem_agent(
            agent=self.agent, image=self.image, environment=self.environment, instruction=prompt,
            workspace=workspace, evidence=evidence, readonly=readonly or {}, recorder=recorder,
            role=role, jobs_root=jobs_root or evidence / "harbor-jobs", candidate_at=self.candidate_at,
            sandbox=self.sandbox,
        )
        if trial.exception_info is not None:
            raise FinishedResearcherError("Native Harbor researcher failed: "
                                          + trial.exception_info.exception_type)
        metadata = evidence / "trajectory-metadata.json"
        if not metadata.is_file():
            raise FinishedResearcherError("Native Harbor researcher did not retain its ATIF trajectory")
        return json.loads(metadata.read_text())

