"""Browsing a run in place, exporting it, and reading its ATIF as a transcript. No model calls."""

import http.client
import json
import os
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from autoresearch_infrastructure import cli, viewer
from autoresearch_infrastructure.persistence import write_json
from autoresearch_infrastructure.serve import RunServer, open_server
from autoresearch_infrastructure.traces import atif_metadata

pytest.importorskip("harbor")

IMAGE = "sha256:" + "a" * 64
TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

QUALITY = ari.Metric("quality")


def evaluate(candidate, context):
    value = json.loads((candidate / "value.json").read_text())
    trace = context.artifacts / "trajectory.json"
    trace.write_text(json.dumps({
        "schema_version": "ATIF-v1.7", "session_id": f"solver-{value}-{context.task}-{context.repeat}",
        "agent": {"name": "solver", "version": "1"},
        "steps": [{"step_id": 1, "source": "user", "message": f"Solve {context.task}. " + "x" * PADDING}]}))
    context.private_artifacts.mkdir(parents=True, exist_ok=True)
    (context.private_artifacts / "secret.json").write_text('{"secret": "held out"}')
    return ari.Evaluation({QUALITY: value}, trajectory=trace)


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", objective=QUALITY, evaluator=evaluate, cases=("a", "b"),
        instructions=ari.Instructions(objective="Raise value.json.", rules=["Hold one number."]),
        memory=ari.Memory(conversations="all", conversation_mode="continue"),
    )
'''


def researcher_atif():
    """A session that reads, edits and submits twice, with parallel calls and fields no schema names."""
    def step(number, source, message, calls=(), results=(), **more):
        return {"step_id": number, "source": source, "message": message, **more,
                **({"tool_calls": [{"tool_call_id": i, "function_name": n, "arguments": a} for i, n, a in calls],
                    "observation": {"results": [{"source_call_id": i, "content": c} for i, c in results]}}
                   if calls else {})}

    submit = {"candidate": "workspace", "proposal": {"hypothesis": "Higher", "mechanism": "New value"}}
    return {
        "schema_version": "ATIF-v1.7", "session_id": "researcher-1",
        "agent": {"name": "codex", "version": "1", "model_name": "openai/fixture"},
        "steps": [
            step(1, "user", "Raise value.json. <img src=x onerror='window.hacked = true'></script>"),
            # Results arrive in the other order, so only the call IDs say which is which.
            step(2, "agent", "Reading both files.",
                 [("call-1", "read_file", {"path": "value.json"}), ("call-2", "read_file", {"path": "notes.md"})],
                 [("call-2", "second result: notes"), ("call-1", "first result: 0")],
                 reasoning_content="Look before editing.", extra={"lab_field": "kept"}),
            step(3, "agent", "Editing.", [("call-3", "edit_file", {"path": "value.json", "text": "1"})],
                 [("call-3", "\n".join(f"line {i}" for i in range(500)) + "\nTHE END")]),
            step(4, "agent", "Submitting.", [("call-4", "mcp__autoresearch__record_candidate", submit)],
                 [("call-4", json.dumps({"candidate_id": "candidate-0002", "status": "valid"}))]),
            step(5, "agent", "Trying again.", [("call-5", "apply_patch", {"patch": "*** Begin Patch"}),
                                                ("call-6", "mcp__autoresearch__record_candidate", submit)],
                 [("call-6", json.dumps({"candidate_id": "candidate-0003", "status": "valid"}))]),
            {"surprise": "a step with no familiar field"},
        ],
    }


def register(document, evidence, jobs, job):
    """Save a trajectory as a Harbor job leaves it, with the metadata ARI keeps beside its evidence."""
    source = jobs / job / "trial" / "agent/trajectory.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps(document))
    evidence.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, evidence / "trajectory.json")
    metadata = {**atif_metadata(source), "viewer_job": job, "viewer_trial": "trial"}
    write_json(evidence / "trajectory-metadata.json", metadata)
    return metadata


@pytest.fixture
def example(tmp_path, monkeypatch):
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("0")

    class FixtureAgent:
        def __init__(self, *, agent, image=None, environment=None):
            pass

        def run(self, prompt, *, workspace, evidence, readonly, recorder, jobs_root):
            for value in (1, 2):
                (workspace / "candidate/value.json").write_text(str(value))
                recorder.dispatch_record_candidate("research", {
                    "candidate": "workspace", "proposal": {"hypothesis": "Higher", "mechanism": "New value"}})
            register(researcher_atif(), evidence, jobs_root, "researcher-job")

    monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)

    def run(action="record", *, padding=0, repeats=1):
        (directory / "task.py").write_text(TASK.replace("PADDING", str(padding)))
        researcher = '[researcher]\nname = "codex"\nmodel_name = "openai/fixture"\n' if action == "run" else ""
        (directory / "run.toml").write_text(
            f"reviewer = false\n[limits]\ncandidates = 3\nrepeats = {repeats}\n{researcher}")
        output = tmp_path / "run"
        code = cli.main([action, str(directory), "--output", str(output), "--image", IMAGE])
        return code, output

    return run


@pytest.fixture
def serve():
    servers = []

    def start(output, **options):
        server = RunServer(output, **options)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def get(server, path, host=None):
    request = urllib.request.Request(server.url.rstrip("/") + path, headers={"Host": host} if host else {})
    try:
        with urllib.request.urlopen(request) as reply:
            return reply.status, reply.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def test_trajectories_too_large_for_a_page_leave_the_run_intact_and_are_each_served(
        example, serve, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(viewer, "MAX_PREVIEW_TRAJECTORY_BYTES", 30_000)
    code, output = example(padding=20_000)
    printed = capsys.readouterr().out
    assert code == 0 and f"Browse: ari serve {output}" in printed
    assert not list(output.glob("*.html"))
    summary = json.loads((output / "summary.json").read_text())
    before = (output / "summary.json").read_bytes()
    assert summary["status"] == "recorded" and summary["candidates"][0]["evaluation"] == "completed"
    assert cli.main(["inspect", str(output)]) == 0
    index = json.loads(capsys.readouterr().out)
    record = index["sessions"][0]["candidates"][0]["evidence"][0]
    assert (record["evaluation"], record["score"]) == ("completed", summary["candidates"][0]["score"])

    page = tmp_path / "page.html"
    assert cli.main(["view", str(output), "--html", str(page)]) == 2
    error = capsys.readouterr().err
    assert "ari serve" in error and "Traceback" not in error and not page.exists()
    page.write_text("an earlier export")
    assert cli.main(["view", str(output), "--html", str(page)]) == 2
    assert page.read_text() == "an earlier export" and (output / "summary.json").read_bytes() == before

    server = serve(output / "research")
    listed = json.loads(get(server, "/api/research")[1])
    traces = [cell["trial_starts"][0]["trajectory"] for cell in
              listed["sessions"][0]["candidates"][0]["evidence"][0]["cells"]]
    sessions = {json.loads(get(server, f"/api/research/trajectories/{trace['sha256']}")[1])["session_id"]
                for trace in traces}
    assert sessions == {"solver-0-a-1", "solver-0-b-1"}


def test_the_index_reads_no_trajectory_and_a_request_reads_only_its_own(example, serve, monkeypatch):
    _, output = example("run")
    opened = []
    read = viewer._read_bounded
    monkeypatch.setattr(viewer, "_read_bounded", lambda path, *limit: (opened.append(Path(path)), read(path, *limit))[1])
    server = serve(output / "research")

    def trajectories():
        # `evaluations/.../trajectory.json` beside a result is ARI's small record of the trace, not its text.
        return [path for path in opened if path.name == "trajectory.json" and "steps" in json.loads(path.read_text())]

    status, body = get(server, "/api/research")
    assert status == 200 and trajectories() == [] and json.loads(body)["run"]["costs"] is None
    session = json.loads(body)["sessions"][0]
    assert session["researcher_sessions"][0]["submissions"][1]["candidate_id"] == "candidate-0003"
    opened.clear()
    sha256 = session["researcher_sessions"][0]["trajectory"]["sha256"]
    status, body = get(server, f"/api/research/trajectories/{sha256}")
    assert status == 200 and json.loads(body) == researcher_atif() and len(trajectories()) == 1


def test_only_listed_verified_trajectories_are_served(example, serve):
    _, output = example()
    root = output / "research"
    server = serve(root)
    assert server.url.startswith("http://127.0.0.1:")
    secret = next(root.rglob("secret.json"))
    assert b"held out" not in get(server, "/api/research")[1]
    relative = secret.relative_to(root).as_posix()
    for path in (f"/{relative}", f"/api/research/trajectories/{relative}", "/api/research/trajectories/../../state.json",
                 "/state.json", "/jobs", "/api/research/trajectories/" + atif_hash(secret)):
        status, body = get(server, path)
        assert status == 404 and b"held out" not in body
    assert get(server, "/api/research", host="attacker.example")[0] == 403
    assert get(server, "/api/research", host="localhost:1")[0] == 200
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
    connection.request("POST", "/api/research")
    assert connection.getresponse().status == 501  # there is nothing to write to

    index = json.loads(get(server, "/api/research")[1])
    trace = index["sessions"][0]["candidates"][0]["evidence"][0]["cells"][0]["trial_starts"][0]["trajectory"]
    stored = root / trace["saved_path"]
    os.chmod(stored, 0o644)
    stored.write_text(stored.read_text().replace("Solve", "Forge"))
    status, body = get(server, f"/api/research/trajectories/{trace['sha256']}")
    assert status == 409 and b"changed" in body and b"Forge" not in body


def atif_hash(path):
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_port_in_use_is_reported_and_a_directory_that_is_no_run_is_refused(example, serve, tmp_path, capsys):
    _, output = example()
    server = serve(output / "research")
    with pytest.raises(ValueError, match="is in use"):
        open_server(output / "research", port=server.server_address[1])
    assert cli.main(["serve", str(tmp_path)]) == 2
    assert "ari serve: ValueError" in capsys.readouterr().err


def test_sessions_without_records_are_listed_without_guessing(example):
    _, output = example("run")
    root = output / "research/sessions/research"
    start = json.loads((root / "agent/researcher-starts.json").read_text())["starts"][0]
    session = viewer.build_index(output / "research")["sessions"][0]["researcher_sessions"]
    assert len(session) == 1 and session[0]["number"] == 1 and session[0]["parent_id"] == "candidate-0001"
    (root / f"agent/inputs/{start['invocation']}/inputs.json").unlink()
    assert viewer.build_index(output / "research")["sessions"][0]["researcher_sessions"][0]["submissions"] is None
    (root / "agent/researcher-starts.json").unlink()
    session = viewer.build_index(output / "research")["sessions"][0]["researcher_sessions"][0]
    assert session["number"] is None and session["submissions"] is None and session["trajectory"]["sha256"]


def browser_available():
    return shutil.which("node") and subprocess.run(
        ["node", "-e", "require('playwright')"], capture_output=True, cwd=Path(__file__).parent).returncode == 0


@pytest.mark.skipif(not browser_available(), reason="needs Node and Playwright")
def test_a_person_can_follow_a_researcher_session_offline_and_served(example, serve, tmp_path):
    _, output = example("run", repeats=2)
    root = output / "research"
    contract = json.loads((root / "state.json").read_text())["sessions"]["research"]["contract_hash"]
    register({"schema_version": "ATIF-v1.7", "session_id": "review-2", "agent": {"name": "reviewer", "version": "1"},
              "steps": [{"step_id": 1, "source": "agent", "message": "The rules hold."}]},
             root / f"sessions/research/history/candidates/candidate-0002/validity/{contract}/agent",
             root / "harbor-jobs", "review-job")
    page = tmp_path / "page.html"
    assert cli.main(["view", str(output), "--html", str(page)]) == 0
    raw = tmp_path / "raw.json"
    raw.write_text(json.dumps(researcher_atif()))
    for address in (page.as_uri(), serve(root).url):
        done = subprocess.run(["node", str(Path(__file__).with_name("viewer-transcript-browser.cjs")), address, str(raw),
                               *([os.environ["ARI_SCREENSHOT"]] if "ARI_SCREENSHOT" in os.environ else [])],
                              capture_output=True, text=True, timeout=90)
        assert done.returncode == 0, done.stdout + done.stderr
