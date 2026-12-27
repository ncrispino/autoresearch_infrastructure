"""Fixture evidence: searches that start from an unscored template. No model calls."""

import json
from types import SimpleNamespace

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import cli, launch
from autoresearch_infrastructure.persistence import write_json
from autoresearch_infrastructure.research import DuplicateCandidateError
from autoresearch_infrastructure.viewer import build_index

pytest.importorskip("harbor")

IMAGE = "sha256:" + "a" * 64
AGENT = 'name = "codex"\nmodel_name = "openai/fixture"\n'
# The template holds null, which the validity function rejects.
TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

ERROR = ari.Metric("error", "min", maximum=50)


def validity(candidate, context):
    value = json.loads((candidate / "value.json").read_text())
    return ari.Validity() if isinstance(value, int) else ari.Validity("invalid", ("Use an integer",))


def evaluate(candidate, context):
    return ari.Evaluation({ERROR: abs(10 - json.loads((candidate / "value.json").read_text()))})


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", objective=ERROR, evaluator=evaluate, validity=validity,
        instructions=ari.Instructions(objective="Write value.json.", rules=["value.json holds one integer."]),
        MEMORY
    )
'''


@pytest.fixture
def example(tmp_path, monkeypatch):
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("null")
    started, reviews = [], []

    def review(**kwargs):
        assignment = json.loads(next(
            path for path, target in kwargs["readonly"].items() if target == "/review/assignment.json").read_text())
        reviews.append(assignment["candidate_hash"])
        write_json(kwargs["workspace"] / "validity/verdict.json", {
            "candidate_hash": assignment["candidate_hash"], "contract_hash": assignment["contract_hash"],
            "verdict": "valid", "reasons": ["Fixture review"],
            "checks": [{"criterion": "rule_1", "status": "pass", "evidence_paths": ["/review/candidate/value.json"]}],
        })
        return SimpleNamespace(agent_result=SimpleNamespace(cost_usd=0.1), exception_info=None)

    monkeypatch.setattr("autoresearch_infrastructure.review.run_filesystem_agent", review)

    def open_run(candidates=3, *, baseline=False, evaluations=None, researcher=True, memory="", output="run", **kwargs):
        (directory / "task.py").write_text(TASK.replace("MEMORY", memory))
        settings = directory / f"{output}.toml"
        settings.write_text(
            ("" if baseline else "baseline = false\n") + ("" if researcher else "reviewer = false\n")
            + f"[limits]\ncandidates = {candidates}\nevaluations = {evaluations or candidates}\n"
            + (f"[researcher]\n{AGENT}" if researcher else ""))
        return launch.open_run(directory, settings, tmp_path / output, IMAGE, **kwargs)

    def search(opened, *sessions):
        """Each session submits its values in turn; None submits the files as they are."""
        queue = list(sessions)

        class FixtureAgent:
            def __init__(self, **_):
                pass

            def run(self, prompt, *, workspace, recorder, readonly, **_):
                file, replies = workspace / "candidate/value.json", []
                started.append(SimpleNamespace(prompt=prompt, files=[], replies=replies))
                for value in queue.pop(0):
                    started[-1].files.append(json.loads(file.read_text()))
                    if value is not None:
                        file.write_text(json.dumps(value))
                    try:
                        replies.append(recorder.dispatch_record_candidate("research", {
                            "candidate": "workspace", "proposal": {"hypothesis": "h", "mechanism": "m"}}))
                    except ValueError as error:
                        replies.append(error)

        monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)
        with opened.research:
            return launch.run_researchers(opened)

    return SimpleNamespace(directory=directory, open=open_run, search=search, started=started, reviews=reviews,
                           output=tmp_path / "run")


def test_a_template_costs_nothing_so_one_candidate_is_one_real_solution(example, capsys):
    opened = example.open(1)
    summary = example.search(opened, [8])
    assert summary["status"] == "completed" and summary["selected"] == "candidate-0001" and summary["improved"]
    assert summary["starts"] == {"researcher": 1, "reviewer": 1, "reviewer_retry": 0} and len(example.reviews) == 1
    assert summary["budget"]["candidates"] == {"limit": 1, "used": 1, "remaining": 0, "including_baseline": False,
                                               "saved": 1, "reviewer_rejections": 0,
                                               "replacements": {"limit": 1, "used": 0, "remaining": 1}}
    assert summary["budget"]["evaluations"]["used"] == 1
    assert summary["template"] == {"id": "seed", "source_hash": opened.research.seed_hash}
    assert summary["candidates"][0]["parent_id"] == "seed"
    prompt = example.started[0].prompt
    assert "You start from the task's template." in prompt and "copied from the task's template." in prompt
    assert "baseline" not in prompt and "candidates/seed" not in prompt and "`seed`" not in prompt
    cli._print(summary)
    assert "Starting files: an unscored template" in capsys.readouterr().out


def test_by_default_the_same_starting_files_stop_the_run(example):
    summary = example.search(example.open(3, baseline=True))
    assert summary["status"] == "failed" and "baseline is not valid" in summary["error"]
    assert example.started == [] and "template" not in summary


def test_researchers_start_from_the_template_until_a_candidate_is_selected(example):
    # Invalid, then over the metric's bound, then selectable: only the last becomes a parent.
    summary = example.search(example.open(4), ["draft"], [90], [7], [9])
    assert [start.files for start in example.started] == [[None], [None], [None], [7]]
    assert [row["parent_id"] for row in summary["candidates"]] == ["seed", "seed", "seed", "candidate-0003"]
    assert summary["selected"] == "candidate-0004"
    assert "If `/history` lists earlier candidates" in example.started[1].prompt
    last = example.started[3].prompt
    assert "This run began from an unmeasured template. Your starting version is `candidate-0003`." in last
    assert "The unchanged baseline" not in last


def test_a_run_without_a_qualifying_candidate_has_no_winner(example):
    summary = example.search(example.open(2), ["draft"], [99])
    assert summary["status"] == "completed" and summary["selected"] is None and summary["improved"] is False


def test_resuming_keeps_the_template_the_parents_and_the_budget(example):
    opened = example.open(3)
    template = opened.research.template
    with opened.research as research:  # one invalid draft, then the controller stops
        (research.workspace / "value.json").write_text('"draft"')
        launch.record_workspace(opened)
    resumed = example.open(3)
    assert resumed.research.template == template
    summary = example.search(resumed, [7], [9])
    assert [start.files for start in example.started] == [[None], [7]]
    assert [row["parent_id"] for row in summary["candidates"]] == ["seed", "seed", "candidate-0002"]
    assert summary["budget"]["candidates"]["used"] == 3 and summary["stopped"] == "candidate limit reached"
    with pytest.raises(ValueError, match="changed"):
        example.open(3, baseline=True)
    (example.output / "research/sessions/research/seed").chmod(0o755)
    seed = example.output / "research/sessions/research/seed/value.json"
    seed.chmod(0o644)
    seed.write_text("1")
    with pytest.raises(ValueError, match="starting files changed"):
        example.open(3)


def test_an_unedited_template_is_refused_and_uses_no_slot(example):
    summary = example.search(example.open(1), [None, 8])
    refusal, recorded = example.started[0].replies
    assert isinstance(refusal, DuplicateCandidateError) and "identical to the starting template" in str(refusal)
    assert recorded["candidate_id"] == "candidate-0001" and summary["budget"]["candidates"]["used"] == 1

    manual = example.open(1, researcher=False, output="manual")
    with manual.research as research:
        with pytest.raises(DuplicateCandidateError, match="starting template"):
            launch.record_workspace(manual)
        assert research.proposals == 0
        (research.workspace / "value.json").write_text("8")
        assert launch.record_workspace(manual)["selected"] == "candidate-0001"
        assert research.candidates["candidate-0001"]["parent_id"] == "seed"


def test_a_continuing_session_is_told_when_it_starts_from_the_template_again(example):
    memory = 'memory=ari.Memory(conversations="all", conversation_mode="continue", log=True),'
    summary = example.search(example.open(3, memory=memory), ["draft", 7, 9])
    session = example.started[0]
    assert session.files == [None, None, 7] and summary["selected"] == "candidate-0003"
    first, second, last = (reply["next"] for reply in session.replies)
    assert first["parent_id"] == "seed" and "the starting template, because no candidate is selected" in first["note"]
    assert second["parent_id"] == "candidate-0002" and "the best candidate so far" in second["note"] and last is None


def test_the_viewer_tells_a_template_from_a_baseline(example):
    opened = example.open(2)
    example.search(opened, [7], [9])
    session = build_index(example.output / "research")["sessions"][0]
    assert session["template"] == opened.research.template
    assert session["candidates"][0]["parent_id"] == "seed" and session["researcher_sessions"][0]["parent_id"] == "seed"


def test_extending_and_reevaluating_keep_the_way_a_run_started(example):
    example.search(example.open(1), [7])
    more = example.search(example.open(2, output="more", extends=example.output), [9])
    assert more["selected"] == "candidate-0002" and more["starts"]["researcher"] == 2 and len(example.reviews) == 2
    with pytest.raises(ValueError, match="evaluation contract changed in baseline"):
        example.open(3, output="other", baseline=True, extends=example.output)

    again = example.search(example.open(1, output="again", reevaluates=example.output))
    assert again["selected"] == "candidate-0001" and again["candidates"][0]["parent_id"] == "seed"
    with pytest.raises(ValueError, match="both to say baseline = false"):
        example.open(3, output="mixed", baseline=True, reevaluates=example.output)


def test_settings_that_need_a_baseline_are_refused_without_one():
    agent = {"name": "codex", "model_name": "openai/fixture"}
    parse = ari.RunSettings.parse
    assert parse({"baseline": False, "researcher": agent}).starts["researcher"] == 60  # half of them for replacements
    assert parse({"researcher": agent}).starts["researcher"] == 57
    assert parse({"researcher": {**agent, "max_attempts": 1}}).starts["researcher"] == 19
    for review in ({"trust_seed": True}, {"rejected_baseline": "continue"}):
        with pytest.raises(ValueError, match="is about the baseline"):
            parse({"baseline": False, "researcher": agent, "review": review})
    with pytest.raises(ValueError, match="true or false"):
        parse({"baseline": "no", "reviewer": False})
