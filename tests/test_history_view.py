"""The compact history researchers read: one validity.json and one scores.json per candidate. No model calls."""

import json
import re
from pathlib import Path

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import history_view, memory
from autoresearch_infrastructure.inputs import Start
from autoresearch_infrastructure.review import FileValidity
from autoresearch_infrastructure.search import researcher_prompt
from autoresearch_infrastructure.viewer import build_index

RUNTIME = ari.Metric("runtime_ms", "min")
MEMORY = ari.Metric("memory_mb", "min")


def runtime_only(candidate, context):
    return ari.Evaluation({RUNTIME: float((candidate / "number").read_text())})


def make(tmp_path, evaluator=runtime_only, *, validity=lambda path, context: ari.Validity(), objective=RUNTIME,
         **kwargs):
    seed = tmp_path / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "number").write_text("1")
    kwargs.setdefault("limits", ari.Limits(max_evaluations=40))
    return ari.Research(tmp_path / "run", seed=seed, objective=objective, evaluator=evaluator, validity=validity,
                        evaluation_config={}, **kwargs)


def submit(research, value, **kwargs):
    (research.workspace / "number").write_text(value)
    return research.record_candidate(**kwargs)["candidate_id"]


def view_of(research, policy=ari.Memory()):
    start, view, manifest = memory.prepare(research, policy, number=1, parent_id="candidate-0001", repeats=1,
                                           preloaded=None, view=research.root / "agent/view")
    return view, start, manifest


def read(view, candidate, name):
    return json.loads((view / "candidates" / candidate / name).read_text())


def files(root):
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def test_a_metric_only_evaluation_needs_no_artifacts_or_placeholders(tmp_path):
    research = make(tmp_path, tasks=("sorted", "random"))
    submit(research, "3.5", proposal={"hypothesis": "h"})
    view, start, manifest = view_of(research)
    assert files(view) == ["candidates/candidate-0001/" + name for name in (
        "diff.patch", "scores.json", "snapshot/number", "validity.json")] + ["index.json"]
    assert read(view, "candidate-0001", "scores.json") == [
        {"case": case, "repeat": 1, "completed": True, "metrics": {"runtime_ms": 3.5}} for case in ("sorted", "random")]
    assert read(view, "candidate-0001", "validity.json") == {"valid": True}
    index = json.loads((view / "index.json").read_text())
    assert index["selected_candidate"] == "candidate-0001"
    assert index["candidates"] == [{
        "id": "candidate-0001", "parent_id": None, "proposal": {"hypothesis": "h"}, "valid": True,
        "evaluation_completed": True, "score": 3.5, "metrics": {"runtime_ms": 3.5}, "feasible": True}]
    assert manifest["history"]["layout"] == "compact" and manifest["history"]["view"] == "full"
    assert research.contract_hash not in "".join(p.read_text() for p in view.rglob("*") if p.is_file())


def test_same_named_files_stay_apart_and_the_objective_scores_the_whole_panel(tmp_path):
    def evaluate(candidate, context):
        (context.artifacts / "profiles").mkdir()
        (context.artifacts / "profiles/run.csv").write_text(f"{context.condition} {context.repeat}")
        (context.artifacts / "log.txt").write_text("public")
        (context.private_artifacts / "secret.txt").write_text("sealed")
        return ari.Evaluation({RUNTIME: float(context.repeat), MEMORY: 2.0})

    research = make(tmp_path, evaluate, tasks=("sort",), conditions=("cold", "warm"),
                    objective=ari.Objective(lambda m: m[RUNTIME] * m[MEMORY], direction="min",
                                            metrics=(RUNTIME, MEMORY)))
    submit(research, "1", total_repeats=2)
    view, _, _ = view_of(research)
    rows = read(view, "candidate-0001", "scores.json")
    assert [(row["condition"], row["repeat"]) for row in rows] == [("cold", 1), ("cold", 2), ("warm", 1), ("warm", 2)]
    assert rows[1]["metrics"] == {"runtime_ms": 2, "memory_mb": 2}
    assert rows[1]["artifacts"] == ["artifacts/sort/cold/repeat-2/log.txt",
                                    "artifacts/sort/cold/repeat-2/profiles/run.csv"]
    for row in rows:
        text = (view / "candidates/candidate-0001" / row["artifacts"][1]).read_text()
        assert text == f"{row['condition']} {row['repeat']}"
    assert json.loads((view / "index.json").read_text())["candidates"][0]["score"] == 3
    assert not list(view.rglob("secret.txt"))


def test_failed_and_unfinished_measurements_differ_from_zero_and_a_retry_replaces_them(tmp_path):
    broken = {"raises": True}

    def evaluate(candidate, context):
        (context.artifacts / "log.txt").write_text("first" if broken["raises"] else "second")
        if context.task == "raises" and broken["raises"]:
            (context.artifacts / "link").symlink_to("/etc/passwd")
            raise RuntimeError("fixture failure")
        return ari.Evaluation({RUNTIME: 0.0}, completed=context.task != "partial" or not broken["raises"])

    research = make(tmp_path, evaluate, tasks=("zero", "raises", "partial"))
    submit(research, "1")
    view, _, _ = view_of(research)
    zero, raised, partial = read(view, "candidate-0001", "scores.json")
    assert zero["completed"] is True and zero["metrics"] == {"runtime_ms": 0}
    assert raised["completed"] is False and raised["metrics"] is None
    assert raised["error"] == "infrastructure error: RuntimeError"
    assert raised["artifacts"] == ["artifacts/raises/repeat-1/log.txt"]  # a link is never followed
    assert partial["completed"] is False and partial["metrics"] is None and "did not finish" in partial["error"]
    entry = json.loads((view / "index.json").read_text())["candidates"][0]
    assert entry["evaluation_completed"] is False and entry["score"] is None
    assert entry["evaluation_error"] == "infrastructure_error"

    broken["raises"] = False
    research.record_candidate("candidate-0001")
    view, _, _ = view_of(research)
    raised = read(view, "candidate-0001", "scores.json")[1]
    assert raised["completed"] is True and raised["metrics"] == {"runtime_ms": 0} and "error" not in raised
    assert (view / "candidates/candidate-0001" / raised["artifacts"][0]).read_text() == "second"
    # One case is still unfinished, so its placeholder is not averaged into an overall score.
    entry = json.loads((view / "index.json").read_text())["candidates"][0]
    assert entry["evaluation_completed"] is False and entry["score"] is None
    # Both attempts stay in the controller's records.
    assert len(list((research.root / "history").rglob("trial-start-*/artifacts/log.txt"))) == 4


def test_evaluations_that_the_budget_did_not_allow_are_listed_as_not_run(tmp_path):
    research = make(tmp_path, limits=ari.Limits(max_evaluations=1))
    submit(research, "1")
    research.record_candidate("candidate-0001", total_repeats=2)
    view, _, _ = view_of(research)
    rows = read(view, "candidate-0001", "scores.json")
    assert [row["completed"] for row in rows] == [True, False] and rows[1]["error"] == "not run"


def test_evaluators_choose_what_to_publish_and_large_files_need_naming(tmp_path, monkeypatch):
    monkeypatch.setattr(history_view, "MAX_UNNAMED_ARTIFACT_BYTES", 10)

    def evaluate(candidate, context):
        (context.artifacts / "small.txt").write_text("small")
        (context.artifacts / "plots").mkdir()
        (context.artifacts / "plots/large.txt").write_text("x" * 100)
        named = (context.artifacts / "plots",) if (candidate / "number").read_text() == "2" else None
        return ari.Evaluation({RUNTIME: 1.0}, artifacts=named)

    research = make(tmp_path, evaluate)
    submit(research, "1")
    submit(research, "2")
    view, _, _ = view_of(research)
    row = read(view, "candidate-0001", "scores.json")[0]
    assert row["artifacts"] == ["artifacts/default/repeat-1/small.txt"]
    assert row["omitted_large_files"] == [{"name": "plots/large.txt", "bytes": 100}]
    row = read(view, "candidate-0002", "scores.json")[0]
    assert row["artifacts"] == ["artifacts/default/repeat-1/plots/large.txt"] and "omitted_large_files" not in row
    assert not list((view / "candidates/candidate-0002").rglob("small.txt"))
    build_index(research.output)  # the run page still accepts the saved results


@pytest.mark.parametrize("name", ["../result.json", "/etc/passwd", "missing.txt"])
def test_unsafe_or_missing_published_paths_fail_the_evaluation(tmp_path, name):
    research = make(tmp_path, lambda candidate, context: ari.Evaluation({RUNTIME: 1.0}, artifacts=(Path(name),)))
    submit(research, "1")
    view, _, _ = view_of(research)
    row = read(view, "candidate-0001", "scores.json")[0]
    assert row["completed"] is False and row["error"] == "infrastructure error: ValueError"
    assert "artifacts" not in row


def test_an_optional_trajectory_is_published_and_named(tmp_path):
    def evaluate(candidate, context):
        path = context.artifacts / "agent/trajectory.json"
        path.parent.mkdir()
        path.write_text(json.dumps(ATIF))
        (context.artifacts / "other.txt").write_text("not named")
        return ari.Evaluation({RUNTIME: 1.0}, trajectory=path, artifacts=())

    research = make(tmp_path, evaluate)
    submit(research, "1")
    view, _, _ = view_of(research)
    row = read(view, "candidate-0001", "scores.json")[0]
    assert row["trajectory"] == "artifacts/default/repeat-1/agent/trajectory.json"
    assert row["artifacts"] == [row["trajectory"]]
    assert json.loads((view / "candidates/candidate-0001" / row["trajectory"]).read_text()) == ATIF


ATIF = {"schema_version": "ATIF-v1.7", "session_id": "fixture", "agent": {"name": "fixture", "version": "1"},
        "steps": [{"step_id": 1, "source": "user", "message": "hello"}]}


def test_a_validity_function_rejects_or_fails_and_a_retry_settles_it(tmp_path):
    state = {"down": True}

    def validity(path, context):
        value = (path / "number").read_text()
        if value == "bad":
            return ari.Validity("invalid", ("Only README.md may be edited.", "Only README.md may be edited."))
        if value == "crash" and state["down"]:
            raise OSError(f"cannot read {path}/number")
        return ari.Validity()

    research = make(tmp_path, lambda c, x: ari.Evaluation({RUNTIME: 1.0}), validity=validity)
    submit(research, "bad")
    submit(research, "crash")
    view, _, _ = view_of(research)
    assert read(view, "candidate-0001", "validity.json") == {
        "valid": False, "decided_by": "check", "reasons": ["Only README.md may be edited."]}
    assert read(view, "candidate-0001", "scores.json") == []
    failed = read(view, "candidate-0002", "validity.json")
    assert failed == {"valid": None, "status": "error", "error": "Validity failed: OSError: cannot read number"}
    assert [c["valid"] for c in json.loads((view / "index.json").read_text())["candidates"]] == [False, None]

    state["down"] = False
    research.close()
    research = make(tmp_path, research.evaluator.function, validity=validity)  # the original run still resumes
    research.record_candidate("candidate-0002")
    view, _, _ = view_of(research)
    assert read(view, "candidate-0002", "validity.json") == {"valid": True}
    assert len(research.candidates["candidate-0002"]["validity_attempts"]) == 2


def test_an_undecided_candidate_is_pending(tmp_path):
    research = make(tmp_path)
    submit(research, "1")
    research.candidates["candidate-0001"].update(status="proposed", evidence={})
    view, _, _ = view_of(research)
    assert read(view, "candidate-0001", "validity.json") == {"valid": None, "status": "pending"}
    assert json.loads((view / "index.json").read_text())["candidates"][0]["valid"] is None


def test_reviewer_decisions_name_the_broken_rule_once_without_review_paths(tmp_path):
    def reviewer(candidate, verdict, prompt):
        assignment = json.loads((verdict.parents[2] / "assignment.json").read_text())
        value = (candidate / "number").read_text()
        if value == "unreadable":
            verdict.write_text("not json")
            return
        bad = value == "2"
        verdict.write_text(json.dumps({
            "candidate_hash": assignment["candidate_hash"], "contract_hash": assignment["contract_hash"],
            "verdict": "invalid" if bad else "valid", "reasons": ["The number is even."],
            "checks": [
                {"criterion": "rule_1", "status": "fail" if bad else "pass",
                 "evidence_paths": ["/review/candidate/number"],
                 "reason": "/review/candidate/number holds 2, which is even."},
                {"criterion": "rule_2", "status": "pass", "evidence_paths": ["/review/candidate/number"],
                 "reason": "One file."}]}))

    research = make(tmp_path, lambda c, x: ari.Evaluation({RUNTIME: 1.0}), validity=FileValidity(
        reviewer, criteria={"rule_1": "The number is odd.", "rule_2": "There is one file."}))
    for value in ("1", "2", "unreadable"):
        submit(research, value)
    view, _, _ = view_of(research)
    assert read(view, "candidate-0001", "validity.json") == {"valid": True}
    assert read(view, "candidate-0002", "validity.json") == {
        "valid": False, "decided_by": "reviewer",
        "reasons": ["number holds 2, which is even. (Rule: The number is odd.)"]}
    unread = read(view, "candidate-0003", "validity.json")
    assert unread["valid"] is None and unread["status"] == "error" and "was not judged" in unread["error"]
    text = "".join(p.read_text() for p in view.rglob("*.json"))
    assert "/review/" not in text and str(tmp_path) not in text and "rule_1" not in text
    # The raw review stays in the controller's records.
    assert list((research.root / "history/candidates/candidate-0002").rglob("assignment.json"))


def test_a_filtered_view_holds_nothing_of_hidden_candidates(tmp_path):
    research = make(tmp_path)
    for value in ("1", "2", "3"):
        submit(research, value)
    view, start, manifest = view_of(research, ari.Memory(history=1, log=True))
    index = json.loads((view / "index.json").read_text())
    assert [c["id"] for c in index["candidates"]] == ["candidate-0003"]
    assert index["selected_candidate"] is None  # candidate-0001 is selected, but hidden
    assert [p.name for p in (view / "candidates").iterdir()] == ["candidate-0003"]
    assert "candidate-0001" not in (view / "log.md").read_text()
    assert manifest["history"]["view"] == "filtered" and start.visible == ("candidate-0003",)


def test_the_archive_layout_keeps_the_controller_paths(tmp_path):
    research = make(tmp_path)
    submit(research, "1")
    submit(research, "2")
    policy = ari.Memory(layout="archive")
    view, start, manifest = view_of(research, policy)
    assert view is None and manifest["history"]["view"] == "canonical" and start.layout == "archive"
    assert "attempts[].paths" in researcher_prompt("Goal", parent_id="candidate-0001", repeats=1, start=start)
    view, _, _ = view_of(research, ari.Memory(layout="archive", history=1))
    entry = json.loads((view / "index.json").read_text())["candidates"][0]
    assert (view / entry["attempts"][0]["paths"]["result"]).is_file()
    with pytest.raises(ValueError, match="compact"):
        ari.Memory(layout="other")


def test_the_prompt_describes_the_files_that_exist():
    prompt = researcher_prompt("Goal", parent_id="candidate-0001", repeats=1, start=Start(1, "candidate-0001", 1))
    assert "`validity.json`" in prompt and "`scores.json`" in prompt
    assert not re.search(r"attempts\[\]|`evaluations/`|\$", prompt)
    assert prompt == researcher_prompt("Goal", parent_id="candidate-0001", repeats=1)
