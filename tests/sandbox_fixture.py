"""A Harbor environment and agent that behave like a remote sandbox, without a provider.

Commands run on this machine, with the container's directories kept under a
private root. Nothing is mounted: files arrive and leave only through Harbor's
upload and download calls, as with a real provider.
"""

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from harbor.agents.base import BaseAgent
from harbor.agents.capabilities import AgentCapabilities
from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentCapabilities

_OURS = re.compile(r"(?<![\w.}/-])/(workspace|context|history|review|logs|tests|solution|app|opt/autoresearch|tmp/autoresearch"
                   r"|tmp/harbor-skills)(?=[/\s'\";*]|$)")
started = []  # every environment, oldest first


class RemoteEnvironment(BaseEnvironment):
    def __init__(self, *args, shipped=None, lose_uploads=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.shipped, self.lose_uploads = shipped, lose_uploads
        self.running, self.commands, self.root = False, [], None

    @staticmethod
    def type():
        return "fixture-remote"

    @property
    def capabilities(self):
        return EnvironmentCapabilities(disable_internet=True, dynamic_network_policy=True)

    def _validate_definition(self):
        pass

    def host(self, path):
        return Path(self.root + str(path)) if _OURS.match(str(path)) else Path(path)

    def mapped(self, text):
        return _OURS.sub(lambda match: self.root + match.group(0), text)

    async def start(self, force_build):
        self.root = tempfile.mkdtemp(prefix="fixture-remote-")
        started.append(self)
        self.running = True
        for name in ("workspace", "logs/agent", "logs/verifier", "logs/artifacts"):
            (Path(self.root) / name).mkdir(parents=True)
        if self.shipped:
            for name, text in self.shipped.items():
                path = self.host(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)

    async def stop(self, delete):
        self.running = False
        if self.root is not None:
            shutil.rmtree(self.root)

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        assert self.running
        self.commands.append(command)
        process = await asyncio.create_subprocess_shell(
            self.mapped(command), stdout=-1, stderr=-1, cwd=str(self.host(cwd)) if cwd else self.root,
            env={**os.environ, **(env or {})}, start_new_session=True)
        try:
            out, err = await process.communicate()
        except asyncio.CancelledError:
            os.killpg(process.pid, 9)
            raise
        return ExecResult(stdout=out.decode(), stderr=err.decode(), return_code=process.returncode)

    async def upload_file(self, source_path, target_path):
        if self.lose_uploads and str(target_path).endswith(".partial"):
            self.lose_uploads -= 1
            raise ConnectionError("fixture connection lost")
        self.host(target_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, self.host(target_path))
        if str(target_path).endswith("mcp_proxy.py"):  # its standard paths need the private root too
            self.host(target_path).write_text(self.mapped(Path(source_path).read_text()))

    async def upload_dir(self, source_dir, target_dir):
        shutil.copytree(source_dir, self.host(target_dir), dirs_exist_ok=True, symlinks=True)
        for script in self.host(target_dir).rglob("*.sh"):  # a script's own paths need the private root too
            script.write_text(self.mapped(script.read_text()))

    async def download_file(self, source_path, target_path):
        shutil.copyfile(self.host(source_path), target_path)

    async def download_dir(self, source_dir, target_dir):
        shutil.copytree(self.host(source_dir), target_dir, dirs_exist_ok=True, symlinks=True)


class ScriptedAgent(BaseAgent):
    """Runs the shell script in its ``script`` option. ``submit`` in it calls the record_candidate tool,
    and ``probe JSON`` the run_probe tool."""

    capabilities = AgentCapabilities(mcp_servers=True, atif=True, skills=True)

    def __init__(self, *args, script="", **kwargs):
        super().__init__(*args, **kwargs)
        self.script = script

    @staticmethod
    def name():
        return "scripted"

    def version(self):
        return "1"

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        submit = ""
        if self.mcp_servers:
            server = self.mcp_servers[0]
            assert server.command == "env" and server.args[1] == "python"
            arguments = json.dumps({"candidate": "workspace",
                                    "proposal": {"hypothesis": "h", "mechanism": "m"}})
            submit = (f"submit() {{ echo '{arguments}' > /workspace/arguments.json; env {server.args[0]} "
                      f"{sys.executable} {server.args[2]} --call /workspace/arguments.json; }}\n"
                      f"probe() {{ echo \"$1\" > /workspace/probe.json; env {server.args[0]} "
                      "AUTORESEARCH_WORKSPACE=/workspace "
                      f"{sys.executable} {server.args[2]} --probe /workspace/probe.json; }}\n")
        result = await environment.exec("set -e\n" + submit + self.script, cwd="/workspace")
        (self.logs_dir / "trajectory.json").write_text(json.dumps({
            "schema_version": "ATIF-v1.8", "session_id": "scripted",
            "agent": {"name": "scripted", "version": "1", "model_name": "fixture"},
            "steps": [{"step_id": 1, "source": "user", "message": instruction},
                      {"step_id": 2, "source": "agent", "message": result.stdout + result.stderr or "nothing"}],
        }))
        if result.return_code:
            raise RuntimeError(result.stdout + result.stderr)


def fake_modal(monkeypatch, root: Path):
    """Replace the Modal SDK that Harbor's own Modal environment calls. Returns the sandboxes it created."""
    from types import SimpleNamespace

    from harbor.environments import modal

    created = []

    def aio(function):
        return SimpleNamespace(aio=function)

    async def create(*command, name, image, **options):
        assert len(name) < 64
        home = root / name
        home.mkdir()
        machine = RemoteEnvironment.__new__(RemoteEnvironment)
        machine.root, machine.running, machine.commands = str(home), True, []

        async def run(shell, flag, text, workdir=None, secrets=(), timeout=None):
            assert machine.running and shell == "bash" and flag == "-c"
            env = {key: value for secret in secrets for key, value in secret.items()}
            result = await machine.exec(text, cwd=workdir if workdir and machine.host(workdir).is_dir() else None,
                                        env=env)

            async def returned(value):
                return value

            return SimpleNamespace(stdout=SimpleNamespace(read=aio(lambda: returned(result.stdout))),
                                   stderr=SimpleNamespace(read=aio(lambda: returned(result.stderr))),
                                   wait=aio(lambda: returned(result.return_code)))

        async def terminate():
            machine.running = False

        machine.lose_uploads, machine.options, machine.image = 0, options, image
        machine.sandbox = SimpleNamespace(
            object_id=name, exec=aio(run), terminate=aio(terminate), wait=aio(terminate),
            filesystem=SimpleNamespace(copy_from_local=aio(machine.upload_file),
                                       copy_to_local=aio(machine.download_file)))
        created.append(machine)
        return machine.sandbox

    async def lookup(**_):
        return "app"

    monkeypatch.setattr(modal, "Sandbox", SimpleNamespace(create=aio(create)))
    monkeypatch.setattr(modal, "App", SimpleNamespace(lookup=aio(lookup)))
    monkeypatch.setattr(modal, "Image", SimpleNamespace(
        from_registry=lambda name, secret=None: name,
        from_dockerfile=lambda path, context_dir: Path(path).read_text()))
    monkeypatch.setattr(modal, "_cached_env_secret", dict)
    monkeypatch.setenv("MODAL_TOKEN_ID", "fixture")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "fixture")
    return created
