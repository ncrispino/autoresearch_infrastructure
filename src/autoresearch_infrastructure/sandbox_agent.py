"""Give an agent in a remote sandbox its files and ``record_candidate``, without mounts.

Locally, a researcher's files are mounted and its tool reaches the controller
over a mounted socket. Neither crosses to another machine. Here the provider's
Harbor environment class is extended for one session:

- after the container starts, the session's files are uploaded;
- while the agent runs, the controller waits inside the container for a request
  file that the agent's tool writes, downloads the candidate, records it,
  uploads whatever the controller changed, and only then writes the reply;
- before the container stops, a submission that was sent but not yet picked up is
  recorded too, and the workspace is downloaded.

The controller opens every connection. The container gets no address or
credential that could reach the host.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import tempfile
from pathlib import Path
from uuid import uuid4

from .sandbox import checked, get_into, put, valid_request
from .tool_server import call_options, dispatcher

REQUESTS = "/tmp/autoresearch"
_MAX_REQUEST = 8_000_000
_TRIES = 4
# Returns the first waiting request, or nothing after about a minute, so that one lost call is soon replaced.
_WAIT = (f'i=0; while [ "$i" -lt 60 ]; do for f in {REQUESTS}/*.request; do if [ -f "$f" ]; then '
         'basename "$f" .request; exit 0; fi; done; i=$((i+1)); sleep 1; done')

_PENDING = f'for f in {REQUESTS}/*.request; do if [ -f "$f" ]; then basename "$f" .request; fi; done'

_classes: dict[str, type] = {}


def __getattr__(name: str):
    # Harbor finds an environment class by import path; each session's class exists only in this process.
    try:
        return _classes[name]
    except KeyError:
        raise AttributeError(name) from None


class AgentSession:
    """The files and the recorder of one agent start.

    ``inputs`` and ``outputs`` are ``(host path, container path)`` pairs.
    ``candidate`` is the pair that a submission reads.
    """

    def __init__(self, *, inputs, outputs, candidate=None, recorder=None):
        self.inputs, self.outputs = list(inputs), list(outputs)
        self.candidate, self.recorder = candidate, recorder
        self.errors, self.left_out = [], {}
        self._task, self._busy, self._ready = None, False, False
        self._replies: dict[str, dict] = {}

    def __enter__(self) -> AgentSession:
        self.name = "Session_" + uuid4().hex
        return self

    def __exit__(self, *_):
        _classes.pop(self.name, None)

    def harbor_config(self, sandbox):
        """The provider's configuration, with this session's class in place of the provider's own."""
        session = self

        class SessionEnvironment(sandbox.environment_class()):
            async def start(self, force_build):
                await super().start(force_build)
                await session.begin(self)

            async def stop(self, delete):
                try:
                    await session.finish(self)
                finally:
                    await super().stop(delete)

        _classes[self.name] = SessionEnvironment
        return sandbox.harbor_config(import_path=f"{__name__}:{self.name}", delete=True)

    async def begin(self, environment) -> None:
        for source, target in self.inputs + self.outputs:
            await _retry(lambda s=source, t=target: put(environment, s, t))
        if self.recorder is not None:
            await checked(environment, f"mkdir -p {REQUESTS}")
        self._ready = True
        if self.recorder is not None and self._task is None:
            self._task = asyncio.create_task(self._serve(environment))

    async def finish(self, environment) -> None:
        """End the session: let a submission in progress finish, then bring the workspace back."""
        if self._task is not None:
            if not self._busy:
                self._task.cancel()
            self._stopping = True
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if not self._ready:
            return  # it never started, so the host's files are the only ones
        if self.recorder is not None:
            await self._answer_pending(environment)
        self._ready = False
        for directory, source in self.outputs:
            left_out = await _retry(lambda d=directory, s=source: get_into(environment, s, d))
            if left_out:
                self.left_out[source] = left_out

    _stopping = False

    async def _answer_pending(self, environment) -> None:
        """Record what the agent sent just before its session ended. A sent submission always counts."""
        try:
            pending = await _retry(lambda: environment.exec(_PENDING, cwd="/", timeout_sec=60))
            for name in (pending.stdout or "").split():
                if valid_request(name):
                    await self._answer(environment, name)
        except Exception as error:
            self.errors.append(f"{type(error).__name__}: {error}")

    async def _serve(self, environment) -> None:
        failures = 0
        while not self._stopping:
            try:
                waiting = await asyncio.wait_for(environment.exec(_WAIT, cwd="/", timeout_sec=120), 180)
                if waiting.return_code != 0:
                    raise RuntimeError((waiting.stderr or "").strip()[-1000:] or "waiting for a request failed")
                name = (waiting.stdout or "").strip()
                if valid_request(name):
                    self._busy = True
                    await self._answer(environment, name)
                failures = 0
            except Exception as error:  # the connection, not the submission: those errors go in the reply
                failures += 1
                if len(self.errors) < 100:
                    self.errors.append(f"{type(error).__name__}: {error}")
                self._busy = False
                await asyncio.sleep(min(2 ** failures, 60))
            finally:
                self._busy = False

    async def _answer(self, environment, name: str) -> None:
        # A reply that could not be delivered is sent again. The submission is never recorded twice.
        if name not in self._replies:
            self._replies[name] = await self._record(environment, name)
        with tempfile.TemporaryDirectory(prefix="ari-reply-") as scratch:
            reply = Path(scratch) / "reply"
            reply.write_text(json.dumps(self._replies[name]) + "\n", encoding="utf-8")
            path = shlex.quote(f"{REQUESTS}/{name}")

            async def send():
                await environment.upload_file(reply, f"{REQUESTS}/{name}.partial")
                await checked(environment, f"rm -f {path}.request && mv {path}.partial {path}.reply")

            await _retry(send)

    async def _announce(self, environment, name: str, candidate_id: str) -> None:
        """Tell the client that its candidate is saved. Without this it waits for the reply."""
        try:
            with tempfile.TemporaryDirectory(prefix="ari-saved-") as scratch:
                saved = Path(scratch) / "saved"
                saved.write_text(json.dumps({"saved": candidate_id}), encoding="utf-8")
                path = f"{REQUESTS}/{name}"
                await environment.upload_file(saved, f"{path}.saving")
                await checked(environment, f"mv {shlex.quote(path + '.saving')} {shlex.quote(path + '.saved')}")
        except Exception as error:
            self.errors.append(f"{type(error).__name__}: {error}")

    async def _record(self, environment, name: str) -> dict:
        directory, source = self.candidate
        try:
            with tempfile.TemporaryDirectory(prefix="ari-request-") as scratch:
                local = Path(scratch) / "request"
                await _retry(lambda: environment.download_file(f"{REQUESTS}/{name}.request", local))
                if local.stat().st_size > _MAX_REQUEST:
                    raise ValueError("Invalid bounded tool request")
                value = json.loads(local.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Unknown tool")
            call = dispatcher(self.recorder, value.get("name"))
            if self._stopping and value["name"] == "run_probe":
                raise ValueError("The session is over")
            loop = asyncio.get_running_loop()
            announced = []

            def announce(candidate_id):  # called from the recording thread, which does not wait for the upload
                announced.append(asyncio.run_coroutine_threadsafe(self._announce(environment, name, candidate_id), loop))

            options = call_options(self.recorder, value, announce)
            left_out = await _retry(lambda: get_into(environment, source, directory))
            if left_out:
                raise ValueError("The candidate holds links or special files, which cannot be saved: "
                                 + ", ".join(left_out[:10]))
            watched = [self.candidate, *self.inputs]
            before = [_fingerprint(path) for path, _ in watched]
            result = await asyncio.to_thread(call, "research", value.get("arguments", {}), **options)
            await asyncio.gather(*map(asyncio.wrap_future, announced))
        except Exception as error:
            return {"error": str(error)}
        try:
            for (path, target), old in zip(watched, before, strict=True):
                if _fingerprint(path) != old:  # the next parent's files, or the updated history
                    await _retry(lambda p=path, t=target: put(environment, p, t))
        except Exception as error:
            self.errors.append(f"{type(error).__name__}: {error}")
            if value["name"] == "run_probe":  # its result is in the reply; only its files in /history are missing
                return {**result, "warning": "/history could not be updated"}
            # The candidate is recorded, but its successor's files did not arrive, so the session must not go on.
            return {**result, "next": None, "stopped": "the sandbox could not be updated"}
        return result


def _fingerprint(path: Path) -> list:
    """Whether a tree changed, from names, sizes and times: cheap enough to take at every submission."""
    paths = [path, *sorted(path.rglob("*"))] if path.is_dir() else [path]
    return [(str(item), stat.st_mode, stat.st_size, stat.st_mtime_ns, stat.st_ino)
            for item in paths for stat in [item.lstat()]]


async def _retry(call):
    for attempt in range(1, _TRIES + 1):
        try:
            return await call()
        except (ValueError, FileNotFoundError):
            raise
        except Exception:
            if attempt == _TRIES:
                raise
            await asyncio.sleep(2 ** (attempt - 1))
