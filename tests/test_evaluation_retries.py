"""Retries of evaluations that a task calls retryable, final or uncertain. No model calls."""

import json
import multiprocessing

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import cli, launch
from autoresearch_infrastructure.ledger import StartLedger
from autoresearch_infrastructure.viewer import build_index

SCORE = ari.Metric("score")


class Flaky(RuntimeError):
    pass


def valid(candidate, context):
    return ari.Validity()


class Evaluator:
    """Plays one outcome for each attempt at a case, then scores 1. ``hang`` waits to be killed."""

    identity = {"fixture": "retries"}

    def __init__(self, outcomes=None, entered=None):
        self.outcomes, self.entered, self.calls = outcomes or {}, entered, []

    def __call__(self, candidate, context):
        self.calls.append((context.task, context.repeat, context.attempt))
        (context.artifacts / "log.txt").write_text(f"attempt {context.attempt}")
        planned = self.outcomes.get(context.task, [])
        outcome = planned[context.attempt - 1] if context.attempt <= len(planned) else 1
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "hang":
            self.entered.set()
            multiprocessing.Event().wait(30)
        if outcome == "unfinished":
            return ari.Evaluation({SCORE: 0}, completed=False, metadata={"reason": "rate limit"})
        return ari.Evaluation({SCORE: outcome})


class Hook:
    """Answers from a list, then keeps giving the last answer. Remembers what it was asked."""

    identity = {"fixture": "hook"}

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, attempt):
        self.asked.append(attempt)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def make(tmp_path, evaluator, retry, *, attempts=3, tasks=("a",), output="run", **options):
    limits = {"evaluation_attempts": attempts, **options.pop("limits", {})}
    seed = tmp_path / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "value").write_text("1")
    return ari.Research(tmp_path / output, seed=seed, objective=SCORE, evaluator=evaluator, validity=valid,
                        evaluation_config={}, tasks=tasks, limits=ari.Limits(**limits), retry=retry, **options)


def attempts(research, task="a", candidate="candidate-0001"):
    return research.evidence(candidate)["cells"][f"{task}/default/1"]["trial_starts"]


def test_a_retryable_failure_is_tried_again_as_its_own_counted_attempt(tmp_path):
    evaluator, hook = Evaluator({"a": [Flaky("socket closed"), "unfinished", 0.5]}), Hook("retry")
    with make(tmp_path, evaluator, hook, tasks=("a", "b")) as research:
        result = research.record_candidate()
        assert research.measured("candidate-0001") and result["evidence"]["score"] == 0.75
        # Only the failed case ran again.
        assert evaluator.calls == [("a", 1, 1), ("b", 1, 1), ("a", 1, 2), ("a", 1, 3)]
        first, second, third = attempts(research)
        assert [a["status"] for a in (first, second, third)] == ["infrastructure_error", "incomplete", "completed"]
        assert first["decision"] == second["decision"] == "retry" and "decision" not in third
        assert research.budget_summary()["evaluations"]["used"] == 4
        assert [(a.outcome, a.error, a.message, a.metadata, a.number) for a in hook.asked] == [
            ("error", "Flaky", "socket closed", {}, 1), ("not_completed", None, None, {"reason": "rate limit"}, 2)]
        for number, asked in enumerate(hook.asked, 1):
            assert (asked.artifacts / "log.txt").read_text() == f"attempt {number}"
            assert asked.private_artifacts.is_dir()
        assert [a.attempt for a in research.evaluation_artifacts("candidate-0001") if a.task_id == "a"] == [3]
        # Researchers see that a try failed, not the task's own error text.
        assert "socket closed" not in (research.root / "history/index.json").read_text()


def test_a_finished_zero_is_final_and_the_hook_is_never_asked(tmp_path):
    evaluator, hook = Evaluator({"a": [0]}), Hook("retry")
    with make(tmp_path, evaluator, hook) as research:
        assert research.record_candidate()["evidence"]["score"] == 0
        assert research.selected == "candidate-0001"
        research.record_candidate("candidate-0001")
    assert hook.asked == [] and evaluator.calls == [("a", 1, 1)]


def test_a_final_unfinished_measurement_is_recorded_as_without_a_hook(tmp_path):
    summaries = []
    for name, hook in (("plain", None), ("hooked", Hook("final"))):
        with make(tmp_path, Evaluator({"a": ["unfinished"]}), hook, attempts=1, output=name) as research:
            evidence = research.record_candidate()["evidence"]
            summaries.append({key: evidence[key] for key in ("evaluation", "metrics", "task_completed", "feasible")})
            assert attempts(research)[0]["status"] == "completed" and research.selected is None
    assert summaries[0] == summaries[1]


def test_the_attempt_limit_and_a_final_error_hold_across_a_resume(tmp_path):
    failures = [Flaky("down")] * 9
    for name, answer, used, error in (("limit", "retry", 2, "evaluation_attempts_used"),
                                      ("final", "final", 1, "infrastructure_error")):
        evaluator, hook = Evaluator({"a": failures}), Hook(answer)
        with make(tmp_path, evaluator, hook, attempts=2, output=name) as research:
            evidence = research.record_candidate()["evidence"]
            assert (evidence["evaluation"], evidence["error"]) == ("incomplete", error)
        with make(tmp_path, evaluator, hook, attempts=2, output=name) as research:
            assert research.record_candidate("candidate-0001")["evidence"]["error"] == error
        assert len(evaluator.calls) == len(hook.asked) == used


def test_an_extension_with_a_larger_limit_goes_on(tmp_path):
    evaluator, hook = Evaluator({"a": [Flaky("down")] * 2}), Hook("retry")
    with make(tmp_path, evaluator, hook, attempts=2) as research:
        research.record_candidate()
    with make(tmp_path, evaluator, hook, attempts=3, output="more", extends=tmp_path / "run") as research:
        research.record_candidate("candidate-0001")
        assert research.measured("candidate-0001") and len(attempts(research)) == 3


def test_a_pause_starts_nothing_until_the_task_or_a_person_settles_it(tmp_path):
    evaluator, hook = Evaluator({"a": [Flaky("launch timed out")], "b": [Flaky("rate limit")]}), Hook("pause", "retry")
    with make(tmp_path, evaluator, hook, tasks=("a", "b")) as research:
        assert research.record_candidate()["evidence"]["error"] == "evaluation_paused"
        assert len(evaluator.calls) == 2  # case b is retryable, but nothing more is spent on this candidate
        [paused] = research.paused_evaluations()
        assert paused["evaluation"] == "candidate-0001/a/default/1" and paused["message"] == "launch timed out"
    hook.answers = ["pause"]
    with make(tmp_path, evaluator, hook, tasks=("a", "b")) as research:
        research.record_candidate("candidate-0001")
        assert len(evaluator.calls) == 2 and hook.asked[-1] == hook.asked[0]  # the same facts after a resume
        with pytest.raises(ValueError, match="Not paused: candidate-0001/b"):
            research.resolve_paused("retry", ["candidate-0001/b/default/1"])
        research.resolve_paused("retry")
        assert research.paused_evaluations() == [] and len(evaluator.calls) == 2
    asked = len(hook.asked)
    with make(tmp_path, evaluator, hook, tasks=("a", "b")) as research:
        research.record_candidate("candidate-0001")
        assert research.measured("candidate-0001") and len(hook.asked) == asked
        assert attempts(research)[0]["decided_by"] == "person"


def test_the_task_can_settle_its_own_pause_when_asked_again(tmp_path):
    evaluator, hook = Evaluator({"a": [Flaky("unknown")]}), Hook("pause", "retry")
    with make(tmp_path, evaluator, hook) as research:
        research.record_candidate()
        research.record_candidate("candidate-0001")
        assert research.measured("candidate-0001")


def test_a_person_may_allow_an_attempt_past_the_limit_or_end_it(tmp_path):
    for decision, measured in (("retry", True), ("final", False)):
        with make(tmp_path, Evaluator({"a": [Flaky("unknown")]}), Hook("pause"), attempts=1,
                  output=decision) as research:
            research.record_candidate()
            research.resolve_paused(decision)
            research.record_candidate("candidate-0001")
            assert research.measured("candidate-0001") is measured
            assert len(attempts(research)) == (2 if measured else 1)


@pytest.mark.parametrize("answer", [ValueError("no such job"), "again", None])
def test_a_hook_that_cannot_decide_pauses(tmp_path, answer):
    evaluator = Evaluator({"a": [Flaky("unknown")]})
    with make(tmp_path, evaluator, Hook(answer)) as research:
        research.record_candidate()
        assert "retry function" in research.paused_evaluations()[0]["message"]
    assert len(evaluator.calls) == 1


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="requires process-loss fixture")
@pytest.mark.parametrize("answer, calls", [("pause", 0), ("retry", 1)])
def test_a_killed_controller_leaves_the_decision_to_the_task(tmp_path, answer, calls):
    context = multiprocessing.get_context("fork")
    entered = context.Event()

    def run():
        with make(tmp_path, Evaluator({"a": ["hang"]}, entered), Hook("retry"), attempts=1) as research:
            research.record_candidate()

    process = context.Process(target=run)
    process.start()
    try:
        assert entered.wait(10)
    finally:
        process.kill()
        process.join(10)
    evaluator, hook = Evaluator({"a": ["hang"]}), Hook(answer)
    with make(tmp_path, evaluator, hook, attempts=1) as research:
        research.record_candidate("candidate-0001")
        assert [a.outcome for a in hook.asked] == ["interrupted"] and len(evaluator.calls) == calls
        # An interrupted attempt does not use up the limit.
        assert research.measured("candidate-0001") is (answer == "retry")


def test_an_unfinished_result_saved_just_before_a_crash_is_still_put_to_the_task(tmp_path):
    evaluator, hook = Evaluator({"a": ["unfinished"]}), Hook("retry")
    with make(tmp_path, evaluator, hook) as research:
        saved = research._settle
        research._settle = lambda *args: "crashed" if evaluator.calls else saved(*args)
        research.record_candidate()
        start = attempts(research)[0]  # as saved while the attempt was still running
        start.pop("result")
        start["status"] = "running"
        research._save_state()
    with make(tmp_path, evaluator, hook) as research:
        assert attempts(research)[0]["status"] == "incomplete"
        research.record_candidate("candidate-0001")
        assert research.measured("candidate-0001") and hook.asked[0].outcome == "not_completed"


def test_retries_stay_within_the_evaluation_limit_and_the_evaluators_own(tmp_path):
    class Charged(Evaluator):
        ledger = StartLedger(tmp_path / "starts.json", limits={"solver_trial": 1}, identity={})

        def reserve_evaluations(self, count):
            self.ledger.require_capacity({"solver_trial": count})

        def __call__(self, candidate, context):
            self.ledger.finish(self.ledger.start("solver_trial", context.task), status="completed")
            return super().__call__(candidate, context)

    for kind, limits, error in ((Evaluator, {"max_evaluations": 1}, "global_solver_trial_start_limit"),
                                (Charged, {}, "evaluator_start_limit")):
        evaluator = kind({"a": [Flaky("down")]})
        with make(tmp_path, evaluator, Hook("retry"), limits=limits, output=kind.__name__) as research:
            assert research.record_candidate()["evidence"]["error"] == error
        assert len(evaluator.calls) == 1


def test_the_setting_needs_a_hook_and_the_hook_is_part_of_the_setup(tmp_path):
    with pytest.raises(ValueError, match="evaluation_attempts above 1 needs the task's retry function"):
        make(tmp_path, Evaluator(), None)
    with pytest.raises(ValueError, match="positive integers"):
        ari.Limits(evaluation_attempts=0)
    make(tmp_path, Evaluator(), Hook("retry"), attempts=1).close()
    with pytest.raises(ValueError, match="setup changed"):
        make(tmp_path, Evaluator(), None, attempts=1)


TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

HERE = Path(__file__).parent
QUALITY = ari.Metric("quality")


def evaluate(candidate, context):
    value = json.loads((candidate / "value.json").read_text())
    with (HERE / "calls.log").open("a") as log:
        log.write(f"{value}\\n")
    if value == FAILS_AT and context.attempt == 1:
        raise TimeoutError("launch not confirmed")
    return ari.Evaluation({QUALITY: value})


def retry(attempt):
    return "retry" if (HERE / "confirmed").exists() else "pause"


def task(run):
    return ari.Task(seed=HERE / "seed", objective=QUALITY, evaluator=evaluate, retry=retry,
                    instructions=ari.Instructions(objective="Raise value.json.", rules=["Hold one number."]))
'''


@pytest.fixture
def example(tmp_path, monkeypatch):
    pytest.importorskip("harbor")
    image = "sha256:" + "a" * 64
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("0")
    (directory / "run.toml").write_text("reviewer = false\n[limits]\ncandidates = 3\nevaluation_attempts = 2\n"
                                        '[researcher]\nname = "codex"\nmodel_name = "openai/fixture"\n')

    class FixtureAgent:
        def __init__(self, **_):
            pass

        def run(self, prompt, *, workspace, recorder, **_):
            value = json.loads((workspace / "candidate/value.json").read_text()) + 1
            (workspace / "candidate/value.json").write_text(json.dumps(value))
            recorder.dispatch_record_candidate("research", {
                "candidate": "workspace", "proposal": {"hypothesis": "Higher", "mechanism": "New value"}})

    monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)

    def command(name, *more):
        return cli.main([name, str(directory), "--output", str(tmp_path / "run"), "--image", image, *more])

    def use(fails_at):
        (directory / "task.py").write_text(TASK.replace("FAILS_AT", str(fails_at)))

    command.directory, command.output, command.use = directory, tmp_path / "run", use
    command.calls = lambda: (directory / "calls.log").read_text().split()
    return command


@pytest.mark.parametrize("fails_at, before", [(0, ["0"]), (1, ["0", "1"])])
def test_ari_run_pauses_and_goes_on_after_resolve(example, capsys, fails_at, before):
    example.use(fails_at)
    assert example("run") == 1
    printed = capsys.readouterr().out
    assert "Status: paused (1 evaluation paused" in printed and "TimeoutError: launch not confirmed" in printed
    assert example("run") == 1 and example.calls() == before  # asking again starts nothing, researchers included
    assert example("resolve", "--as", "retry") == 0 and example.calls() == before
    assert example("run") == 0
    summary = json.loads((example.output / "summary.json").read_text())
    assert summary["status"] == "completed" and summary["selected"] == "candidate-0003"
    assert [row["evaluation"] for row in summary["candidates"]] == ["completed"] * 3
    assert example.calls() == sorted(["0", "1", "2", str(fails_at)])
    assert example("resolve", "--as", "retry") == 2  # nothing is paused


def test_ari_run_goes_on_when_the_task_confirms(example):
    example.use(1)
    assert example("run") == 1
    (example.directory / "confirmed").touch()
    assert example("run") == 0 and example.calls() == ["0", "1", "1", "2"]


def test_ari_record_pauses_and_the_viewer_keeps_each_attempt(example, capsys):
    example.use(0)
    assert example("record") == 1 and "Status: paused" in capsys.readouterr().out
    index = build_index(example.output / "research")
    [cell] = index["sessions"][0]["candidates"][0]["evidence"][0]["cells"]
    [attempt] = cell["trial_starts"]
    assert (attempt["decision"], attempt["decided_by"], attempt["message"]) == (
        "pause", "task", "launch not confirmed")
    assert example("resolve", "--as", "retry", "--evaluation", "candidate-0001/default/default/1") == 0
    assert example("record") == 0


def test_a_task_without_a_hook_refuses_the_setting(example):
    example.use(0)
    text = (example.directory / "task.py").read_text().replace(", retry=retry", "")
    (example.directory / "task.py").write_text(text)
    assert example("check") == 2
    assert launch.RunSettings.parse({"reviewer": False}).limits.evaluation_attempts == 1
