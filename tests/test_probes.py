"""Fixture evidence: low-fidelity probes that researchers run before they submit. No model calls."""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import cli, launch, mcp_proxy
from autoresearch_infrastructure.search import SubmissionRecorder
from autoresearch_infrastructure.tool_server import CandidateToolServer
from autoresearch_infrastructure.viewer import build_index

pytest.importorskip("harbor")

IMAGE = "sha256:" + "a" * 64
AGENT = 'name = "codex"\nmodel_name = "openai/fixture"\n'
TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

ERROR, ROUGH = ari.Metric("error", "min"), ari.Metric("rough", "min")


def evaluate(candidate, context):
    return ari.Evaluation({ERROR: abs(10 - json.loads((candidate / "value.json").read_text()))})


def quick(candidate, context):
    (context.artifacts / "log.txt").write_text("what happened")
    (context.private_artifacts / "secret.txt").write_text("the answer is 10")
    value = json.loads((candidate / "value.json").read_text())
    if value == 13:
        raise RuntimeError("the service is down")
    return ari.Evaluation({ROUGH: round(abs(10 - value) / 5)}, metadata={"seed": 3})


def ask(candidate, context):
    return {"answer": json.loads(context.input.read_text())["question"].upper()}


def check(candidate, context):
    if "question" not in json.loads(context.input.read_text()):
        raise ValueError("The input needs a question")


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", objective=ERROR, evaluator=evaluate,
        instructions=ari.Instructions(objective="Move value.json toward ten.", rules=["Hold one integer."]),
        probes={
            "quick": ari.Probe(quick, "A rough error | in steps of 5.", limit=2),
            "ask": ari.Probe(ask, "Ask a question.", limit=1, input='{"question": text}', check=check),
        },
        MEMORY
    )
'''


def given(value):
    return {"path": "in.json", "base64": base64.b64encode(json.dumps(value).encode()).decode()}


@pytest.fixture
def example(tmp_path, monkeypatch):
    directory, starts = tmp_path / "task", []
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("0")

    def open_run(settings="", *, candidates=3, memory="", task=TASK, output="run", **kwargs):
        (directory / "task.py").write_text(task.replace("MEMORY", memory))
        path = directory / f"{output}.toml"
        path.write_text(f"reviewer = false\n[limits]\ncandidates = {candidates}\n[researcher]\n{AGENT}{settings}")
        return launch.open_run(directory, path, tmp_path / output, IMAGE, **kwargs)

    def search(opened, *sessions):
        """Each session is a list of (tool, value, arguments); replies and errors are kept."""
        queue = list(sessions)

        class FixtureAgent:
            def __init__(self, **_):
                pass

            def run(self, prompt, *, workspace, recorder, readonly, **_):
                history = next(path for path, target in readonly.items() if target == "/history")
                start = SimpleNamespace(prompt=prompt, replies=[], probes=[], recorder=recorder)
                starts.append(start)
                for tool, value, *arguments in queue.pop(0):
                    index = history / "probes/index.json"
                    start.probes.append([p["id"] for p in json.loads(index.read_text())["probes"]]
                                        if index.exists() else [])
                    if value is not None:
                        (workspace / "candidate/value.json").write_text(json.dumps(value))
                    sent = arguments[0] if arguments else {
                        "candidate": "workspace", "proposal": {"hypothesis": "h", "mechanism": "m"}}
                    try:
                        start.replies.append(getattr(recorder, f"dispatch_{tool}")("research", sent))
                    except ValueError as error:
                        start.replies.append(str(error))
                start.files = sorted(p.relative_to(history).as_posix() for p in history.rglob("*") if p.is_file())

        monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)
        with opened.research:
            summary = launch.run_researchers(opened)
        assert summary["status"] == "completed", summary
        return summary

    return SimpleNamespace(open=open_run, search=search, starts=starts, output=tmp_path / "run",
                           root=tmp_path / "run/research/sessions/research")


QUICK, SUBMIT = {"probe": "quick"}, "record_candidate"


def test_two_probes_and_one_submission_fit_in_one_default_session(example):
    summary = example.search(example.open(candidates=2),
                             [("run_probe", 1, QUICK), ("run_probe", 6, QUICK), (SUBMIT, 8), ("run_probe", 9, QUICK)])
    first, second, submitted, late = example.starts[0].replies
    assert first == {"probe_id": "probe-0001", "probe": "quick", "result": {"completed": True, "metrics": {"rough": 2}},
                     "history_relative_path": "probes/probe-0001/", "uses_left_before_submission": 1}
    assert second["result"]["metrics"] == {"rough": 1} and second["uses_left_before_submission"] == 0
    assert submitted["candidate_id"] == "candidate-0002" and "already submitted" in late
    # Only the submission is a candidate or an evaluation.
    assert summary["budget"]["candidates"]["used"] == summary["budget"]["evaluations"]["used"] == 2
    assert [row["metrics"] for row in summary["candidates"]] == [{"error": 10}, {"error": 2}]
    assert summary["probes"]["used"] == {"quick": 2, "ask": 0} and summary["probes"]["failed"] == 0
    assert "Do not compare" in summary["probes"]["note"]
    assert example.starts[0].probes == [[], ["probe-0001"], ["probe-0001", "probe-0002"], ["probe-0001", "probe-0002"]]


def test_a_probe_keeps_what_it_saw_and_shows_researchers_only_the_public_part(example):
    example.search(example.open(candidates=2), [("run_probe", 6, QUICK), (SUBMIT, 8)])
    probes = [name for name in example.starts[0].files if name.startswith("probes/")]
    assert probes == ["probes/index.json", *(f"probes/probe-0001/{name}" for name in (
        "artifacts/log.txt", "candidate/value.json", "result.json"))]
    record = json.loads((example.root / "probes.json").read_text())["probes"][0]
    assert record["status"] == "completed" and record["submitted_as"] == "candidate-0002" and record["session"] == 1
    assert record["metadata"] == {"seed": 3} and record["identity"]["limit"] == 2 and record["candidate_hash"]
    shown = (example.root / "history/probes/probe-0001/result.json").read_text()
    assert "seed" not in shown and "answer is 10" not in shown
    assert (example.root / "private/probes/probe-0001/secret.txt").read_text() == "the answer is 10"


def test_bad_input_costs_nothing_and_a_failure_costs_one_use(example):
    ask = {"probe": "ask"}
    example.search(example.open(candidates=2), [
        ("run_probe", None, {"probe": "none"}),
        ("run_probe", None, {"probe": "quick", "input": given({})}),
        ("run_probe", None, ask),
        ("run_probe", None, {**ask, "input": {"path": "x", "base64": "not base64!"}}),
        ("run_probe", None, {**ask, "input": {"path": "x", "base64": base64.b64encode(b"x" * 1_000_001).decode()}}),
        ("run_probe", None, {**ask, "input": given({"wrong": 1})}),
        ("run_probe", None, {**ask, "input": {"path": "x", "base64": base64.b64encode(b"{").decode()}}),
        ("run_probe", None, {**ask, "input": given({"question": "why"})}),
        ("run_probe", None, {**ask, "input": given({"question": "again"})}),
        ("run_probe", 13, QUICK),
        (SUBMIT, 8),
    ])
    replies = example.starts[0].replies
    assert ["Unknown probe" in replies[0], "takes no input" in replies[1], "needs an input file" in replies[2],
            "could not be decoded" in replies[3], "at most 1000000 bytes" in replies[4]] == [True] * 5
    assert "nothing was used: ValueError: The input needs a question" in replies[5] and "nothing was used" in replies[6]
    assert replies[7]["result"] == {"answer": "WHY"} and replies[7]["uses_left_before_submission"] == 0
    assert "All 1 uses of the ask probe" in replies[8]
    assert "the service is down" in replies[9] and "Uses left before you submit: 1" in replies[9]
    records = json.loads((example.root / "probes.json").read_text())["probes"]
    assert [(record["probe"], record["status"]) for record in records] == [("ask", "completed"), ("quick", "failed")]
    # Neither the refused probes nor the failed one left anything a researcher could take for a result.
    assert sorted(path.name for path in (example.root / "history/probes").iterdir()) == ["index.json", "probe-0001"]
    assert sorted(path.name for path in (example.root / "probes").iterdir()) == ["probe-0001", "probe-0002"]


def test_each_submission_gives_a_continuing_session_fresh_uses(example):
    memory = 'memory=ari.Memory(conversations="all", conversation_mode="continue"),'
    example.search(example.open(memory=memory), [
        ("run_probe", 1, QUICK), ("run_probe", 2, QUICK), ("run_probe", 3, QUICK), (SUBMIT, 4),
        ("run_probe", 5, QUICK), (SUBMIT, 6)])
    replies = example.starts[0].replies
    assert "All 2 uses" in replies[2] and replies[4]["uses_left_before_submission"] == 1
    records = json.loads((example.root / "probes.json").read_text())["probes"]
    assert [record["submitted_as"] for record in records] == ["candidate-0002", "candidate-0002", "candidate-0003"]


@pytest.mark.parametrize("memory, seen", [("", ["probe-0001"]), ("memory=ari.Memory(history='none'),", [])])
def test_later_researchers_see_earlier_probes_unless_history_is_limited(example, memory, seen):
    example.search(example.open(memory=memory), [("run_probe", 1, QUICK), (SUBMIT, 2)],
                   [("run_probe", 3, QUICK), (SUBMIT, 4)])
    assert example.starts[1].probes == [seen, [*seen, "probe-0002"]]


def test_settings_change_each_limit_and_can_turn_a_probe_off(example):
    opened = example.open("[probes]\nquick = 1\nask = 0\n", candidates=2)
    example.search(opened, [("run_probe", 1, QUICK), ("run_probe", 2, QUICK), ("run_probe", 2, {"probe": "ask"}),
                            (SUBMIT, 4)])
    assert "All 1 uses" in example.starts[0].replies[1] and "Unknown probe" in example.starts[0].replies[2]
    prompt = example.starts[0].prompt
    assert "| `quick` | A rough error \\| in steps of 5. | none | 1 |" in prompt and "`ask`" not in prompt
    with pytest.raises(ValueError, match="plan changed"):
        example.open("[probes]\nquick = 3\n", candidates=2)
    with pytest.raises(ValueError, match=r"\[probes\] names \['typo'\]"):
        example.open("[probes]\ntypo = 1\n", output="typo")
    for bad in ("quick = -1", "quick = true", 'quick = "many"'):
        with pytest.raises(ValueError, match="nonnegative integer"):
            example.open(f"[probes]\n{bad}\n", output="bad")


def test_resuming_and_extending_keep_probe_records_and_mark_an_interrupted_one(example):
    example.search(example.open(candidates=2), [("run_probe", 1, QUICK), (SUBMIT, 2)])
    path = example.root / "probes.json"
    saved = json.loads(path.read_text())
    saved["probes"].append({**saved["probes"][0], "id": "probe-0002", "status": "started", "submitted_as": None})
    path.write_text(json.dumps(saved))
    resumed = example.open(candidates=2)
    with resumed.research:
        assert [r["status"] for r in resumed.probes.records()] == ["completed", "interrupted"]
        assert resumed.probes.summary()["used"]["quick"] == 2
    more = example.search(example.open("[probes]\nquick = 5\n", candidates=3, output="more", extends=example.output),
                          [("run_probe", 3, QUICK), (SUBMIT, 9)])
    assert more["probes"]["used"]["quick"] == 3 and more["probes"]["limits_per_submission"]["quick"] == 5
    assert example.starts[1].replies[0]["probe_id"] == "probe-0003"


def test_a_probe_can_reuse_the_tasks_evaluator(example):
    task = TASK.replace('ari.Probe(quick, "A rough error | in steps of 5.", limit=2)', "evaluate")
    summary = example.search(example.open(candidates=2, task=task), [("run_probe", 7, QUICK), (SUBMIT, 8)])
    assert example.starts[0].replies[0]["result"]["metrics"] == {"error": 3}
    assert example.starts[0].replies[0]["uses_left_before_submission"] == 9  # the default limit is 10
    assert summary["budget"]["evaluations"]["used"] == 2


def test_runs_without_probes_are_unchanged(example):
    start = TASK.index("        probes={")
    task = TASK[:start] + TASK[TASK.index("        MEMORY"):]
    summary = example.search(example.open(candidates=2, task=task), [("run_probe", 1, QUICK), (SUBMIT, 2)])
    assert example.starts[0].replies[0] == "Unknown tool" and example.starts[0].recorder.probe_tools == []
    assert "probe" not in example.starts[0].prompt and "probes" not in summary
    assert not (example.root / "probes.json").exists() and not (example.root / "history/probes").exists()
    assert "probes" not in json.loads((example.output / "plan.json").read_text())["inputs"]


def test_the_command_line_and_the_viewer_report_probes_apart_from_evaluations(example, capsys):
    summary = example.search(example.open(candidates=2), [("run_probe", 1, QUICK), (SUBMIT, 2)])
    cli._print(summary)
    printed = capsys.readouterr().out
    assert "Probes: quick 1 used (up to 2 before each submission), ask 0 used" in printed and "Do not compare" in printed
    probes = build_index(example.output / "research")["sessions"][0]["probes"]
    assert [(p["id"], p["submitted_as"], p["result"]["metrics"]) for p in probes] == [
        ("probe-0001", "candidate-0002", {"rough": 2})]


@pytest.mark.parametrize("probe, message", [
    (lambda c, x: 3, "returns an ari.Evaluation or a JSON object"),
    (lambda c, x: {"n": float("nan")}, "Out of range"),
    (lambda c, x: {"n": "x" * 100_001}, "at most 100000 bytes"),
    (lambda c, x: (x.artifacts / "link").symlink_to("/etc/passwd") or {}, "Links and special files"),
    (lambda c, x: (c.chmod(0o755), (c / "new").write_text("x")) and {}, "changed the files"),
])
def test_an_unusable_result_is_a_failure_that_publishes_nothing(tmp_path, probe, message):
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed/a.txt").write_text("a")
    quality = ari.Metric("quality")
    with ari.Research(tmp_path / "run", seed=tmp_path / "seed", objective=quality, evaluation_config={},
                      evaluator=lambda c, x: ari.Evaluation({quality: 1}), validity=lambda c, x: ari.Validity()) as run:
        probes = ari.Probes(run, {"p": probe})
        with pytest.raises(ValueError, match=message):
            probes.run("p")
        assert probes.records()[0]["status"] == "failed" and not (run.root / "history/probes").exists()
        assert run.record_candidate()["status"] == "valid"  # the experiment is not left locked


def test_probe_definitions_are_checked():
    for arguments in ({"run": 3}, {"run": len, "limit": -1}, {"run": len, "limit": True}, {"run": len, "check": 1},
                      {"run": len, "input": {}}):
        with pytest.raises(ValueError):
            ari.Probe(**arguments)
    for probes in ([len], {"two words": len}, {"x": 3}):
        with pytest.raises(ValueError):
            ari.Task(objective=ari.Metric("m"), evaluator=len, probes=probes)


# The client inside the container

class Recorder:
    def __init__(self):
        self.calls = []

    def dispatch_record_candidate(self, session, arguments):
        raise AssertionError("a probe must not submit")

    def dispatch_run_probe(self, session, arguments):
        self.calls.append(arguments)
        return {"probe_id": "probe-0001", "result": {"ok": True}}


@pytest.mark.parametrize("stdio", [False, True])
def test_the_client_offers_probes_and_sends_the_input_files_contents(tmp_path, stdio):
    client, workspace = tmp_path / "opt/mcp_proxy.py", tmp_path / "workspace"
    client.parent.mkdir()
    client.write_text(Path(mcp_proxy.__file__).read_text())
    (client.parent / "probes.json").write_text(json.dumps([
        {"name": "ask", "description": "Ask.", "limit": 3, "input": "a question"}]))
    (workspace / "probes").mkdir(parents=True)
    (workspace / "probes/in.json").write_text('{"question": "why"}')
    (workspace / "big").write_bytes(b"x" * 1_000_001)
    socket, recorder = tmp_path / "c.sock", Recorder()

    def call(arguments):
        command, sent = [sys.executable, str(client)], None
        if stdio:
            sent = "\n".join(json.dumps({"jsonrpc": "2.0", "id": i, **request}) for i, request in enumerate((
                {"method": "tools/list"},
                {"method": "tools/call", "params": {"name": "run_probe", "arguments": arguments}}))) + "\n"
        else:
            (tmp_path / "args.json").write_text(json.dumps(arguments))
            command += ["--probe", str(tmp_path / "args.json")]
        with CandidateToolServer(recorder, "research", socket):
            done = subprocess.run(command, input=sent, capture_output=True, text=True, timeout=10, env={
                **os.environ, "AUTORESEARCH_SOCKET": str(socket), "AUTORESEARCH_WORKSPACE": str(workspace)})
        return [json.loads(line) for line in done.stdout.splitlines()]

    replies = call({"probe": "ask", "input_path": "probes/in.json"})
    assert recorder.calls == [{"probe": "ask", "input": {
        "path": "probes/in.json", "base64": base64.b64encode(b'{"question": "why"}').decode()}}]
    if stdio:
        names = [tool["name"] for tool in replies[0]["result"]["tools"]]
        assert names == ["record_candidate", "run_probe"]
        assert replies[0]["result"]["tools"][1]["inputSchema"]["properties"]["probe"]["enum"] == ["ask"]
    assert "probe-0001" in json.dumps(replies[-1])
    for path, message in (("missing.json", "No input file"), ("probes", "No input file"), ("big", "at most 1000000")):
        assert message in json.dumps(call({"probe": "ask", "input_path": path})[-1])
    assert len(recorder.calls) == 1


def test_a_client_hears_that_its_candidate_is_saved_before_it_is_evaluated(tmp_path):
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed/a.txt").write_text("a")
    quality, order = ari.Metric("quality"), []

    def evaluate(candidate, context):
        order.append("evaluated")
        return ari.Evaluation({quality: 1})

    with ari.Research(tmp_path / "run", seed=tmp_path / "seed", objective=quality, evaluation_config={},
                      evaluator=evaluate, validity=lambda c, x: ari.Validity()) as run:
        recorder = SubmissionRecorder(run, None, 1)
        submission = {"candidate": "workspace", "proposal": {"hypothesis": "h", "mechanism": "m"}}

        def saved(candidate):
            order.append((candidate, (run.root / "history/candidates" / candidate / "snapshot/a.txt").read_text()))

        assert recorder.waits is False and SubmissionRecorder(run, None, 1, limit=3).waits is True
        recorder.dispatch_record_candidate("research", submission, on_saved=saved)
        assert order == [("candidate-0001", "a"), "evaluated"]
        with pytest.raises(ValueError, match="already submitted"):
            recorder.dispatch_record_candidate("research", submission, on_saved=saved)


@pytest.mark.parametrize("save", ['(context.artifacts / "holdout.json").write_text("x" * 5_000)',
                                  '(context.private_artifacts / "holdout.json").symlink_to("/etc/hostname")'])
def test_a_probe_that_saves_too_much_does_not_name_the_file_to_the_researcher(tmp_path, save):
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed/value").write_text("1")
    metric = ari.Metric("m")

    def run(candidate, context):
        exec(save)
        return {"ok": True}

    with ari.Research(tmp_path / "run", seed=tmp_path / "seed", objective=metric, evaluator=run,
                      validity=lambda path, context: ari.Validity(), evaluation_config={},
                      files=ari.FileLimits(evidence_file_mb=0.001)) as research:
        probes = ari.Probes(research, {"quick": ari.Probe(run, "Quick.")})
        with pytest.raises(ValueError, match="it saved files that are too large|a private file") as caught:
            probes.run("quick")
        assert "holdout" not in str(caught.value)
