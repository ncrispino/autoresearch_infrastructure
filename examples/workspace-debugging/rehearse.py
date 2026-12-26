"""Run two researcher rounds of this task with a scripted stand-in. No model, container or cost.

    python examples/workspace-debugging/rehearse.py --output runs/rehearsal

The evaluations, records, limits and history are real. Only the researcher is
replaced. To rehearse your own task, copy this file beside it and change ``ROUNDS``.
"""

import argparse
import json
from pathlib import Path

from autoresearch_infrastructure import cli, launch

HERE = Path(__file__).parent
# What the stand-in does in each round: the files it writes and deletes, by path under /workspace.
ROUNDS = [
    {"write": {"candidate/keywords.json": {"refund": "billing", "password": "access", "invoice": "billing"},
               "analysis/first-look.md": "Missed: charge, locked."},
     "delete": ["candidate/NOTES.md"], "reads": ["/context/reference/labels.md"]},
    {"write": {"candidate/keywords.json": {"refund": "billing", "password": "access", "invoice": "billing",
                                           "charge": "billing", "locked": "access"},
               "analysis/first-look.md": "Both fixed."},
     "delete": [], "reads": ["/history/candidates/candidate-0002/artifacts/default/repeat-1/index.json"]},
]


class StandIn:
    """Edits the workspace as ``ROUNDS`` says, saves a trajectory of it, and submits."""

    def __init__(self):
        self.rounds = iter(ROUNDS)

    def run(self, prompt, *, workspace, evidence, recorder, **_):
        actions, calls = next(self.rounds), []
        for path in actions["reads"]:
            calls.append(("read", {"path": path}))
        for path, content in actions["write"].items():
            target = Path(workspace) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content if isinstance(content, str) else json.dumps(content, indent=2) + "\n")
            calls.append(("write", {"path": f"/workspace/{path}"}))
        for path in actions["delete"]:
            (Path(workspace) / path).unlink()
            calls.append(("shell", {"command": f"rm /workspace/{path}"}))
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "trajectory.json").write_text(json.dumps({
            "schema_version": "ATIF-v1.6", "session_id": "rehearsal", "agent": {"name": "stand-in", "version": "1"},
            "steps": [{"step_id": 1, "source": "user", "message": prompt},
                      {"step_id": 2, "source": "agent", "message": "Scripted edits", "tool_calls": [
                          {"tool_call_id": str(number), "function_name": name, "arguments": arguments}
                          for number, (name, arguments) in enumerate(calls)]}]}))
        recorder.dispatch_record_candidate("research", {
            "candidate": "workspace", "proposal": {"hypothesis": "More keywords", "mechanism": "Scripted"}})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, required=True, help="A new run directory")
    parser.add_argument("--config", type=Path, default=HERE / "run.toml", help="Run settings")
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"{args.output} already exists; a rehearsal needs a new directory")
    # The image is recorded but never started, because the stand-in replaces the agent.
    run = launch.open_run(HERE, args.config, args.output, "sha256:" + "0" * 64)
    with run.research:
        cli._print(launch.run_researchers(run, agent=StandIn()))


if __name__ == "__main__":
    main()
