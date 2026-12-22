"""``ari serve``: browse a run in place, over loopback and read-only.

The server has three routes: the page, the index of the run, and one trajectory
by its hash. A trajectory is served only if the index lists it, and only after its
bytes are checked against the recorded hash. No path is ever taken from a request,
so private evidence and unlisted files cannot be reached.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .viewer import _trajectory_bytes, _trajectory_references, build_index, dashboard_html

DEFAULT_PORTS = range(8710, 8720)
_TRAJECTORY = re.compile(r"/api/research/trajectories/([0-9a-f]{64})")
_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "img-src data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
}


class RunServer(ThreadingHTTPServer):
    """Serves one experiment output. ``url`` is where to open it."""

    daemon_threads = True

    def __init__(self, output: Path, *, host: str = "127.0.0.1", port: int = 0,
                 partial_evidence: Path | None = None):
        self.output, self.partial_evidence = Path(output), partial_evidence
        self._lock = threading.Lock()
        self.index()  # fail now, not in the browser, when this is not a run
        self.output = self.output.resolve()
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), _Handler)
        self.loopback = _is_loopback(host)
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{self.server_address[1]}/"

    def index(self) -> dict:
        """The current state of the run, which may still be going. Reads no trajectory."""
        data = build_index(self.output, partial_evidence=self.partial_evidence, read_trajectories=False)
        listed = {value["sha256"]: value for value in _trajectory_references(data).values()}
        with self._lock:
            self._listed = listed
        return data

    def trajectory(self, sha256: str) -> bytes | None:
        """One listed trajectory, verified, or None when the index does not list it."""
        with self._lock:
            metadata = self._listed.get(sha256)
        return None if metadata is None else _trajectory_bytes(metadata, self.output)


class _Handler(BaseHTTPRequestHandler):
    server: RunServer
    server_version, sys_version = "ari", ""

    def do_GET(self):
        # A page elsewhere can point its own name at 127.0.0.1; its requests then carry that name.
        if self.server.loopback and not _is_loopback(_hostname(self.headers.get("Host", ""))):
            return self._send(403, b"Open this page by its loopback address", "text/plain")
        path = self.path.partition("?")[0]
        try:
            if path == "/":
                return self._send(200, dashboard_html().encode(), "text/html; charset=utf-8")
            if path == "/api/research":
                return self._send(200, json.dumps(self.server.index()).encode(), "application/json")
            match = _TRAJECTORY.fullmatch(path)
            body = self.server.trajectory(match[1]) if match else None
        except (ValueError, OSError) as error:
            # The hash no longer matches, or the run's state cannot be read.
            return self._send(409, json.dumps({"error": str(error)}).encode(), "application/json")
        if body is None:
            return self._send(404, json.dumps({"error": "Not found"}).encode(), "application/json")
        self._send(200, body, "application/json")

    def _send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        for name, value in {**_HEADERS, "Content-Type": kind, "Content-Length": str(len(body))}.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser closed the page or the trace before it finished loading

    def log_message(self, *_):
        """The terminal shows only the address to open."""


def _hostname(value: str) -> str:
    return value[1:].partition("]")[0] if value.startswith("[") else value.partition(":")[0]


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def open_server(output: Path, *, host: str = "127.0.0.1", port: int | None = None,
                partial_evidence: Path | None = None) -> RunServer:
    """A server on ``port``, or on the first free default port."""
    for candidate in DEFAULT_PORTS if port is None else (port,):
        try:
            return RunServer(output, host=host, port=candidate, partial_evidence=partial_evidence)
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            if port is not None:
                raise ValueError(f"Port {port} is in use; choose another with --port") from error
    raise ValueError(f"Ports {DEFAULT_PORTS[0]} to {DEFAULT_PORTS[-1]} are in use; choose one with --port")
