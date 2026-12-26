"""Opt-in workspace debugging: what each researcher round began and ended with. No model calls."""

import json
import runpy
import urllib.error
import urllib.request
from pathlib import Path
from threading import Thread

import pytest

import autoresearch_infrastructure as ari
from autoresearch_infrastructure import launch, workspace_debug
from autoresearch_infrastructure.serve import RunServer
from autoresearch_infrastructure.viewer import build_index, write_html_preview

EXAMPLE = Path(__file__).parents[1] / "examples/workspace-debugging"
IMAGE = "sha256:" + "0" * 64
StandIn = runpy.run_path(str(EXAMPLE / "rehearse.py"))["StandIn"]


def one_attempt(text):
    return text.replace('name = "codex"', 'max_attempts = 1\nname = "codex"', 1)


def rehearse(tmp_path, agent=None, *, change=lambda text: text, name="run"):
    config = tmp_path / f"{name}.toml"
    config.write_text(change((EXAMPLE / "run.toml").read_text()))
    run = launch.open_run(EXAMPLE, config, tmp_path / name, IMAGE)
    with run.research as research:
        return launch.run_researchers(run, agent=agent or StandIn()), research


def test_two_rounds_show_added_changed_and_deleted_files_and_an_unchanged_reference(tmp_path):
    summary, research = rehearse(tmp_path)
    assert [row["metrics"]["accuracy"] for row in summary["candidates"]] == pytest.approx([1 / 3, 2 / 3, 1])
    first, second = workspace_debug.rounds(research.root)
    assert first["changes"] == {"added": ["analysis/first-look.md"], "changed": ["candidate/keywords.json"],
                                "deleted": ["candidate/NOTES.md"]}
    assert second["changes"] == {"added": [], "deleted": [],
                                 "changed": ["analysis/first-look.md", "candidate/keywords.json"]}
    for record in (first, second):
        reference = record["mounts"]["/context"]
        assert set(reference["files"]) == {"reference/INDEX.md", "reference/labels.md", "reference/examples.json"}
        assert reference["changes"] == {"added": [], "changed": [], "deleted": []} and not record["errors"]
    # Files that were available are kept apart from files the agent's tool calls name.
    assert "/context/reference/labels.md" in first["named_by_agent"]
    assert "/context/reference/examples.json" not in first["named_by_agent"]
    assert "candidates/candidate-0002/artifacts/default/repeat-1/index.json" in second["mounts"]["/history"]["files"]
    # The private fixture is in the controller's records and nowhere in the debugging ones.
    assert list((research.root / "private").rglob("expected-labels.json"))
    saved = b"".join(path.read_bytes() for path in (research.root / "debug").rglob("*") if path.is_file())
    assert b"expected-labels" not in saved
    # Researchers are never given the debugging records.
    assert not any("debug" in name for record in (first, second) for name in record["mounts"]["/history"]["files"])
    assert summary["workspace_debugging"]["rounds"] == 2 and summary["workspace_debugging"]["bytes"] > 0


def test_equal_contents_are_stored_once(tmp_path):
    _, research = rehearse(tmp_path)
    objects = list((research.root / "debug/objects").iterdir())
    records = workspace_debug.rounds(research.root)
    listed = {entry["sha256"] for record in records for side in ("start", "end")
              for entry in record[side]["files"].values()}
    assert {path.name for path in objects} == listed
    assert sum(record["stored_bytes"] for record in records) == sum(path.stat().st_size for path in objects)


def test_without_debugging_nothing_is_written(tmp_path):
    summary, research = rehearse(tmp_path, change=lambda text: text.replace("workspace = true", "workspace = false"))
    assert not (research.root / "debug").exists() and "workspace_debugging" not in summary
    assert "workspaces" not in build_index(research.output)["sessions"][0]
    assert ari.RunSettings.parse({"reviewer": False}).debug == ari.Debug(workspace=False)


class Edits:
    """Runs one function on the workspace in each round, and submits nothing."""

    def __init__(self, *edits):
        self.edits = iter(edits)

    def run(self, prompt, *, workspace, **_):
        next(self.edits)(Path(workspace))


def test_a_failed_round_is_saved_with_what_it_left(tmp_path):
    def fail(workspace):
        (workspace / "half-done.txt").write_text("so far")
        raise RuntimeError("fixture failure")

    summary, research = rehearse(tmp_path, Edits(fail, lambda workspace: None), change=one_attempt)
    assert [item["status"] for item in summary["proposals"]] == ["failed", "completed"]
    first = workspace_debug.rounds(research.root)[0]
    assert first["status"] == "failed" and first["changes"]["added"] == ["half-done.txt"]
    assert first["named_by_agent"] is None  # no trajectory was saved, so nothing is claimed


def test_an_interrupted_round_keeps_how_it_began(tmp_path):
    def stop(workspace):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        rehearse(tmp_path, Edits(stop))
    root = tmp_path / "run/research/sessions/research"
    record = workspace_debug.rounds(root)[0]
    assert record["status"] == "interrupted" and "candidate/keywords.json" in record["start"]["files"]


def test_credentials_links_and_large_files_are_listed_without_their_content(tmp_path, monkeypatch):
    monkeypatch.setenv("FIXTURE_API_KEY", "fixture-value-0123456789")
    outside = tmp_path / "outside.txt"
    outside.write_text("not in the workspace")

    def edit(workspace):
        (workspace / ".env").write_text("A=hidden-one")
        (workspace / ".aws").mkdir()
        (workspace / ".aws/config").write_text("hidden-two")
        (workspace / "id.txt").write_text("-----BEGIN PRIVATE KEY-----\nhidden-three")
        # Across the boundary between two reads.
        (workspace / "log.txt").write_text("x" * (workspace_debug._CHUNK - 5) + "fixture-value-0123456789")
        (workspace / "link").symlink_to(outside)
        (workspace / "large.bin").write_bytes(b"\0" * 3_000)
        (workspace / "node_modules").mkdir()
        (workspace / "node_modules/x.js").write_text("generated")

    _, research = rehearse(tmp_path, Edits(edit, lambda workspace: None),
                           change=lambda text: text.replace("workspace = true", "workspace = true\nfile_mb = 0.002"))
    record = workspace_debug.rounds(research.root)[0]
    files = record["end"]["files"]
    for name in (".env", ".aws/config", "id.txt", "log.txt"):
        assert files[name]["not_saved"] == "it looks like a credential" and "sha256" not in files[name]
    assert files["link"] == {"not_saved": "a link"} and "over file_mb" in files["large.bin"]["not_saved"]
    assert record["end"]["skipped"] == ["node_modules/"]
    # A credential that changed is still reported as changed.
    assert {".env", "log.txt"} <= set(record["changes"]["added"])
    saved = b"".join(path.read_bytes() for path in (research.root / "debug").rglob("*") if path.is_file())
    for hidden in (b"hidden-", b"fixture-value", b"not in the workspace", b"generated"):
        assert hidden not in saved
    page = tmp_path / "page.html"
    write_html_preview(research.output, page)
    assert "fixture-value" not in page.read_text() and "hidden-" not in page.read_text()


def test_a_capture_problem_never_fails_the_round(tmp_path, monkeypatch):
    def broken(*_, **__):
        raise OSError("fixture disk error")

    monkeypatch.setattr(workspace_debug.WorkspaceRound, "_store", broken)
    summary, research = rehearse(tmp_path)
    assert summary["status"] == "completed" and summary["selected"] == "candidate-0003"
    first = workspace_debug.rounds(research.root)[0]
    entry = first["end"]["files"]["candidate/keywords.json"]
    assert entry["not_saved"] == "it could not be stored: OSError" and first["mounts"]["/context"]["files"]
    build_index(research.output)

    monkeypatch.setattr(workspace_debug.WorkspaceRound, "_tree", broken)
    summary, research = rehearse(tmp_path, name="worse")
    assert summary["status"] == "completed"
    assert "OSError: fixture disk error" in workspace_debug.rounds(research.root)[0]["errors"]
    build_index(research.output)


def test_an_environment_variable_that_is_not_text_does_not_stop_the_run(tmp_path, monkeypatch):
    monkeypatch.setenv("ODD_API_KEY", "\udcff\udcfe-fixture-value")
    summary, research = rehearse(tmp_path)
    assert summary["status"] == "completed" and workspace_debug.rounds(research.root)[0]["errors"] == []


def test_stopping_during_the_last_capture_keeps_the_accounting(tmp_path, monkeypatch):
    def stop(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(workspace_debug.WorkspaceRound, "_finish", stop)
    with pytest.raises(KeyboardInterrupt):
        rehearse(tmp_path)
    starts = json.loads((tmp_path / "run/starts.json").read_text())["starts"]
    assert [start["status"] for start in starts.values()] == ["completed"]
    log = tmp_path / "run/research/sessions/research/agent/researcher-starts.json"
    assert len(json.loads(log.read_text())["starts"]) == 1


def test_changes_are_right_beyond_the_listing_limit_and_for_odd_names(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_debug, "MAX_LISTED_FILES", 6)

    def fill(workspace):
        (workspace / "z").mkdir()
        for number in range(10):
            (workspace / f"z/f{number}").write_text(str(number))

    def edit(workspace):
        (workspace / "z/a").write_text("new")
        (workspace / "z/f9").write_text("edited")
        (workspace / "z/empty").touch()
        (workspace / "z" / b"bad\xff.txt".decode("utf-8", "surrogateescape")).write_text("odd")

    _, research = rehearse(tmp_path, Edits(fill, edit), change=one_attempt)
    record = workspace_debug.rounds(research.root)[1]
    assert record["changes"] == {"added": ["z/a", "z/bad\\xff.txt", "z/empty"], "changed": ["z/f9"], "deleted": []}
    assert {"z/a", "z/f9", "z/empty"} <= set(record["end"]["files"]) and len(record["end"]["files"]) == 6
    assert record["end"]["unlisted"] == 9 and record["status"] == "completed" and record["errors"] == []
    shown = build_index(research.output)["sessions"][0]["workspaces"][1]
    assert "/workspace/z/empty" in shown["without_diff"] and "+new" in shown["diff_patch"]


@pytest.mark.parametrize("name", [".credentials.json", "aws_credentials", "client_secret.json", "service_account.json",
                                  "api_key.txt", "prod.env", ".envrc", ".env.local", "server.pem", "AUTH.json"])
def test_credential_names(name):
    assert workspace_debug._SECRET_NAME.fullmatch(name)


@pytest.mark.parametrize("name", ["keywords.json", "tokenizer.json", "author.md", "environment.py", "keys.py"])
def test_ordinary_names_are_saved(name):
    assert not workspace_debug._SECRET_NAME.fullmatch(name)


def test_a_damaged_record_or_file_never_breaks_the_page(tmp_path):
    _, research = rehearse(tmp_path)
    paths = sorted((research.root / "debug/rounds").glob("*.json"), key=lambda path: json.loads(path.read_text())["round"])
    record = json.loads(paths[0].read_text())
    kept = record["end"]["files"]
    kept["no-hash.txt"], kept["no-size.txt"] = {"bytes": 3}, {"sha256": "c" * 64}
    paths[0].write_text(json.dumps(record))
    objects = sorted((research.root / "debug/objects").iterdir())
    objects[0].unlink()
    objects[1].write_text("edited")
    objects[2].unlink()
    objects[2].symlink_to("/etc/hostname")
    (research.root / "debug/rounds/broken.json").write_text("{")
    data = build_index(research.output)
    assert [saved["round"] for saved in data["sessions"][0]["workspaces"]] == [1, 2]
    assert any("broken.json" in warning for warning in data["warnings"])
    write_html_preview(research.output, tmp_path / "page.html")
    RunServer(research.output).server_close()


def test_an_extension_leaves_the_records_with_the_source(tmp_path):
    rehearse(tmp_path)
    config = tmp_path / "more.toml"
    config.write_text((tmp_path / "run.toml").read_text().replace("candidates = 3", "candidates = 4"))
    run = launch.open_run(EXAMPLE, config, tmp_path / "more", IMAGE, extends=tmp_path / "run")
    with run.research as research:
        assert len(research.candidates) == 3 and not (research.root / "debug").exists()


@pytest.mark.parametrize("command, named", [
    ("cat /workspace/candidate/a.py", {"/workspace/candidate/a.py"}),
    ("cd candidate && python a.py", {"/workspace/candidate/a.py"}),
    ("sed -n 1,5p notes/b.md.", {"/workspace/notes/b.md"}),
    ("cat candidate/*", set()),
])
def test_paths_in_tool_calls(command, named):
    document = {"steps": [{"tool_calls": [{"function_name": "shell", "arguments": {"command": command}}]}]}
    found = workspace_debug._paths_in(document, ["/workspace", "/workspace/candidate", "/context"],
                                      {"/workspace/candidate/a.py", "/workspace/notes/b.md"})
    assert found == named


def test_a_candidate_with_a_path_of_its_own_is_shown_there():
    assert workspace_debug.container_path("candidate/x.py", "/app/output") == "/app/output/x.py"
    assert workspace_debug.container_path("scratch/n.md", "/app/output") == "/workspace/n.md"
    assert workspace_debug.container_path("candidate/x.py", "/workspace/candidate") == "/workspace/candidate/x.py"


def test_the_viewer_compares_both_versions_and_serves_only_listed_files(tmp_path):
    _, research = rehearse(tmp_path)
    first = build_index(research.output)["sessions"][0]["workspaces"][0]
    files = {file["path"]: file for file in first["files"]}
    assert files["/workspace/candidate/NOTES.md"]["change"] == "deleted"
    assert files["/workspace/analysis/first-look.md"]["start"] is None
    assert '+  "password": "access",' in first["diff_patch"] and first["without_diff"] == []
    page = tmp_path / "page.html"
    write_html_preview(research.output, page)
    assert "Missed: charge, locked." in page.read_text() and "expected-labels" not in page.read_text()

    sha256 = files["/workspace/analysis/first-look.md"]["end"]["sha256"]
    (research.root / "debug/objects" / ("b" * 64)).write_text("unlisted")
    with RunServer(research.output) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        read = lambda name: json.load(urllib.request.urlopen(server.url + "api/research/workspace/" + name))  # noqa: E731
        assert read(sha256) == {"text": "Missed: charge, locked.", "bytes": 23}
        with pytest.raises(urllib.error.HTTPError, match="404"):
            read("b" * 64)
        (research.root / "debug/objects" / sha256).write_text("edited")
        with pytest.raises(urllib.error.HTTPError, match="409"):
            read(sha256)
        server.shutdown()
