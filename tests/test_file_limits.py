"""Configurable file limits: what an evaluation may save, and what the user is told about it. No model calls."""

import hashlib
import json

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import cli, launch, memory
from autoresearch_infrastructure.viewer import build_index, write_html_preview

IMAGE = "sha256:" + "a" * 64
PANEL = '''
from pathlib import Path

import autoresearch_infrastructure as ari

SCORE = ari.Metric("score")
FILES, SIZE = {files}, {size}


def evaluate(candidate, context):
    names = []
    for number in range(FILES):
        path = context.artifacts / f"traces/trial-{{number:02d}}.json"
        path.parent.mkdir(exist_ok=True)
        with path.open("wb") as stream:
            stream.write(f"trial {{number}}".encode())
            stream.truncate(SIZE)
        names.append(path)
    {extra}
    return ari.Evaluation({{SCORE: float((candidate / "value").read_text())}}, artifacts={named})


def task(run):
    return ari.Task(objective=SCORE, evaluator=evaluate, seed=Path(__file__).parent / "seed",
                    instructions="## Objective\\nRaise value.\\n\\n## Constraints\\n### Rules\\n- Hold one number.\\n",
                    expected_evidence={expected})
'''


@pytest.fixture
def panel(tmp_path):
    def make(files=32, size=3_500_000, *, named="names", extra="pass", expected=None):
        directory = tmp_path / "task"
        (directory / "seed").mkdir(parents=True, exist_ok=True)
        (directory / "seed/value").write_text("1")
        (directory / "task.py").write_text(PANEL.format(files=files, size=size, named=named, extra=extra,
                                                        expected=expected))
        return directory
    return make


def settings(tmp_path, text="", name="run.toml"):
    path = tmp_path / name
    path.write_text("reviewer = false\n" + text)
    return path


def record(task, config, output, **kwargs):
    run = launch.open_run(task, config, output, None, **kwargs)
    with run.research as research:
        return launch.record_workspace(run), research


def test_a_large_panel_fails_with_the_numbers_and_succeeds_with_a_larger_budget(tmp_path, panel):
    task = panel()  # 32 x 3.5 MB = 112 MB
    failed, research = record(task, settings(tmp_path), tmp_path / "small")
    row = failed["candidates"][0]
    assert failed["status"] == "not_measured" and row["metrics"] is None
    assert row["detail"] == (
        "artifacts/ is too large: its 32 files come to 112 MB, over the limit of 110 MB. The largest is "
        "traces/trial-00.json (3.5 MB). Raise evidence_total_mb under [files] in the run settings, "
        'or write "unlimited"')
    build = build_index(research.output)
    attempt = build["sessions"][0]["candidates"][0]["evidence"][0]["cells"][0]["trial_starts"][0]
    assert attempt["detail"] == row["detail"]

    larger = settings(tmp_path, "[files]\nevidence_total_mb = 200\n", "larger.toml")
    done, research = record(task, larger, tmp_path / "large")
    assert done["status"] == "recorded" and done["candidates"][0]["metrics"] == {"score": 1}
    assert json.loads((tmp_path / "large/plan.json").read_text())["settings"]["files"]["evidence_total_mb"] == 200
    # Every named trace reaches the next researcher byte for byte.
    view = tmp_path / "view"
    memory.prepare(research, ari.Memory(), number=1, parent_id="candidate-0001", repeats=1, preloaded=None, view=view)
    row = json.loads((view / "candidates/candidate-0001/scores.json").read_text())[0]
    assert len(row["artifacts"]) == 32
    saved = next((research.root / "history").rglob("trial-start-1/artifacts"))
    for name in row["artifacts"]:
        shown = view / "candidates/candidate-0001" / name
        original = saved / "traces" / shown.name
        assert hashlib.sha256(shown.read_bytes()).digest() == hashlib.sha256(original.read_bytes()).digest()


def test_a_failed_run_continues_with_larger_limits_through_extend(tmp_path, panel, capsys):
    task = panel(files=3, size=1_000)
    small = settings(tmp_path, "[files]\nevidence_total_mb = 0.002\n")
    record(task, small, tmp_path / "small")
    larger = settings(tmp_path, '[files]\nevidence_total_mb = "unlimited"\n', "larger.toml")
    with pytest.raises(ValueError, match="Run plan changed"):
        launch.open_run(task, larger, tmp_path / "small", None)
    run = launch.open_run(task, larger, tmp_path / "more", None, extends=tmp_path / "small")
    with run.research as research:
        research.record_candidate("candidate-0001")
        assert research.measured("candidate-0001")
        summary = run.summary("checked")
    assert "detail" not in summary["candidates"][0]
    # An extension may also go back to a smaller limit: saved evidence is checked by its hash alone.
    again = launch.open_run(task, small, tmp_path / "less", None, extends=tmp_path / "more")
    with again.research as research:
        assert research.measured("candidate-0001")
        assert [w for w in launch.file_warnings(again) if "close to the limit" in w]


def test_a_researcher_never_sees_the_message_and_private_files_are_not_named(tmp_path, panel):
    extra = '(context.private_artifacts / "answer-is-42.txt").write_text("x" * 5_000)'
    task = panel(files=1, size=10, extra=extra)
    summary, research = record(task, settings(tmp_path, "[files]\nevidence_file_mb = 0.001\n"), tmp_path / "run")
    detail = summary["candidates"][0]["detail"]
    assert "a file is 5.0 KB, over the limit of 1.0 KB" in detail and "answer" not in detail
    for layout in ("compact", "archive"):
        view = tmp_path / layout
        memory.prepare(research, ari.Memory(layout=layout, log=True), number=1, parent_id="candidate-0001", repeats=1,
                       preloaded=None, view=view)
        text = "".join(path.read_text() for path in view.rglob("*") if path.is_file())
        assert "FileLimitError" in text and "over the limit" not in text and "answer" not in text


def test_the_baseline_failure_says_which_limit(tmp_path, panel):
    task = panel(files=3, size=1_000)
    config = settings(tmp_path, '[files]\nevidence_files = 2\n[researcher]\nname = "codex"\nmodel_name = "openai/x"\n')
    run = launch.open_run(task, config, tmp_path / "run", IMAGE)
    with run.research:
        summary = launch.run_researchers(run, agent=object())
    assert "it holds 3 files, over the limit of 2" in summary["error"] and "ari extend" in summary["error"]


def test_check_shows_the_limits_and_warns_about_the_plan_before_anything_runs(tmp_path, panel, capsys):
    task = panel(expected="ari.ExpectedEvidence(files=32, file_mb=3.5)")
    assert cli.main(["check", str(task), "--output", str(tmp_path / "run"),
                     "--config", str(settings(tmp_path))]) == 0
    out = capsys.readouterr().out
    assert "evidence: 50 MB a file, 110 MB and 2,000 files for each evaluation" in out
    assert "context: 268.4 MB a file, 536.9 MB and 2,000 files" in out and "copied up to 10 MB" in out
    assert "Warning: One evaluation is expected to save 32 files of about 3.5 MB, 112 MB in total." in out
    assert "Raise evidence_total_mb under [files]" in out
    config = settings(tmp_path, '[files]\nevidence_total_mb = "unlimited"\n', "unlimited.toml")
    assert cli.main(["check", str(task), "--output", str(tmp_path / "other"), "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "Warning" not in out and "unlimited and 2,000 files" in out


def test_files_left_out_of_history_are_named_for_the_user(tmp_path, panel):
    task = panel(files=2, size=2_000, named=None)
    summary, _ = record(task, settings(tmp_path, "[files]\nhistory_file_mb = 0.001\n"), tmp_path / "run")
    assert len(summary["warnings"]) == 2
    assert "traces/trial-00.json is 2.0 KB" in summary["warnings"][0] and "history_file_mb" in summary["warnings"][0]


def test_context_has_its_own_limits_and_the_error_names_the_file(tmp_path, panel):
    task = panel()
    source = (task / "task.py").read_text().replace("expected_evidence=None", 'context={"notes.txt": "x" * 3_000}')
    (task / "task.py").write_text(source)
    with pytest.raises(ValueError, match=r"context/ is too large: notes.txt is 3.0 KB.*Raise context_file_mb"):
        launch.open_run(task, settings(tmp_path, "[files]\ncontext_file_mb = 0.001\n"), tmp_path / "run", None)
    assert not (tmp_path / "run").exists()


def test_a_trajectory_may_be_as_large_as_the_run_allows(tmp_path):
    def evaluate(candidate, context):
        path = context.artifacts / "trajectory.json"
        path.write_text(json.dumps({"schema_version": "ATIF-v1.6", "agent": {"name": "a"}, "steps": [],
                                    "extra": "x" * 3_000}))
        return ari.Evaluation({SCORE: 1.0}, trajectory=path)

    SCORE = ari.Metric("score")
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed/value").write_text("1")

    def run(name, **limits):
        with ari.Research(tmp_path / name, seed=tmp_path / "seed", objective=SCORE, evaluator=evaluate,
                          validity=lambda path, context: ari.Validity(), evaluation_config={},
                          files=ari.FileLimits(**limits)) as research:
            research.record_candidate()
            return research
    assert not run("small", evidence_file_mb=0.002).measured("candidate-0001")
    research = run("large")
    assert research.measured("candidate-0001")
    # The page's own limit is chosen when it is written.
    with pytest.raises(ValueError, match="--max-mb"):
        write_html_preview(research.output, tmp_path / "page.html", max_bytes=1_000)
    assert write_html_preview(research.output, tmp_path / "page.html", max_bytes=float("inf"))["trajectories"] == 1


@pytest.mark.parametrize("table", ["evidence_total_mb = 0", "evidence_files = 1.5", 'history_file_mb = "none"',
                                   "evidence_file_mb = true", "total = 3", "evidence_total_mb = inf"])
def test_wrong_limits_are_refused(table):
    with pytest.raises(ValueError, match=r"\[files\]"):
        ari.RunSettings.parse({"reviewer": False, **__import__("tomllib").loads("[files]\n" + table)})
