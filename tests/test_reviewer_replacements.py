"""Drafts that a reviewer rejected can be replaced without using up a candidate. Fixture agents, no model calls."""

import json
from types import SimpleNamespace

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import cli, launch, viewer
from autoresearch_infrastructure.search import SubmissionRecorder
from autoresearch_infrastructure.validity import ValidityCheck, ValidityVerdict

IMAGE = "sha256:" + "a" * 64
AGENT = 'name = "codex"\nmodel_name = "openai/fixture"\n'
QUALITY = ari.Metric("quality")
CONTROL = {}  # what the fixture evaluator does; see evaluate()
PROPOSAL = {"candidate": "workspace", "proposal": {"hypothesis": "h", "mechanism": "m"}}


def judge(candidate, context):
    """The file's first word decides: a reviewer's or a function's rejection, a crash, or an accepted candidate."""
    word = (candidate / "a.txt").read_text().split()[0]
    if word == "crash" and not CONTROL.get("recovered"):
        raise RuntimeError("Fixture review failure")
    if word == "check":
        return ari.Validity("invalid", ("Fixture check",))
    verdict = "invalid" if word in ("reject", "crash") else "valid"
    check = ValidityCheck("rule", "fail" if verdict == "invalid" else "pass", ())
    return ValidityVerdict(context.candidate_hash, context.contract_hash, verdict, ("Fixture review",), (check,))


def evaluate(candidate, context):
    word = (candidate / "a.txt").read_text().split()[0]
    if word == "broken":
        raise RuntimeError("Fixture evaluation failure")
    return ari.Evaluation({QUALITY: 1}, completed=word != "unfinished")


@pytest.fixture(autouse=True)
def control():
    CONTROL.clear()


def opened(tmp_path, candidates=2, replacements=1, *, baseline=False, name="run", **options):
    seed = tmp_path / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "a.txt").write_text("seed")
    return ari.Research(
        tmp_path / name, seed=seed, objective=QUALITY, evaluator=evaluate, validity=judge, evaluation_config={},
        baseline=baseline, limits=ari.Limits(max_candidates=candidates, reviewer_replacements=replacements), **options)


def save(research, text, **options):
    (research.workspace / "a.txt").write_text(text)
    return research.record_candidate(**options)


def used(research):
    budget = research.budget_summary()["candidates"]
    return budget["saved"], budget["used"], budget["remaining"], budget["replacements"]["used"]


def test_a_rejected_draft_leaves_its_slot_for_a_replacement(tmp_path):
    with opened(tmp_path) as research:
        assert save(research, "reject 1")["replaced"] is True
        assert used(research) == (1, 0, 2, 1)
        assert "replaced" not in save(research, "good 1") and "replaced" not in save(research, "good 2")
        assert used(research) == (3, 2, 0, 1)
        with pytest.raises(ValueError, match="limit reached"):
            save(research, "good 3")
        # The rejected draft keeps its ID, files and verdict.
        assert (research.candidate_files("candidate-0001") / "a.txt").read_text() == "reject 1"
        assert research.rejected_by_reviewer("candidate-0001")


def test_rejections_beyond_the_allowance_use_slots(tmp_path):
    with opened(tmp_path) as research:
        save(research, "reject 1")
        save(research, "reject 2")
        assert used(research) == (2, 1, 1, 1) and research.candidate_budget()["reviewer_rejections"] == 2
        save(research, "reject 3")  # on the last slot, with no replacement left
        assert used(research) == (3, 2, 0, 1)


def test_a_rejection_on_the_last_slot_can_be_replaced(tmp_path):
    with opened(tmp_path) as research:
        save(research, "good 1")
        save(research, "reject 1")
        assert used(research) == (2, 1, 1, 1)
        save(research, "good 2")
        assert used(research) == (3, 2, 0, 1)


def test_reopening_and_checking_again_never_grant_a_replacement_twice(tmp_path):
    with opened(tmp_path, 3) as research:
        save(research, "reject 1")
        save(research, "crash 1")  # not judged, so it uses a slot
        assert used(research) == (2, 1, 2, 1)
    with opened(tmp_path, 3) as research:
        assert used(research) == (2, 1, 2, 1)
        research.record_candidate("candidate-0001")
        assert used(research) == (2, 1, 2, 1)
        CONTROL["recovered"] = True  # its second review finishes, and rejects it
        research.record_candidate("candidate-0002")
        assert used(research) == (2, 1, 2, 1) and research.candidate_budget()["reviewer_rejections"] == 2


@pytest.mark.parametrize("text", ["check 1", "crash 1", "broken 1", "unfinished 1", "good 1"])
def test_only_a_reviewers_rejection_is_replaced(tmp_path, text):
    with opened(tmp_path) as research:
        assert "replaced" not in save(research, text)
        assert used(research) == (1, 1, 1, 0)


def test_a_measured_rejection_and_the_baseline_use_slots(tmp_path):
    with opened(tmp_path) as research:
        save(research, "reject 1", measure_rejected=True)
        assert used(research) == (1, 1, 1, 0)
    with opened(tmp_path, baseline=True, name="with-baseline") as research:
        save(research, "reject baseline")
        assert used(research) == (1, 1, 1, 0)


def test_a_replaced_draft_is_measured_later_only_with_a_free_slot(tmp_path):
    with opened(tmp_path) as research:
        for text in ("reject 1", "good 1", "good 2"):
            save(research, text)
        with pytest.raises(ValueError, match="no candidate is left"):
            research.record_candidate("candidate-0001", measure_rejected=True)
        assert used(research) == (3, 2, 0, 1)


def test_nothing_changes_without_replacements(tmp_path):
    with opened(tmp_path, replacements=0) as research:
        result = save(research, "reject 1")
        assert not {"replaced", "candidate_budget"} & set(result) and used(research) == (1, 1, 1, 0)
        assert "candidate_budget" not in json.loads((research.root / "history/index.json").read_text())
        recorder = SubmissionRecorder(research, "seed", 1)
        assert recorder.waits is False
        (research.workspace / "a.txt").write_text("reject 2")
        assert "next" not in recorder.dispatch_record_candidate("research", PROPOSAL)
    with pytest.raises(ValueError, match="nonnegative"):
        ari.Limits(reviewer_replacements=-1)


def test_a_client_waits_for_the_review_while_its_draft_may_be_replaced(tmp_path):
    with opened(tmp_path) as research:
        recorder, told = SubmissionRecorder(research, "seed", 1), []
        assert recorder.waits is True
        for text in ("reject 1", "good 1"):
            (research.workspace / "a.txt").write_text(text)
            reply = recorder.dispatch_record_candidate("research", PROPOSAL, on_saved=told.append)
        assert told == ["candidate-0002"] and reply["next"] is None
        with pytest.raises(ValueError, match="already submitted"):
            recorder.dispatch_record_candidate("research", PROPOSAL)


# ---- ari run, with a fixture reviewer that rejects negative values

TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

ERROR = ari.Metric("error", "min")


def evaluate(candidate, context):
    return ari.Evaluation({ERROR: abs(10 - json.loads((candidate / "value.json").read_text()))})


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", objective=ERROR, evaluator=evaluate, MEMORY
        instructions=ari.Instructions(objective="Move value.json toward ten.", rules=["Hold no negative number."]),
    )
'''


@pytest.fixture
def example(tmp_path, monkeypatch):
    pytest.importorskip("harbor")
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("0")

    def review(**kwargs):
        mounted = {target: path for path, target in kwargs["readonly"].items()}
        assignment = json.loads(mounted["/review/assignment.json"].read_text())
        valid = json.loads((mounted["/review/candidate"] / "value.json").read_text()) >= 0
        (kwargs["workspace"] / "validity").mkdir(parents=True, exist_ok=True)
        (kwargs["workspace"] / "validity/verdict.json").write_text(json.dumps({
            "candidate_hash": assignment["candidate_hash"], "contract_hash": assignment["contract_hash"],
            "verdict": "valid" if valid else "invalid", "reasons": ["Fixture review"],
            "checks": [{"criterion": "rule_1", "status": "pass" if valid else "fail",
                        "evidence_paths": ["/review/candidate/value.json"], "reason": "Fixture reason"}],
        }))
        return SimpleNamespace(agent_result=SimpleNamespace(cost_usd=0.25), exception_info=None)

    monkeypatch.setattr("autoresearch_infrastructure.review.run_filesystem_agent", review)

    def agent(sessions):
        """Each session submits its values in turn, unless a reply tells it to stop."""
        seen = []

        class FixtureAgent:
            def __init__(self, **_):
                pass

            def run(self, prompt, *, workspace, recorder, readonly, **_):
                value = workspace / "candidate/value.json"
                history = next(path for path, target in readonly.items() if target == "/history")
                session = SimpleNamespace(prompt=prompt, replies=[], files=[value.read_text()])
                seen.append(session)
                for number in sessions[len(seen) - 1]:
                    value.write_text(json.dumps(number))
                    session.replies.append(recorder.dispatch_record_candidate("research", PROPOSAL))
                    session.files.append(value.read_text())
                    session.index = json.loads((history / "index.json").read_text())
                    if session.replies[-1].get("next") is None:
                        break

        monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)
        return seen

    def open_run(limits, *, memory="", attempts=1, output="run", **options):
        (directory / "task.py").write_text(TASK.replace("MEMORY", memory))
        (directory / "run.toml").write_text(
            f"[limits]\n{limits}\n[researcher]\nmax_attempts = {attempts}\n{AGENT}")
        return launch.open_run(directory, directory / "run.toml", tmp_path / output, IMAGE, **options)

    return SimpleNamespace(agent=agent, open=open_run, output=tmp_path)


def test_a_session_fixes_its_rejected_draft_and_the_next_candidate_gets_a_new_session(example, capsys):
    seen = example.agent([[-1, -2, 4, 99], [6, 99]])
    run = example.open("candidates = 3")
    with run.research:
        summary = launch.run_researchers(run)
    first, second = seen
    assert summary["status"] == "completed" and summary["stopped"] == "candidate limit reached"
    assert first.files == ["0", "-1", "-2", "4"]  # the rejected files stay for the researcher to fix
    assert second.files == ["4", "6"]
    note = first.replies[0]["next"]
    assert note["replaces"] == "candidate-0002" and note["parent_id"] == "candidate-0001"
    assert first.replies[2]["next"] is None and first.replies[2]["status"] == "valid"
    assert "`/workspace/candidate/` still holds" in first.prompt and "one submission" not in first.prompt
    assert [row["parent_id"] for row in summary["candidates"]] == [
        None, "candidate-0001", "candidate-0001", "candidate-0001", "candidate-0004"]
    assert [row.get("replaced", False) for row in summary["candidates"]] == [False, True, True, False, False]
    assert summary["starts"] == {"researcher": 2, "reviewer": 5, "reviewer_retry": 0}
    # The feedback, the archive, the summary and the viewer all give the same numbers.
    budget = {"limit": 3, "used": 3, "remaining": 0, "saved": 5, "reviewer_rejections": 2,
              "replacements": {"limit": 3, "used": 2, "remaining": 1}}
    assert second.replies[-1]["candidate_budget"] == second.index["candidate_budget"] == budget
    assert summary["budget"]["candidates"] == {**budget, "including_baseline": True}
    session = viewer.build_index(example.output / "run/research")["sessions"][0]
    assert session["candidate_budget"] == budget
    assert [c["replaced"] for c in session["candidates"]] == [False, True, True, False, False]
    cli._print(summary)
    printed = capsys.readouterr().out
    assert "Candidates: 3 of 3 used" in printed
    assert "Replacements: 2 of 3 used (5 candidates saved, 2 rejected by the reviewer)" in printed


def test_a_draft_left_rejected_is_replaced_by_a_new_session_even_without_retries(example):
    seen = example.agent([[-1], [4]])  # the first session stops without fixing its draft
    run = example.open("candidates = 2")
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["status"] == "completed" and len(seen) == 2
    assert seen[1].files[0] == "0" and summary["selected"] == "candidate-0003"


def test_unused_replacements_give_no_extra_researcher_starts(example):
    seen = example.agent([[], [], [], []])  # sessions that submit nothing
    run = example.open("candidates = 3")
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["stopped"] == "researcher starts used" and len(seen) == 2


def test_replacements_run_out_and_a_resumed_run_does_not_get_them_back(example):
    seen = example.agent([[-1, -2, 99]])
    run = example.open("candidates = 2\nreviewer_replacements = 1")
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["stopped"] == "candidate limit reached" and seen[0].replies[1]["next"] is None
    run = example.open("candidates = 2\nreviewer_replacements = 1")
    with run.research:
        again = launch.run_researchers(run)
    assert len(seen) == 1 and again["budget"]["candidates"] == summary["budget"]["candidates"]


def test_a_continuing_session_keeps_a_rejected_draft_and_its_own_limit(example):
    seen = example.agent([[-1, 4, -2, 6, 99], [7]])
    run = example.open("candidates = 4",
                       memory='memory=ari.Memory(conversations=2, conversation_mode="continue"),')
    with run.research:
        summary = launch.run_researchers(run)
    first = seen[0]
    # Two candidates of its own and two replaced drafts. Each accepted one is followed by the best candidate's files.
    assert first.files == ["0", "-1", "4", "-2", "6"] and len(first.replies) == 4
    assert first.replies[2]["next"]["replaces"] == "candidate-0004"
    assert first.replies[2]["next"]["parent_id"] == "candidate-0003"
    assert first.replies[3]["next"] is None and len(seen) == 2
    assert summary["budget"]["candidates"]["used"] == 4 and summary["budget"]["candidates"]["saved"] == 6


def test_the_setting_defaults_to_the_candidates_and_is_off_without_a_reviewer(example):
    parse = ari.RunSettings.parse
    agent = {"name": "codex", "model_name": "openai/fixture"}
    assert parse({"researcher": agent}).limits.reviewer_replacements == 10
    default = parse({"researcher": agent, "limits": {"candidates": 4}})
    assert default.limits.reviewer_replacements == 4
    assert default.starts == {"researcher": 21, "reviewer": 8, "reviewer_retry": 16}
    off = parse({"researcher": agent, "limits": {"candidates": 4, "reviewer_replacements": 0}})
    assert off.starts == {"researcher": 9, "reviewer": 4, "reviewer_retry": 8}
    assert parse({"reviewer": False}).limits.reviewer_replacements == 0
    with pytest.raises(ValueError, match="review is turned off"):
        parse({"reviewer": False, "limits": {"reviewer_replacements": 1}})


def test_with_the_setting_off_a_rejection_ends_the_session(example):
    seen = example.agent([[-1, 99], [4]])
    run = example.open("candidates = 3\nreviewer_replacements = 0")
    with run.research:
        summary = launch.run_researchers(run)
    assert len(seen) == 2 and len(seen[0].replies) == 1 and "This attempt allows one submission" in seen[0].prompt
    assert summary["budget"]["candidates"]["used"] == 3


def test_an_extension_keeps_used_replacements_and_an_import_grants_none(example):
    example.agent([[-1, 4], [-3, 6]])
    source = example.open("candidates = 2")
    with source.research:
        launch.run_researchers(source)
    with pytest.raises(ValueError, match="cannot lower reviewer_replacements"):
        example.open("candidates = 3\nreviewer_replacements = 0", output="lower", extends=example.output / "run")
    extended = example.open("candidates = 3", output="more", extends=example.output / "run")
    with extended.research as research:
        assert used(research) == (3, 2, 1, 1)
    copied = example.open("candidates = 4", output="copied", reevaluates=example.output / "run")
    with copied.research as research:
        launch._replay(copied)
        assert research.rejected_by_reviewer("candidate-0002") and used(research) == (3, 3, 1, 0)
