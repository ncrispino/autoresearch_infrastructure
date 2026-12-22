"""Run containers somewhere other than local Docker, on any environment Harbor supports.

Harbor already knows how to start a container on Modal, Daytona, E2B and other
providers. A ``Sandbox`` names one of them and passes its options through, so
ARI has no code for any single provider. It is set once, in the run settings:

    [sandbox]
    type = "modal"

ARI then runs the researcher, the reviewer and the Harbor graders there. A task's
own evaluator can use the same place through ``run.sandbox.run(...)``.

A remote container cannot mount a host directory. Files are uploaded before a
command and downloaded after it, so nothing a container does can reach the host
except through what is downloaded. The image needs ``tar`` and ``gzip``.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import tarfile
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from uuid import uuid4

_FIELDS = {"type", "import_path", "kwargs", "cpu_enforcement_policy", "memory_enforcement_policy"}
_TRANSFER_TIMEOUT = 600
_PLACEHOLDER = "ari.invalid/check@sha256:" + "0" * 64


class SandboxTimeout(RuntimeError):
    """The command ran past its time limit. The container was stopped."""


@dataclass(frozen=True)
class SandboxResult:
    return_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class Sandbox:
    """Where containers run: a Harbor environment and its options.

    ``type`` is a Harbor environment type, such as ``"modal"``, ``"daytona"``
    or ``"docker"``. ``import_path`` names an environment class of your own
    instead, as ``"module:Class"``. ``kwargs`` are that environment's options,
    such as Modal's ``app_name``. The two policies say how CPU and memory are
    enforced. All of them mean what they mean in a Harbor job. Options are saved
    in the run's plan, so they must hold no secrets.
    """

    type: str | None = None
    import_path: str | None = None
    kwargs: dict = field(default_factory=dict)
    cpu_enforcement_policy: str = "auto"
    memory_enforcement_policy: str = "auto"

    def __post_init__(self):
        if (self.type is None) == (self.import_path is None):
            raise ValueError("A sandbox needs either type, such as \"modal\", or import_path")
        self.harbor_config()

    @classmethod
    def parse(cls, table) -> Sandbox | None:
        """Read the ``[sandbox]`` table. Local Docker without options is None: ARI's own path."""
        if not isinstance(table, dict) or set(table) - _FIELDS:
            raise ValueError(f"[sandbox] accepts only {sorted(_FIELDS)}")
        if table.get("type") == "docker":
            if set(table) != {"type"}:
                raise ValueError("[sandbox] type = \"docker\" is local Docker, which takes no other settings here")
            return None
        return cls(**table)

    @property
    def is_docker(self) -> bool:
        return self.type == "docker"

    def harbor_config(self, **more):
        """Harbor's configuration of this environment. ``more`` replaces or adds fields."""
        from harbor.models.trial.config import EnvironmentConfig

        given = {"type": self.type, "import_path": self.import_path, "kwargs": dict(self.kwargs),
                 "cpu_enforcement_policy": self.cpu_enforcement_policy,
                 "memory_enforcement_policy": self.memory_enforcement_policy}
        return EnvironmentConfig.model_validate({**given, **more})

    def environment_class(self) -> type:
        from harbor.environments import factory
        from harbor.utils.import_path import import_class

        if self.import_path is not None:
            return import_class(self.import_path, label="environment")
        return factory._load_environment_class(self.harbor_config().type)

    def check(self) -> None:
        """Check the provider's package, credentials and options. Starts nothing."""
        from harbor.environments.factory import EnvironmentFactory

        try:
            EnvironmentFactory.run_preflight(self.harbor_config().type, self.import_path)
        except SystemExit as error:  # how Harbor reports missing credentials
            raise ValueError(f"The {self.type or self.import_path} sandbox is not ready: {error}") from None
        with tempfile.TemporaryDirectory(prefix="ari-sandbox-") as scratch:
            self._environment(Path(scratch), image=_PLACEHOLDER, build=None, network=True, resources={})

    def require_image(self, image: str, role: str) -> str:
        """Refuse a bare image ID, which names an image only this machine has."""
        if not self.is_docker and "@" not in image:
            raise ValueError(f"{role} runs in a {self.type or self.import_path} sandbox, which cannot use the local "
                             f"image {image[:19]}... Push it and name it as repository@sha256:...")
        return image

    def _environment(self, scratch: Path, *, image, build, network, resources):
        from harbor.environments.factory import EnvironmentFactory
        from harbor.models.task.config import EnvironmentConfig, NetworkPolicy
        from harbor.models.trial.paths import TrialPaths

        files = scratch / "environment"
        if build is None:
            files.mkdir()
        else:  # a compose file beside a Dockerfile would make Harbor start its services too
            shutil.copytree(build, files, symlinks=True, ignore=shutil.ignore_patterns("docker-compose.yaml"))
        paths = TrialPaths(scratch / "trial")
        paths.mkdir()
        more = {}
        if self.is_docker and not network:
            from .harbor_trial import OFFLINE_ENVIRONMENT

            more["import_path"] = OFFLINE_ENVIRONMENT
        name = "ari-" + uuid4().hex[:16]
        return EnvironmentFactory.create_environment_from_config(
            self.harbor_config(**more), environment_dir=files, environment_name=name, session_id=name,
            trial_paths=paths,
            task_env_config=EnvironmentConfig.model_validate(
                {"cpus": 1, "memory_mb": 4096, **resources, "docker_image": image}),
            network_policy=NetworkPolicy(network_mode="public" if network else "no-network"),
        )

    def run(self, command: str, *, image: str | None = None, build: Path | None = None,
            upload: dict | None = None, download: dict | None = None, directories=(),
            env: dict[str, str] | None = None, network: bool = False, resources: dict | None = None,
            timeout: float = 600) -> SandboxResult:
        """Run one shell command in a new container, then delete the container.

        ``image`` is an image pinned by digest; ``build`` is a directory with a
        Dockerfile for the provider to build instead. ``upload`` maps host paths
        to container paths. An uploaded directory replaces what the image has
        there, as a mount would. ``directories`` are created empty.
        ``download`` maps container paths to new host directories or files; a
        path that does not exist is skipped. There is no network unless
        ``network`` is true. ``resources`` are fields of a Harbor
        ``[environment]`` table, such as ``cpus``, ``memory_mb`` and ``gpus``.

        A nonzero exit is returned, not raised. A command that runs past
        ``timeout`` seconds raises ``SandboxTimeout`` and downloads nothing.
        """
        if (image is None) == (build is None):
            raise ValueError("Name either an image or a directory to build")
        if image is not None:
            self.require_image(image, "This command")
        for target in (upload or {}).values():
            replaceable(target)

        async def execute():
            with tempfile.TemporaryDirectory(prefix="ari-sandbox-") as scratch:
                environment = self._environment(Path(scratch), image=image, build=build, network=network,
                                                resources=resources or {})
                try:
                    await asyncio.wait_for(environment.start(force_build=False),
                                           environment.task_env_config.build_timeout_sec)
                    for source, target in (upload or {}).items():
                        await put(environment, Path(source), target)
                    if directories:
                        await checked(environment, "mkdir -p " + shlex.join(map(str, directories)))
                    try:
                        result = await asyncio.wait_for(environment.exec(command, env=env), timeout)
                    except TimeoutError as error:
                        raise SandboxTimeout(f"The command ran past {timeout} seconds") from error
                    for source, target in (download or {}).items():
                        await get(environment, source, Path(target))
                    return SandboxResult(result.return_code, result.stdout or "", result.stderr or "")
                finally:
                    await asyncio.shield(environment.stop(delete=True))

        with _docker_turn() if self.is_docker else nullcontext():
            return asyncio.run(execute())


def _docker_turn():
    from .harbor_trial import _TRIAL_LOCK  # Harbor's Docker build locks belong to one event loop at a time

    return _TRIAL_LOCK


_SYSTEM = {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "sbin", "sys", "usr"}


def replaceable(target) -> str:
    """Check a container path that an upload replaces, so a mistake cannot empty a system directory."""
    path = PurePosixPath(target)
    if (not path.is_absolute() or ".." in path.parts or len(path.parts) < 2
            or (len(path.parts) == 2 and path.parts[1] in _SYSTEM)):
        raise ValueError(f"Files cannot be uploaded to {target!r}: name an absolute path below / that is not a "
                         "system directory")
    return str(path)


async def checked(environment, command: str, timeout: int = _TRANSFER_TIMEOUT) -> str:
    result = await environment.exec(command, cwd="/", timeout_sec=timeout)
    if result.return_code != 0:
        raise RuntimeError(f"The sandbox could not run {command.split()[0]}: "
                           f"{(result.stderr or result.stdout or '').strip()[-1000:]}")
    return result.stdout or ""


async def put(environment, source: Path, target: str) -> None:
    """Upload a file, or make the container directory ``target`` hold exactly what ``source`` does."""
    quoted = shlex.quote(replaceable(target))
    if source.is_dir():
        await checked(environment, f"mkdir -p {quoted} && cd {quoted} && rm -rf ./* ./.[!.]* ./..?*")
        await environment.upload_dir(source, target)
    else:
        await checked(environment, f"mkdir -p {shlex.quote(str(PurePosixPath(target).parent))}")
        await environment.upload_file(source, target)


async def get(environment, source: str, target: Path) -> list[str] | None:
    """Download a file or directory; None when it does not exist, else the names that were left out.

    Links that leave the directory and special files are left out, because on the
    host they could point at the host's own files.
    """
    quoted = shlex.quote(str(source))
    kind = await checked(environment, f"if [ -d {quoted} ]; then echo directory; "
                                      f"elif [ -f {quoted} ]; then echo file; else echo none; fi")
    if kind.strip() == "none":
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind.strip() == "file":
        await environment.download_file(str(source), target)
        return []
    archive = f"/tmp/ari-{uuid4().hex}.tar.gz"
    try:
        packed = await environment.exec(f"tar -czf {archive} -C {quoted} .", cwd="/",
                                        timeout_sec=_TRANSFER_TIMEOUT)
        # GNU tar exits 1 when a file is still being written; the archive is complete all the same.
        if packed.return_code != 0 and not (packed.return_code == 1 and "as we read it" in (packed.stderr or "")):
            raise RuntimeError(f"The sandbox could not pack {source} (its image needs tar and gzip): "
                               f"{(packed.stderr or '').strip()[-1000:]}")
        with tempfile.TemporaryDirectory(prefix="ari-download-") as scratch:
            local = Path(scratch) / "archive.tar.gz"
            await environment.download_file(archive, local)
            return _extract(local, target)
    finally:
        await environment.exec(f"rm -f {archive}", cwd="/", timeout_sec=60)


def _extract(archive: Path, target: Path) -> list[str]:
    left_out = []
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as packed:
        for member in packed:
            try:
                packed.extract(member, target, filter="data")
            except tarfile.FilterError:
                left_out.append(member.name.removeprefix("./"))
    return left_out


async def get_into(environment, source: str, directory: Path) -> list[str]:
    """Replace a host directory's contents with the container's, only once all of it has arrived."""
    with tempfile.TemporaryDirectory(prefix=".ari-download-", dir=directory.parent) as scratch:
        staged = Path(scratch) / "files"
        left_out = await get(environment, source, staged)
        if left_out is None or not staged.is_dir():
            raise RuntimeError(f"{source} is no longer a directory in the sandbox")
        for child in directory.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        for child in staged.iterdir():
            os.rename(child, directory / child.name)
    return left_out


def valid_request(name: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{32}", name) is not None
