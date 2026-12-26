"""Runs that count evaluations without limiting them (issue #32). No model calls."""

import json
import math
from pathlib import Path

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import cli, launch
from autoresearch_infrastructure.ledger import StartLedger, StartLimitError
from autoresearch_infrastructure.viewer import build_index

pytest.importorskip("harbor")

IMAGE = "sha256:" + "a" * 64
AGENT = '[researcher]\nname = "codex"\nmodel_name = "openai/fixture"\n'
TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

HERE = Path(__file__).parent


def evaluate(candidate, context):
    if (HERE / "broken").exists():
        raise RuntimeError("grader is down")
    return ari.Evaluation({ari.Metric("quality"): json.loads((candidate / "value.json").read_text())})


def task(run):
    return ari.Task(
        seed=HERE / "seed", objective=ari.Objective(ari.Metric("quality"), score_ceiling=1.0), evaluator=evaluate,
        cases=tuple(f"case-{i}" for i in range(CASES)),
        instructions=ari.Instructions(objective="Raise value.json.", rules=["Hold one number."]),
    )
'''


@pytest.fixture
def example(tmp_path, monkeypatch):
    """A task with a baseline of 0, and a researcher that submits 0.1, 0.2 and so on."""
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("0")

    class FixtureAgent:
        starts = 0

        def __init__(self, *, agent, image=None, environment=None):
            pass

        def run(self, prompt, *, workspace, evidence, readonly, recorder, jobs_root):
            FixtureAgent.starts += 1
            (workspace / "candidate/value.json").write_text(json.dumps(FixtureAgent.starts / 10))
            recorder.dispatch_record_candidate("research", {
                "candidate": "workspace", "proposal": {"hypothesis": "Higher", "mechanism": "New value"}})

    monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)

    def opened(evaluations, *, cases=1, candidates=2, repeats=1, output="run", agent=AGENT, **kwargs):
        (directory / "task.py").write_text(TASK.replace("CASES", str(cases)))
        settings = directory / f"{output}.toml"
        settings.write_text(f"reviewer = false\n[limits]\ncandidates = {candidates}\nrepeats = {repeats}\n"
                            f"parallel = 8\nevaluations = {json.dumps(evaluations)}\n{agent}")
        return launch.open_run(directory, settings, tmp_path / output, IMAGE, **kwargs)

    opened.directory, opened.root = directory, tmp_path
    return opened


def test_every_case_and_repeat_of_both_candidates_is_evaluated_and_a_resume_keeps_the_count(example):
    run = example("unlimited", cases=50, repeats=3)
    with run.research:
        summary = launch.run_researchers(run)
        assert summary["stopped"] == "candidate limit reached" and summary["selected"] == "candidate-0002"
        assert [row["evaluation"] for row in summary["candidates"]] == ["completed", "completed"]
        assert summary["budget"]["evaluations"] == {
            "limit": "unlimited", "used": 300, "reserved": 0, "remaining": "unlimited"}
    plan = json.loads((run.output / "plan.json").read_text())
    assert plan["settings"]["limits"]["max_evaluations"] == "unlimited"
    index = build_index(run.output / "research")["run"]
    assert (index["solver_trial_starts"], index["max_solver_trial_starts"]) == (300, "unlimited")

    again = example("unlimited", cases=50, repeats=3)
    with again.research:
        resumed = launch.run_researchers(again)
    assert resumed["budget"]["evaluations"]["used"] == 300 and resumed["proposals"] == []
    with pytest.raises(ValueError, match="plan changed"):
        example(300, cases=50, repeats=3)


def test_a_smaller_number_still_stops_the_run(example):
    run = example(299, cases=50, repeats=3)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["stopped"] == "too few evaluations left for another candidate"
    assert summary["budget"]["evaluations"]["used"] == 150 and len(summary["candidates"]) == 1


def test_a_failed_evaluation_is_counted_and_is_not_retried_until_asked(example, capsys):
    (example.directory / "broken").touch()
    run = example("unlimited", cases=2, agent="")
    with run.research:
        summary = launch.record_workspace(run)
        assert summary["status"] == "not_measured" and summary["budget"]["evaluations"]["used"] == 2
        (example.directory / "broken").unlink()
        assert launch.record_workspace(run)["budget"]["evaluations"]["used"] == 4
    code = cli.main(["check", str(example.directory), "--config", str(example.directory / "run.toml"),
                     "--output", str(run.output), "--image", IMAGE])
    assert code == 0 and "Evaluations: 4 (unlimited) used" in capsys.readouterr().out


def test_an_extension_may_lift_the_limit_but_not_restore_one(example):
    run = example(2)
    with run.research:
        launch.run_researchers(run)
    more = example("unlimited", candidates=3, output="more", extends=run.output)
    with more.research:
        summary = launch.run_researchers(more)
    assert summary["budget"]["evaluations"]["used"] == 3 and len(summary["candidates"]) == 3
    with pytest.raises(ValueError, match="cannot lower max_evaluations below the source's unlimited"):
        example(1000, candidates=4, output="fewer", extends=more.output)


def test_an_evaluators_own_limit_still_applies(tmp_path):
    class Measured:
        ledger = StartLedger(tmp_path / "starts.json", limits={"solver_trial": 3}, identity={})
        identity = {"fixture": 1}

        def reserve_evaluations(self, count):
            self.ledger.require_capacity({"solver_trial": count})

        def __call__(self, candidate, context):
            self.ledger.finish(self.ledger.start("solver_trial", context.task), status="completed")
            return ari.Evaluation({ari.Metric("quality"): 1})

    (tmp_path / "seed").mkdir()
    (tmp_path / "seed/value").write_text("1")
    with ari.Research(tmp_path / "run", seed=tmp_path / "seed", objective=ari.Metric("quality"),
                      evaluator=Measured(), validity=lambda candidate, context: ari.Validity(),
                      evaluation_config={}, tasks=("a", "b"),
                      limits=ari.Limits(max_evaluations="unlimited")) as research:
        assert research.record_candidate()["remaining_evaluations"] == "unlimited"
        (research.workspace / "value").write_text("2")
        with pytest.raises(StartLimitError):
            research.record_candidate()
        assert research.budget_summary()["evaluations"]["used"] == 2


def test_a_ledger_counts_an_unlimited_kind_and_only_evaluations_may_be_unlimited(tmp_path):
    limits = {"solver_trial": "unlimited", "reviewer": 1}
    ledger = StartLedger(tmp_path / "starts.json", limits=limits, identity={})
    ledger.require_capacity({"solver_trial": 10_000})
    for _ in range(3):
        ledger.start("solver_trial", "fixture")
    assert ledger.remaining("solver_trial") == math.inf and ledger.remaining("reviewer") == 1
    assert StartLedger(tmp_path / "starts.json", limits=limits, identity={}).snapshot()["counts"] == {
        "solver_trial": 3, "reviewer": 0}
    with pytest.raises(ValueError, match="more .*solver_trial.* starts than the extension allows"):
        StartLedger.continued(tmp_path / "next.json", ledger.path, limits={**limits, "solver_trial": 2}, identity={})
    for bad in ({"max_candidates": "unlimited"}, {"max_evaluations": "none"}, {"max_evaluations": 0},
                {"max_evaluations": True}, {"max_evaluations": None}):
        with pytest.raises(ValueError, match="Limits must be positive integers"):
            ari.Limits(**bad)
    assert ari.Limits().max_evaluations == "unlimited"
    assert ari.RunSettings.parse({"reviewer": False}).limits.max_evaluations == "unlimited"


@pytest.mark.parametrize("evaluations, sessions", [("unlimited", "unlimited"), (4, 12)])
def test_the_harness_task_sizes_both_of_its_start_limits_from_the_evaluations(tmp_path, evaluations, sessions):
    example = Path(__file__).parents[1] / "examples/sum-harness"
    settings = ari.RunSettings.parse({
        "reviewer": False, "limits": {"evaluations": evaluations},
        "task": {"solver": {"harness": "codex", "provider": "openrouter", "model": "openai/fixture",
                            "max_sessions": 3}, "image": IMAGE}})
    run = ari.Run(settings, tmp_path / "run", IMAGE, directory=example)
    task = ari.bases.harbor_harness(run, harbor_tasks={"sum": "harbor-task"})
    assert task.evaluator.ledger.limits == {"solver_trial": evaluations, "solver_session": sessions}
    task.evaluator.reserve_evaluations(4)
