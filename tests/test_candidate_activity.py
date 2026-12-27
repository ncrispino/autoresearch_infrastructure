"""The results page tells a candidate the run is working on from one that was rejected or left unfinished."""

import json

import pytest

from autoresearch_infrastructure import launch
from autoresearch_infrastructure.viewer import build_index

pytest.importorskip("harbor")

TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

REWARD = ari.Metric("reward")
SEEN = []


def look(moment):
    for watch in SEEN:
        watch(moment)


def validity(candidate, context):
    look("checking")
    value = json.loads((candidate / "value.json").read_text())
    return ari.Validity("invalid", ("Too large",)) if value > 9 else ari.Validity()


def evaluate(candidate, context):
    look("evaluating")
    return ari.Evaluation({REWARD: json.loads((candidate / "value.json").read_text())})


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", evaluator=evaluate, validity=validity,
        objective=ari.Objective(REWARD), instructions=ari.Instructions(objective="Raise the reward.", rules=["Small."]),
    )
'''


@pytest.fixture
def opened(tmp_path):
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "task.py").write_text(TASK)
    (directory / "seed/value.json").write_text("1")
    (directory / "run.toml").write_text("reviewer = false\n[limits]\ncandidates = 4\n")
    return launch.open_run(directory, directory / "run.toml", tmp_path / "run", None)


def page(run):
    candidates = build_index(run.research.output)["sessions"][0]["candidates"]
    return {candidate["id"]: candidate["activity"] for candidate in candidates}


def record(run, value):
    (run.research.workspace / "value.json").write_text(json.dumps(value))
    return run.research.record_candidate(total_repeats=1, proposal={"hypothesis": "h"})


def test_a_candidate_is_active_only_while_the_run_works_on_it(opened):
    seen = []
    watchers = opened.research.evaluator.function.__globals__["SEEN"]
    watchers.append(lambda moment: seen.append((moment, page(opened))))
    with opened.research:
        record(opened, 1)
        assert seen == [("checking", {"candidate-0001": "checking"}), ("evaluating", {"candidate-0001": "evaluating"})]
        seen.clear()
        record(opened, 10)
        assert seen == [("checking", {"candidate-0001": None, "candidate-0002": "checking"})]
        # A rejected candidate is settled, although its evaluation never starts.
        assert page(opened) == {"candidate-0001": None, "candidate-0002": None}


@pytest.mark.parametrize("moment", ["checking", "evaluating"])
def test_a_stopped_run_leaves_no_candidate_in_progress(opened, moment):
    class Killed(BaseException):
        pass

    def stop(now):
        if now == moment:
            raise Killed

    opened.research.evaluator.function.__globals__["SEEN"].append(stop)
    with opened.research:
        with pytest.raises(Killed):
            record(opened, 1)
        assert page(opened) == {"candidate-0001": moment}
    assert page(opened) == {"candidate-0001": None}


def test_an_older_unfinished_candidate_is_not_in_progress(opened):
    with opened.research:
        record(opened, 1)
        record(opened, 2)
        state = opened.research.state["sessions"]["research"]["candidates"]
        next(iter(state["candidate-0001"]["evidence"].values()))["evaluation"] = "running"
        opened.research._save_state()
        assert page(opened) == {"candidate-0001": None, "candidate-0002": None}
