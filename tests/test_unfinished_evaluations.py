"""An evaluation returned with ``completed=False`` holds placeholders, so no view shows a score made from them."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import cli, launch
from autoresearch_infrastructure.lifecycle import unfinished_reasons, unfinished_text
from autoresearch_infrastructure.probes import _result
from autoresearch_infrastructure.research import DuplicateCandidateError
from autoresearch_infrastructure.viewer import build_index

pytest.importorskip("harbor")

IMAGE = "sha256:" + "a" * 64
# value.json maps "case/repeat" to what that evaluation returns; the rest score 1. null does not finish.
TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

REWARD, COST = ari.Metric("reward"), ari.Metric("cost", maximum=5)


def evaluate(candidate, context):
    value = json.loads((candidate / "value.json").read_text())
    reward = value.get(f"{context.task}/{context.repeat}", 1)
    if reward is None:
        return ari.Evaluation({REWARD: 0, COST: 99}, completed=False)  # placeholders, one over the bound
    if reward == "error":
        raise RuntimeError("fixture failure")
    return ari.Evaluation({REWARD: reward, COST: 1})


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", evaluator=evaluate, validity=lambda candidate, context: ari.Validity(),
        cases=("a", "b", "c"), objective=ari.Objective(REWARD, metrics=(REWARD, COST)),
        instructions=ari.Instructions(objective="Raise the reward.", rules=["One file."]),
    )
'''


@pytest.fixture
def search(tmp_path):
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "task.py").write_text(TASK)

    def run(seed, *submitted, settings="", limits="", action=launch.run_researchers):
        (directory / "seed/value.json").write_text(json.dumps(seed))
        (directory / "run.toml").write_text(
            f"reviewer = false\n{settings}\n[limits]\ncandidates = {len(submitted) + 1}\nrepeats = 3\n{limits}\n"
            '[researcher]\nname = "codex"\nmodel_name = "openai/fixture"\n')
        queue = list(submitted)

        class Agent:
            def run(self, prompt, *, workspace, recorder, **_):
                (workspace / "candidate/value.json").write_text(json.dumps(queue.pop(0)))
                recorder.dispatch_record_candidate("research", {
                    "candidate": "workspace", "proposal": {"hypothesis": "h", "mechanism": "m"}})

        opened = launch.open_run(directory, directory / "run.toml", tmp_path / "run", IMAGE)
        with opened.research:
            return action(opened, agent=Agent()) if action is launch.run_researchers else action(opened)

    def page():
        candidates = build_index(tmp_path / "run/research")["sessions"][0]["candidates"]
        return [candidate["evidence"][0] for candidate in candidates]

    return SimpleNamespace(run=run, page=page, state=tmp_path / "run/research/state.json", directory=directory)


UNFINISHED = {"a/1": None}


def test_an_unfinished_baseline_has_no_score_and_stops_the_run(search, capsys):
    summary = search.run(UNFINISHED, {"b/1": 1})
    row, = summary["candidates"]
    assert (row["evaluation"], row["metrics"], row["score"]) == ("incomplete", None, None)
    assert row["evaluations"] == {"finished": 8, "scheduled": 9}
    assert summary["status"] == "failed" and summary["starts"] == {"researcher": 0}
    assert "Only 8 of the baseline's 9 evaluations finished" in summary["error"]
    assert "retry function" in summary["error"] and "baseline = false" in summary["error"]
    cli._print(summary)
    assert "8 of 9 evaluations finished, so no score" in capsys.readouterr().out

    shown, = search.page()
    assert (shown["evaluation"], shown["metrics"], shown["score"]) == ("incomplete", {}, None)
    assert (shown["finished_evaluations"], shown["scheduled_evaluations"]) == (8, 9)
    assert shown["constraint_failures"] == []  # a placeholder over the bound breaks no limit


def test_a_later_unfinished_candidate_is_marked_and_the_run_goes_on(search):
    summary = search.run({"a/1": 0}, UNFINISHED, {"b/2": 1})
    baseline, unfinished, last = summary["candidates"]
    assert summary["status"] == "completed" and summary["selected"] == last["candidate_id"]
    assert baseline["score"] == pytest.approx(8 / 9) and last["score"] == 1
    assert "evaluations" not in baseline and unfinished["evaluations"] == {"finished": 8, "scheduled": 9}
    assert unfinished["score"] is None and last["parent_id"] == baseline["candidate_id"]


def test_a_finished_zero_is_still_a_measured_zero(search):
    zero = {f"{case}/{repeat}": 0 for case in "abc" for repeat in (1, 2, 3)}
    row, = search.run(zero)["candidates"]
    assert (row["evaluation"], row["score"], row["metrics"]) == ("completed", 0, {"reward": 0, "cost": 1})
    assert search.page()[0]["score"] == 0


def test_an_evaluation_that_failed_after_complete_repeats_shows_no_partial_average(search):
    summary = search.run({"c/3": "error"})
    row, = summary["candidates"]
    assert (row["evaluation"], row["metrics"], row["score"]) == ("incomplete", None, None)
    assert row["evaluations"] == {"finished": 8, "scheduled": 9, "unfinished": "1 failed"}
    assert search.page()[0]["metrics"] == {} and search.page()[0]["finished_evaluations"] == 8


def test_recording_an_unfinished_candidate_is_not_measured_and_runs_nothing_again(search):
    summary = search.run(UNFINISHED, {}, action=launch.record_workspace)
    assert summary["status"] == "not_measured" and summary["budget"]["evaluations"]["used"] == 9
    with pytest.raises(DuplicateCandidateError, match="candidate-0001"):  # identical files, and nothing left to finish
        search.run(UNFINISHED, {}, action=launch.record_workspace)


def test_the_page_hides_the_average_that_an_earlier_version_saved(search):
    search.run(UNFINISHED)
    state = json.loads(search.state.read_text())
    evidence, = state["sessions"]["research"]["candidates"]["candidate-0001"]["evidence"].values()
    evidence.update(metrics={"reward": 8 / 9, "cost": 11.9}, score=8 / 9)
    search.state.write_text(json.dumps(state))
    shown, = search.page()
    assert (shown["evaluation"], shown["metrics"], shown["score"]) == ("incomplete", {}, None)


def test_a_probe_that_did_not_finish_shows_no_metrics():
    shown, _, _ = _result(ari.Evaluation({ari.Metric("rough"): 0}, completed=False), Path("."))
    assert shown == {"completed": False, "metrics": None}


def test_each_reason_for_an_unfinished_evaluation_is_told_apart():
    def cell(*starts, status="missing", **more):
        return {"task_id": "a", "condition": "default", "repeat": 1, "status": status, "trial_starts": list(starts), **more}

    def start(decision=None, by="task", status="infrastructure_error"):
        return {"status": status, **({"decision": decision, "decided_by": by} if decision else {})}

    retry, kept = start("retry"), {"completed": False}
    for error, unfinished, reason, text in (
        ("evaluation_attempts_used", cell(retry, retry, retry), "attempts_used", "1 failed after 3 attempts"),
        ("evaluation_attempts_used", cell(retry), "attempts_used", "1 failed after 1 attempt"),
        ("evaluation_paused", cell(retry, start("pause")), "paused", "1 paused for your decision"),
        ("evaluation_paused", cell(retry), "waiting", "1 waiting to be retried"),
        ("evaluation_resolved", cell(start("retry", "person")), "waiting", "1 waiting to be retried"),
        ("infrastructure_error", cell(retry, start("final")), "final", "1 failed and not retried"),
        (None, cell(start("final", status="completed"), status="completed", result=kept), "final",
         "1 failed and not retried"),
        ("evaluator_start_limit", cell(retry), "no_budget", "1 failed with no evaluations left to retry"),
        ("global_solver_trial_start_limit", cell(retry), "no_budget", "1 failed with no evaluations left to retry"),
        ("interrupted", cell(start(status="interrupted")), "interrupted", "1 interrupted"),
        ("infrastructure_error", cell(start()), "failed", "1 failed"),
        (None, cell(start(status="completed"), status="completed", result=kept), "not_completed", ""),
    ):
        done = cell(retry, start(status="completed"), status="completed", result={"completed": True})
        evidence = {"error": error, "cells": {"one": unfinished, "done": done}}
        assert unfinished_reasons(evidence) == {"one": reason}, error
        assert unfinished_text(evidence) == text
    # Only the evaluation that reached the limit used up its attempts; the other could still be tried.
    mixed = {"error": "evaluation_attempts_used", "cells": {"one": cell(retry, retry), "two": cell(retry)}}
    assert unfinished_reasons(mixed) == {"one": "attempts_used", "two": "waiting"}


def test_used_up_retries_are_named_in_the_summary_and_on_the_page(search, capsys):
    task = TASK.replace("return ari.Task(", "return ari.Task(retry=lambda attempt: 'retry',")
    (search.directory / "task.py").write_text(task)
    summary = search.run({"a/1": 0}, {"b/2": "error"}, limits="evaluation_attempts = 2")
    row = summary["candidates"][1]
    assert row["evaluations"] == {"finished": 8, "scheduled": 9, "unfinished": "1 failed after 2 attempts"}
    cli._print(summary)
    assert "8 of 9 evaluations finished, so no score; 1 failed after 2 attempts" in capsys.readouterr().out
    shown = search.page()[1]
    assert shown["unfinished_text"] == "1 failed after 2 attempts"
    assert {cell["key"]: cell["reason"] for cell in shown["cells"] if "reason" in cell} == {"b/default/2": "attempts_used"}
