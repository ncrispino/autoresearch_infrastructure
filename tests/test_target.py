"""Fixture evidence: stopping at a joint metric target. No model calls."""

import json
from types import SimpleNamespace

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import launch

pytest.importorskip("harbor")

IMAGE = "sha256:" + "a" * 64
AGENT = 'name = "codex"\nmodel_name = "openai/fixture"\n'
# value.json holds the metrics themselves. "partial" fails the second repeat, "unfinished" does not complete.
TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

MISSES, GAIN, DROP = ari.Metric("misses", "min"), ari.Metric("gain", maximum=1), ari.Metric("drop")
COMPLETE = ari.Metric("completeness")


def validity(candidate, context):
    value = json.loads((candidate / "value.json").read_text())
    return ari.Validity("invalid", ("Marked invalid",)) if value.get("invalid") else ari.Validity()


def evaluate(candidate, context):
    value = json.loads((candidate / "value.json").read_text())
    if value.get("partial") and context.repeat == 2:
        raise RuntimeError("fixture failure")
    return ari.Evaluation({MISSES: value["misses"], GAIN: value["gain"], DROP: value["drop"], COMPLETE: 1},
                          completed=not value.get("unfinished"))


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", evaluator=evaluate, validity=validity,
        objective=ari.Objective(MISSES, tie_breakers=(GAIN, COMPLETE), metrics=(MISSES, GAIN, DROP, COMPLETE),
                                target={MISSES: 0, GAIN: 0.75, DROP: 0.75}),
        instructions=ari.Instructions(objective="Miss nothing.", rules=["One file."]),
    )
'''


def value(misses, gain, drop, **extra):
    return {"misses": misses, "gain": gain, "drop": drop, **extra}


@pytest.fixture
def search(tmp_path, monkeypatch):
    """Run a search whose researchers submit the given values, and return its summary."""
    directory, prompts = tmp_path / "task", []
    (directory / "seed").mkdir(parents=True)
    (directory / "task.py").write_text(TASK)

    def run(seed, *submitted, repeats=1, task=TASK, resume=False):
        (directory / "seed/value.json").write_text(json.dumps(seed))
        (directory / "task.py").write_text(task)
        (directory / "run.toml").write_text(
            f"reviewer = false\n[limits]\ncandidates = 5\nrepeats = {repeats}\n[researcher]\n{AGENT}")
        queue = list(submitted)

        class FixtureAgent:
            def __init__(self, **_):
                pass

            def run(self, prompt, *, workspace, recorder, **_):
                prompts.append(prompt)
                (workspace / "candidate/value.json").write_text(json.dumps(queue.pop(0)))
                recorder.dispatch_record_candidate("research", {
                    "candidate": "workspace", "proposal": {"hypothesis": "h", "mechanism": "m"}})

        monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)
        opened = launch.open_run(directory, directory / "run.toml", tmp_path / "run", IMAGE)
        with opened.research:
            return launch.run_researchers(opened)

    return SimpleNamespace(run=run, prompts=prompts, output=tmp_path / "run")


def test_only_one_candidate_that_meets_every_target_stops_the_search(search):
    seed = value(3, 0, 0)
    # Zero misses alone, and the best values spread over two candidates, keep the search going.
    summary = search.run(seed, value(0, 0, 1), value(1, 0.9, 0.9), value(0, 0.75, 0.75))
    assert summary["stopped"] == "target met by candidate-0004: misses 0, gain 0.75, drop 0.75"
    assert summary["target_met"] == {"candidate_id": "candidate-0004",
                                     "metrics": {"misses": 0, "gain": 0.75, "drop": 0.75}}
    assert summary["selected"] == "candidate-0004" and summary["starts"] == {"researcher": 3}
    assert ("- Target: `misses` at most 0, `gain` at least 0.75, `drop` at least 0.75. The search stops once one "
            "valid, fully measured candidate meets all of them.") in search.prompts[0]
    contract = json.loads((search.output / "research/contract.json").read_text())
    assert contract["objective"]["target"] == {"misses": 0, "gain": 0.75, "drop": 0.75}

    again = search.run(seed)  # resuming a satisfied run starts no researcher
    assert again["stopped"] == summary["stopped"] and again["starts"] == {"researcher": 3} and again["proposals"] == []
    with pytest.raises(ValueError, match="changed"):
        search.run(seed, task=TASK.replace("GAIN: 0.75", "GAIN: 0.5"))


def test_a_baseline_that_meets_the_target_starts_no_researcher(search):
    summary = search.run(value(0, 1, 1))
    assert summary["stopped"].startswith("target met by candidate-0001") and summary["starts"] == {"researcher": 0}


@pytest.mark.parametrize("ineligible", [
    {"invalid": True}, {"partial": True}, {"unfinished": True}, {"gain": 1.5},  # 1.5 is over the metric's bound
])
def test_a_candidate_that_cannot_be_selected_cannot_meet_the_target(search, ineligible):
    summary = search.run(value(3, 0, 0), {**value(0, 1, 1), **ineligible}, value(0, 0.8, 0.8), repeats=2)
    assert summary["stopped"].startswith("target met by candidate-0003") and summary["starts"] == {"researcher": 2}


def test_the_stop_says_when_another_candidate_ranks_higher(search):
    summary = search.run(value(3, 0, 0), value(0, 0.9, 0.1), value(0, 0.8, 0.8))
    assert summary["selected"] == "candidate-0002" and summary["target_met"]["candidate_id"] == "candidate-0003"
    assert summary["stopped"].endswith("; candidate-0002 ranks higher and stays selected")


def test_without_a_target_the_search_runs_to_its_limits(search):
    task = TASK.replace("target={MISSES: 0, GAIN: 0.75, DROP: 0.75}", "")
    summary = search.run(value(3, 0, 0), *(value(0, 0.9 + i / 100, 1) for i in range(4)), task=task)
    assert summary["stopped"] == "candidate limit reached" and "target_met" not in summary
    assert "Target:" not in search.prompts[0]


def test_targets_are_checked_when_declared(tmp_path):
    quality, cost = ari.Metric("quality", maximum=1), ari.Metric("cost", "min", minimum=2)
    objective = ari.Objective(quality, target={cost: 3})
    assert objective.named_metrics == (quality, cost) and objective.referenced_metrics == (quality,)
    assert objective.meets_target({"quality": 0, "cost": 3}) and not objective.meets_target({"quality": 1, "cost": 4})
    assert "target" not in ari.Objective(quality).identity()
    for target, message in (({}, "one or more"), ({"quality": 1}, "one or more"), (3, "maps Metric"),
                            ({quality: True}, "finite number"), ({quality: float("nan")}, "finite number"),
                            ({quality: 1.1}, "outside its bounds"), ({cost: 1}, "outside its bounds")):
        with pytest.raises(ValueError, match=message):
            ari.Objective(quality, target=target)
    with pytest.raises(ValueError, match="its target must use declared"):
        ari.Research(tmp_path / "run", seed=tmp_path, objective=objective, metrics=(quality,),
                     evaluator=lambda candidate, context: None, validity=lambda candidate, context: None,
                     evaluation_config={})
