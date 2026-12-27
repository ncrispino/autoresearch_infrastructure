"""The ``ari`` command: open a task, run it, and view the results."""

import argparse
import contextlib
import json
import math
import shlex
import sys
from pathlib import Path

from .file_limits import size
from .ledger import UNLIMITED


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ari", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    actions = {
        "check": "Open the task and settings and print the budget. Starts nothing.",
        "record": "Save the current workspace as a candidate, then review and evaluate it.",
        "run": "Measure the baseline, then start researchers until a budget runs out. May incur charges.",
        "resolve": "Settle paused evaluations after looking at them, then run or record again. Starts nothing.",
        "extend": "Continue a finished run in a new output with larger limits. Starts nothing.",
        "prepare": "Build or resolve the task's Harbor environments and record their images. Starts no agent.",
        "import": "Start a new run that reviews and evaluates a finished run's candidates again. Starts nothing.",
    }
    for name, summary in actions.items():
        command = commands.add_parser(name, help=summary, description=summary)
        command.add_argument("task", type=Path, help="A task file, or a directory containing task.py")
        command.add_argument("--output", type=Path, required=True, help="Run directory")
        command.add_argument("--config", type=Path, help="Run settings; default is run.toml beside the task")
        command.add_argument("--image", help="Immutable image ID for the researcher and reviewer")
        command.add_argument("--reviewer-image", help="Immutable image ID for the reviewer only")
        command.add_argument("--json", action="store_true", help="Print one JSON summary and no progress display")
        command.set_defaults(source=None)
        if name == "resolve":
            command.add_argument("--as", dest="decision", choices=("retry", "final"), required=True,
                                 help="retry: allow one more attempt. final: do not try it again")
            command.add_argument("--evaluation", action="append",
                                 help="A paused evaluation's name, as printed; repeatable. The default is all of them")
        if name in ("extend", "import"):
            command.add_argument("--from", dest="source", type=Path, required=True,
                                 help="The finished run directory to read; it is not modified")
    for name, summary in {
        "serve": "Browse the results of a run in a web browser, reading its files in place.",
        "view": "Export the results of a run as one self-contained HTML page.",
        "inspect": "Print the results of a run as JSON.",
        "sealed": "Print the held-out rewards a Harbor deliverable task recorded privately, as JSON.",
    }.items():
        command = commands.add_parser(name, help=summary, description=summary)
        command.add_argument("output", type=Path, help="A run directory or an experiment output")
        if name == "view":
            command.add_argument("--html", type=Path, required=True, help="A new file to write")
            command.add_argument("--max-mb", type=_megabytes,
                                 help="The most MB of agent trajectories the page may hold, or unlimited; default 50")
        if name == "serve":
            command.add_argument("--port", type=int, help="Port to listen on; default is the first free one from 8710")
            command.add_argument("--host", default="127.0.0.1",
                                 help="Address to listen on. The default accepts only this machine; there is no login")
        if name != "sealed":
            command.add_argument("--partial-evidence", type=Path,
                                 help="Inventory of partial native evidence approved by the controller")
    summary = "Copy the starting deliverable a Harbor task's image ships into a new directory, to use as the seed."
    command = commands.add_parser("extract-seed", help=summary, description=summary)
    command.add_argument("harbor_task", type=Path, help="A Harbor task directory")
    command.add_argument("--deliverable", required=True, help="The container path of the deliverable, such as /app/output")
    command.add_argument("--output", type=Path, required=True, help="A new directory to write the files into")
    command.add_argument("--image", help="An image ID to read instead of building the task's image")
    command.add_argument("--config", type=Path, help="Run settings whose [sandbox] to use instead of local Docker")
    summary = ("Show how a task's instruction.md became the researcher's instructions, part by part, from its "
               "split. Starts nothing.")
    command = commands.add_parser("instructions", help=summary, description=summary)
    command.add_argument("task", type=Path,
                         help="A task file, a directory containing task.py, or a run directory to read the plan of")
    command.add_argument("--config", type=Path, help="Run settings; default is run.toml beside the task")
    command.add_argument("--image", help="Immutable image ID for the researcher and reviewer")
    command.add_argument("--changes", action="store_true", help="Leave out the parts kept verbatim")
    command.add_argument("--rendered", action="store_true",
                         help="Print the instructions as the researcher sees them, after any transforms")
    args = parser.parse_args(argv)
    if args.command == "instructions":
        return _instructions(args)
    if args.command == "extract-seed":
        from .harbor_deliverable import extract_seed
        from .task import RunSettings

        try:
            sandbox = RunSettings.load(args.config).sandbox if args.config else None
            result = extract_seed(args.harbor_task, args.deliverable, args.output, image=args.image,
                                  sandbox=sandbox)
        except (ValueError, RuntimeError, OSError) as error:
            print(f"ari extract-seed: {type(error).__name__}: {error}", file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2))
        return 0 if result["problem"] is None else 1
    if args.command in actions:
        return _task_command(args)
    if args.command == "sealed":
        from .harbor_deliverable import sealed_rewards

        print(json.dumps(sealed_rewards(args.output), indent=2))
        return 0

    from .viewer import build_index, write_html_preview

    output = args.output / "research" if (args.output / "research/state.json").is_file() else args.output
    try:
        if args.command == "serve":
            from .serve import open_server

            with open_server(output, host=args.host, port=args.port,
                             partial_evidence=args.partial_evidence) as server:
                print(f"Browse the run at {server.url} (Ctrl+C to stop)", flush=True)
                with contextlib.suppress(KeyboardInterrupt):
                    server.serve_forever()
        elif args.command == "view":
            print(json.dumps(write_html_preview(output, args.html, partial_evidence=args.partial_evidence,
                                                max_bytes=args.max_mb and args.max_mb * 1_000_000)))
        else:
            print(json.dumps(build_index(output, partial_evidence=args.partial_evidence), indent=2))
    except (ValueError, OSError) as error:
        print(f"ari {args.command}: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    return 0


def _megabytes(text: str) -> float:
    value = math.inf if text == UNLIMITED else float(text)
    if not value > 0:
        raise ValueError(text)
    return value


def _instructions(args) -> int:
    import tempfile

    from . import instruction_split, launch

    try:
        if (args.task / "plan.json").is_file():  # a run: what it recorded
            plan = json.loads((args.task / "plan.json").read_text())
        else:  # a task: open it as `ari check` does, in a directory that is then deleted
            directory = args.task if args.task.is_dir() else args.task.parent
            config = args.config or (directory / "run.toml" if (directory / "run.toml").is_file() else None)
            with tempfile.TemporaryDirectory(prefix="ari-instructions-") as scratch:
                with contextlib.redirect_stdout(sys.stderr):
                    run = launch.open_run(args.task, config, Path(scratch) / "run", args.image)
                    run.research.close()
                plan = json.loads((Path(scratch) / "run/plan.json").read_text())
    except (ValueError, RuntimeError, OSError) as error:
        print(f"ari instructions: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    if args.rendered:
        print(plan["instructions"])
        return 0
    record = plan["inputs"].get("instruction_split")
    if record is None:
        print("This task has no split: instruction.md is the objective as written. "
              "--rendered prints the instructions in full.")
        return 0
    print(instruction_split.describe(record, changes_only=args.changes), end="")
    if plan["inputs"].get("transforms"):
        print(f"\n{len(plan['inputs']['transforms'])} transform(s) then change these; --rendered shows the result.")
    return 0


def _task_command(args) -> int:
    from . import launch
    from .progress import TerminalProgress

    directory = args.task if args.task.is_dir() else args.task.parent
    config = args.config or (directory / "run.toml" if (directory / "run.toml").is_file() else None)
    action = {"check": launch.check_run, "record": launch.record_workspace, "run": launch.run_researchers,
              "extend": launch.check_run, "import": launch.check_run, "prepare": launch.prepare_run,
              "resolve": lambda run: launch.resolve_run(run, args.decision, args.evaluation)}[args.command]
    try:
        with TerminalProgress(enabled=not args.json) as progress:
            run = launch.open_run(args.task, config, args.output, args.image, progress=progress,
                                  extends=args.source if args.command == "extend" else None,
                                  reevaluates=args.source if args.command == "import" else None,
                                  reviewer_image=args.reviewer_image)
            with run.research:
                if args.command in ("run", "record", "prepare"):
                    for warning in launch.planned_warnings(run):  # before anything is paid for
                        print("Warning:", warning, file=sys.stderr)
                if args.json:
                    # Harbor prints progress to stdout; --json promises one JSON document there.
                    with contextlib.redirect_stdout(sys.stderr):
                        summary = action(run)
                else:
                    summary = action(run)
    except (ValueError, RuntimeError, OSError) as error:
        print(f"ari {args.command}: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(summary))
    else:
        _print(summary)
    return 0 if summary["status"] in {"checked", "prepared", "recorded", "completed", "resolved"} else 1


def _used(used: int, limit: int | str) -> str:
    return f"{used} (unlimited)" if limit == UNLIMITED else f"{used} of {limit}"


def _print(summary: dict) -> None:
    reason = summary.get("error") or summary.get("stopped")
    print("Status:", summary["status"] + (f" ({reason})" if reason else ""))
    for row in summary["candidates"]:
        counts = row.get("evaluations")
        unfinished = counts and "; ".join(filter(None, (
            f"{counts['finished']} of {counts['scheduled']} evaluations finished, so no score",
            counts.get("unfinished"), row.get("detail"))))
        detail = row["metrics"] or unfinished or "; ".join(row["reasons"]) or row.get("detail") or row["error"] or ""
        print(f"  {row['candidate_id']}  {row['status']:<8}  {row['evaluation']:<11}  {detail}")
    for item in summary.get("paused_evaluations", ()):
        why = ": ".join(filter(None, (item["error"] or item["status"], item["message"])))
        print(f"Paused: {item['evaluation']}, attempt {item['attempt']} ({why}). Look at {item['path']}, then use "
              "ari resolve --as retry or --as final")
    print("Selected:", summary["selected"])
    budget = summary["budget"]
    for name in ("candidates", "evaluations"):
        print(f"{name.capitalize()}: {_used(budget[name]['used'], budget[name]['limit'])} used")
    candidates = budget["candidates"]
    if candidates["replacements"]["limit"]:
        print(f"Replacements: {_used(candidates['replacements']['used'], candidates['replacements']['limit'])} used "
              f"({candidates['saved']} candidates saved, {candidates['reviewer_rejections']} rejected by the reviewer)")
    if "starts" in summary:
        limits = summary["start_limits"]
        print("Agent starts:", ", ".join(f"{kind} {_used(used, limits[kind])}" for kind, used in summary["starts"].items()))
    print("Review:", summary["review"])
    if "probes" in summary:
        probes = summary["probes"]
        print("Probes:", ", ".join(f"{name} {used} used (up to {probes['limits_per_submission'][name]} before each "
                                   "submission)" for name, used in probes["used"].items()))
        print("Note:", probes["note"])
    if "template" in summary:
        print("Starting files: an unscored template (baseline = false)")
    if "extends" in summary:
        lineage = summary["extends"]
        print(f"Extends: {lineage['source']} ({len(lineage['imported_candidates'])} candidates imported)")
    if "reevaluates" in summary:
        source = summary["reevaluates"]
        print(f"Re-evaluates: {source['source']} ({len(source['pending'])} candidates still to evaluate)")
    if "file_limits" in summary:
        print("File limits:")
        for kind, words in summary["file_limits"].items():
            print(f"  {kind}: {words}")
    if "workspace_debugging" in summary:
        saved = summary["workspace_debugging"]
        print(f"Workspace debugging: on, {saved['rounds']} rounds saved, {size(saved['bytes'])} in {saved['path']}")
    for warning in summary.get("warnings", ()):
        print("Warning:", warning)
    print("Workspace:", summary["workspace"])
    print("Browse:", f"ari serve {shlex.quote(summary['output'])}")


if __name__ == "__main__":
    sys.exit(main())
