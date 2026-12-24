"""Serve ``record_candidate``, and ``run_probe`` when a task has probes, to an agent in a container over a Unix socket."""

import json
import socket
import socketserver
import threading
from pathlib import Path


def dispatcher(runner, name):
    """The recorder's method for a tool, by the tool's name."""
    call = getattr(runner, f"dispatch_{name}", None) if name in ("record_candidate", "run_probe") else None
    if call is None:
        raise ValueError("Unknown tool")
    return call


def call_options(runner, request: dict, announce) -> dict:
    """How to tell a terminal client that its candidate is saved, before the evaluation ends.

    A terminal harness may stop a command after seconds, while an evaluation takes
    minutes. Its client asks for ``early`` news. It gets that only when the
    submission is the session's one candidate, so the researcher needs no result.
    """
    early = request.get("early") is True and request.get("name") == "record_candidate"
    return {"on_saved": announce} if early and getattr(runner, "limit", None) == 1 else {}


class _UnixServer(socketserver.ThreadingUnixStreamServer):
    # Request threads are not daemons: an evaluation finishes even if its client disconnects.
    daemon_threads = False


class CandidateToolServer:
    """Accepts one JSON request per connection and passes it to ``runner.dispatch_record_candidate``.

    Requests are handled one at a time. Leaving the context waits for a request
    that is still being evaluated.
    """

    def __init__(self, runner, session_id: str, socket_path: Path):
        self.runner = runner
        self.session_id = session_id
        self.socket_path = socket_path
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(30)
                try:
                    line = self.rfile.readline(8_000_001)
                    if not line or len(line) > 8_000_000:
                        raise ValueError("Invalid bounded tool request")
                    value = json.loads(line)
                    call = dispatcher(outer.runner, value.get("name"))
                    options = call_options(outer.runner, value, self.announce)
                    with outer.dispatch_lock:
                        result = call(outer.session_id, value.get("arguments", {}), **options)
                except Exception as exc:
                    result = {"error": str(exc)}
                try:
                    self.wfile.write(json.dumps(result).encode() + b"\n")
                except (BrokenPipeError, ConnectionResetError, socket.timeout):
                    # The result is already saved by the runner; the client only missed the reply.
                    pass

            def announce(self, candidate_id):
                try:
                    self.wfile.write(json.dumps({"saved": candidate_id}).encode() + b"\n")
                except OSError:
                    pass  # the client is gone; the submission goes on

        socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.dispatch_lock = threading.Lock()
        self.server = _UnixServer(str(socket_path), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.socket_path.unlink(missing_ok=True)
