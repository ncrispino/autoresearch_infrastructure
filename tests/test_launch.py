"""Fixture evidence: tasks, run settings and the researcher loop with a fake agent. No model calls."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import launch
from autoresearch_infrastructure.coding_agent import FinishedResearcherError
from autoresearch_infrastructure.persistence import write_json
from autoresearch_infrastructure.research import DuplicateCandidateError

pytest.importorskip("harbor")

IMAGE = "sha256:" + "a" * 64
TASK = '''
import json
from pathlib import Path

import autoresearch_infrastructure as ari

ERROR = ari.Metric("error", "min")


def validity(candidate, context):
    value = json.loads((candidate / "value.json").read_text())
    return ari.Validity() if isinstance(value, int) else ari.Validity("invalid", ("Use an integer",))


def evaluate(candidate, context):
    return ari.Evaluation({ERROR: abs(10 - json.loads((candidate / "value.json").read_text()))})


def task(run):
    return ari.Task(
        seed=Path(__file__).parent / "seed", objective=ERROR, evaluator=evaluate, validity=validity,
        instructions=ari.Instructions(
            objective="Move value.json toward ten.", rules=["value.json holds one integer."],
        ),
        context={"target.json": {"target": 10}, "note.txt": "Read-only note"},
    )
'''
AGENT = 'name = "codex"\nmodel_name = "openai/fixture"\n'


@pytest.fixture
def example(tmp_path):
    directory = tmp_path / "task"
    (directory / "seed").mkdir(parents=True)
    (directory / "seed/value.json").write_text("0")
    (directory / "task.py").write_text(TASK)

    def settings(text):
        (directory / "run.toml").write_text(text)
        return directory / "run.toml"

    return SimpleNamespace(directory=directory, settings=settings, output=tmp_path / "run")


def fake_researcher(monkeypatch, values, *, fail_on=(), unsafe_fail_on=(),
                    no_submit_on=(), ambiguous_fail_on=()):
    """Each start writes the next value and submits it, as a Harbor researcher would."""
    prompts = []

    class FixtureAgent:
        def __init__(self, *, agent, image):
            assert agent["name"] == "codex" and image == IMAGE

        def run(self, prompt, *, workspace, evidence, readonly, recorder, jobs_root):
            prompts.append(prompt)
            assert {"/context", "/history"} <= set(readonly.values())
            context = next(path for path, target in readonly.items() if target == "/context")
            assert json.loads((context / "target.json").read_text()) == {"target": 10}
            if len(prompts) in ambiguous_fail_on:
                raise RuntimeError("fixture ambiguous Harbor ending")
            if len(prompts) in no_submit_on:
                write_json(evidence / "trajectory.json", {"steps": [], "note": "clean exit without submission"})
                return {}
            if len(prompts) in fail_on:
                write_json(evidence / "trajectory.json", {"steps": [], "note": "finished failed trial"})
                if len(prompts) in unsafe_fail_on:
                    (workspace / "candidate/unsafe").symlink_to("value.json")
                else:
                    (workspace / "candidate/value.json").write_text("4")
                raise FinishedResearcherError("fixture researcher failure")
            if fail_on and len(prompts) > min(fail_on):
                mounted = {target: path for path, target in readonly.items()}
                for number in range(1, len(prompts)):
                    prior = mounted[f"/previous-attempts/{number}"]
                    assert (prior / "failure.json").is_file()
                    assert (prior / "trajectory.json").is_file()
                    assert sorted(path.name for path in prior.iterdir()) == ["failure.json", "trajectory.json"]
                if unsafe_fail_on:
                    assert "/previous-draft" not in mounted
                else:
                    assert json.loads((mounted["/previous-draft"] / "value.json").read_text()) == 4
                assert json.loads((workspace / "candidate/value.json").read_text()) == 0
            (workspace / "candidate/value.json").write_text(json.dumps(values[len(prompts) - 1]))
            recorder.dispatch_record_candidate("research", {
                "candidate": "workspace", "proposal": {"hypothesis": "Closer", "mechanism": "New value"},
            })

    monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FixtureAgent)
    return prompts


def test_check_freezes_the_plan_and_starts_nothing(example):
    settings = example.settings(
        f"reviewer = false\n[limits]\ncandidates = 3\nevaluations = 3\n[researcher]\n{AGENT}"
    )
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.check_run(run)
    assert summary["status"] == "checked" and summary["candidates"] == []
    assert summary["starts"] == {"researcher": 0}
    assert summary["review"] == "the task's validity function"
    plan = json.loads((example.output / "plan.json").read_text())
    assert plan["settings"]["researcher"]["override_timeout_sec"] is None  # the task's limit, else 600
    assert "Move value.json toward ten." in plan["instructions"]
    assert "- Starting files: `value.json`." in plan["instructions"]
    assert "- Score: `error`. Lower is better." in plan["instructions"]
    assert (example.output / "context/note.txt").read_text() == "Read-only note"
    ledger = (example.output / "starts.json").read_bytes()
    launch.open_run(example.directory, settings, example.output, IMAGE).research.close()
    assert (example.output / "starts.json").read_bytes() == ledger


def test_large_context_is_checked_and_context_tampering_blocks_resume(example):
    history = example.directory / "history.json.gz"
    with history.open("wb") as stream:
        stream.truncate(8 * 1024 * 1024 + 1)
    task_file = example.directory / "task.py"
    task_file.write_text(task_file.read_text().replace(
        'context={"target.json": {"target": 10}, "note.txt": "Read-only note"},',
        'context={"history.json.gz": Path("history.json.gz")},',
    ))
    settings = example.settings("reviewer = false\n")

    run = launch.open_run(example.directory, settings, example.output, None)
    with run.research:
        assert launch.check_run(run)["status"] == "checked"
    staged = example.output / "context/history.json.gz"
    assert staged.stat().st_size == 8 * 1024 * 1024 + 1
    resumed = launch.open_run(example.directory, settings, example.output, None)
    with resumed.research:
        assert launch.check_run(resumed)["status"] == "checked"

    with staged.open("r+b") as stream:
        stream.write(b"tampered")
    with pytest.raises(ValueError, match="plan changed"):
        launch.open_run(example.directory, settings, example.output, None)
    assert not any(path.name.startswith(".context-") for path in example.output.iterdir())


@pytest.mark.parametrize("change", ["settings", "prompt", "image"])
def test_a_changed_task_settings_or_image_needs_a_fresh_output(example, change):
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n[researcher]\n{AGENT}")
    launch.open_run(example.directory, settings, example.output, IMAGE).research.close()
    plan = (example.output / "plan.json").read_bytes()
    image = IMAGE
    if change == "settings":
        example.settings(f"reviewer = false\n[limits]\ncandidates = 3\n[researcher]\n{AGENT}")
    elif change == "prompt":
        task = example.directory / "task.py"
        task.write_text(task.read_text().replace("toward ten", "toward eleven"))
    else:
        image = "sha256:" + "b" * 64
    with pytest.raises(ValueError, match="plan changed"):
        launch.open_run(example.directory, settings, example.output, image)
    assert (example.output / "plan.json").read_bytes() == plan
    assert json.loads((example.output / "starts.json").read_text())["counts"] == {"researcher": 0}
    assert sorted(path.name for path in example.output.iterdir() if path.name.startswith(".context")) == []


@pytest.mark.parametrize("text, reason", [
    ("[researcher", "Expected"),
    ("[agents]\n", "accept only"),
    ("reviewer = false\n[limits]\nmax_rounds = 3\n", "\\[limits\\] accepts only"),
    ("reviewer = false\n[limits]\ncandidates = 0\n", "positive integers"),
    ("", "No reviewer is configured"),
    ('[researcher]\nname = "nop"\nmodel_name = "fixture"\n', "MCP servers and ATIF"),
    (f'[reviewer]\n{AGENT}[reviewer.kwargs]\nunknown_option = true\n', "Unknown"),
    (f'[reviewer]\n{AGENT}[review]\nretries = 1\n', "\\[review\\] accepts only"),
    (f'[reviewer]\n{AGENT}[review]\nverdict_retries = 9\n', "from 0 to 5"),
    (f'[reviewer]\n{AGENT}[review]\nrejected_baseline = "skip"\n', "stop.*continue"),
    ('reviewer = false\n[review]\nrejected_baseline = "continue"\n', "review is turned off"),
    (f'[reviewer]\n{AGENT}[review]\ntrust_seed = "yes"\n', "true or false"),
    (f'reviewer = false\n[researcher]\nmax_attempts = 0\n{AGENT}', "a positive integer"),
    (f'reviewer = false\n[researcher]\nmax_attempts = true\n{AGENT}', "a positive integer"),
])
def test_invalid_settings_fail_before_anything_is_created(example, text, reason):
    with pytest.raises(ValueError, match=reason):
        launch.open_run(example.directory, example.settings(text), example.output, IMAGE)
    assert not example.output.exists()


def test_agents_need_an_image_and_review_must_be_turned_off_explicitly(example):
    settings = example.settings(f"[researcher]\n{AGENT}")
    with pytest.raises(ValueError, match="--image"):
        launch.open_run(example.directory, settings, example.output, None)
    with pytest.raises(ValueError, match="reviewer = false"):
        launch.open_run(example.directory, None, example.output, None)
    task = example.directory / "task.py"
    task.write_text(task.read_text().replace("validity=validity,", ""))
    run = launch.open_run(example.directory, example.settings("reviewer = false\n"), example.output, None)
    with run.research:
        assert launch.check_run(run)["review"] == "off"
        assert launch.record_workspace(run)["candidates"][0]["reasons"] == [
            "Review is turned off and the task has no validity function"]


def test_the_reviewer_defaults_to_the_researchers_agent(example):
    run = launch.open_run(example.directory, example.settings(f"[researcher]\n{AGENT}"), example.output, IMAGE)
    with run.research as research:
        summary = launch.check_run(run)
        assert summary["review"] == "the task's validity function, then a reviewer"
        # One review and three researchers for every candidate and replacement, but no researcher for the baseline.
        assert summary["starts"] == {"researcher": 0, "reviewer": 0, "reviewer_retry": 0}
        assert run.ledger.limits == {"researcher": 57, "reviewer": 20, "reviewer_retry": 40}
        assert research.validity.agent.name == "codex"
        assert research.validity.criteria == {"rule_1": "value.json holds one integer."}


def test_record_evaluates_manual_edits_without_agents(example):
    run = launch.open_run(example.directory, example.settings("reviewer = false\n"), example.output, None)
    with run.research as research:
        assert launch.record_workspace(run)["status"] == "recorded"
        (research.workspace / "value.json").write_text("9")
        summary = launch.record_workspace(run)
        assert [row["metrics"] for row in summary["candidates"]] == [{"error": 10.0}, {"error": 1.0}]
        assert summary["selected"] == "candidate-0002" and "starts" not in summary
        (research.workspace / "value.json").write_text('"nine"')
        rejected = launch.record_workspace(run)
        assert rejected["status"] == "not_measured"
        assert rejected["candidates"][-1]["reasons"] == ["Use an integer"]
        assert rejected["budget"]["evaluations"]["used"] == 2
        with pytest.raises(ValueError, match=r"needs a \[researcher\]"):
            launch.run_researchers(run)
    assert json.loads((example.output / "summary.json").read_text()) == rejected
    assert not (example.output / "viewer.html").exists()  # exporting a page is a separate command


def test_researchers_propose_from_the_selected_candidate_until_starts_run_out(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [4, 2, 9])
    settings = example.settings(
        f"reviewer = false\n[limits]\ncandidates = 4\nevaluations = 5\n[researcher]\n{AGENT}"
    )
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research as research:
        summary = launch.run_researchers(run)
        assert summary["status"] == "completed" and summary["stopped"] == "candidate limit reached"
        assert [row["metrics"]["error"] for row in summary["candidates"]] == [10, 6, 8, 1]
        # The second proposal was worse, so the third again started from the first.
        assert [item["parent_id"] for item in summary["proposals"]] == [
            "candidate-0001", "candidate-0002", "candidate-0002"]
        assert summary["selected"] == "candidate-0004" and summary["improved"] is True
        assert summary["starts"] == {"researcher": 3} and summary["total_cost_usd"] is None
        assert "Move value.json toward ten." in prompts[0] and "`candidate-0002`" in prompts[2]
        assert "mcp_proxy.py --call /tmp/proposal.json" in prompts[0]
        assert json.loads((research.workspace / "value.json").read_text()) == 9
        # Running again spends nothing more.
        again = launch.run_researchers(run)
        assert again["starts"] == {"researcher": 3} and len(prompts) == 3 and again["proposals"] == []


def test_a_failed_researcher_is_charged_and_the_next_one_continues(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [None, 7], fail_on={1})
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n"
                                f"[researcher]\nmax_attempts = 2\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert [item["status"] for item in summary["proposals"]] == ["failed", "completed"]
    assert summary["proposals"][0]["error"] == "FinishedResearcherError: fixture researcher failure"
    assert summary["proposals"][0]["submitted"] is False
    assert summary["starts"] == {"researcher": 2} and len(prompts) == 2
    assert summary["selected"] == "candidate-0002"
    failure = Path(summary["proposals"][0]["evidence"]) / "failure.json"
    assert json.loads(failure.read_text())["type"] == "FinishedResearcherError"
    draft = summary["proposals"][0]["draft"]
    assert json.loads((run.research.root / draft["path"] / "value.json").read_text()) == 4
    assert "`/previous-draft/`" in prompts[1]
    assert "`/previous-attempts/1/trajectory.json`" in prompts[1]


def test_unsafe_failed_draft_is_not_mounted_but_failure_transcript_is(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [None, 7], fail_on={1}, unsafe_fail_on={1})
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n"
                                f"[researcher]\nmax_attempts = 2\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert [item["status"] for item in summary["proposals"]] == ["failed", "completed"]
    assert summary["proposals"][0]["draft"]["path"] is None
    assert "`/previous-attempts/1/trajectory.json`" in prompts[1]
    assert "`/previous-draft/`" not in prompts[1]


def test_researcher_third_attempt_sees_both_failed_logs_and_can_submit(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [None, None, 7], fail_on={1, 2})
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n"
                                f"[researcher]\nmax_attempts = 3\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert [item["status"] for item in summary["proposals"]] == ["failed", "failed", "completed"]
    assert summary["starts"] == {"researcher": 3}
    assert run.ledger.limits["researcher"] == 3
    assert summary["selected"] == "candidate-0002"
    assert "`/previous-attempts/1/trajectory.json`" in prompts[2]
    assert "`/previous-attempts/2/trajectory.json`" in prompts[2]


def test_researcher_stops_after_three_failed_attempts(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [None, None, None], fail_on={1, 2, 3})
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n"
                                f"[researcher]\nmax_attempts = 3\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["status"] == "failed"
    assert "3 of 3 allowed" in summary["error"] and "ari extend" in summary["error"]
    assert len(prompts) == 3 and summary["starts"] == {"researcher": 3}
    assert all(item["submitted"] is False for item in summary["proposals"])


def test_clean_researcher_exit_without_submission_is_retryable(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [None, 7], no_submit_on={1})
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n"
                                f"[researcher]\nmax_attempts = 2\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["selected"] == "candidate-0002"
    assert summary["proposals"][0]["error"] == "Researcher ended without submitting a candidate"
    assert len(prompts) == 2
    assert "`/previous-attempts/1/trajectory.json`" in prompts[1]


def test_unconfirmed_researcher_ending_never_auto_retries(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [None], ambiguous_fail_on={1})
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n"
                                f"[researcher]\nmax_attempts = 3\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["status"] == "failed"
    assert "without a confirmed result" in summary["error"] and "run the command again" in summary["error"]
    assert len(prompts) == 1 and summary["starts"] == {"researcher": 1}


def scripted_researcher(monkeypatch, steps):
    """Each start does the next step: "fail", "exit", "stop", "lost", or a value to submit."""
    seen = []

    class FakeAgent:
        def __init__(self, **options):
            pass

        def run(self, prompt, *, workspace, evidence, readonly, recorder, jobs_root):
            step = steps[len(seen)]
            seen.append((prompt, sorted(readonly.values())))
            write_json(evidence / "trajectory.json", {"steps": []})
            if step == "fail":
                raise FinishedResearcherError("fixture failure")
            if step == "stop":
                raise KeyboardInterrupt
            if step == "lost":
                raise RuntimeError("fixture gateway error")
            if step != "exit":
                (workspace / "candidate/value.json").write_text(json.dumps(step))
                recorder.dispatch_record_candidate("research", {
                    "candidate": "workspace", "proposal": {"hypothesis": "Closer", "mechanism": "New value"}})

    monkeypatch.setattr("autoresearch_infrastructure.coding_agent.CodingAgent", FakeAgent)
    return seen


def research_with(example, candidates, attempts=None, *, output=None, extends=None):
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = {candidates}\n[researcher]\n"
                                + (f"max_attempts = {attempts}\n" if attempts else "") + AGENT)
    run = launch.open_run(example.directory, settings, output or example.output, IMAGE,
                          **({"extends": extends} if extends else {}))
    with run.research:
        return launch.run_researchers(run)


def test_with_one_attempt_nothing_is_retried_or_carried_over(example, monkeypatch):
    seen = scripted_researcher(monkeypatch, ["fail", "exit", "lost", 7])
    summary = research_with(example, 5, 1)
    assert [item["status"] for item in summary["proposals"]] == ["failed", "completed", "failed", "completed"]
    assert all(mounts == ["/context", "/history"] and "previous-" not in prompt for prompt, mounts in seen)
    assert "retryable" not in summary["proposals"][0]
    assert not list(example.output.rglob("retry-logs")) and not list(example.output.rglob("failed-drafts"))


def test_a_failed_session_is_retried_by_default(example, monkeypatch):
    seen = scripted_researcher(monkeypatch, ["fail", "exit", 7, "fail", "fail", "fail"])
    summary = research_with(example, 3)
    assert [item["status"] for item in summary["proposals"]] == ["failed", "failed", "completed"] + ["failed"] * 3
    assert "/previous-attempts/2" in seen[2][1] and "previous-" not in seen[3][0]
    assert summary["status"] == "failed" and "3 of 3 allowed" in summary["error"]
    # A researcher is told about its own files, never about the programs around it.
    assert "is a fresh copy of your starting version" in seen[2][0]
    assert not [word for prompt, _ in seen for word in ("controller", "Controller", "ARI") if word in prompt]


@pytest.mark.parametrize("ending", ["stop", "lost"])
def test_a_run_with_an_unconfirmed_ending_continues_when_it_is_run_again(example, monkeypatch, ending):
    seen = scripted_researcher(monkeypatch, ["fail", ending, 7])
    if ending == "stop":
        with pytest.raises(KeyboardInterrupt):
            research_with(example, 2, 3)
    else:
        assert research_with(example, 2, 3)["status"] == "failed"
    summary = research_with(example, 2, 3)
    assert summary["status"] == "completed" and summary["selected"] == "candidate-0002"
    # The confirmed attempt before it is still there to read; the unconfirmed one is not offered.
    assert "/previous-attempts/1" in seen[2][1] and "/previous-attempts/2" not in seen[2][1]


def test_an_extension_with_more_attempts_continues_after_they_ran_out(example, monkeypatch):
    seen = scripted_researcher(monkeypatch, ["fail", "exit", "fail", "fail", "exit", 7])
    assert research_with(example, 2, 2)["status"] == "failed"
    assert research_with(example, 2, 2)["status"] == "failed" and len(seen) == 2  # nothing more is paid for
    summary = research_with(example, 2, 6, output=example.output.with_name("more"), extends=example.output)
    assert summary["selected"] == "candidate-0002" and "/previous-attempts/5" in seen[5][1]


def test_the_loop_stops_before_a_candidate_it_cannot_evaluate(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [5, 6, 7])
    settings = example.settings(
        f"reviewer = false\n[limits]\ncandidates = 4\nevaluations = 2\n[researcher]\n{AGENT}"
    )
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["stopped"] == "too few evaluations left for another candidate"
    assert len(prompts) == 1 and summary["starts"] == {"researcher": 1}


def test_an_invalid_baseline_starts_no_researcher(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [5])
    (example.directory / "seed/value.json").write_text('"zero"')
    settings = example.settings(f"reviewer = false\n[limits]\ncandidates = 2\n[researcher]\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["status"] == "failed" and "no researcher was started" in summary["error"]
    assert prompts == [] and summary["starts"] == {"researcher": 0}


def test_the_reviewer_sees_only_candidates_that_pass_the_validity_function(example, monkeypatch):
    reviews, contexts, instructions = [], [], []

    def review(**kwargs):
        assignment = json.loads(next(
            path for path, target in kwargs["readonly"].items() if target == "/review/assignment.json"
        ).read_text())
        reviews.append(assignment["required_criteria"])
        contexts.append(assignment["context"])
        instructions.append(kwargs["instruction"])
        write_json(kwargs["workspace"] / "validity/verdict.json", {
            "candidate_hash": assignment["candidate_hash"], "contract_hash": assignment["contract_hash"],
            "verdict": "valid", "reasons": ["Fixture review"],
            "checks": [{"criterion": "rule_1", "status": "pass", "evidence_paths": ["/review/candidate/value.json"]}],
        })
        return SimpleNamespace(agent_result=SimpleNamespace(cost_usd=0.25), exception_info=None)

    monkeypatch.setattr("autoresearch_infrastructure.review.run_filesystem_agent", review)
    settings = example.settings(f"[limits]\ncandidates = 2\n[reviewer]\n{AGENT}")
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research as research:
        assert isinstance(research.validity, ari.LLMValidity)
        first = launch.record_workspace(run)
        assert first["review"] == "the task's validity function, then a reviewer" and first["starts"] == {"reviewer": 1, "reviewer_retry": 0}
        assert first["observed_cost_usd"] == first["total_cost_usd"] == 0.25
        (research.workspace / "value.json").write_text('"nine"')
        second = launch.record_workspace(run)
    # The reviewer is given exactly the text the researcher reads, and nothing else.
    plan = json.loads((example.output / "plan.json").read_text())
    assert contexts == [{"task_specification": plan["instructions"]}]
    assert "- Score: `error`. Lower is better." in contexts[0]["task_specification"]
    assert "mcp_proxy" not in json.dumps(contexts[0]) and "target.json" not in json.dumps(contexts[0])
    assert "It adds no criteria" in instructions[0] and "Submit one candidate" not in instructions[0]
    assert second["candidates"][-1]["reasons"] == ["Use an integer"]
    assert second["starts"] == {"reviewer": 1, "reviewer_retry": 0} and reviews[0] == {"rule_1": "value.json holds one integer."}


def fake_reviewer(monkeypatch, verdicts):
    """Each review writes the next verdict: "valid", "invalid", or "malformed" for a file that is not JSON."""
    instructions = []

    def review(**kwargs):
        assignment = json.loads(next(
            path for path, target in kwargs["readonly"].items() if target == "/review/assignment.json"
        ).read_text())
        instructions.append(kwargs["instruction"])
        verdict = verdicts.pop(0) if verdicts else "valid"
        status = "pass" if verdict == "valid" else "fail"
        text = json.dumps({
            "candidate_hash": assignment["candidate_hash"], "contract_hash": assignment["contract_hash"],
            "verdict": "valid" if verdict == "valid" else "invalid", "reasons": ["Fixture review"],
            "checks": [{"criterion": "rule_1", "status": status, "evidence_paths": ["/review/candidate/value.json"],
                        "reason": f"Fixture {status}"}],
        })
        (kwargs["workspace"] / "validity").mkdir(parents=True, exist_ok=True)
        (kwargs["workspace"] / "validity/verdict.json").write_text(text + (")" if verdict == "malformed" else ""))
        return SimpleNamespace(agent_result=SimpleNamespace(cost_usd=0.25), exception_info=None)

    monkeypatch.setattr("autoresearch_infrastructure.review.run_filesystem_agent", review)
    return instructions


REVIEWED = f"[limits]\ncandidates = 3\nevaluations = 3\n[researcher]\n{AGENT}[reviewer]\n{AGENT}"


def test_a_baseline_the_reviewer_rejects_stops_the_run_by_default(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [5, 9])
    fake_reviewer(monkeypatch, ["invalid"])
    run = launch.open_run(example.directory, example.settings(REVIEWED), example.output, IMAGE)
    with run.research as research:
        summary = launch.run_researchers(run)
        assert research.evidence("candidate-0001")["evaluation"] == "not_started"
    assert summary["status"] == "failed" and 'rejected_baseline = "continue"' in summary["error"]
    assert prompts == []


def test_a_rejected_baseline_can_be_measured_and_fixed_by_researchers(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [5, 9])
    fake_reviewer(monkeypatch, ["invalid"])
    settings = example.settings(REVIEWED + '[review]\nrejected_baseline = "continue"\n')
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research as research:
        summary = launch.run_researchers(run)
        baseline = research.evidence("candidate-0001")
        # Measured, but never selectable.
        assert research.candidates["candidate-0001"]["status"] == "invalid"
        assert baseline["evaluation"] == "completed" and baseline["metrics"] == {"error": 10.0}
        assert research.rejected_by_reviewer("candidate-0001") and not research.measured("candidate-0001")
    assert summary["status"] == "completed" and summary["selected"] == "candidate-0003"
    # The first researcher starts from the rejected baseline and reads the reviewer's reasons in its history.
    assert "Your starting version is `candidate-0001`" in prompts[0]
    index = json.loads((run.research.root / "history/index.json").read_text())
    assert index["candidates"][0]["validity"]["checks"] == [
        {"criterion": "rule_1", "status": "fail", "reason": "Fixture fail"}]
    assert index["candidates"][0]["evaluation"]["metrics"] == {"error": 10.0}


def test_a_baseline_the_validity_function_rejects_still_stops_the_run(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [5])
    reviews = fake_reviewer(monkeypatch, [])
    (example.directory / "seed/value.json").write_text('"zero"')
    settings = example.settings(REVIEWED + '[review]\nrejected_baseline = "continue"\n')
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["status"] == "failed" and "not valid and fully measured" in summary["error"]
    assert prompts == [] and reviews == []


TRUSTED = REVIEWED + "[review]\ntrust_seed = true\n"


def test_a_trusted_seed_is_evaluated_without_a_reviewer_and_says_so_everywhere(example, monkeypatch, tmp_path):
    prompts = fake_researcher(monkeypatch, [5, 9])
    reviews = fake_reviewer(monkeypatch, [])
    settings = example.settings(TRUSTED)
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research as research:
        research.record_candidate(proposal={"hypothesis": "Unchanged starting files"})
        assert reviews == [] and run.ledger.snapshot()["counts"]["reviewer"] == 0
        verdict = json.loads(json.dumps(research.evidence("candidate-0001")["validity"]))
    assert verdict["verdict"] == "valid" and verdict["decided_by"] == "trusted_seed" and "checks" not in verdict
    assert "The validity function accepted them; no reviewer judged them." in verdict["reasons"][0]

    # Reopening keeps the decision, and only the researcher's two candidates are reviewed.
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research as research:
        summary = launch.run_researchers(run)
        assert research.evidence("candidate-0001")["validity"] == verdict
        assert len(research.candidates["candidate-0001"]["validity_attempts"]) == 1
    assert summary["status"] == "completed" and len(prompts) == len(reviews) == 2
    assert summary["starts"] == {"researcher": 2, "reviewer": 2, "reviewer_retry": 0}
    assert summary["review"].endswith("a reviewer (trusts the unchanged starting files)")
    assert [row["decided_by"] for row in summary["candidates"]] == ["trusted_seed", "reviewer", "reviewer"]
    index = json.loads((run.research.root / "history/index.json").read_text())
    assert index["candidates"][0]["validity"]["decided_by"] == "trusted_seed"

    from autoresearch_infrastructure.viewer import build_index

    shown = build_index(example.output / "research")["sessions"][0]["candidates"][0]["evidence"][0]
    assert shown["validity_record"]["decided_by"] == "trusted_seed" and shown["validator_trajectory"] is None


def test_the_unchanged_seed_is_reviewed_by_default(example, monkeypatch):
    reviews = fake_reviewer(monkeypatch, [])
    run = launch.open_run(example.directory, example.settings(REVIEWED), example.output, IMAGE)
    with run.research as research:
        summary = launch.record_workspace(run)
        assert research.evidence("candidate-0001")["validity"]["decided_by"] == "reviewer"
    assert len(reviews) == summary["starts"]["reviewer"] == 1


def test_an_edited_first_candidate_is_reviewed_even_when_the_seed_is_trusted(example, monkeypatch):
    fake_researcher(monkeypatch, [9, 10])
    reviews = fake_reviewer(monkeypatch, [])
    run = launch.open_run(example.directory, example.settings(TRUSTED), example.output, IMAGE)
    with run.research as research:
        (research.workspace / "value.json").write_text("1")
        launch.run_researchers(run)
        assert research.evidence("candidate-0001")["validity"]["decided_by"] == "reviewer"
    assert len(reviews) == 3


def test_a_trusted_seed_must_still_pass_the_validity_function(example, monkeypatch):
    prompts = fake_researcher(monkeypatch, [5])
    reviews = fake_reviewer(monkeypatch, [])
    (example.directory / "seed/value.json").write_text('"zero"')
    run = launch.open_run(example.directory, example.settings(TRUSTED), example.output, IMAGE)
    with run.research as research:
        summary = launch.run_researchers(run)
        assert research.evidence("candidate-0001")["validity"]["decided_by"] == "check"
    assert summary["status"] == "failed" and prompts == reviews == []


@pytest.mark.parametrize("change", ["seed", "rules", "setting"])
def test_a_trusted_decision_is_not_reused_after_the_seed_or_the_review_changes(example, monkeypatch, tmp_path, change):
    fake_reviewer(monkeypatch, [])
    run = launch.open_run(example.directory, example.settings(TRUSTED), example.output, IMAGE)
    with run.research:
        launch.record_workspace(run)
    settings = example.settings(TRUSTED)
    if change == "seed":
        (example.directory / "seed/value.json").write_text("1")
    elif change == "rules":
        task = example.directory / "task.py"
        task.write_text(task.read_text().replace("holds one integer.", "holds one even integer."))
    else:
        settings = example.settings(REVIEWED)
    with pytest.raises(ValueError, match="changed"):  # neither by reopening the run
        launch.open_run(example.directory, settings, example.output, IMAGE)
    with pytest.raises(ValueError, match="evaluation contract changed"):  # nor by extending it
        launch.open_run(example.directory, settings, tmp_path / "child", IMAGE, extends=example.output)


def test_a_malformed_baseline_verdict_is_corrected_before_anything_is_recorded(example, monkeypatch):
    fake_researcher(monkeypatch, [5, 9])
    instructions = fake_reviewer(monkeypatch, ["malformed", "valid"])
    run = launch.open_run(example.directory, example.settings(REVIEWED), example.output, IMAGE)
    with run.research as research:
        summary = launch.run_researchers(run)
        assert research.measured("candidate-0001")
    assert "Correction 1 of 2" in instructions[1] and "malformed_json" in instructions[1]
    assert summary["starts"] == {"researcher": 2, "reviewer": 3, "reviewer_retry": 1}


def test_a_baseline_review_that_cannot_finish_says_so(example, monkeypatch):
    fake_researcher(monkeypatch, [5])
    fake_reviewer(monkeypatch, ["malformed"] * 3)
    settings = example.settings(REVIEWED + '[review]\nrejected_baseline = "continue"\n')
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["status"] == "failed" and "review could not finish" in summary["error"]
    row = summary["candidates"][0]
    assert row["review_error"] == "VerdictError" and "not judged" in row["reasons"][0]
    assert summary["starts"]["reviewer_retry"] == 2


def test_task_files_must_define_task(tmp_path):
    (tmp_path / "task.py").write_text("TASK = None\n")
    with pytest.raises(ValueError, match="must define task"):
        launch.open_run(tmp_path, None, tmp_path / "run", None)
    with pytest.raises(ValueError, match="No task file"):
        launch.open_run(tmp_path / "missing", None, tmp_path / "run", None)


def test_review_needs_rules_and_misplaced_sections_are_refused(example):
    task = example.directory / "task.py"
    original = task.read_text()
    task.write_text(original.replace('rules=["value.json holds one integer."],', ""))
    with pytest.raises(ValueError, match="lists? no rules"):
        launch.open_run(example.directory, example.settings(f"[researcher]\n{AGENT}"), example.output, IMAGE)
    with pytest.raises(ValueError, match="Unexpected heading"):
        ari.Instructions.parse("## Objective\nImprove it.\n\n## Advice\nTry harder.\n")
    with pytest.raises(ValueError, match="bullet list"):
        ari.Instructions.parse("## Objective\nImprove it.\n\n## Constraints\n### Rules\nBe good.\n")
    parsed = ari.Instructions.parse(
        "# Title\n\n## Objective\nImprove it.\n### Interface\nOne file.\n\n"
        "## Constraints\n### Rules\n- First rule\n  continued.\n- Second.\n### Environment\n- No network.\n"
    )
    assert parsed.title == "Title" and parsed.rules == ("First rule continued.", "Second.")
    assert parsed.environment == ("No network.",) and "### Interface" in parsed.objective


@pytest.mark.parametrize("edit", [
    ('objective="Move value.json toward ten."', 'objective="Move value.json toward ten, as close as you can."'),
    ('rules=["value.json holds one integer."],', 'rules=["value.json holds one integer."], environment=["The target is fixed."],'),
])
def test_an_objective_or_environment_edit_reaches_the_reviewer_and_changes_its_identity(example, edit):
    settings = example.settings(f"[limits]\ncandidates = 2\n[reviewer]\n{AGENT}")
    first = launch.open_run(example.directory, settings, example.output, IMAGE)
    before = first.research.validity
    first.research.close()
    task = example.directory / "task.py"
    task.write_text(task.read_text().replace(*edit))
    second = launch.open_run(example.directory, settings, example.output.with_name("edited"), IMAGE)
    after = second.research.validity
    second.research.close()
    assert before.criteria == after.criteria  # the Rules list did not change
    assert before.context != after.context and edit[1].split('"')[1][:20] in json.dumps(after.context)
    assert before.identity != after.identity
    assert first.research.contract_hash != second.research.contract_hash


MAX_TASK = (TASK
    .replace('ERROR = ari.Metric("error", "min")', 'ERROR = ari.Metric("success")')
    .replace('abs(10 - json.loads((candidate / "value.json").read_text()))',
             '1 if json.loads((candidate / "value.json").read_text()) == 10 or context.repeat == 1 else 0')
    .replace('objective=ERROR,', 'objective=ari.Objective(ERROR, score_ceiling=1.0),'))


def test_research_stops_at_a_score_ceiling_only_after_all_required_repeats(example, monkeypatch):
    (example.directory / "task.py").write_text(MAX_TASK)
    prompts = fake_researcher(monkeypatch, [5, 10, 9])
    settings = example.settings(
        f"reviewer = false\n[limits]\ncandidates = 4\nevaluations = 12\nrepeats = 3\n[researcher]\n{AGENT}"
    )
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
        assert summary["stopped"] == "best possible score reached"
        assert [row["score"] for row in summary["candidates"]] == [1 / 3, 1 / 3, 1]
        assert summary["selected"] == "candidate-0003"
        assert summary["budget"]["evaluations"]["used"] == 9
        assert summary["starts"] == {"researcher": 2}
        assert len(prompts) == 2
        resumed = launch.run_researchers(run)
        assert resumed["stopped"] == "best possible score reached"
        assert resumed["starts"] == {"researcher": 2} and resumed["proposals"] == []


def test_a_perfect_baseline_uses_no_researcher_start(example, monkeypatch):
    (example.directory / "task.py").write_text(MAX_TASK)
    (example.directory / "seed/value.json").write_text("10")
    prompts = fake_researcher(monkeypatch, [5])
    settings = example.settings(
        f"reviewer = false\n[limits]\ncandidates = 3\nevaluations = 9\nrepeats = 3\n[researcher]\n{AGENT}"
    )
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["stopped"] == "best possible score reached"
    assert summary["selected"] == "candidate-0001"
    assert summary["budget"]["evaluations"]["used"] == 3
    assert summary["starts"] == {"researcher": 0} and prompts == []


def test_an_ineligible_ceiling_score_does_not_stop_research(example, monkeypatch):
    (example.directory / "task.py").write_text(MAX_TASK.replace(
        'ari.Metric("success")', 'ari.Metric("success", maximum=0.5, bounds_scope="mean")'))
    prompts = fake_researcher(monkeypatch, [10, 5])
    settings = example.settings(
        f"reviewer = false\n[limits]\ncandidates = 3\nevaluations = 9\nrepeats = 3\n[researcher]\n{AGENT}"
    )
    run = launch.open_run(example.directory, settings, example.output, IMAGE)
    with run.research:
        summary = launch.run_researchers(run)
    assert summary["stopped"] == "candidate limit reached"
    assert summary["candidates"][1]["score"] == 1
    assert summary["selected"] == "candidate-0001"
    assert summary["starts"] == {"researcher": 2} and len(prompts) == 2


def test_recording_unchanged_files_finishes_an_unfinished_candidate_and_otherwise_refuses(example):
    broken = example.directory / "broken"
    broken.touch()
    (example.directory / "task.py").write_text(TASK.replace(
        "def evaluate(candidate, context):\n",
        "def evaluate(candidate, context):\n    if (Path(__file__).parent / 'broken').exists():\n"
        "        raise RuntimeError('grader is down')\n"))
    settings = example.settings("reviewer = false\n[limits]\ncandidates = 3\nevaluations = 3\n")
    run = launch.open_run(example.directory, settings, example.output, None)
    with run.research:
        assert launch.record_workspace(run)["status"] == "not_measured"
        broken.unlink()
        summary = launch.record_workspace(run)
        assert summary["status"] == "recorded" and summary["recorded"] == "candidate-0001"
        with pytest.raises(DuplicateCandidateError, match="identical to candidate-0001"):
            launch.record_workspace(run)
        assert len(run.research.candidates) == 1
        assert run.research.budget_summary()["evaluations"]["used"] == 2
