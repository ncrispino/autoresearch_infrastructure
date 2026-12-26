"""Run a Harbor agent in a locked-down container that sees a few mounted directories.

Researchers and reviewers both run this way. There is no Harbor grader: a
researcher's output is the candidate it records, and a reviewer's is its verdict file.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import tempfile
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from . import mcp_proxy, sandbox_agent
from .persistence import write_json
from .tool_server import CandidateToolServer
from .traces import capture_atif

# One researcher session may make every proposal of a run, so its timeout may span a day.
RESEARCHER_MAX_TIMEOUT = 86400


def immutable_image(image, role: str) -> str:
    """Require an image ID or digest, so a retagged image cannot change a running study."""
    if not isinstance(image, str) or not re.fullmatch(r"(?:[^@\s]+@)?sha256:[0-9a-f]{64}", image):
        raise ValueError(f"{role} requires an immutable image ID or repository@sha256 digest")
    return image


_NOT_FOR_CANDIDATE = {"workspace", "context", "history", "run", "opt", "tmp", "installed-agent", "review",
                      "previous-attempts", "previous-draft", "proc", "sys", "dev", "etc", "bin", "sbin",
                      "lib", "lib64", "usr", "logs", "tests"}


def candidate_mount(path) -> str:
    """Check a container path for the candidate directory and return it without a trailing slash."""
    parts = Path(path).parts if isinstance(path, str) else ()
    if len(parts) < 2 or parts[0] != "/" or ".." in parts or parts[1] in _NOT_FOR_CANDIDATE:
        raise ValueError(f"The candidate cannot be mounted at {path!r}: name an absolute path outside "
                         "the system directories and the paths ARI mounts")
    return str(Path(path))


def native_agent_config(value, *, default_timeout, researcher=False, max_timeout=7200):
    """Validate a Harbor agent configuration and return a private copy.

    Call this before any paid start so that a bad configuration costs nothing.
    ``max_timeout`` is the longest timeout accepted, in seconds.
    """
    from harbor.agents.factory import AgentFactory
    from harbor.models.trial.config import AgentConfig
    from harbor.utils.env import resolve_env_vars

    agent = AgentConfig.model_validate(value).model_copy(deep=True)
    implementation = AgentFactory.get_agent_class_from_config(agent)
    implementation.parse_options(agent.kwargs, resolve_env_vars(agent.env))
    if researcher and (
        not implementation.capabilities.mcp_servers or not implementation.capabilities.atif
    ):
        raise ValueError("A researcher requires a native Harbor agent supporting MCP servers and ATIF")
    if not agent.model_name:
        raise ValueError("Declare the native agent's model_name")
    if agent.override_timeout_sec is None:
        agent.override_timeout_sec = default_timeout
    if agent.override_timeout_sec is None:
        raise ValueError("Declare the native agent's override_timeout_sec")
    for name in ("override_timeout_sec", "override_setup_timeout_sec", "max_timeout_sec"):
        timeout = getattr(agent, name)
        if timeout is not None and (
            type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= max_timeout
        ):
            raise ValueError(f"Native agent {name} must be positive and at most {max_timeout} seconds")
    if any(server.name == "autoresearch" for server in agent.mcp_servers):
        raise ValueError("The autoresearch MCP server name is reserved for the candidate recorder")
    return agent


def _save_native_trajectory(jobs_root, job_name, evidence):
    """Copy the agent's trajectory into the evidence directory, even after a failed job."""
    job = jobs_root / job_name
    paths = sorted(job.glob("*/agent/trajectory.json"))
    if not paths:
        return
    if len(paths) != 1:
        raise RuntimeError("Filesystem job must retain at most one native trajectory")
    trajectory = paths[0]
    metadata = capture_atif(trajectory, evidence / "trajectory.json", harbor_validation=True)
    metadata.update(
        format="ATIF", schema_version=json.loads((evidence / "trajectory.json").read_text())["schema_version"],
        viewer_job=job_name, viewer_trial=trajectory.parent.parent.name,
    )
    write_json(evidence / "trajectory-metadata.json", metadata)


TOOL_TIMEOUT = 7200  # seconds, when the agent has no timeout of its own


def _codex_server(agent, server) -> bool:
    """Give Codex the candidate server in its own config, with a tool timeout as long as its session.

    A submission waits for review and grading, which can take longer than the
    time Codex gives an MCP tool call by default, and a call that times out ends
    the session. Harbor writes its MCP servers into Codex's config.toml with
    only a command and arguments, so the server goes into the agent's native
    ``config`` instead, where Codex reads ``tool_timeout_sec``. Returns whether
    it did; any other agent gets the server through Harbor as before.
    """
    from harbor.agents.factory import AgentFactory
    from harbor.agents.installed.codex import Codex

    if not issubclass(AgentFactory.get_agent_class_from_config(agent), Codex):
        return False
    import tomllib

    native = agent.kwargs.get("config")
    if isinstance(native, (str, Path)):
        native = tomllib.loads(Path(native).read_text(encoding="utf-8"))
    native = json.loads(json.dumps(native or {}))
    servers = native.setdefault("mcp_servers", {})
    if not isinstance(servers, dict) or "autoresearch" in servers:
        raise ValueError("The Codex config may not define mcp_servers.autoresearch: "
                         "ARI reserves it for the candidate recorder")
    timeout = agent.override_timeout_sec or TOOL_TIMEOUT
    servers["autoresearch"] = {"command": server.command, "args": list(server.args),
                               "tool_timeout_sec": float(math.ceil(timeout))}
    agent.kwargs["config"] = native
    return True


def _mini_swe_limit(agent) -> None:
    """Let Mini-SWE wait for a reply that its session needs.

    Mini-SWE stops every shell command after 30 seconds by default, and it can
    submit only from the shell. In a session that goes on after a submission, or
    has probes, that would cut off the reply. Its own ``environment.timeout``
    setting is raised to the session's timeout, unless the user already set one.
    """
    from harbor.agents.factory import AgentFactory
    from harbor.agents.installed.mini_swe_agent import MiniSweAgent

    if not issubclass(AgentFactory.get_agent_class_from_config(agent), MiniSweAgent):
        return
    import yaml

    native = agent.kwargs.get("config")
    file = agent.kwargs.get("config_file")
    if native is None and file:
        native = yaml.safe_load(Path(file).read_text(encoding="utf-8"))
    native = json.loads(json.dumps(native or {}))
    settings = native.setdefault("environment", {})
    if "timeout" not in settings:
        settings["timeout"] = math.ceil(agent.override_timeout_sec or TOOL_TIMEOUT)
        agent.kwargs.pop("config_file", None)
        agent.kwargs["config"] = native


_SOCKET = "/run/autoresearch/controller.sock"
_PROXY = "/opt/autoresearch/mcp_proxy.py"
_PROBES = "/opt/autoresearch/probes.json"  # the proxy reads the file beside it


def _isolation(task: Path, recorder) -> Path:
    """Write the compose overlay that locks down a local container."""
    environment = {"HOME": "/tmp"}
    if recorder is not None:
        environment["AUTORESEARCH_SOCKET"] = _SOCKET
    isolation = task / "environment/isolation.json"
    write_json(isolation, {"services": {"main": {
        "user": f"{os.getuid()}:{os.getgid()}",
        "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
        "pids_limit": 512, "init": True, "environment": environment,
        # Agents write logs under /logs during setup. Harbor mounts its own log directories beneath this one.
        "tmpfs": ["/tmp:rw,nosuid,size=1g,mode=1777", "/installed-agent:rw,nosuid,size=128m,mode=1777",
                  "/logs:rw,nosuid,size=128m,mode=1777"],
    }}})
    return isolation


def _sandboxed(sandbox, stack: ExitStack, mounts: list[dict], recorder, candidate_at):
    """The environment of a remote session that uploads what a local one mounts, and the session itself."""
    pairs = [(Path(mount["source"]), mount["target"], mount.get("read_only", False)) for mount in mounts]
    inputs = [(source, target) for source, target, read_only in pairs if read_only]
    outputs = [(source, target) for source, target, read_only in pairs if not read_only]
    candidate = None
    if recorder is not None:
        inputs.append((Path(mcp_proxy.__file__).resolve(), _PROXY))
        candidate = outputs[-1] if candidate_at is not None else (
            outputs[0][0] / "candidate", "/workspace/candidate")
    session = stack.enter_context(sandbox_agent.AgentSession(
        inputs=inputs, outputs=outputs, candidate=candidate, recorder=recorder))
    return session.harbor_config(sandbox), session


def run_filesystem_agent(
    *, agent, image, instruction, readonly, workspace, evidence, jobs_root,
    recorder=None, role="validity", environment=None, candidate_at=None, sandbox=None,
):
    """Run the agent once and return Harbor's trial result.

    ``readonly`` maps host paths to read-only mount points. ``workspace`` is
    mounted read-write at ``/workspace``. With a ``recorder``, the agent also
    gets an MCP server named ``autoresearch`` whose ``record_candidate`` tool, and
    ``run_probe`` when the recorder has probes, reach the recorder through a mounted socket. The agent's logs and
    trajectory are saved under ``evidence``.

    The container has a read-only root filesystem, no capabilities, and no
    access to the Docker socket or to anything not mounted here.

    ``environment`` is an optional ``HarborEnvironment``: its ``[environment]``
    settings, prepared image and services replace the plain ``image``
    container, and its ``[agent]`` network policy applies while the agent
    runs. ARI's working directory, supported skills directory and isolation
    overlay still apply. Every container is deleted with its volumes when its job
    ends, so only the workspace outlives a start.

    ``candidate_at`` mounts the workspace's ``candidate`` directory,
    read-write, at that container path instead. ``/workspace`` is then the
    workspace's ``scratch`` directory, so the candidate is at one path only.

    ``sandbox`` is a ``Sandbox`` to run in instead of local Docker. The same
    paths then hold uploaded copies: the workspace is downloaded when the agent
    ends, and a submission passes through files instead of a socket. The
    provider's own isolation replaces the overlay, so the agent may be root
    with a writable root filesystem, and a read-only input is a copy it can
    edit without any effect on the original.
    """
    from harbor.agents.factory import AgentFactory
    from harbor.job import Job
    from harbor.models.job.config import JobConfig, RetryConfig
    from harbor.models.task.config import MCPServerConfig
    from harbor.models.task.config import TaskConfig as FilesystemTask
    from harbor.models.trial.config import AgentConfig, EnvironmentConfig, TaskConfig, VerifierConfig

    agent = AgentConfig.model_validate(agent).model_copy(deep=True)
    agent_class = AgentFactory.get_agent_class_from_config(agent)
    if not isinstance(role, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", role):
        raise ValueError("Filesystem agent role must be a safe job label")
    if any(server.name == "autoresearch" for server in agent.mcp_servers):
        raise ValueError("The autoresearch MCP server name is reserved for the candidate recorder")
    if recorder is not None:
        if not agent_class.capabilities.mcp_servers:
            raise ValueError("A candidate recorder requires native Harbor MCP support")
        if not callable(getattr(recorder, "dispatch_record_candidate", None)):
            raise ValueError("The candidate recorder must expose dispatch_record_candidate")
    evidence, workspace, jobs_root = Path(evidence), Path(workspace), Path(jobs_root)
    evidence.mkdir(parents=True, exist_ok=True)
    task = evidence / "filesystem-task"
    # Harbor applies a task's [agent] network policy while the agent runs, and [environment]'s otherwise.
    agent_network = getattr(environment, "agent_network", None) or {}
    if environment is not None:
        from .harbor_environment import runtime

        settings = runtime(environment, task / "environment", sandbox)  # the prepared image, never a rebuild
    else:
        settings = {"docker_image": image, "cpus": 1, "memory_mb": 4096}
        (task / "environment").mkdir(parents=True)
    (task / "instruction.md").write_text(instruction, encoding="utf-8")
    task_environment = {**settings, "workdir": "/workspace"}
    if agent_class.capabilities.skills:
        task_environment["skills_dir"] = "/tmp/harbor-skills"
    (task / "task.toml").write_text(FilesystemTask(
        environment=task_environment,
        agent=agent_network,
    ).model_dump_toml(), encoding="utf-8")
    mounts = []
    for source, target in readonly.items():
        if target in {"/", "/workspace", "/run/autoresearch", _PROXY, _PROBES}:
            raise ValueError("Read-only input shadows a reserved filesystem-agent mount")
        mounts.append({"type": "bind", "source": str(Path(source).resolve()), "target": target, "read_only": True})
    if getattr(recorder, "probe_tools", None):
        write_json(task / "probes.json", recorder.probe_tools)
        mounts.append({"type": "bind", "source": str((task / "probes.json").resolve()), "target": _PROBES,
                       "read_only": True})
    if candidate_at is None:
        mounts.append({"type": "bind", "source": str(workspace.resolve()), "target": "/workspace"})
    else:
        # The candidate at the task's own path only. The scratch files stay in the workspace on the host,
        # beside the candidate, so they are kept between starts exactly as /workspace's files are.
        (workspace / "candidate").mkdir(parents=True, exist_ok=True)
        (workspace / "scratch").mkdir(exist_ok=True)
        mounts.append({"type": "bind", "source": str((workspace / "scratch").resolve()), "target": "/workspace"})
        mounts.append({"type": "bind", "source": str((workspace / "candidate").resolve()),
                       "target": candidate_mount(candidate_at)})
    with ExitStack() as stack:
        session = None
        if sandbox is not None:
            where, session = _sandboxed(sandbox, stack, mounts, recorder, candidate_at)
        else:
            where = EnvironmentConfig(type="docker", delete=True, mounts=mounts,
                                      extra_docker_compose=[_isolation(task, recorder)])
        if recorder is not None and sandbox is None:
            socket_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ari-agent-socket-")))
            socket_path = socket_dir / "controller.sock"
            stack.enter_context(CandidateToolServer(recorder, "research", socket_path))
            where.mounts = mounts + [
                {"type": "bind", "source": str(socket_dir), "target": "/run/autoresearch", "read_only": True},
                {"type": "bind", "source": str(Path(mcp_proxy.__file__).resolve()),
                 "target": _PROXY, "read_only": True},
            ]
        if recorder is not None:
            # `env` sets the socket or request path for the proxy using only Harbor's own
            # command-and-arguments form, which every agent already understands.
            server = MCPServerConfig(
                name="autoresearch", transport="stdio", command="env",
                args=[f"AUTORESEARCH_SOCKET={_SOCKET}" if sandbox is None
                      else f"AUTORESEARCH_REQUESTS={sandbox_agent.REQUESTS}", "python", _PROXY],
            )
            if not _codex_server(agent, server):
                agent.mcp_servers.append(server)
            if getattr(recorder, "waits", False):
                _mini_swe_limit(agent)
        config = JobConfig(
            job_name=role + "-" + uuid4().hex, jobs_dir=jobs_root,
            agents=[agent], tasks=[TaskConfig(path=task)],
            environment=where,
            verifier=VerifierConfig(disable=True), n_attempts=1, n_concurrent_trials=1,
            retry=RetryConfig(max_retries=0), quiet=True,
        )
        write_json(evidence / "job-config.json", config)

        async def execute():
            job = await Job.create(config)
            return await job.run()

        try:
            result = asyncio.run(execute())
        finally:
            _save_native_trajectory(jobs_root, config.job_name, evidence)
            if session is not None:
                write_json(evidence / "sandbox.json", {
                    "sandbox": asdict(sandbox), "connection_errors": session.errors,
                    "not_downloaded": session.left_out})
        if len(result.trial_results) != 1:
            raise RuntimeError("Filesystem agent must produce exactly one Harbor trial")
        return result.trial_results[0]
