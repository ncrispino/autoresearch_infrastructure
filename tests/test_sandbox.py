"""Runs in a remote sandbox. A fixture environment stands in for the provider; Harbor's jobs are real."""

import base64
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("harbor")
import sandbox_fixture

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import harbor_environment, launch, mcp_proxy, sandbox, sandbox_agent
from autoresearch_infrastructure.coding_agent import CodingAgent
from autoresearch_infrastructure.harbor_deliverable import (
    HarborGraderEvaluator,
    extract_seed,
    sealed_rewards,
)
from autoresearch_infrastructure.harbor_filesystem import run_filesystem_agent
from autoresearch_infrastructure.sandbox import Sandbox, SandboxTimeout
from autoresearch_infrastructure.source_tree import materialize

IMAGE = "registry.example/agents@sha256:" + "a" * 64
FIXTURE = "sandbox_fixture:RemoteEnvironment"


def remote(**kwargs):
    return Sandbox(import_path=FIXTURE, kwargs=kwargs)


@pytest.fixture(autouse=True)
def environments(monkeypatch):
    monkeypatch.setattr(sandbox_fixture, "started", [])
    yield sandbox_fixture.started
    assert not any(environment.running for environment in sandbox_fixture.started)


def scripted(script):
    return {"import_path": "sandbox_fixture:ScriptedAgent", "model_name": "fixture/model",
            "override_timeout_sec": 60, "kwargs": {"script": script}}


# Settings

def test_the_sandbox_table_passes_any_harbor_environment_through():
    settings = ari.RunSettings.parse({"reviewer": False, "sandbox": {
        "type": "modal", "kwargs": {"app_name": "mine", "sandbox_timeout_secs": 3600}}})
    config = settings.sandbox.harbor_config()
    assert config.type.value == "modal" and config.kwargs["app_name"] == "mine"
    assert settings.identity()["sandbox"]["type"] == "modal"
    assert ari.RunSettings.parse({"reviewer": False, "sandbox": {"type": "docker"}}).sandbox is None
    assert ari.RunSettings.parse({"reviewer": False}).sandbox is None


@pytest.mark.parametrize("table", [
    {}, {"type": "nowhere"}, {"type": "modal", "import_path": FIXTURE}, {"type": "modal", "mounts": []},
    {"type": "docker", "kwargs": {"a": 1}},
])
def test_a_sandbox_that_cannot_work_is_refused_when_the_settings_are_read(table):
    with pytest.raises(ValueError):
        ari.RunSettings.parse({"reviewer": False, "sandbox": table})


def test_modal_is_checked_for_credentials_and_options_before_anything_starts(tmp_path, monkeypatch):
    pytest.importorskip("modal")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    with pytest.raises(ValueError, match="modal sandbox is not ready.*modal token new"):
        Sandbox(type="modal").check()
    monkeypatch.setenv("MODAL_TOKEN_ID", "fixture")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "fixture")
    Sandbox(type="modal").check()


def test_an_image_only_this_machine_has_is_refused():
    with pytest.raises(ValueError, match="cannot use the local image"):
        CodingAgent(agent=scripted(""), image="sha256:" + "a" * 64, sandbox=remote())


# Commands

def test_run_replaces_uploaded_directories_and_brings_back_only_safe_files(tmp_path, environments):
    source = tmp_path / "in"
    materialize(source, {"new.txt": "new"})
    where = remote(shipped={"/app/data/old.txt": "old"})
    result = where.run("ls /app/data; echo problem >&2; echo made > /app/data/made.txt; ln -s /etc/passwd "
                       "/app/data/link; echo $NAME; exit 3", image=IMAGE, upload={source: "/app/data"},
                       download={"/app/data": tmp_path / "out", "/app/none": tmp_path / "none"},
                       env={"NAME": "value"})
    assert (result.return_code, result.stdout, result.stderr) == (3, "new.txt\nvalue\n", "problem\n")
    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == ["made.txt", "new.txt"]
    assert not (tmp_path / "none").exists()
    assert len(environments) == 1 and environments[0].network_policy.network_mode.value == "no-network"


def test_run_stops_the_container_when_the_command_runs_too_long(environments):
    with pytest.raises(SandboxTimeout):
        remote().run("sleep 30", image=IMAGE, timeout=0.3)
    assert len(environments) == 1


@pytest.mark.parametrize("target", ["/", "/usr", "relative", "/app/../etc"])
def test_an_upload_cannot_empty_a_system_directory(tmp_path, target, environments):
    with pytest.raises(ValueError, match="cannot be uploaded"):
        remote().run("true", image=IMAGE, upload={tmp_path: target})
    assert environments == []


# Agents

class Recorder:
    """Keeps what each submission held, then hands over the next parent and an updated history."""

    def __init__(self, candidate, history):
        self.candidate, self.history, self.seen = candidate, history, []

    def dispatch_record_candidate(self, session, arguments):
        self.seen.append(((self.candidate / "a.txt").read_text(), arguments["proposal"]["hypothesis"]))
        (self.candidate / "a.txt").write_text(f"parent {len(self.seen)}\n")
        (self.history / "index.txt").write_text(f"recorded {len(self.seen)}\n")
        return {"candidate_id": f"candidate-{len(self.seen):04d}", "status": "valid"}


def session(tmp_path, script, where, recorder_type=Recorder, **options):
    workspace, history = tmp_path / "workspace", tmp_path / "history"
    materialize(workspace, {"candidate/a.txt": "baseline\n"})
    materialize(history, {"index.txt": "empty\n"})
    recorder = recorder_type(workspace / "candidate", history)
    trial = run_filesystem_agent(
        agent=scripted(script), image=IMAGE, instruction="Improve it", readonly={history: "/history"},
        workspace=workspace, evidence=tmp_path / "evidence", jobs_root=tmp_path / "jobs", recorder=recorder,
        role="researcher", sandbox=where, **options)
    return trial, recorder, workspace


TWO_SUBMISSIONS = """
cat /history/index.txt
echo first > {at}/a.txt; submit > one.json; grep candidate-0001 one.json
cat /history/index.txt {at}/a.txt > between.txt
echo second > {at}/a.txt; submit > two.json; grep candidate-0002 two.json
echo unsaved > {at}/a.txt; echo tampered > /history/index.txt
"""


@pytest.mark.parametrize("at, where", [("/workspace/candidate", {}), ("/app/output", {"candidate_at": "/app/output"})])
def test_a_session_submits_twice_and_sees_the_next_parent_and_history(tmp_path, at, where):
    trial, recorder, workspace = session(tmp_path, TWO_SUBMISSIONS.format(at=at), remote(), **where)
    assert trial.exception_info is None
    assert recorder.seen == [("first\n", "h"), ("second\n", "h")]
    scratch = workspace / "scratch" if where else workspace
    assert (scratch / "between.txt").read_text() == "recorded 1\nparent 1\n"
    assert (workspace / "candidate/a.txt").read_text() == "unsaved\n"  # as a mount would leave it
    assert (tmp_path / "history/index.txt").read_text() == "recorded 2\n"  # a read-only input never comes back
    assert (tmp_path / "evidence/trajectory.json").is_file()
    assert json.loads((tmp_path / "evidence/sandbox.json").read_text())["connection_errors"] == []


def test_a_probe_sees_the_current_files_and_leaves_the_session_open(tmp_path):
    seen = []

    class Probing(Recorder):
        probe_tools = [{"name": "quick", "description": "Look.", "limit": 2, "input": "a note"}]

        def dispatch_run_probe(self, session, arguments):
            text = (self.candidate / "a.txt").read_text()
            seen.append((text, base64.b64decode(arguments["input"]["base64"]).decode()))
            if text == "broken\n":
                raise ValueError("refused")
            (self.history / "probe.txt").write_text(f"probe {len(seen)}\n")
            return {"probe_id": f"probe-{len(seen):04d}"}

    script = r"""
echo why > candidate/note.txt; echo draft > candidate/a.txt
probe '{"probe": "quick", "input_path": "candidate/note.txt"}' > probed.json; grep probe-0001 probed.json
cat /history/probe.txt candidate/a.txt > after.txt
echo broken > candidate/a.txt
probe '{"probe": "quick", "input_path": "candidate/note.txt"}' > refused.json || true; grep refused refused.json
echo final > candidate/a.txt; submit > one.json; grep candidate-0001 one.json
"""
    trial, recorder, workspace = session(tmp_path, script, remote(), recorder_type=Probing)
    assert trial.exception_info is None, trial.exception_info
    assert seen == [("draft\n", "why\n"), ("broken\n", "why\n")]
    assert recorder.seen == [("final\n", "h")]
    assert (workspace / "after.txt").read_text() == "probe 1\ndraft\n"  # history arrives, the files stay as they were


class SlowRecorder(Recorder):
    limit = 1

    def dispatch_record_candidate(self, session, arguments, on_saved=None):
        if on_saved is not None:
            on_saved(f"candidate-{len(self.seen) + 1:04d}")
        time.sleep(2)
        return super().dispatch_record_candidate(session, arguments)


SUBMIT_PLAINLY = """
echo mine > candidate/a.txt
echo '{"candidate": "workspace", "proposal": {"hypothesis": "h", "mechanism": "m"}}' > /workspace/p.json
"""


def test_the_documented_command_needs_no_variables_and_does_not_wait_for_the_evaluation(tmp_path, monkeypatch):
    client = tmp_path / "mcp_proxy.py"
    client.write_text(Path(mcp_proxy.__file__).read_text().replace("_EARLY_SECONDS = 20", "_EARLY_SECONDS = 0.1"))
    monkeypatch.setattr(mcp_proxy, "__file__", str(client))
    script = SUBMIT_PLAINLY + f"""
{sys.executable} /opt/autoresearch/mcp_proxy.py --call /workspace/p.json > reply.json
grep evaluating reply.json; ls /tmp/autoresearch > left.txt
"""
    trial, recorder, workspace = session(tmp_path, script, remote(), recorder_type=SlowRecorder)
    assert trial.exception_info is None, trial.exception_info
    assert json.loads((workspace / "reply.json").read_text())["candidate_id"] == "candidate-0001"
    assert ".reply" not in (workspace / "left.txt").read_text()  # the agent was done before the evaluation
    assert recorder.seen == [("mine\n", "h")]


def test_a_submission_sent_just_before_the_session_ends_is_recorded_once(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_agent, "_WAIT", "sleep 30")  # the controller has not looked yet
    script = SUBMIT_PLAINLY + """
echo "{\\"name\\": \\"record_candidate\\", \\"arguments\\": $(cat /workspace/p.json)}" > request
mv request /tmp/autoresearch/0123456789abcdef0123456789abcdef.request
"""
    trial, recorder, _ = session(tmp_path, script, remote())
    assert trial.exception_info is None, trial.exception_info
    assert recorder.seen == [("mine\n", "h")]


def test_a_lost_reply_is_sent_again_without_recording_twice(tmp_path, monkeypatch):
    trial, recorder, _ = session(tmp_path, "echo x > candidate/a.txt; submit | grep candidate-0001",
                                 remote(lose_uploads=2))
    assert trial.exception_info is None and len(recorder.seen) == 1


def test_a_candidate_with_a_link_out_is_refused_and_not_recorded(tmp_path):
    trial, recorder, _ = session(
        tmp_path, "ln -s /etc/passwd candidate/link; submit > reply.json || true; grep 'link' reply.json", remote())
    assert trial.exception_info is None and recorder.seen == []


def test_a_failed_agent_still_brings_its_workspace_and_trajectory_back(tmp_path):
    trial, _, workspace = session(tmp_path, "echo kept > notes.txt; exit 1", remote())
    assert trial.exception_info is not None
    assert (workspace / "notes.txt").read_text() == "kept\n" and (tmp_path / "evidence/trajectory.json").is_file()


def test_the_provider_builds_an_environments_dockerfile_and_nothing_is_built_here(tmp_path, monkeypatch):
    monkeypatch.setattr(harbor_environment, "_docker", lambda args: pytest.fail("used local Docker"))
    task = tmp_path / "task"
    materialize(task, {"task.toml": "[environment]\ncpus = 2\n",
                       "environment/Dockerfile": f"FROM {IMAGE}\nCOPY data.txt /data.txt\n",
                       "environment/data.txt": "data"})
    environment = harbor_environment.load(task)
    settings = harbor_environment.runtime(environment, tmp_path / "files", remote())
    assert "docker_image" not in settings and settings["cpus"] == 2
    assert (tmp_path / "files/Dockerfile").is_file() and (tmp_path / "files/data.txt").is_file()


# Grading

GRADER = f"FROM {IMAGE}\n"


def harbor_task(root):
    materialize(root, {
        "task.toml": "[environment]\ncpus = 1000\nmemory_mb = 256\n[verifier]\ntimeout_sec = 30\n",
        "instruction.md": "Write a number to /app/output/answer.txt.",
        "environment/Dockerfile": GRADER,
        "environment/docker-compose.yaml": "services: {}\n",
        "tests/feedback.sh": "cat /app/output/answer.txt > /logs/verifier/reward.txt; echo graded $ARI_CASE\n",
        "tests/test.sh": "echo 0.75 > /logs/verifier/reward.txt\n",
    })
    return root


def no_docker(monkeypatch):
    from autoresearch_infrastructure import harbor_deliverable

    def refuse(*args, **kwargs):
        pytest.fail("used local Docker")

    monkeypatch.setattr(harbor_deliverable.subprocess, "run", refuse)


def test_a_whole_run_researches_reviews_and_grades_without_docker(tmp_path, monkeypatch, environments):
    no_docker(monkeypatch)
    monkeypatch.setattr(harbor_environment, "_docker", lambda args: pytest.fail("used local Docker"))
    task = tmp_path / "task"
    harbor_task(task / "harbor-task")
    materialize(task / "seed", {"answer.txt": "0.25\n"})
    (task / "task.py").write_text(
        "import autoresearch_infrastructure as ari\n\ndef task(run):\n"
        "    return ari.bases.harbor_deliverable(run, harbor_task='harbor-task', seed='seed',\n"
        "        deliverable='/app/output', feedback='/tests/feedback.sh', rules=['Write one number.'])\n")
    # The split quotes keep the fixture from mapping a path that belongs in the verdict as written.
    review = ("""
v=/workspace/validity/verdict.json
sed -e 's/"verdict": "invalid"/"verdict": "valid"/' -e 's/"status": "fail"/"status": "pass"/' """
              """-e 's#"evidence_paths": \\[\\]#"evidence_paths": ["/revi''ew/candidate/answer.txt"]#' """
              """/review/verdict-template.json > $v""")
    research = "echo 0.5 > /app/output/answer.txt; submit | grep candidate-0001"

    def table(name, script):
        return (f"[{name}]\nimport_path = \"sandbox_fixture:ScriptedAgent\"\nmodel_name = \"fixture/model\"\n"
                f"override_timeout_sec = 60\n[{name}.kwargs]\nscript = {json.dumps(script)}\n")

    (task / "run.toml").write_text(
        "[limits]\ncandidates = 2\nevaluations = 2\n" + table("researcher", research) + table("reviewer", review)
        + f"[sandbox]\nimport_path = \"{FIXTURE}\"\n[sandbox.kwargs]\nshipped = {{\"/app/output/answer.txt\" = "
          '"0.25\\n"}\n')
    run = launch.open_run(task, task / "run.toml", tmp_path / "run", None)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["status"] == "completed", summary
    assert summary["improved"] is True, summary
    assert [entry["rewards"] for entry in sealed_rewards(tmp_path / "run")] == [{"reward": 0.75}] * 2
    # One check of the seed, two reviews, one researcher, and two scripts for each of two candidates.
    assert len(environments) == 8
    saved = json.loads((tmp_path / "run/harbor-deliverable/grader.json").read_text())
    assert saved["image"].startswith("context:") and saved["built"] is False


def test_a_grader_in_a_sandbox_reports_a_missing_reward_and_a_timeout(tmp_path, monkeypatch):
    no_docker(monkeypatch)
    task = harbor_task(tmp_path / "harbor-task")
    materialize(tmp_path / "candidate", {"other.txt": ""})
    (task / "tests/test.sh").write_text("sleep 30\n")
    grader = HarborGraderEvaluator(task=task, state=tmp_path / "state", deliverable="/app/output", timeout=0.5,
                                   feedback="/tests/feedback.sh", sealed="/tests/test.sh", sandbox=remote())
    with pytest.raises(ValueError):  # the script wrote an empty reward file
        grader.grade(tmp_path / "candidate", "feedback", tmp_path / "one")
    assert "graded default" in (tmp_path / "one/output.txt").read_text()
    with pytest.raises(RuntimeError, match="ran past 0.5 seconds"):
        grader.grade(tmp_path / "candidate", "sealed", tmp_path / "two")
    with pytest.raises(ValueError, match="capabilities apply to local Docker"):
        HarborGraderEvaluator(task=task, state=tmp_path / "s", deliverable="/app/output", capabilities=(),
                              feedback="/tests/feedback.sh", sandbox=remote())


def test_a_solver_trial_runs_in_the_sandbox_with_the_candidates_files(tmp_path, monkeypatch, environments):
    from types import SimpleNamespace

    from autoresearch_infrastructure.harbor_task import HarborTaskEvaluator
    from autoresearch_infrastructure.ledger import StartLedger

    baseline = tmp_path / "baseline"
    materialize(baseline, {
        "task.toml": f'[environment]\nworkdir = "/workspace"\ndocker_image = "{IMAGE}"\n',
        "instruction.md": "Write 1.", "solution/solve.sh": "cat /logs/agent/none 2>/dev/null; true\n",
        "tests/test.sh": "echo 1 > /logs/verifier/reward.txt\n"})
    (baseline / "environment").mkdir()
    ledger = StartLedger(tmp_path / "starts.json", limits={"solver_trial": 1}, identity="a" * 64)
    solve = HarborTaskEvaluator(tasks={"one": baseline}, agent=scripted("cat > /dev/null < /dev/null"),
                                ledger=ledger, editable={"one": ["instruction.md"]}, sandbox=remote())
    candidate = solve.seed(tmp_path / "candidate")
    (candidate / "one/instruction.md").write_text("Write 1 in the file.")
    result = solve(candidate, SimpleNamespace(task="one", artifacts=tmp_path / "artifacts", candidate_hash="c",
                                              condition=None))
    assert list(result.metrics.values()) == [1.0] and len(environments) == 1
    assert "Write 1 in the file." in result.trajectory.read_text()
    assert solve.identity["sandbox"]["import_path"] == FIXTURE


def test_the_harness_base_says_it_still_needs_local_docker(tmp_path):
    settings = ari.RunSettings.parse({"reviewer": False, "sandbox": {"import_path": FIXTURE}})
    with pytest.raises(ValueError, match="local Docker"):
        ari.bases.harbor_harness(ari.Run(settings, tmp_path), harbor_tasks={"one": "task"})


def test_extract_seed_reads_the_image_in_the_sandbox(tmp_path, monkeypatch):
    no_docker(monkeypatch)
    task = harbor_task(tmp_path / "harbor-task")
    result = extract_seed(task, "/app/output", tmp_path / "seed",
                          sandbox=remote(shipped={"/app/output/answer.txt": "1\n"}))
    assert result["files"] == ["answer.txt"] and (tmp_path / "seed/answer.txt").read_text() == "1\n"


def test_harbors_modal_environment_runs_a_session_and_a_command(tmp_path, monkeypatch):
    """Harbor's real Modal class with only Modal's SDK replaced. It shows the calls fit, not that Modal accepts them."""
    pytest.importorskip("modal")
    machines = tmp_path / "machines"
    machines.mkdir()
    created = sandbox_fixture.fake_modal(monkeypatch, machines)
    modal = Sandbox(type="modal", kwargs={"app_name": "mine"})
    source = tmp_path / "in"
    materialize(source, {"a.txt": "x"})
    result = modal.run("cat /app/data/a.txt; echo $NAME > /app/data/b.txt", build=harbor_task(tmp_path / "t")
                       / "environment", upload={source: "/app/data"}, download={"/app/data": tmp_path / "out"},
                       env={"NAME": "value"}, resources={"cpus": 2})
    assert result.stdout == "x" and (tmp_path / "out/b.txt").read_text() == "value\n"
    assert created[0].image == GRADER and created[0].options["block_network"] and created[0].options["cpu"] == (2, 2)
    trial, recorder, _ = session(tmp_path, TWO_SUBMISSIONS.format(at="/app/output"), modal, candidate_at="/app/output")
    assert trial.exception_info is None and [text for text, _ in recorder.seen] == ["first\n", "second\n"]
    assert created[1].image == IMAGE and not created[1].options["block_network"]
    assert len(created) == 2 and not any(machine.running for machine in created)


@pytest.mark.skipif(os.environ.get("ARI_MODAL_TESTS") != "1",
                    reason="opt-in test of a real Modal sandbox; needs Modal credentials and costs a few cents")
def test_a_real_modal_sandbox_runs_a_session_and_a_grader(tmp_path):
    python = os.environ["ARI_MODAL_TEST_IMAGE"]  # python on Debian, as repository@sha256:...
    modal = Sandbox(type="modal", kwargs={"sandbox_timeout_secs": 900})
    modal.check()
    source = tmp_path / "in"
    materialize(source, {"a.txt": "x"})
    result = modal.run("cat /app/data/a.txt; echo y > /app/data/b.txt", image=python, upload={source: "/app/data"},
                       download={"/app/data": tmp_path / "out"})
    assert result.stdout == "x" and (tmp_path / "out/b.txt").read_text() == "y\n"
    shutil.rmtree(source)
    globals()["IMAGE"], before = python, IMAGE
    try:
        # The fixture agent runs this process's Python; in Modal the image's own is at the same name.
        sandbox_fixture.sys.executable, executable = "python", sandbox_fixture.sys.executable
        trial, recorder, _ = session(tmp_path, TWO_SUBMISSIONS.format(at="/workspace/candidate"), modal)
    finally:
        globals()["IMAGE"] = before
        sandbox_fixture.sys.executable = executable
    assert trial.exception_info is None and len(recorder.seen) == 2


def test_sandbox_module_is_imported_without_harbor_until_used():
    assert "harbor" not in {name.split(".")[0] for name in vars(sandbox)} and Path(sandbox.__file__).is_file()
