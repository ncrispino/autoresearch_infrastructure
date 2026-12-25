# Set up the workspace and look at each round

A researcher sees three directories. Decide what goes in each before writing the
instructions.

| Path | Access | Put here |
| --- | --- | --- |
| `/workspace/candidate` | Edit | Only the files that should change. A small candidate is easier to review and to compare. |
| `/workspace` | Edit | Nothing. It is the researcher's scratch space. |
| `/context` | Read | Reference material, from `Task(context=...)`, in a directory of its own |
| `/history` | Read | Nothing. ARI writes earlier candidates, scores and published files here. |

## A minimal layout

```text
my-task/
  task.py              the evaluator, the instructions and context={"reference": Path("reference")}
  run.toml             limits, agents, and while debugging, [debug] workspace = true
  seed/                the starting files, copied to /workspace/candidate
  reference/           read-only, mounted at /context/reference
    INDEX.md           one line for each file, and where full results appear
```

[examples/workspace-debugging](../../../examples/workspace-debugging/README.md) is
this layout, complete and small.

- Give one clear assignment: which file to change and which number should move.
- Keep references out of the seed. A file in the seed is part of every candidate,
  so the researcher may edit it and the reviewer must read it.
- Write an index and name it in the objective. It says what each reference file holds and
  points to full artifacts, so the researcher opens the right one instead of all of them.
- Keep graders, expected answers and credentials out of `seed/` and `context`. An evaluator
  saves such files in `context.private_artifacts`, which researchers never see.

## Which files the next researcher gets

Files in `context.artifacts` appear under `/history/candidates/<id>/artifacts/`.

- Without `Evaluation(artifacts=...)`, every file is copied except those over 10 MB,
  which are only listed.
- Name the files when some are over 10 MB, or when the directory also holds files that
  do not help. Then exactly the named files, and the trajectory, are copied, whatever their size.
- For many large traces, also save a short `index.json` that says which ones to open first.

## Rehearse without a model

This runs two researcher rounds with a scripted stand-in. The evaluations, limits and
history are real, and nothing is paid for:

```sh
python examples/workspace-debugging/rehearse.py --output runs/rehearsal
ari serve runs/rehearsal
```

For a new task, copy `rehearse.py` beside its `task.py` and change `ROUNDS` to edits that
make sense there. If its evaluator starts models or solver trials, those still
cost money: replace them with saved results first, or ask for approval.

Open "Workspace by round" on the page and check both rounds in the file tree.

Round 1:

- `/workspace/candidate` holds the starting files and nothing else.
- `/context` lists every reference the instructions mention, and no answer or credential.
- `/history` lists `candidate-0001` with the artifacts you expect.
- The changes are the ones the stand-in made.

Round 2:

- `/history` now lists `candidate-0002`, with its scores and named artifacts.
- `/workspace/candidate` starts from the selected candidate.
- Files outside `candidate/` are still there, unless the task uses `workspace="reset"`.
- `/context` is unchanged.

Then set `workspace = true` for the first real run too, with two or three candidates. A file marked "Named"
appears in one of the agent's tool calls. If the index is never named, the researcher
probably missed it, so mention it earlier in the objective. Turn the setting off for the
long run.

Use `ari serve` while a run is going or when it is large: it reads files in place, and a reload shows
progress. Use `ari view --html` for a page to keep or send. It holds 50 MB of
trajectories unless you pass `--max-mb`.

## File-budget checklist

Work it out for one evaluation: one candidate on one case and repeat. A panel inside
the evaluator counts as one evaluation.

1. Files: models x inputs x conditions x attempts, times the files each trial saves.
2. Size: that number times a typical file. Measure one real trajectory if you can.
   2 x 2 x 2 x 4 = 32 trajectories of 3.5 MB are 112 MB, over the default total of 110 MB.
3. Compare with the `File limits:` lines of `ari check`: 50 MB a file, 110 MB and 2,000 files
   by default. Leave room: trajectories grow with longer sessions.
4. Write the estimate in the task, `expected_evidence=ari.ExpectedEvidence(files=32, file_mb=3.5)`,
   so `ari check` warns when it does not fit.
5. If it does not fit, raise the key under `[files]`, or make the inputs `cases`
   of the task, so that each is an evaluation with its own limits.
6. Name every file over 10 MB that the next researcher needs.
7. Multiply by candidates, cases and repeats for the disk space of the whole run.
   `/history` holds another copy of the shown files while a researcher works.

Use `"unlimited"` only with a task and evaluator the user trusts. An opened run keeps its
limits. After a failure, continue with larger ones through `ari extend`; the
failed evaluation is run, and paid for, again.
