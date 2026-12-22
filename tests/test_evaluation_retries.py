"""Retrying failed evaluations: charged, bounded, and never mistaken for a repeat. No model calls."""

import json

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import history_view
from autoresearch_infrastructure.task import RunSettings
from autoresearch_infrastructure.viewer import build_index

SCORE = ari.Metric("score")


class Flaky:
    """Plays a script of outcomes for each (case, repeat); an evaluation without one scores 1."""

    def __init__(self, script):
        self.script, self.calls, self.identity = script, [], "flaky"

    def __call__(self, candidate, context):
        key = (context.task, context.repeat)
        self.calls.append(key)
        outcome = self.script[key].pop(0) if self.script.get(key) else 1.0
        if outcome == "raise":
            raise ConnectionError("fixture")
        if outcome == "stop":
            raise KeyboardInterrupt
        return ari.Evaluation({SCORE: 0.0 if outcome == "unfinished" else outcome}, completed=outcome != "unfinished")


def make(tmp_path, script, *, retries, evaluations=20):
    (tmp_path / "seed").mkdir(exist_ok=True)
    (tmp_path / "seed/file").write_text("1")
    evaluator = Flaky(script)
    return ari.Research(
        tmp_path / "run", seed=tmp_path / "seed", objective=SCORE, evaluator=evaluator, evaluation_config={},
        validity=lambda path, context: ari.Validity(), tasks=("a", "b", "c"),
        limits=ari.Limits(max_evaluations=evaluations, evaluation_retries=retries)), evaluator


def attempts(research, key):
    return [a["status"] for a in research.evidence("candidate-0001")["cells"][key]["trial_starts"]]


@pytest.mark.parametrize("failure, status", [("raise", "infrastructure_error"), ("unfinished", "incomplete")])
def test_only_the_failed_evaluation_is_retried_and_both_attempts_are_kept(tmp_path, failure, status):
    research, evaluator = make(tmp_path, {("b", 2): [failure]}, retries=1)
    result = research.record_candidate(total_repeats=3)
    assert result["evidence"]["evaluation"] == "completed" and result["evidence"]["task_completed"] is True
    assert result["evidence"]["score"] == 1 and "error" not in result["evidence"]
    assert result["selected"] == "candidate-0001"
    assert len(evaluator.calls) == research.state["solver_trial_starts"] == 10 and evaluator.calls[-1] == ("b", 2)
    assert attempts(research, "b/default/2") == [status, "completed"]
    # Only the attempt that counts is returned as evidence, and the run page reads both.
    assert [a.attempt for a in research.evaluation_artifacts("candidate-0001") if (a.task_id, a.repeat) == ("b", 2)] == [2]
    build_index(research.output)
    # Resuming repeats nothing.
    research.close()
    resumed, evaluator = make(tmp_path, {}, retries=1)
    assert resumed.record_candidate("candidate-0001", total_repeats=3)["evidence"]["score"] == 1
    assert evaluator.calls == [] and resumed.state["solver_trial_starts"] == 10


def test_retries_are_bounded_and_a_resume_does_not_renew_them(tmp_path):
    research, evaluator = make(tmp_path, {("a", 1): ["unfinished"] * 9}, retries=2)
    evidence = research.record_candidate()["evidence"]
    assert evaluator.calls.count(("a", 1)) == 3 and evidence["task_completed"] is False
    assert research.selected is None
    row = history_view._scores(research, "candidate-0001", tmp_path / "view")[0]
    assert row["completed"] is False and row["metrics"] is None
    research.record_candidate("candidate-0001")
    assert evaluator.calls.count(("a", 1)) == 3


def test_retries_can_mix_kinds_of_failure(tmp_path):
    research, _ = make(tmp_path, {("a", 1): ["unfinished", "raise", 0.0], ("b", 1): ["raise"]}, retries=2)
    evidence = research.record_candidate()["evidence"]
    assert attempts(research, "a/default/1") == ["incomplete", "infrastructure_error", "completed"]
    assert attempts(research, "b/default/1") == ["infrastructure_error", "completed"]
    assert evidence["task_completed"] is True and evidence["score"] == pytest.approx(2 / 3)
    research.evaluation_artifacts("candidate-0001")


def test_an_interrupted_retry_is_finished_on_resume(tmp_path):
    research, _ = make(tmp_path, {("a", 1): ["unfinished", "stop"]}, retries=1)
    with pytest.raises(KeyboardInterrupt):
        research.record_candidate()
    research.close()
    resumed, evaluator = make(tmp_path, {}, retries=1)
    assert resumed.record_candidate("candidate-0001")["evidence"]["task_completed"] is True
    assert evaluator.calls == [("a", 1)]
    assert attempts(resumed, "a/default/1") == ["incomplete", "interrupted", "completed"]


def test_a_retry_that_the_budget_cannot_cover_is_not_started(tmp_path):
    research, evaluator = make(tmp_path, {("a", 1): ["raise"]}, retries=5, evaluations=3)
    evidence = research.record_candidate()["evidence"]
    assert len(evaluator.calls) == 3
    assert evidence["evaluation"] == "incomplete" and evidence["error"] == "infrastructure_error"


def test_an_evaluators_own_budget_also_stops_retries(tmp_path):
    research, evaluator = make(tmp_path, {("a", 1): ["raise"]}, retries=5)

    def reserve(count):
        if len(evaluator.calls) + count > 3:
            raise ValueError("spent")

    evaluator.reserve_evaluations = reserve
    assert research.record_candidate()["evidence"]["error"] == "infrastructure_error"
    assert len(evaluator.calls) == 3


def test_retries_are_off_by_default_and_a_zero_is_not_a_failure(tmp_path):
    research, evaluator = make(tmp_path, {("a", 1): ["unfinished"], ("b", 1): [0.0]}, retries=0)
    research.record_candidate()
    assert len(evaluator.calls) == 3 and ari.Limits().evaluation_retries == 0
    assert RunSettings.parse({"reviewer": False, "limits": {"retries": 2}}).limits.evaluation_retries == 2
    for value in (-1, True, 1.5):
        with pytest.raises(ValueError, match="retries"):
            ari.Limits(evaluation_retries=value)


@pytest.mark.parametrize("retries, status", [(1, "failed"), (0, "completed")])
def test_a_run_stops_when_the_baseline_stays_unfinished_after_its_retries(tmp_path, monkeypatch, retries, status):
    pytest.importorskip("harbor")
    from test_researcher_inputs import AGENT, IMAGE, TASK, fixture_agent

    from autoresearch_infrastructure import launch

    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("0")
    (directory / "task.py").write_text(TASK.replace("EXTRA", "").replace(
        '.read_text()))})', '.read_text()))}, completed=(candidate / "value.json").read_text() != "0")'))
    (directory / "run.toml").write_text(
        f"reviewer = false\n[limits]\ncandidates = 2\nevaluations = 6\nretries = {retries}\n[researcher]\n{AGENT}")
    seen = fixture_agent(monkeypatch)
    opened = launch.open_run(directory, directory / "run.toml", tmp_path / "run", IMAGE)
    with opened.research:
        summary = launch.run_researchers(opened)
    assert summary["status"] == status and len(seen) == (0 if retries else 1)
    if retries:
        assert "did not finish within its retries" in summary["error"]
        assert summary["budget"]["evaluations"]["used"] == 2
    assert json.loads((tmp_path / "run/plan.json").read_text())["settings"]["limits"]["evaluation_retries"] == retries
