"""The researcher's client for ``record_candidate`` and ``run_probe``, copied into its container.

Run with no arguments it is an MCP stdio server that forwards the tool to the
controller's socket, or, in a remote sandbox that no socket reaches, to a request
file that the controller collects. Run with ``--call FILE`` it sends the arguments in FILE once
and prints the reply; ``--probe FILE`` does the same for a probe. It uses the standard library only.

With ``--call``, a session's only submission does not wait for a long evaluation: once the
controller has saved the candidate, the client says so and exits, so a harness that stops slow
commands neither cuts it off nor has to poll. Other calls wait for the whole reply.

The harness may run this without the variables that name the controller's socket or request
directory, so both have a standard place.

A probe's input file is read here, inside the container, and its contents are sent. The controller
never opens a path that the researcher chose.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import sys
import time
import uuid
from pathlib import Path


def _tool():
    schema = os.environ.get("AUTORESEARCH_INFRASTRUCTURE_TOOL_SCHEMA")
    if schema:
        return json.loads(Path(schema).read_text())
    return {
        "name": "record_candidate",
        "description": "Record candidate or add missing repeats",
        "inputSchema": {
            "type": "object",
            "properties": {
                "candidate": {"type": "string"},
                "total_repeats": {"type": "integer", "minimum": 1},
                "parent_id": {"type": ["string", "null"]},
                "proposal": {"type": "object"},
            },
            "required": ["candidate"],
            "additionalProperties": False,
        },
    }


# The probes this task offers, which the controller puts beside this file. Without it there is no run_probe tool.
_PROBES = Path(__file__).with_name("probes.json")
_WORKSPACE = "/workspace"
_MAX_INPUT_BYTES = 1_000_000


def _tools() -> list[dict]:
    tools = [_tool()]
    if _PROBES.is_file():
        probes = json.loads(_PROBES.read_text(encoding="utf-8"))
        described = "\n".join(
            f"- {probe['name']}: {probe['description']} (up to {probe['limit']} before each submission"
            + (f"; input file: {probe['input']})" if probe["input"] else "; takes no input file)") for probe in probes)
        tools.append({
            "name": "run_probe",
            "description": "Run a quick, low-fidelity check of your current files. It is not a submission.\n"
                           + described,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "probe": {"type": "string", "enum": [probe["name"] for probe in probes]},
                    "input_path": {"type": "string",
                                   "description": "For a probe that takes an input file: its path, "
                                                  "relative to /workspace"},
                },
                "required": ["probe"],
                "additionalProperties": False,
            },
        })
    return tools


def _probe_arguments(arguments: dict) -> dict:
    """Replace ``input_path`` with the file's contents."""
    arguments = dict(arguments)
    named = arguments.pop("input_path", None)
    if named is None:
        return arguments
    path = Path(os.environ.get("AUTORESEARCH_WORKSPACE", _WORKSPACE)) / str(named)
    if not path.is_file():
        raise ValueError(f"No input file at {path}")
    with path.open("rb") as stream:
        data = stream.read(_MAX_INPUT_BYTES + 1)
    if len(data) > _MAX_INPUT_BYTES:
        raise ValueError(f"A probe's input file may hold at most {_MAX_INPUT_BYTES} bytes")
    return {**arguments, "input": {"path": str(named), "base64": base64.b64encode(data).decode()}}


_REQUESTS = "/tmp/autoresearch"
_SOCKET = "/run/autoresearch/controller.sock"
# Shorter than the 30 seconds that some harnesses give a command.
_EARLY_SECONDS = 20


def _call(name: str, arguments: dict, *, early: bool = False) -> dict:
    if name == "run_probe":
        return _call_controller(_probe_arguments(arguments), name)
    return _feedback(_call_controller(arguments, early=early))


def _channel() -> tuple[str | None, str | None]:
    """The request directory or the socket: the one the environment names, or else the one that is there."""
    requests, target = os.environ.get("AUTORESEARCH_REQUESTS"), os.environ.get("AUTORESEARCH_SOCKET")
    if requests or target:
        return requests, target
    if Path(_REQUESTS).is_dir():
        return _REQUESTS, None
    if Path(_SOCKET).exists():
        return None, _SOCKET
    raise RuntimeError("Candidates cannot be submitted from here: no connection was found")


def _saved_reply(candidate_id: str) -> dict:
    return {"candidate_id": candidate_id, "status": "evaluating", "next": None,
            "note": "Your candidate is saved, and what is left of its review and evaluation finishes without you. "
                    "This was the session's one submission: stop now. Do not wait or poll for the result."}


def _call_controller(arguments: dict, name: str = "record_candidate", *, early: bool = False) -> dict:
    deadline = time.monotonic() + _EARLY_SECONDS
    requests, target = _channel()
    if requests:
        return _call_by_file(Path(requests), arguments, name, deadline if early else None)
    request = json.dumps({"name": name, "arguments": arguments, **({"early": True} if early else {})}).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(target)
        connection.sendall(request)
        stream = connection.makefile("rb")
        line = stream.readline(8_000_001)
        if early and line and set(news := json.loads(line)) == {"saved"}:
            connection.settimeout(max(deadline - time.monotonic(), 0.1))
            try:
                line = stream.readline(8_000_001)
            except TimeoutError:
                return _saved_reply(news["saved"])
    if not line or len(line) > 8_000_000:
        raise RuntimeError("The reply to this request was empty or too large")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise RuntimeError("The reply to this request could not be read")
    return value


def _call_by_file(directory: Path, arguments: dict, tool: str, deadline: float | None = None) -> dict:
    """Leave the request in a file and wait for the controller's reply beside it, for as long as it takes.

    With a ``deadline``, only until then if the controller has said that the candidate is saved.
    """
    name = uuid.uuid4().hex
    partial, reply = directory / f"{name}.writing", directory / f"{name}.reply"
    saved = directory / f"{name}.saved"
    partial.write_text(json.dumps({"name": tool, "arguments": arguments,
                                   **({"early": True} if deadline is not None else {})}), encoding="utf-8")
    partial.rename(directory / f"{name}.request")  # it appears whole or not at all
    while not reply.is_file():
        if deadline is not None and time.monotonic() > deadline and saved.is_file():
            return _saved_reply(json.loads(saved.read_text(encoding="utf-8"))["saved"])
        time.sleep(0.2)
    value = json.loads(reply.read_text(encoding="utf-8"))
    reply.unlink()
    if not isinstance(value, dict):
        raise RuntimeError("The reply to this request could not be read")
    return value


def _feedback(value: dict) -> dict:
    """Keep native terminal feedback readable; full evidence remains in history."""
    evidence = value.get("evidence")
    if not value.get("candidate_id") or not isinstance(evidence, dict):
        return value
    result = {key: value[key] for key in (
        "candidate_id", "status", "source_hash", "contract_hash", "selected", "remaining_evaluations",
        "candidate_budget", "next", "stopped",  # whether this session may submit again, and from which candidate
    ) if key in value}
    if "error" in value:
        result["error"] = value["error"]
    validity = evidence.get("validity", {})
    result["validity"] = {key: validity[key] for key in (
        "verdict", "reasons", "checks", "decided_by", "controller_error", "review_error",
    ) if key in validity}
    result["evaluation"] = {key: evidence[key] for key in (
        "evaluation", "metrics", "score", "total_repeats", "task_completed", "feasible",
        "constraint_failures", "error",
    ) if key in evidence}
    result["history_relative_path"] = f"candidates/{value['candidate_id']}/"
    return result


def _response(request: dict) -> dict | None:
    method = request.get("method")
    request_id = request.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "autoresearch_infrastructure", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": _tools()}
    elif method == "tools/call":
        params = request.get("params", {})
        if params.get("name") not in ("record_candidate", "run_probe") or not isinstance(
                params.get("arguments"), dict):
            raise ValueError("Unknown tool or invalid arguments")
        value = _call(params["name"], params["arguments"])
        rejected = "error" in value and not value.get("candidate_id")
        result = {"content": [{"type": "text", "text": json.dumps(value)}], "isError": rejected}
    elif method == "ping":
        result = {}
    else:
        raise ValueError("Unsupported MCP method")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--call", type=Path, metavar="JSON_FILE",
                        help="Send a record_candidate arguments object, then print the result and exit")
    parser.add_argument("--probe", type=Path, metavar="JSON_FILE",
                        help="Send a run_probe arguments object, then print the result and exit")
    args = parser.parse_args(argv)
    if args.call is not None or args.probe is not None:
        name, file = ("record_candidate", args.call) if args.call is not None else ("run_probe", args.probe)
        try:
            arguments = json.loads(file.read_text(encoding="utf-8"))
            if not isinstance(arguments, dict):
                raise ValueError("The arguments file must contain a JSON object")
            value = _call(name, arguments, early=True)
        except Exception as exc:
            value = {"error": str(exc)}
        print(json.dumps(value, ensure_ascii=False))
        return int("error" in value and not value.get("candidate_id"))
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                raise ValueError("Invalid JSON-RPC request")
            reply = _response(request)
        except Exception as exc:
            reply = {
                "jsonrpc": "2.0",
                "id": request.get("id") if isinstance(request, dict) else None,
                "error": {"code": -32603, "message": str(exc)},
            }
        if reply is not None:
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
