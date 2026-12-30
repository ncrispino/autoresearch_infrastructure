# Reference

This page describes the Python API, the `ari` command and the files they write.
To install ARI and run a first experiment, start with the [README](README.md). To
drive an experiment from your own Python, see
[Programmatic use](docs/programmatic.md).

```python
import autoresearch_infrastructure as ari
```

## Define a task in Python

Most tasks are a Harbor task directory with a short `task.py` that calls a
[Harbor base task](#harbor-base-tasks); start there. This section describes the
interface those base tasks are built on: `ari.Task`, with an evaluator that is a
Python function ARI calls on the host. Use it directly when no base task fits,
or for a small problem where a container would add nothing. It needs neither
Docker nor Harbor.

![task.py holds the task, run.toml says who runs it, and the ari commands read both and write the results. The researcher reads the objective and constraints you wrote, plus what is measured and how to submit, which ARI adds.](docs/assets/experiment-parts.svg)

A task is a file, `task.py`, that defines `task(run)` and returns an `ari.Task`.

```python
import autoresearch_infrastructure as ari

LENGTH = ari.Metric("length", direction="min")
INSTRUCTIONS = ari.Instructions(
    objective="Improve answer.txt so that the answer is shorter.",
    rules=["The answer is not empty.", "answer.txt stays the only file."],
)


def validity(candidate, context):
    text = (candidate / "answer.txt").read_text()
    return ari.Validity() if text.strip() else ari.Validity("invalid", ("Empty answer",))


def evaluate(candidate, context):
    text = (candidate / "answer.txt").read_text()
    (context.artifacts / "answer-copy.txt").write_text(text)
    return ari.Evaluation({LENGTH: len(text)})


def task(run):
    return ari.Task(
        instructions=INSTRUCTIONS,
        objective=LENGTH,
        evaluator=evaluate,
        validity=validity,
    )
```

This task needs a `seed/answer.txt` beside it. A candidate is one saved version
of the seed files, and both functions receive its directory. The unchanged seed
files are the baseline, saved as `candidate-0001`.

A task has four parts:

| Part | Meaning |
| --- | --- |
| `seed` | Directory of starting files. Paths are relative to the task file; the default is `seed/` beside it. |
| `instructions` | What the researcher is told: an `ari.Instructions(objective=..., rules=[...], environment=[...])`, or Markdown with `## Objective` and `## Constraints` (`### Rules`, `### Environment`). A `Path` names a Markdown file; the default is `instructions.md` beside the task file. ARI lays the instructions out the same way for every task and adds what the task already knows: the starting files, the metric and its direction, tie-breakers, bounds, and the number of cases and repeats. Do not restate the direction in prose. |
| `objective` | The `Metric` to improve, or an `Objective`: what is measured and how candidates are ranked. This is not the written goal in `Instructions.objective`. See [Metrics, objectives and bounds](#metrics-objectives-and-bounds). |
| `evaluator` | Measures one candidate on one case. See [Write an evaluator](#write-an-evaluator). |

Seven more are optional:

| Optional part | Meaning |
| --- | --- |
| `validity` | A function that decides the constraints code can decide exactly. It runs before the reviewer. See [Validity](#validity). |
| `cases` | Names of the cases: the fixed inputs every candidate is evaluated on. The default is one case named `default`. |
| `context` | Read-only files for the researcher, by file name under `/context`. A `Path` is copied, a string is written as text, and any other value is saved as JSON. Its size is bounded by the [file limits](#file-limits), by default 256 MiB per file, 512 MiB total and 2,000 regular files; symbolic links, hard-linked files and special files are rejected. |
| `environment` | An `ari.Environment`: a Harbor environment definition for the researcher's container, and whether files outside the candidate survive between starts. See [Researcher inputs](#researcher-inputs). |
| `memory` | An `ari.Memory`: which earlier candidates a researcher sees, preloaded records, and earlier researcher conversations. See [Researcher inputs](#researcher-inputs). |
| `presenter` | A function `(ResearcherInputs, Start) -> str` that writes the prompt of one start. The default, `ari.present`, is the standard layout. |
| `retry` | A function that says whether a failed evaluation is final, may be retried, or must pause. See [Retry failed evaluations](#retry-failed-evaluations). |

`task(run)` can read the run before it builds its evaluator. `run.settings` holds
the parsed run settings, `run.output` is the run directory and `run.image` is the
`--image` value. `task.py` can import modules beside it.

A [Harbor base task](#harbor-base-tasks) returns an `ari.Task` built this way,
with the Harbor task's grader as the evaluator.

## Run settings

Run settings are one TOML file, `run.toml`, with nine tables, and two switches
above them, `reviewer = false` and `baseline = false`:

| Table | Contents |
| --- | --- |
| `[limits]` | How much the run may do. The keys are listed below. |
| `[researcher]` | The Harbor agent that proposes candidates, as a Harbor `AgentConfig` table with a `model_name`. `max_attempts`, a positive integer, is how many finished sessions one proposal may take: 3 by default, and 1 for no retries. See [failed sessions](#commands). Leave the table out to propose candidates yourself with `ari record`. |
| `[reviewer]` | The Harbor agent that judges each candidate against the task's instructions. Leave it out to use the researcher's agent. |
| `[review]` | How review goes, when review is on. The keys are listed below. |
| `[probes]` | How many times a researcher may use each of the task's probes before each submission. See [Probes](#probes). |
| `[files]` | How large saved and provided files may be. See [File limits](#file-limits). |
| `[debug]` | `workspace = true` saves each researcher's files at the start and end of its round. Off by default. See [Look at each round](#look-at-each-round). |
| `[task]` | Values the task reads from `run.settings.task`. `[task.solver]` is the solver: the agent being evaluated, in tasks that evaluate one. |
| `[sandbox]` | Where containers run, when not on local Docker. See [Sandboxes](#sandboxes). |

| `[limits]` key | Default | Meaning |
| --- | --- | --- |
| `candidates` | 10 | Candidates the run may use, including the baseline. |
| `reviewer_replacements` | the value of `candidates`, or 0 without a reviewer | Drafts the reviewer rejected that may be replaced without using up a candidate. 0 turns this off. See [Replace rejected drafts](#replace-rejected-drafts). |
| `evaluations` | `"unlimited"` | Evaluations the run may start. See [The evaluation limit](#the-evaluation-limit). |
| `repeats` | 1 | Times each candidate is evaluated on each case. A candidate needs this many complete repeats before it can be selected. See [Repeats](#repeats). |
| `parallel` | 1 | Evaluations that run at the same time. |
| `evaluation_attempts` | 1 | Attempts one evaluation may take. Above 1 it needs the task's `retry` function. See [Retry failed evaluations](#retry-failed-evaluations). |

| `[review]` key | Default | Meaning |
| --- | --- | --- |
| `verdict_retries` | 2 | Extra reviewer starts, 0 to 5, that one review may use when the reviewer's verdict file cannot be read. See [The reviewer](#the-reviewer). |
| `rejected_baseline` | `"stop"` | What `ari run` does when the reviewer rejects the baseline. `"stop"` starts no researcher. `"continue"` evaluates the baseline anyway and starts researchers from it. |
| `trust_seed` | `false` | `true` accepts the unchanged starting files without a reviewer. See [Trust the starting files](#trust-the-starting-files). |

Review is on by default. To turn it off, write `reviewer = false` above the
tables. Then the task's `validity` function alone decides validity. Settings that have no
`[researcher]`, no `[reviewer]` and no `reviewer = false` are refused, and so is
running without a settings file.

The limits also fix the agent starts: at most one reviewer start for each candidate and
replacement, and up to `[researcher].max_attempts` researcher starts, 3 by default, for each
candidate after the baseline and each replacement used.
Verdict retries have
their own `reviewer_retry` starts, `verdict_retries` for each review, so they
never use a start meant for a later candidate. See
[Starts and the ledger](#starts-and-the-ledger).

The researcher's timeout (`override_timeout_sec`) defaults to the task's own
limit when it has one, as a Harbor task's `[agent] timeout_sec` is for
`harbor_deliverable`, and otherwise to 600 seconds. The reviewer's defaults to 240. The reviewer's maximum is 7200 seconds. The researcher's is
86400, a day, for one session that makes every proposal of a run; see
[A benchmark's time budget](#a-benchmarks-time-budget). A reviewer that defaults
to the researcher's agent cannot inherit a timeout over 7200, so give it its own
`[reviewer]` table. The researcher must be a Harbor agent
that supports MCP servers and ATIF trajectories. Credentials and agent options
use Harbor's own configuration. The
[curve-fitting settings](examples/curve-fitting/run.toml) are a complete example
with agents, and [local.toml](examples/curve-fitting/local.toml) is one without.

### Start from a template

By default `ari run` measures the unchanged starting files first, as the baseline
`candidate-0001`. Some tasks have nothing to measure yet: the starting files are a
scaffold, and a researcher writes the first working solution. For those, write this
above the tables:

```toml
baseline = false
```

- The starting files are then a template. They are frozen and hashed as usual, but are
  never a candidate: they use no candidate, review or evaluation, have no score and
  cannot be selected. They may fail the task's validity function.
- `candidates` counts only real submissions, and each may have a researcher start. So
  `candidates = 1` allows one researcher to submit one solution.
- Every researcher starts from the template until a candidate is selected, and from
  the selected candidate after that. If none qualifies, `selected` is null.
- Submitting the template unedited is refused and uses no candidate.
- A candidate made from the template has the parent `"seed"`. The run summary has a
  `template` entry with its hash, and the viewer says that there is no baseline.
- `rejected_baseline` and `trust_seed` are about the baseline, so they are refused here.
- The switch is part of the experiment's setup. Reopening or extending a run with a
  different one is refused, and `ari import` needs both runs to use the same.

`ari record` works the same way: the first call needs an edited workspace. In Python,
pass `ari.Research(..., baseline=False)`.

### The evaluation limit

By default a run may start any number of evaluations, because the other limits
already bound it: `candidates` x cases x `repeats` when none fails. Agent starts,
a `score_ceiling` or `target` and any limit your evaluator sets itself still apply too. To
cap the total, set `evaluations` to a number, or `ari.Limits(max_evaluations=12)`
in Python; a candidate that no longer fits is not started.

Evaluations are counted and saved either way, failed ones included, and shown as
`300 (unlimited)`. ARI does not retry a failed evaluation by itself, unless the task
[decides retries](#retry-failed-evaluations). Each time you rerun the command to
finish one, it is evaluated and counted again.

Without a number, `run.settings.limits.max_evaluations` is the text
`"unlimited"`, which `run.starts(...)` accepts as a limit. A task that computes with it, for example to
size a budget of its own, should use a number from `[task]` instead. `ari extend`
can go from a number to `"unlimited"`, but not back.

### File limits

ARI bounds the files it hashes, saves and copies. `ari check` prints the limits in
force. Sizes are in MB (1,000,000 bytes), and any value may be `"unlimited"`:

| `[files]` key | Default | What it bounds | Over the limit |
| --- | --- | --- | --- |
| `evidence_file_mb` | 50 | One file an evaluation saves, its trajectory included | The evaluation fails |
| `evidence_total_mb` | 110 | All files of one evaluation | The evaluation fails |
| `evidence_files` | 2000 | How many files one evaluation saves | The evaluation fails |
| `context_file_mb` | 268.4 (256 MiB) | One file agents are given: context, preloaded memory, a Harbor environment, files kept between starts | The run does not open; files kept between starts are not kept |
| `context_total_mb` | 536.9 (512 MiB) | All files of one such directory | The same |
| `context_files` | 2000 | How many files one such directory holds | The same |
| `history_file_mb` | 10 | One evaluation file copied to `/history` that the evaluator did not name | Researchers see it listed, not its content |

```toml
[files]
evidence_total_mb = 200    # a panel of 32 trajectories of about 3.5 MB is 112 MB
```

The evidence limits apply to `context.artifacts` and to `context.private_artifacts`
separately, and to each evaluation, not to the whole run. ARI can only check them
when the evaluator returns, after its trials ran, so say in the task what one
evaluation will save. `ari check` then warns if that would not fit, and so does
`ari run` before it starts:

```python
ari.Task(..., expected_evidence=ari.ExpectedEvidence(files=32, file_mb=3.5))
```

An error names the file or the total, its size, the limit and the key to raise. For a
failed evaluation it is the candidate's `detail` in `summary.json`, and the run page
shows it. Researchers see only `FileLimitError`, and a private file's name is left out.
The summary also has `warnings`, for an evaluation above 80% of the total and for
each file that was left out of `/history`.

The limits are saved in `plan.json`, so an opened run keeps them. To change them,
continue in a new directory with [`ari extend`](#extend-a-finished-run); they do not
affect saved evidence. An evaluation that failed over a limit is run again there, and paid for again.
In Python, pass `ari.Research(..., files=ari.FileLimits(evidence_total_mb=200))`.

`"unlimited"` suits a run whose task and evaluator you trust: nothing then stops an
evaluation from filling the disk. These settings do not cover the size of a candidate
(see [What ARI does not do](#what-ari-does-not-do)), Harbor's own trajectories of
the researcher and reviewer (50 MB), or the Harbor tasks that `harbor_task_files` and
`harbor_harness` read (8 MB a file, 100 MB in total). The size of an exported page is an option of
[`ari view`](#viewer).

### Look at each round

While you debug a new task, save what every researcher had when its round began and
what it left:

```toml
[debug]
workspace = true
# file_mb = 10      # a larger file is listed, but its content is not saved
```

The run page then has a section "Workspace by round". Choose a round to see
its files as a tree: the workspace first, then the read-only `/context` and `/history`.
Beside the tree are all changes of the round. Choose a workspace file to see only its changes, or its
start or end version. A round that failed is saved
too. One that was interrupted keeps at least how it began.

- A file marked "Named" has its path in one of the agent's tool calls. The others were available.
  A command such as `cat *` reads files without naming them, so an unmarked file may
  still have been read.
- `/workspace` is saved with its contents, and each distinct content only once. `/context` and `/history` are listed by
  name, size and hash, since the run already holds them. Generated
  directories such as `.git` and `node_modules` are named and skipped.
- Files that look like credentials are listed without content or hash: names such as
  `.env` and `*.pem`, private keys, and any file that holds the value of one of ARI's own
  environment variables named like a key, token or password. This is a precaution, not a guarantee, so
  look at a page before you send it.
- The evaluator's private files are never in the workspace, so they are never saved here.
  Researchers are never given these records.
- With a remote sandbox the workspace is copied back when the session ends. If that fails, the end
  shows the files ARI still had.
- A list holds at most 5,000 files, the changed ones first, and says how many it leaves out.
- `ari extend` leaves the source's records with the source.

The records are in `debug/` beside the run's `history/`, and the summary says how much
space they take. Nothing is written when the setting is off. To try a task without a model, see
[examples/workspace-debugging](examples/workspace-debugging/README.md).

### Probes

A probe is a low-fidelity check that a researcher runs on unfinished work, to see
whether it is on the right track before it submits. A task may offer any number of
them, each with its own name, function and limit:

![A task defines two probes, quick and try_text, each with its own function and limit, and a check_text function that raises an error for a bad input. A researcher calls them with the run_probe tool, giving the probe's name and sometimes an input file, and the reply holds the result and the uses left. It runs them on its draft: each use counts against that probe's limit, a bad input is refused and costs nothing, and none is an evaluation. It then submits one candidate, which is evaluated and can be selected, and the limits start again.](docs/assets/probes.svg)

```python
def quick(candidate, context):
    """Two easy cases instead of twenty."""
    return ari.Evaluation({SCORE: score(candidate, cases=EASY)})


def ask(candidate, context):
    """Try one prompt of the researcher's own."""
    prompt = json.loads(context.input.read_text())["prompt"]
    return {"answer": call_model(candidate, prompt)}


def check_prompt(candidate, context):
    if not json.loads(context.input.read_text()).get("prompt"):
        raise ValueError("The input needs a prompt")


ari.Task(..., probes={
    "quick": ari.Probe(quick, "Score two easy cases.", limit=5),
    "ask": ari.Probe(ask, "Send the current agent one prompt.", limit=20,
                     input='{"prompt": text}', check=check_prompt),
})
```

| `ari.Probe` field | Meaning |
| --- | --- |
| `run` | `(candidate, context)`, trusted code that ARI calls on the host, as it calls an evaluator. It returns an `ari.Evaluation`, with any metrics, or a JSON object of at most 100 KB. |
| `description` | What the researcher is told the probe does. |
| `limit` | Times a researcher may use it before each submission. The default is 10. Each submission starts the count again. |
| `input` | What the researcher's input file must hold, for a probe that takes one. Without it, an input file is refused. The file may hold at most 1 MB. |
| `check` | `(candidate, context)`, run before the probe. Raise an error to refuse a bad input. |

A plain function works in place of an `ari.Probe` and gets the defaults. Run
settings can change the limits by name, and 0 turns a probe off:

```toml
[probes]
quick = 3
ask = 0
```

`candidate` is a frozen copy of the researcher's current files, made under the same
rules as a submission. `context` is an [evaluator's context](#write-an-evaluator)
with one more field, `input`, the copied input file or `None`. `context.task` is the
first case, so a probe can call the task's own evaluator with
`dataclasses.replace(context, task="case-1")`. A base function returns an
`ari.Task`, so `dataclasses.replace(task, probes={...})` adds probes to it.

The researcher sees each probe's description and limit in its prompt, and runs one with the
`run_probe` tool. The reply holds the result. `/history/probes/<id>/` keeps
`result.json`, the files probed, the input and what the probe saved in
`context.artifacts`. Files in `context.private_artifacts` and an `Evaluation`'s
`metadata` are kept from researchers. With the default memory, later researchers see
earlier probes too; when [`Memory.history`](#memory) is limited, each session sees only its own.

What uses up a limit:

- **Refused before it runs: nothing.** An unknown probe, a missing, unreadable or
  oversized input, files that could not be submitted, or an error from `check`.
- **Started: one use**, also when it then fails. A failed probe leaves its error in the
  records and no result in history.

A probe uses no candidate, review or evaluation and never affects selection. It is recorded
in `probes.json`, with its input's hash and its code's identity. ARI does not count what
the probe itself calls: a paid model call in one costs money each time. A probe that
calls a Harbor evaluator uses that evaluator's own starts.

> **Do not compare runs by their number of evaluations when probes are on.** A
> researcher limited to 20 evaluations can test many more ideas through probes, so "20
> evaluations each" is not an equal budget for two models or harnesses.
> `summary.json`, `ari` and the results page show how many probes were used and repeat
> this note.

A probe also tells the researcher something about the grader. The closer it is to the
real evaluation, the more a researcher can tune against it, so probe with other cases
than the ones you score.

Changing `[probes]` needs a new run directory or `ari extend`. The probes' code is part of
`task.py`, so changing it needs a new run directory.

### Sandboxes

By default every container runs on local Docker. A `[sandbox]` table moves them
to any environment Harbor supports, such as Modal:

```toml
[sandbox]
type = "modal"

[sandbox.kwargs]                # optional; passed to Harbor's environment as they are
app_name = "my-study"
sandbox_timeout_secs = 14400
```

| `[sandbox]` key | Meaning |
| --- | --- |
| `type` | A Harbor environment type, from [the list below](#sandbox-types). `docker` is the default. |
| `import_path` | An environment class of your own, as `"module:Class"`, instead of `type`. |
| `kwargs` | That environment's options, as `--ek` gives them to Harbor. They are saved in `plan.json`, so write no secrets here. |
| `cpu_enforcement_policy`, `memory_enforcement_policy` | As in a Harbor job. |

For Modal, install the package's `modal` extra and sign in with `modal token
new`, or set `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`. For another provider,
install Harbor's extra for it, such as `harbor[daytona]==0.24.0`. `ari prepare`
and `ari run` check the package, the credentials and the options first, so a
missing one costs no start. `ari check` does not.

These run in the sandbox: the researcher, the reviewer, the graders of
`harbor_deliverable`, the trials of `harbor_task_files`, and anything your own
evaluator starts with `run.sandbox.run(...)`. `harbor_harness` still runs its
solver sessions on local Docker and refuses a `[sandbox]`. The controller, the
ledger and Python evaluators stay on the host.

What differs from local Docker:

- **Images.** A provider cannot use an image that only your machine has. Give
  `--image`, `[task] image` and `[task] grader_image` as
  `repository@sha256:...`, or let the provider build the task's Dockerfile.
  Images need `tar`, `gzip` and `bash`, and the researcher's needs `python`.
- **Builds.** ARI records the digest of the Dockerfile and its files, not of a
  built image. The provider may build it again during a run, so a Dockerfile
  that downloads unpinned packages can change. Use a pushed image to rule that out.
- **Files.** Nothing is mounted. Inputs are uploaded, and the workspace is
  downloaded at each submission and at the end. A session can edit its copy
  of `/history` or a grader its copy of the candidate; the originals do not
  change. Links that point outside the workspace are not downloaded.
  `sandbox.json` in the start's evidence lists them, with any connection errors.
- **Isolation.** It is the provider's. ARI's read-only root filesystem, dropped
  capabilities and process limit do not apply, and an agent is usually root in its
  own container. Graders still have no network unless `network=True`.
  `capabilities` cannot be set.
- **CPUs.** The task's request is not compared with this machine.
- **Leftovers.** If `ari` is killed, a container may run until the provider's own
  limit, which Harbor sets to 24 hours on Modal. Lower it with
  `sandbox_timeout_secs`, but keep it longer than a researcher's session.

The sandbox is part of what makes results comparable, so `ari extend` refuses a
different one.

#### Sandbox types

These are the types in Harbor 0.24.0, the version ARI pins. ARI passes each one
through in the same way, but its tests cover only the calls it makes to Modal, with
Modal's SDK replaced. **No type has been tried with ARI on its real service yet**,
so do a small run first. Install the extra as `harbor[<extra>]==0.24.0`.

Hosted sandboxes:

| `type` | Service | Extra | Credentials |
| --- | --- | --- | --- |
| `modal` | Modal | `modal` | `modal token new`, or `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` |
| `daytona` | Daytona | `daytona` | `DAYTONA_API_KEY` |
| `e2b` | E2B | `e2b` | `E2B_API_KEY` |
| `runloop` | Runloop | `runloop` | `RUNLOOP_API_KEY` |
| `beam` | Beam | `beam` | `beam login`, or `BEAM_TOKEN` |
| `blaxel` | Blaxel | `blaxel` | `BL_WORKSPACE` and `BL_API_KEY` |
| `cwsandbox` | CoreWeave Sandbox | `cwsandbox` | See the provider |
| `hf-sandbox` | Hugging Face | `hf-sandbox` | `hf auth login`, or `HF_TOKEN` |
| `hyperbrowser` | Hyperbrowser | `hyperbrowser` | `HYPERBROWSER_API_KEY` |
| `islo` | ISLO | `islo` | `ISLO_API_KEY` |
| `langsmith` | LangSmith | `langsmith` | `LANGSMITH_API_KEY` |
| `mosaic` | Mosaic Sandbox | `mosaic` | `mos login`, or `MOSAIC_API_TOKEN` |
| `novita` | Novita | `novita` | `NOVITA_API_KEY` |
| `prime` | Prime Intellect | `prime` | See the provider |
| `runta` | Runta | `runta` | `RUNTA_TOKEN` |
| `smol` | Smol, on this machine or in Smol Cloud | `smol` | See the provider |
| `tensorlake` | TensorLake | `tensorlake` | `TENSORLAKE_API_KEY` |
| `vercel` | Vercel Sandbox | `vercel` | `VERCEL_TOKEN` |
| `use-computer` | use.computer desktops | `use-computer` | See the provider |
| `cua-cloud` | Cua Cloud desktops | `cua` | See the provider |

Your own cloud account, cluster or server:

| `type` | Runs on | Extra |
| --- | --- | --- |
| `ec2` | Amazon EC2 | `ec2` |
| `gke` | Google Kubernetes Engine | `gke` |
| `ack` | Any Kubernetes cluster in your kubeconfig. Images are built locally and pushed to your registry | |
| `openshift` | OpenShift, through `oc` | |
| `skypilot` | SkyPilot | `skypilot` |
| `opensandbox` | An OpenSandbox server, named by `OPENSANDBOX_DOMAIN` | `opensandbox` |

This machine, without a cloud: `docker`, `podman`, `singularity`,
`apple-container` (Macs with Apple silicon) and `kata` (Linux with KVM).

Two limits rule some of these out:

- **Graders need the network off.** `ack`, `apple-container`, `cua-cloud`,
  `hf-sandbox`, `openshift`, `singularity` and `use-computer` do not offer that in
  Harbor, and neither does `gke` for a single container, so Harbor refuses the
  grader unless the task sets `network=True`.
- **Some need a prebuilt image.** `cwsandbox` and `opensandbox` do not build a
  Dockerfile, so give them a pushed image.

## Commands

| Command | What it does |
| --- | --- |
| `ari check TASK --output DIR` | Opens the task and prints its budget and who reviews. Starts nothing. |
| `ari record TASK --output DIR` | Saves the workspace as a candidate, then reviews and evaluates it. Use it for your own edits. |
| `ari run TASK --output DIR` | Evaluates the baseline, unless the settings say [`baseline = false`](#start-from-a-template), then starts researchers until a budget runs out or the [best possible score or target](#metrics-objectives-and-bounds) is reached. This calls your models. |
| `ari resolve TASK --output DIR --as retry\|final` | Settles evaluations that [paused](#retry-failed-evaluations). Starts nothing; run the earlier command again to go on. |
| `ari extend TASK --from SRC --output DIR` | Continues the finished run `SRC` in a new directory with the larger limits of `--config`. Starts nothing; run `ari run` on `DIR` next. See [Extend a finished run](#extend-a-finished-run). |
| `ari import TASK --from SRC --output DIR` | Starts a new run that reviews and evaluates the candidates of `SRC` again under this task. Starts nothing; `ari run` on `DIR` does the work. |
| `ari prepare TASK --output DIR` | Builds or resolves the task's Harbor environments and, for a Harbor deliverable task, its grader image, and records them. It also checks that the seed is what the task's image ships. Starts no agent. `run` and `record` do this first themselves. |
| `ari extract-seed HARBOR_TASK --deliverable PATH --output DIR` | Copies what a Harbor task's image holds at `PATH` into the new directory `DIR`, to use as the seed when importing the task. Builds the image and starts nothing. |
| `ari serve DIR` | Opens a local, read-only server to browse the results in a web browser. See [Viewer](#viewer). |
| `ari view DIR --html FILE [--max-mb N]` | Exports the results as one self-contained HTML page. `FILE` must not exist yet. |
| `ari inspect DIR` | Prints the results as JSON. |
| `ari sealed DIR` | Prints the held-out rewards that a [Harbor deliverable task](#improve-a-harbor-tasks-deliverable) recorded privately. |
| `ari instructions TASK_OR_RUN [--changes] [--rendered]` | Shows how a task's `instruction.md` became the researcher's instructions: one hunk per part of its split, with the source's words as `-` lines, the words used instead as `+` lines, and the reason. `--changes` leaves out the verbatim parts; `--rendered` prints the instructions as the researcher sees them, after any transforms. Given a run directory, it reads what that run's plan recorded. Starts nothing. |

`TASK` is a directory containing `task.py`, or the file itself. `DIR` is the run
directory. The commands that open a task also take:

- `--config FILE`: the run settings. The default is `run.toml` beside the task.
- `--image ID`: the container image for the researcher and reviewer, required
  when the settings have either. A researcher with a Harbor `environment`, or a
  reviewer with a `review_environment`, does not use it.
- `--reviewer-image ID`: a separate image for the reviewer. Without it the
  reviewer uses `--image`, as before. It must be an image ID (`sha256:...`) or a digest
  (`repository@sha256:...`), so a moved tag cannot change a run.
- `--json`: print one JSON summary and turn off the progress display.

These commands print a `Review:` line that says what decides validity in this
run: `the task's validity function, then a reviewer`, `the task's validity function`,
`a reviewer` or `off`.

If the baseline is invalid or not fully measured, `ari run` starts no researcher.
With `rejected_baseline = "continue"` under `[review]`, a baseline that the
reviewer rejected is evaluated anyway. It stays invalid and is never selected,
and researchers start from it, with the reviewer's reasons in `/history` as for
any rejected candidate, so the first candidates can fix what the reviewer found.
A baseline that the task's `validity` function rejects, or whose review could
not finish, still stops the run.
Each researcher works on a copy of the selected candidate and may submit one
candidate. The run stops when the candidates, the evaluations or the starts of
either agent run out. Running the command again continues with the budget that
is left.

A finished researcher trial that fails, or a clean exit without a candidate,
can start a fresh researcher up to `[researcher].max_attempts` times for the
same proposal, 3 by default. Each retry's prompt names the earlier read-only logs under
`/previous-attempts/1/`, `/previous-attempts/2/`, and the latest safe draft
under `/previous-draft/` when one was saved. Logs stay as files rather than
being inserted into the prompt. A start whose Harbor ending cannot be
confirmed stops the run for inspection. It uses a start but is not one of the attempts,
and running the command again continues, also after you stopped a run yourself. When every
attempt ended without a candidate the run stops; `ari extend` with a larger `max_attempts` continues it.
A retry sees the earlier attempts at the same proposal whatever the task's `Memory` says.
With `max_attempts = 1` nothing is retried: the next researcher sees nothing of a failed session, and the
run goes on after any ending. Use it when you compare researchers and each should get one try. A submitted candidate ends that
proposal's retry chain even if its researcher later exits with an error.

The first command to open a run directory writes `plan.json`: the settings, the
image, the instructions, and hashes of the task file, the context files and the
package source. Opening the directory again after any of these changed fails
with `Run plan changed; use a fresh output`, so editing the settings cannot reset
a budget. ARI also rehashes the copied `context/` tree before reusing it, so
tampering with a run's staged context blocks resume.

The exit status is 0 on success, 1 when a recorded candidate was not measured or
a run failed or paused, and 2 when the task or settings could not be opened.

### Replace rejected drafts

A draft that the reviewer rejects was never evaluated, so by default it does not use up a
candidate. `reviewer_replacements` under `[limits]` says how many times that may happen. It
defaults to `candidates`: with `candidates = 10` a run saves at most 20 drafts and uses at
most 10 candidates. Up to twice as many drafts may then be written and reviewed. Write 0
to count every draft.

- **The same session fixes the draft.** Its files stay as they are, the reply gives the reviewer's
  reasons, and `next` says that the draft may be replaced. The researcher edits and submits
  again. The next candidate then starts in the usual way: in a new session, or in the same
  one when the task's `Memory` continues the conversation.
- **The session waits for each review** while replacements are left, and that time counts
  against the researcher's timeout. Allow for the reviewer's timeout when you set it.
- **A session that ends without fixing its draft** leaves the replacement to the next session, which
  starts from the selected candidate. Each replacement used allows `max_attempts` more researcher starts.
- **Only a reviewer's final rejection counts,** and only before any evaluation started. The
  baseline, a rejection by the task's `validity` function, a review that could not
  finish, a rejected candidate that was measured, and a failed or incomplete
  evaluation all use a candidate. So does every candidate that `ari import` records again.
- **Every rejected draft is kept,** with its own ID, files, verdict and transcript.

The number used is worked out from the saved verdicts, so running a command again never grants
the same replacement twice. The summary's `budget.candidates`, `/history/index.json`, the reply to
a submission and the viewer show candidates `saved` and `used`, `reviewer_rejections` and `replacements`.
A run directory opened by an earlier version cannot be continued with this one, as after any package change, so no saved run changes its limits.

### Extend a finished run

Three ways to reuse a run differ in what they keep:

| You want | Use | What happens |
| --- | --- | --- |
| To finish the budget a run already has | `ari run` on the same directory | Same-plan resume. Any change to the plan is refused. |
| More candidates or evaluations than a finished run allowed | `ari extend` into a new directory | The source is copied and verified. Its candidates keep their IDs, parents, reviews, measurements and selection, and their evidence is reused without new calls. |
| To judge saved candidates under a changed evaluator or rules | `ari import` into a new directory | The source's candidates are recorded again with the same IDs, parents and proposals, then reviewed and evaluated under the new task before any researcher starts. No evidence is reused, and the new run's limits pay for it. |

```sh
ari extend examples/curve-fitting --from runs/curve --output runs/curve-more --config more.toml
ari run examples/curve-fitting --output runs/curve-more
```

The limits in `more.toml` are cumulative totals, not additions, and may not be
lower than the source's. That includes `reviewer_replacements`, which also covers drafts the
reviewer rejected in the source. Every start the source used, including failed starts
and starts of unknown cost, stays counted. The next researcher starts from the
imported selected candidate and sees the imported history under `/history`.

Evidence is reused only if everything it depends on is unchanged: the task file,
the image, the `[reviewer]` and `[task]` tables, the repeat limits, the
instructions, the context and the package source. Otherwise `ari extend` names
the fields that changed and creates nothing. The researcher's own settings,
`[researcher]`, the memory, the environment and the presenter may change.

Before the new directory is usable, ARI checks every snapshot, result and
artifact of the source against its saved hash. A tampered source, or one with an
interrupted evaluation, is refused and leaves no new directory. The source is
only read. Its `plan.json` and `starts.json` are bound into the new plan, so
reopening the extension after the source changed is refused. The viewer shows
the source and marks imported candidates.

`ari import` needs the source's baseline to equal the task's starting files and
limits large enough for every source candidate. Each snapshot is checked against
its saved hash first. Re-recorded candidates keep the source's proposal, with
`reevaluated_from` added. Reopening the new directory finds its source in
`plan.json`, refuses a changed source, and continues any re-evaluation that was
interrupted.

## Run directory

```text
DIR/
  plan.json          the task, settings and researcher inputs this run was opened with
  starts.json        the ledger, when the run has agents
  context/           the researcher's read-only files
  memory/preloaded/  preloaded records, when the memory has them
  environment/       the researcher's Harbor environment, when the task has one
  review-environment/  the reviewer's Harbor environment, when the task has one
  prepared/          the image identities each environment was prepared with
  harbor-deliverable/  a Harbor deliverable task's grader image record and derived agent environment
  research/          the ari.Research output
    state.json
    sessions/research/
      seed/                  the starting files
      workspace/candidate/   the workspace
      history/index.json     a summary of every candidate
      history/candidates/candidate-0001/
        snapshot/            the saved files
        diff.patch           changes from the parent
        validity/            verdicts
        evaluations/         results and artifacts
      history/probes/<id>/   what researchers saw of each probe, when the task has probes
      probes.json, probes/   every probe that started, with its files
      agent/invocations/     researcher logs and trajectories
      agent/retry-logs/      sealed transcript and ending copies mounted on retry
      agent/failed-drafts/   safe unsubmitted drafts for researcher retries
      agent/inputs/          each start's exact prompt and input manifest
      agent/retained/        files exported after each start, when they are kept
      agent/researcher-starts.json   every researcher start, oldest first
      debug/                 each round's workspace, with `[debug] workspace = true`
  summary.json       the outcome of the last run or record
```

Keep the run directory of a paid run in storage that persists, outside the source
checkout.

## Define a small experiment

`ari.Research` is the object under every run. It works without a task file or the
`ari` command.

```python
from pathlib import Path

import autoresearch_infrastructure as ari
from task import LENGTH, evaluate, validity  # the functions from "Define a task"

with ari.Research(
    Path("runs/short-answer"),
    seed=Path("seed"),
    objective=LENGTH,
    validity=validity,
    evaluator=evaluate,
    evaluation_config={"measurement_version": 1},
    limits=ari.Limits(max_candidates=5, max_evaluations=12),
) as research:
    baseline = research.record_candidate()
    (research.workspace / "answer.txt").write_text("A short answer")
    result = research.record_candidate(parent_id=baseline["candidate_id"])
    print(result["candidate_id"], result["status"], result["evidence"]["metrics"])
```

`seed`, `objective` and `evaluator` are the task parts of the same names.
`Research` has no `instructions`, because it starts no agent by itself. Its other
arguments are:

| Argument | Meaning |
| --- | --- |
| `validity` | A validity function, an `LLMValidity` or a `FileValidity`. See [Validity](#validity). |
| `evaluation_config` | JSON data that names fixed inputs that are not code, such as a dataset version. |
| `limits` | An `ari.Limits`. Its fields are `max_candidates`, `max_evaluations`, `selection_repeats`, `parallel_evaluations`, `max_repeats`, the most repeats one candidate may have (default 3), and `reviewer_replacements`, 0 by default here. See [Replace rejected drafts](#replace-rejected-drafts). |
| `tasks` | The case names. |
| `conditions` | Optional names of a second dimension. Every case is evaluated under every condition. |
| `metrics` | Every `Metric` the evaluator returns. Optional when the objective names them all. |

Define the evaluator and validity functions in a `.py` file. ARI hashes their
source file, which a REPL does not have.

### Record a candidate

`research.workspace` is the workspace: the editable copy of the files.
`record_candidate(candidate="workspace", total_repeats=1, parent_id=None, proposal=None)`
saves it as the next candidate, checks validity and evaluates every case.
`parent_id` names the candidate the edit started from and is used for the saved
diff. `proposal` is a dictionary of your notes, such as a hypothesis.

Files identical to any saved candidate's, the baseline included, raise
`DuplicateCandidateError`, which names that candidate. No candidate, review or
evaluation is used, and a researcher can edit and submit again in the same start.
To measure the same files more often, use [repeats](#repeats). `ari record` on
unchanged files finishes the saved candidate if its review or evaluation did not
finish, and otherwise reports the duplicate.

| Result key | Meaning |
| --- | --- |
| `candidate_id` | For example `candidate-0002`. |
| `status` | `valid` or `invalid`. |
| `selected` | The selected candidate after this call, or `None`. |
| `remaining_evaluations` | Evaluations left in the limit, or `"unlimited"`. |
| `evidence["validity"]` | The verdict and its reasons. |
| `evidence["evaluation"]` | `not_started`, `completed` or `incomplete`. |
| `evidence["task_completed"]` | `False` when an evaluation returned `completed=False`. `evidence["evaluation"]` is then still `completed`, because nothing is left to run. |
| `evidence["metrics"]` | The mean of each metric, by metric name. `None` when an evaluation returned `completed=False`. |
| `evidence["score"]` | The objective's value, or `None` as for the metrics. |
| `evidence["feasible"]` | Whether every bound holds. `evidence["constraint_failures"]` lists the measurements that broke one. |
| `evidence["total_repeats"]` | The number of complete repeats. |

An invalid candidate is saved and not evaluated. Reaching the candidate limit
raises `ValueError`. If the missing evaluations do not fit the remaining budget, none
starts and `evaluation` is `incomplete`.

The selected candidate is the valid, feasible candidate with the best objective
among those with at least `selection_repeats` complete repeats (`repeats` in the
run settings). An exact tie
keeps the earlier candidate.

### Add repeats

Pass a saved candidate's ID to evaluate it again:

```python
research.record_candidate("candidate-0002", total_repeats=2)
```

`total_repeats` is a target. ARI runs only the evaluations the candidate is
missing, so this call adds one repeat to a candidate that has one. The same call
retries evaluations that failed or were interrupted, unless the experiment has a
[`retry` function](#retry-failed-evaluations), which then decides.

### Read results

| Member | Returns |
| --- | --- |
| `research.candidates` | Saved candidate records by ID, in order. |
| `research.proposals` | The number of saved candidates, including the baseline. |
| `research.selected` | The selected candidate's ID, or `None`. |
| `research.evidence(id)` | The evidence dictionary of one candidate. |
| `research.measured(id)` | Whether a candidate is valid and every requested evaluation finished. |
| `research.candidate_files(id)` | The read-only directory of a saved candidate. |
| `research.evaluation_artifacts(id)` | A tuple of integrity-checked `EvaluationArtifact` records for completed attempts. Each record names its case, condition, repeat, attempt number, researcher-visible `artifacts`, and optional trusted `private_artifacts`. Private evidence is sealed with the result but never mounted in `/history`. Failed or interrupted attempts are omitted; changed evidence raises `ValueError`. |
| `research.reset_workspace(id)` | Replaces the workspace with a saved candidate's files. |
| `research.replaced_candidates` | The IDs of rejected candidates that used no candidate slot. |
| `research.budget_summary()` | Limits, use and remainder for candidates, evaluations, reviews and ledgers. |

### Resume

Open the same output with the same setup to continue. Completed evaluations are
reused. `record_candidate()` with no ID saves a new candidate, so a script that
resumes should read `research.candidates` first, and pass a saved ID to finish
that candidate's evaluations.

The setup is the objective, metrics, limits, cases, conditions, starting files,
`evaluation_config`, the source files of the evaluator and validity functions, the
package source and the Python version. If any of them changes, opening fails with
`Experiment setup changed; use a fresh output`. ARI cannot see inputs that your
functions load at run time, so put the versions of datasets, models and
dependencies in `evaluation_config`.

Evidence is keyed by an evaluation contract that leaves out allocation: the
candidate, evaluation and parallel limits and the review budget. Resuming the
same output with different limits is still refused. To continue a finished
experiment under larger limits, pass `extends=` the finished output when
creating a new one; `ari extend` does this for a run directory.

One process writes an output at a time. A forked child must open its own
`Research`.

## Metrics, objectives and bounds

Declare each metric once and use the same object as the key everywhere.

```python
QUALITY = ari.Metric("quality")
TOKENS = ari.Metric("tokens", direction="min")
LATENCY = ari.Metric("latency_seconds", direction="min", maximum=30)


def score(m):
    return m[QUALITY] - 0.001 * m[TOKENS]


objective = ari.Objective(score, tie_breakers=(LATENCY,), metrics=(QUALITY, TOKENS, LATENCY))
```

`ari.Metric(name, direction="max", minimum=None, maximum=None, bounds_scope="each")`
declares one measurement and, optionally, a bound on it.

`ari.Objective(score, direction=None, tie_breakers=(), description="", metrics=None, score_ceiling=None, target=None)`
ranks candidates. `score` is a metric, or a function of the metric values that
returns one finite number. A function is maximized unless `direction="min"`. When
scores tie, the tie-breaker metrics decide in order. A bare `Metric` works as an
objective.

`score_ceiling` is the best possible score, when you know it, such as `1.0` for a
success rate. `ari run` then stops, with `stopped` set to `"best possible score
reached"`, once the selected candidate reaches it. That candidate must be valid,
feasible and measured on every case and repeat, so one lucky repeat does not stop
a run. It needs a maximized objective without tie-breakers. The two base tasks
that score a success rate set it to 1 themselves. Without a ceiling or a target, a
run continues to its limits.

`target` says what is good enough when that takes more than one metric, or when the
objective has tie-breakers, is minimized or is a function:

```python
objective = ari.Objective(MISSES, tie_breakers=(GAIN, COMPLETENESS), metrics=(MISSES, GAIN, DROP, COMPLETENESS),
                          target={MISSES: 0, GAIN: 0.75, DROP: 0.75})
```

- Each value is an "at most" for a metric that is minimized and an "at least" for one
  that is maximized. It is compared with the metric's mean over all cases and repeats.
- `ari run` stops once one candidate meets every target. That candidate must be valid,
  feasible and measured on every case and repeat. Values from different candidates are
  never combined.
- `stopped` names that candidate and its values, and the summary's `target_met` holds
  the same as data.
- The ranking does not change, so another candidate may rank higher without meeting the
  target. `stopped` then says so, and that candidate stays selected.
- Researchers are told the target. It is part of the experiment's setup, so changing it
  needs a new run.

`metrics` lists every metric the evaluator returns. Pass it when `score` is a
function, or when the evaluator returns metrics that the score and the
tie-breakers do not name. The extra metrics are recorded and shown, and do not
affect selection unless they carry a bound.

- Each metric is averaged with equal weight over every case, condition and
  complete repeat.
- The objective is computed from those means. A ratio objective is therefore a
  ratio of means.
- A bound applies to each evaluation. One repeat over a memory limit makes the
  candidate infeasible even when the mean is under the limit. A completed
  evaluation that breaks a bound counts even if its repeat is not complete.
- `bounds_scope="mean"` applies the bound to the mean, as in
  `ari.Metric("accuracy", minimum=0.8, bounds_scope="mean")`.
- A candidate that breaks a bound is measured and shown, and cannot be selected.

A wrong answer that was graded normally is a completed measurement with a low
metric, and it competes. A missing or unfinished evaluation has no value. It is
never treated as zero, and its candidate cannot be selected.

When an evaluation returns `completed=False`, its metrics are placeholders, so ARI
does not average them and the candidate has no score. `summary.json` and the
results page show the candidate as `incomplete`, with how many evaluations finished:

```json
{"candidate_id": "candidate-0002", "evaluation": "incomplete", "metrics": null, "score": null,
 "evaluations": {"finished": 8, "scheduled": 9, "unfinished": "1 failed after 3 attempts"}}
```

With [retries](#retry-failed-evaluations), `unfinished` and the page say why the rest have no
measurement: paused, attempts used up, not retried, no evaluations left, waiting or
interrupted. The page's Evaluations tab says it for each case and repeat, with the last error.
An evaluation that finished on a retry counts as finished.

- **The baseline:** `ari run` stops before the first researcher, because later candidates
  would have nothing to be compared with. To search without a measured baseline, use
  [`baseline = false`](#start-from-a-template).
- **A later candidate:** the run goes on, and the next researcher starts from the selected candidate.
- **`ari record`:** the summary's status is `not_measured` and the exit status is 1.

`research.check_metrics(ari.Evaluation({...}))` scores sample values without
running validity or the evaluator, and uses no budget. It reports the score,
whether the sample is feasible and which metrics the objective read. It tests one
sample, so it does not prove every branch of a score function.

## Validity

Validity decides whether a candidate follows the task's constraints. It is
separate from how well the candidate scores. An invalid candidate is saved with
its reasons and is not evaluated.

`ari` decides validity in two steps. The task's `validity` function runs first, if the task
has one. The reviewer then judges the candidates that pass. With review turned
off, the validity function alone decides, and a task without a validity function accepts every candidate.

### Check

A validity function is a function `(candidate, context) -> ari.Validity`. Return
`ari.Validity()` to accept or `ari.Validity("invalid", ("reason",))` to reject. Use
a validity function for anything a program can decide exactly, such as file names, schemas
and numeric ranges.

If a validity function raises, the candidate is recorded as invalid with the error as its
reason. Recording that saved candidate again reruns the validity function.

### The reviewer

The reviewer is a Harbor agent that reads a candidate and judges whether it
obeys each rule listed under Constraints, Rules in the task's instructions. Each
rule is a separate check, named `rule_1`, `rule_2` and so on, and the verdict says
which one failed. Write rules about facts the reviewer can see in the candidate
and the baseline. With review on, instructions that list no rules are refused.

What the reviewer is given:

| Given | Where |
| --- | --- |
| The rules, one criterion each | `required_criteria` in the assignment |
| The task specification: the exact text the researcher read, with the Objective, the generated "What is measured" list and both Constraints lists | `context.task_specification` in the assignment |
| The candidate's files and the baseline's files | `/review/candidate`, `/review/baseline` |

The specification is there so the reviewer can tell what a rule refers to. It
adds no criteria. The reviewer is told not to fail a candidate for a low score
or for anything outside the listed rules, and to apply a rule and explain the
conflict if a rule and the specification seem to disagree.

The reviewer is not given the researcher's submission steps, the `context`
files, earlier candidates, the evaluator, its data or any score. The
specification is part of the reviewer's identity, so editing only the Objective
or the Environment list still requires a fresh output, and an old verdict is
never reused for a changed specification.

Each review is one Harbor job with one attempt and uses one `reviewer` start, plus a `reviewer_retry` start for each correction described below. A
candidate that fails the validity function uses none. The reviewer reads the candidate at
`/review/candidate`, the baseline at `/review/baseline` and its assignment at
`/review/assignment.json`. It must write `/workspace/validity/verdict.json`. ARI
accepts the verdict only if all of these hold:

- It carries the hashes of this candidate and this experiment setup.
- It gives `pass` or `fail` for every criterion.
- Every `pass` cites at least one file that exists in the candidate.
- It says `valid` only when every criterion passes.

Each check may also give a `reason`, a sentence or two on that criterion alone.
The template asks for one, so read each criterion's result from
`checks[].status` and `checks[].reason`, never from the wording of `reasons`.
ARI's own `history/index.json` lists the checks of every candidate. Researchers
see only the outcome, in the candidate's `validity.json`: see [Memory](#memory).

A verdict file that cannot be read because of its form, such as malformed JSON,
a missing criterion or a cited file that does not exist, says nothing about the
candidate. ARI then starts the reviewer again, up to `verdict_retries` times, with
the error added to its instructions and its earlier file still in place, before
anything is recorded. Each of these starts is a `reviewer_retry` start, and each
error is saved in the attempt's `verdict-errors.json`. A verdict bound to another
candidate or setup, or an unsafe file, is refused without a retry.

If the verdict still cannot be accepted, the candidate is recorded as invalid
with a `controller_error`, and its reason says that it was not judged. This is
distinct from a reviewer's `invalid`: `history/index.json` and the run summary
show the `controller_error`, and recording the candidate again reviews it again.
The reviewer's messages are never read as a verdict. A saved verdict is reused when
repeats are added. A verdict is a judgment. It does not prove that a candidate is
correct or better.

### Trust the starting files

`ari run` records the unchanged starting files first and reviews them like any
candidate, which costs a reviewer start. If you already trust them, skip that review:

```toml
[review]
trust_seed = true
```

- The task's validity function still runs first, and can still reject them.
- It applies only to a candidate whose files are identical to the run's starting
  files. A workspace edited before the first record is reviewed, and so is every
  candidate a researcher changes.
- The saved verdict says `"decided_by": "trusted_seed"`, and its reason says that no
  reviewer judged the files. The run summary, `history/index.json` and the viewer
  show this too.
- The setting is part of the review setup. A run whose starting files, rules or
  `trust_seed` changed cannot be reopened or extended, so the decision is never
  carried over. A new run applies the setting to the starting files it opens with,
  so check them again when you change them.

`ari.LLMValidity` takes the same option as `trust_seed=True`.

### Build a reviewer yourself

`ari` builds its reviewer as an `ari.LLMValidity` with one criterion, the task's
instructions. With `ari.Research`, build one yourself and pass it as `validity`:

```python
validity = ari.LLMValidity(
    {"scope": "The candidate contains only answer.txt."},
    agent={"name": "terminus-2", "model_name": "openrouter/openai/gpt-6-luna"},
    image="<image-id>",
    validity=validity,
)
```

- The first argument holds the criteria: 1 to 32 names with the text the
  reviewer judges. It is a mapping, or the path of a `.toml` or `.json` file.
- `agent` is a Harbor `AgentConfig` or its dictionary form. `image` is an image ID
  or digest that contains the agent.
- `precheck` is an optional validity function that runs before the reviewer.
- `context` is optional JSON data holding facts the reviewer may trust, such as
  which inputs are fixed.
- `max_reviews` is the number of reviewer starts allowed for this output. The
  default is 10, counted in `validity-starts.json`. Pass `ledger=` instead to
  count reviews in a shared `StartLedger` that has a `reviewer` limit.
- `verdict_retries` is how many `reviewer_retry` starts one review may use to
  fix a verdict file it could not have accepted. The default is 2, with
  `2 * max_reviews` such starts for the output. With a shared ledger, retries
  need a `reviewer_retry` limit in it and are off without one.

`research.record_candidate(..., measure_rejected=True)` also evaluates a
candidate that a reviewer rejected, without making it selectable. This is how
`rejected_baseline = "continue"` measures the baseline.

Creating an `LLMValidity` starts nothing.

`FileValidity(reviewer, criteria=...)` in `autoresearch_infrastructure.review`
applies the same verdict conditions to your own `reviewer(candidate,
verdict_path, prompt)` function. You are responsible for isolating it. Its
`verdict_retries`, 0 by default, calls your function again in the same way.

### Relabel a finished run

The reviewer is part of the run: it judges against the rules and text the
researcher was given. A study that changes those, for example by rewording or
leaving out a rule, may also want every candidate judged against the original
rules afterwards. ARI has no command for this, but a run saves what it needs.
Paths are relative to the run directory:

| Saved output | What it holds |
| --- | --- |
| `plan.json`, key `instructions` | The exact text the researcher read |
| `research/sessions/research/history/candidates/<id>/snapshot/` | Each candidate's files, frozen. The baseline is `candidate-0001`. |
| `research/sessions/research/history/candidates/<id>/validity/<contract>/attempt-NNNN/assignment.json` | The criteria and task specification each review used |
| `research/sessions/research/history/index.json` | Every candidate's parent, proposal, verdict and scores |

Candidates the reviewer rejected were not evaluated, so they have no scores,
except a baseline measured under `rejected_baseline = "continue"`.

## Write an evaluator

An evaluator is a function or callable object `(candidate, context) ->
ari.Evaluation`. ARI calls it once for each evaluation: one candidate on one case
and repeat.

| `context` attribute | Meaning |
| --- | --- |
| `task`, `condition`, `repeat` | The case name, the condition name and the repeat number, from 1. |
| `attempt` | Which try at this evaluation this is, from 1. |
| `artifacts` | An empty directory for files to keep with this evaluation. |
| `candidate_hash`, `contract_hash` | Hashes of the candidate's files and of the experiment setup. |

| `ari.Evaluation` field | Meaning |
| --- | --- |
| `metrics` | A dictionary with exactly the declared metrics as keys and finite numbers as values. |
| `completed` | `False` when the measurement did not finish. Its metrics are then placeholders, and the candidate gets [no score](#metrics-objectives-and-bounds). A graded failure is still `True`, the default. |
| `trajectory` | Optional path of an ATIF trajectory file inside `context.artifacts`. |
| `metadata` | Optional JSON data to save with the result. |
| `artifacts` | Optional paths inside `context.artifacts`: the files or directories researchers are shown, whatever their size. Without it they are shown every file there, except that a file over [`history_file_mb`](#file-limits), 10 MB by default, is only listed. The trajectory is always shown. |

If the evaluator raises, the evaluation is recorded as missing and still counts
against the evaluation limit. Files in `context.artifacts` are hashed and saved with
the result, within the [file limits](#file-limits).

To run something untrusted, such as the candidate's own code, start a container
from the evaluator. `run.sandbox` is the run's sandbox, or local Docker without one:

```python
def task(run):
    def evaluate(candidate, context):
        result = run.sandbox.run(
            "python /app/solution/main.py > /app/out/answer.txt",
            image="python@sha256:...",                    # or build="directory-with-a-Dockerfile"
            upload={candidate: "/app/solution"},
            directories=["/app/out"],
            download={"/app/out": context.artifacts / "out"},
            resources={"cpus": 2, "memory_mb": 4096},     # a Harbor [environment] table's fields
            timeout=300,
        )
        ...
```

It returns `return_code`, `stdout` and `stderr`, and always deletes the
container. A command that runs past `timeout` raises `SandboxTimeout`.
It needs the `harbor` extra.

### Repeats

Set `repeats` in `[limits]` when measuring the same candidate twice can give
different numbers: a runtime, a training run, a simulation or an agent. Leave it
at 1 when the result is deterministic.

- Every candidate, including the baseline, is measured `repeats` times on every
  case. It can be selected only when all of them are complete.
- The score is computed from the mean of each metric over those measurements.
  Researchers also see each repeat as its own row in `scores.json`.
- Each repeat is one evaluation. If you set `evaluations`, allow
  candidates x cases x `repeats`.
- `context.repeat` is the repeat's number, from 1. An evaluator can use it as a
  random seed, so that every candidate is measured on the same seeds.

ARI does not summarize the spread or retry a failed evaluation by itself. What to
report and which failures deserve another try depend on the task: a timeout may
be a dropped connection or a slow algorithm. Write a retry inside your evaluator,
where one call is one evaluation, or let the task [decide what ARI retries](#retry-failed-evaluations).
To score on a spread, measure several times
inside one evaluation and return the spread as a metric.

The evaluator runs in the controller process, as do the validity function and the objective
function. ARI never imports or executes candidate files. An evaluator that
executes them must isolate that execution.

An evaluator object may also define `identity` (JSON data describing its
configuration, which becomes part of the setup), `ledger` (a `StartLedger` that
`Research` holds while it is open) and `reserve_evaluations(count)`. ARI calls the
last one with the number of missing evaluations before any starts, and the
evaluator raises to refuse them all.

### Retry failed evaluations

By default ARI evaluates each case and repeat once and keeps the outcome. A task
that can tell a dropped connection from a bad candidate may pass `retry`, a
function that says what follows an attempt without a finished measurement. ARI
keeps the attempts, their limit and their order:

```python
def retry(attempt):
    if attempt.outcome == "interrupted" or attempt.error == "LaunchUnconfirmed":
        return "pause"      # it may still be running, so do not start a second one
    if attempt.error in ("ConnectionError", "RateLimitError"):
        return "retry"
    return "final"


def task(run):
    return ari.Task(..., evaluator=evaluate, retry=retry)
```

```toml
[limits]
evaluation_attempts = 3   # attempts one evaluation may take; 1, the default, retries nothing
```

| Decision | What ARI does |
| --- | --- |
| `"final"` | Never tries this evaluation again. A result with `completed=False` is kept as it is without `retry`. An evaluation that raised has no result, so its candidate stays unmeasured. |
| `"retry"` | Evaluates that case and repeat again, up to `evaluation_attempts`. When they are used, the candidate stays unmeasured. |
| `"pause"` | Starts nothing more for the candidate. `ari run` stops with the status `paused` and starts no researcher. |

A finished measurement is always final, a zero included: ARI never asks about it.
Without `retry` nothing changes, and `evaluation_attempts` above 1 is refused.

`attempt` is an `ari.EvaluationAttempt`, read from saved state, so a resumed run
gives the function the same facts:

| Field | Meaning |
| --- | --- |
| `outcome` | `"error"` when the evaluator raised, `"not_completed"` when it returned `completed=False`, and `"interrupted"` when ARI was stopped before the result was saved. |
| `error`, `message` | The exception's class name, without its module, and its text, up to 2,000 characters. |
| `metadata` | The `metadata` returned with `completed=False`. |
| `candidate_id`, `candidate_hash`, `task`, `condition`, `repeat`, `number` | Which evaluation this is, and which attempt at it, from 1. |
| `artifacts`, `private_artifacts` | What the evaluator wrote. After an interruption they may be partial or missing. |

- Each attempt has its own directory and record, and counts as one evaluation. A
  retry that no longer fits `evaluations`, or the evaluator's own ledger, is not started.
- Retries start after the other evaluations of that candidate have ended, with no delay.
  An evaluator can read `context.attempt` to wait first, or to look for the
  earlier attempt's work instead of repeating it.
- ARI saves each decision before acting on it. The limit holds across reruns;
  `ari extend` with a larger one goes on. Interrupted attempts do not use it up.
- Rerunning `ari run` finishes every candidate whose evaluation was paused or
  interrupted before it starts a researcher.
- A function that raises, or returns anything else, pauses the evaluation.
- The function is part of the setup, so changing it needs a fresh output. It runs in the controller,
  and may look outside ARI, such as asking whether a job exists.

A paused evaluation goes on in one of two ways. Each time you rerun the command,
ARI asks the function again, which may know more by then. Or look at the printed
directory yourself and decide:

```sh
ari resolve TASK --output DIR --as retry    # allow one more attempt, even past the limit
ari resolve TASK --output DIR --as final    # do not try it again
ari run TASK --output DIR
```

`--evaluation candidate-0002/default/default/1` settles one of several. In Python, use
`research.paused_evaluations()` and `research.resolve_paused("retry")`.

## Starts and the ledger

A start is one launch of an agent or a Harbor trial. `StartLedger` is a file that
counts starts against fixed limits. A limit of `"unlimited"` counts a kind without
ever refusing it, and `remaining` is then `math.inf`.

```python
from pathlib import Path

from autoresearch_infrastructure.ledger import StartLedger

ledger = StartLedger(
    Path("runs/study/starts.json"),
    limits={"researcher": 2, "reviewer": 3},
    identity={"study": "example"},
)
key = ledger.start("researcher", "first proposal")
ledger.finish(key, status="completed", cost_usd=None)
print(ledger.remaining("researcher"))  # 1
```

A start is counted before the agent or trial begins and is not refunded if it
fails. `start` raises `StartLimitError` at the limit.
`require_capacity({"reviewer": 3})` raises unless that many starts still fit.

Starts are counts. They do not limit tokens or cost. `finish` records a start's
cost when the agent reports one. A start with no reported cost makes the total
unknown.

`ari` creates one ledger for a run that has agents, in `starts.json`. The limits
follow from the run settings:

| Kind | Used by | Limit |
| --- | --- | --- |
| `researcher` | Each researcher start. | `candidates` minus one (or `candidates` with `baseline = false`), plus `reviewer_replacements`, multiplied by `[researcher].max_attempts`, 3 by default. The starts for a replacement can be used only once it is granted. |
| `reviewer` | Each review. | `candidates` plus `reviewer_replacements`, also with `trust_seed`, where the baseline uses none. |
| `reviewer_retry` | Each extra start that fixes an unreadable verdict. | The `reviewer` limit times `verdict_retries`. |
| `solver_trial` | Each Harbor trial that a Harbor evaluator runs. | Named by the task. |
| `solver_session` | Each solver session inside a `HarborHarnessEvaluator` trial. | Named by the task. |

A task whose evaluator starts agents names those kinds in one call,
`run.starts(solver_trial=20)`. The call returns the run's ledger to pass to the
evaluator. The [Harbor base tasks](#harbor-base-tasks) make this call for you.

Several `Research` outputs can share one ledger file. Reopening a ledger with
different limits or a different `identity` fails, and one controller process holds
a ledger at a time. The ledger is the only record of the starts used. If the file
is lost, do not recreate it from a remembered count.

The candidate and evaluation limits are separate from the ledger. They bound one
`Research` output.

## Human terminal progress

`Research` prints nothing by default. Attach `TerminalProgress` to show two status
lines on an interactive terminal:

```python
from autoresearch_infrastructure.progress import TerminalProgress

with TerminalProgress() as progress:
    with ari.Research(..., progress=progress) as research:
        research.record_candidate()
```

The display shows the current candidate, the stage, evaluations started and
measured, and the latest metrics. It writes to stderr, and only when stderr is a
terminal and `TERM` is not `dumb`. It does not show an agent's messages.

The `ari` commands attach this display unless you pass `--json`. An agent that
runs `ari` in a terminal should pass `--json`. In Python, pass
`TerminalProgress(enabled=False)` or omit `progress`. Any function that takes one
event dictionary can be the observer, and an error in it does not change what is
recorded.

## Harbor base tasks

A Harbor task is Harbor's unit: an instruction, a container and tests. `ari.bases`
holds three base tasks for experiments on Harbor tasks. Each is a function that
returns a complete `ari.Task`, so a task file is a few lines. Start here for any
experiment that a Harbor task's own grader scores.

| Base task | A candidate is | What stays fixed | Starts a solver |
| --- | --- | --- | --- |
| `ari.bases.harbor_deliverable` | The deliverable the Harbor task asks for. | The Harbor task and its grader. | No |
| `ari.bases.harbor_task_files` | Files of the Harbor tasks, such as `instruction.md`. | The solver. | Yes |
| `ari.bases.harbor_harness` | The solver's harness. | The Harbor tasks. | Yes |

The two that start a solver do the following:

- They read the solver from `[task.solver]` in the run settings.
- They use each key of `harbor_tasks` as a case name.
- They use one `solver_trial` start for each evaluation and allow as many as
  `evaluations` in `[limits]`, unlimited by default.
- They build each Harbor task's image from its Dockerfile. To use a prepared
  image, write `image = "sha256:..."` under `[task]`.

They need the `harbor` extra, which installs Harbor 0.24.0, and Docker or, except
for `harbor_harness`, a [sandbox](#sandboxes).
`harbor_deliverable` needs Docker or a sandbox to grade, and the `harbor` extra only when
the settings name a researcher, a reviewer or a sandbox.

### Improve a Harbor task's deliverable

Use this for a Harbor task in which the agent writes files into one directory
and the task's grader scores them, which is the shape of most published
autoresearch tasks. The Harbor task directory is used as it is.

![The files of a Harbor deliverable task and where each one is used at run time.](docs/assets/harbor-deliverable.svg)

```python
import autoresearch_infrastructure as ari


def task(run):
    return ari.bases.harbor_deliverable(
        run,
        harbor_task="harbor-task",
        feedback="/tests/feedback.sh",
        sealed="/tests/test.sh",
        rules=["The deliverable is the single file `model.json`."],
    )
```

| Argument | Meaning |
| --- | --- |
| `harbor_task` | The Harbor task directory. |
| `deliverable` | The container path the grader reads the candidate from. The default is `/workspace/candidate`, the convention for a task written for ARI: the researcher edits that same path, so the instruction is true as written. For a task from elsewhere, pass its own path, such as `/app/output`: the researcher then sees the candidate at that path only, and `/workspace` is its scratch directory. |
| `feedback` | The grader script whose reward the researcher sees and selection ranks: a path in the grader container. |
| `sealed` | The grader script whose reward is held out. The default is Harbor's `/tests/test.sh`. `None` means the task has no held-out score. |
| `seed` | The starting deliverable, a directory relative to the task file. The default is `environment/candidate` in the Harbor task, the directory its Dockerfile copies to `deliverable`, so the files exist once. Without that directory it is `seed/` beside the task file. |
| `check_seed` | `True` (the default) compares the seed with what the task's image holds at `deliverable` before the baseline, and refuses the run if they differ, naming each file. `False` skips this, to start from files of your own. |
| `grader` | Where the scripts run. The default is the task's main image, with the task's `tests/` mounted at `/tests`. A directory in the Harbor task that holds the grader's own Dockerfile, such as `"environment/grader"`, is built instead, or an image pinned by digest is used; either is used as it is, with nothing mounted at `/tests`, and the scripts are paths inside it that are checked before the baseline. Name the directory even when its image is already built, and give that image as `grader_image = "sha256:..."` under `[task]`, so that the directory is still left out of the agents' container. |
| `split` | A TOML file, relative to the task file, that divides `instruction.md` into the objective, named rules and named environment notes, and drops the rest with a reason. See [Splitting an imported instruction](#splitting-an-imported-instruction). |
| `rules`, `environment` | Without a split: lists added to `instruction.md`, which becomes the written objective unchanged. Pass `instructions` instead to write all three parts yourself. |
| `objective`, `rewards` | The default objective is the metric `reward`, higher is better, read from the feedback script's single reward. For other rewards, pass an objective and `rewards={METRIC: "reward_key"}` together. |
| `validity` | An optional validity function. |
| `task_environment` | `True` (the default) runs the researcher and the reviewer in the Harbor task's main container. `False` runs them in `--image`. |
| `cases` | Names of the fixed inputs every candidate is graded on. Each is a separate run of the scripts, which read the name from the environment variable `ARI_CASE`. The default is one case. |
| `feedback_artifacts` | `True` shows the researcher the files the feedback script writes under `/logs/artifacts`, such as a plot. Off, they stay in the private evidence. The sealed script's files are always private. |
| `private` | More paths in the Harbor task to keep out of the agents' container. |
| `memory` | An `ari.Memory`, as in `ari.Task`. |
| `capabilities` | The Linux capabilities the grader container keeps. The default, `"docker-default"`, is Docker's own default set: what a grader that ran as root in an ordinary container was written with. A list replaces it, `[]` for none. The plan records the list used, under `evaluator`. |
| `network`, `feedback_log` | Loosen the grader container: the default Docker network, and publishing the feedback script's output to the researcher. Both are off by default. |

**The grader.** Each evaluation starts a new container from the grader image, with the task's `[environment]` CPUs and memory. A task asking for more CPUs than the machine has is refused when it opens, because a grader with time limits scores differently on fewer; `cpus = N` under `[task]` accepts fewer for the grader and the agents' container, and each evaluation records the number the grader used. It mounts the saved candidate read-only at `deliverable`, and the Harbor task's
`tests/` read-only at `/tests` when the grader is the task's main image, then
runs the feedback script. The script writes
`/logs/verifier/reward.txt` (one number) or `reward.json` (a mapping), as for
Harbor's verifier. Then the sealed script runs the same way in a second
container. Both containers are deleted with everything they wrote. If the process dies first, as when the machine restarts, the next process to grade the run removes what it left: every grader container carries a label naming its run. The interrupted evaluation is recorded as incomplete, with no score. They have no
network, Docker's default capabilities unless `capabilities` says otherwise, a memory and CPU limit from
`task.toml`, and the time limit of `[verifier] timeout_sec`. A script that
writes no reward leaves the evaluation unfinished. The image is built once, on
the first evaluation, and its ID is recorded in
`harbor-deliverable/grader.json`; `ari check` builds nothing.

Harbor's verifier is not used, because it runs a task's one test script once,
after the agent stops. ARI runs the two scripts itself with `docker`. Scripts
are run with `bash`, or `sh` in an image without it.

**The held-out score.** The researcher sees only the feedback reward, and
selection ranks candidates only by it. The sealed reward and the logs of both
scripts are written to the evaluation's private evidence, under
`research/sessions/research/private/`, which is never mounted in a container
and is not in `summary.json` or the viewer. `ari sealed DIR` prints the sealed
reward of every evaluation. Three limits apply:

- A candidate that review judged invalid is never graded, so it has no sealed
  reward.
- A grader usually executes the deliverable beside its hidden data. The two
  rewards are the only things returned, so a deliverable that reads that data
  can leak it only through the feedback reward. `feedback_log=True` adds the
  feedback script's output and should stay off unless that output is safe.
- A Harbor task that ships one hidden test set has nothing to seal. Divide its
  instances into a feedback split and a sealed split once, before any run, and
  write one script for each.

**The agents' container.** With `task_environment=True` the researcher and the
reviewer run in a [Harbor environment](#environment) derived from the task:
its `[environment]` table and its `environment/` directory. Left out are the
task's `docker-compose.yaml`, which starts the benchmark's own grader services
and submission tool, the task's MCP servers, the `grader` directory and every
path in `private`. The image is built from that reduced copy, so a Dockerfile
that copies a left-out path fails to build instead of handing the grader to the
researcher. `tests/` and `solution/` are outside `environment/` and are never
part of it. As for any Harbor environment, Dockerfile `FROM` lines must be
pinned by digest; a task whose Dockerfile is not pinned needs that one edit, or
`task_environment=False` with an `--image` you built from it.

**The agents' network.** The task's `[agent]` network policy is kept, so the
researcher and the reviewer can reach what an agent under `harbor run` can,
and only while they work. Hosts that name the task's own compose services,
such as `grader`, are dropped, since those services are not started. The
instructions say what the network reaches. An agent that calls its model from
inside the container, such as Codex or Claude Code, needs its provider's host
on the allowlist; add it under `[task]` as `allowed_hosts = ["openrouter.ai"]`.
Terminus-2 calls its model from the host and needs nothing added.

An agent may need something the task's image lacks, such as `tmux` for
Terminus-2. Build an image from the task's own that adds it, and write
`image = "sha256:..."` under `[task]` in the run settings. The agents then run
in that image. The grader still uses the task's own image.

**The starting files.** The researcher's container mounts the candidate over
whatever the task's image has at the deliverable path, and the grader sees only
the candidate. Under `harbor run`, by contrast, an agent starts from the
image's files there. So the seed must be those files, or the run is a
different task. Before the baseline, ARI copies them out of the image once and
compares them with the seed, file by file, and refuses the run if they differ. With `[task] image` set, it reads that image instead of building the task's.
When importing a task, `ari extract-seed` writes them for you, which matters
when the Dockerfile generates the starter instead of copying it from the task
directory:

```sh
ari extract-seed my-task/harbor-task --deliverable /app/output --output my-task/seed
```

`--image sha256:...` reads an image already built instead of building one.

It drops links and special files, reports the files it wrote, and says when the
image has nothing at that path or when a file is not UTF-8 text, which a
candidate cannot hold. Pass `check_seed=False` to start from files of your own
instead.

The researcher's candidate is at `deliverable`, and only there. With the
default, `/workspace/candidate`, that is ARI's usual layout. With another path,
such as `/app/output`, the candidate is mounted at that path in the
researcher's container, `/workspace` holds only the researcher's scratch
files, and the file table and the replies name the task's path. The task's text
is then true as written. A deliverable written to run from the task's own place then behaves
for the researcher as it does for the grader: `../data` from `/app/output` is
`/app/data` in both. This is `ari.Environment(candidate_at=...)`, which any task
can set. The instructions also say that `record_candidate` replaces the task's
own submission tool.

ARI mounts the researcher's workspace over `/workspace`, which would hide
anything else a task's image keeps there. A `deliverable` under `/workspace`
other than `/workspace/candidate` is refused, and so is a task whose `workdir`
is under `/workspace` unless `task_environment=False`. In a task that follows
the convention, the deliverable should reach other files by absolute path, such
as `/app/data`, because `/workspace` holds different things for the researcher
and for the grader. Review needs at least one rule, which a Harbor instruction
does not list: pass `rules`, or write `reviewer = false`.

[AutoResearchExam subset selection](examples/task-bank/autoresearchexam-carps/TASK.md) is a real benchmark task imported this way, with a grader in its own image and two hidden splits. See the [curve-fitting example](examples/curve-fitting/README.md), which has
one script and three rewards, and the
[threshold-deliverable example](examples/threshold-deliverable/README.md), which
has a sealed split.

#### Splitting an imported instruction

Without a split, `instruction.md` becomes the objective as it is, and your
`rules` and `environment` are added. That copies the task's own constraints,
time limits and submission instructions into the objective, where the reviewer
does not judge them and some are no longer true. A split adapts the instruction
to ARI's parts instead, with every change recorded:

```python
ari.bases.harbor_deliverable(run, harbor_task="harbor-task", deliverable="/app/output",
                             split="instruction-split.toml")
```

```toml
title = "Low-discrepancy subset selection"

[[part]]
to = "dropped"
source = "# Low-discrepancy subset selection"
reason = "The title; ARI shows it as the task's title."

[[part]]
to = "objective"
tag = "verbatim"
source = "You get a cloud of `n` points ..."     # the exact text, which must occur once

[[part]]
to = "rule"
tag = "adapted"
name = "time_budget"
source = "`select` must return within it."
text = "Do not let `select` run past `time_budget_s`."
reason = "Made a prohibition, so the empty starter passes review."
enforced = "The grader kills a call `time_budget_s + 5` seconds after it starts."

[[part]]
to = "rule"
tag = "added"
name = "no_lookup"
text = "Do not store subsets chosen for particular clouds."
reason = "The importer's: the task states no rule against stored answers."
```

| Key | Meaning |
| --- | --- |
| `to` | `objective`, `rule`, `environment` or `dropped`. Objective parts are joined in order; parts on consecutive source lines stay on consecutive lines, and a part that followed a list marker keeps it. An objective heading must be `###` or lower, since it sits under ARI's `## Objective`. |
| `tag` | `verbatim` (the source as it is), `adapted` (`text` replaces `source`, with a `reason`) or `added` (new `text`, no `source`, with a `reason`). A dropped part has no tag, and needs a `reason`. |
| `name` | A rule's or note's stable name: lowercase letters, digits and underscores. |
| `enforced` | A rule only: what enforces it besides the reviewer, such as the grader, or that nothing does. |

The split is checked whenever the task opens, including by `ari check`: each
`source` must occur exactly once in `instruction.md`, no two may overlap, and
every non-blank character must be in some part, except a list marker at the
start of a line. A miss names the line and the text. The plan records the whole
mapping with the hashes of the split and the source as `inputs.instruction_split`.

ARI's own environment notes follow the task's, by name: `ari_submission`,
`ari_grader`, `ari_network` (when the task restricts it), `ari_container` and `ari_budget`.
A split may not use those names. Without a split the rules are named `rule_1`,
`rule_2`, … and the notes `note_1`, `note_2`, …. The reviewer's checks use the
same names. [The carps example](examples/task-bank/autoresearchexam-carps/TASK.md#how-instructionmd-is-split)
shows a full split, part by part. `ari instructions TASK --changes` prints
the same mapping as a diff:

```
@@ rule time_budget (adapted)
- `select` must return within it.
+ Do not let `select` run past `time_budget_s`.
  # Made a prohibition, so the empty starter passes review.
  # enforced: The grader kills a call `time_budget_s + 5` seconds after it starts …
```

#### A benchmark's time budget

A benchmark task usually gives one agent a wall-clock budget and lets it submit
many times. Two settings reproduce that:

```python
ari.bases.harbor_deliverable(..., memory=ari.Memory(conversation_mode="continue", conversations="all"))
```

```toml
[limits]
candidates = 41              # the baseline plus up to 40 submissions
evaluations = 41

[researcher]                 # its timeout is the task's [agent] timeout_sec, here 86400

[reviewer]                   # its own table: a reviewer's timeout is at most 7200
override_timeout_sec = 240
```

The researcher's timeout defaults to the task's `[agent] timeout_sec`, capped at
86400; `override_timeout_sec` under `[researcher]` replaces it. The plan records
the default as `inputs.researcher_timeout`, and the session is told its budget in
the `ari_budget` note.

One researcher session then makes every proposal, so the run normally uses one
researcher start; if the agent stops early, the next start is a fresh
conversation. The session ends when its timeout, the candidate limit or the
evaluation limit is reached, whichever comes first. The time a submission waits
for review and grading counts against the session's timeout. Codex limits how
long one MCP tool call may take, 300 seconds by default in 0.170, so ARI gives
the submission tool `tool_timeout_sec` equal to the researcher's timeout, in the
Codex `config` it passes through Harbor; a `config` of your own is kept, and may
not define the `autoresearch` server. Without the
continuing memory, each proposal is a new session with the timeout to itself.

### Edit Harbor task files and keep the solver fixed

```python
import autoresearch_infrastructure as ari


def task(run):
    return ari.bases.harbor_task_files(
        run,
        harbor_tasks={"sum": "harbor-task"},
        editable=["instruction.md"],
    )
```

```toml
[task.solver]        # a Harbor AgentConfig table
name = "terminus-2"
model_name = "openrouter/openai/gpt-6-luna"
```

| Argument | Meaning |
| --- | --- |
| `harbor_tasks` | A mapping from case name to Harbor task directory. |
| `instructions` | The task's instructions, as in `ari.Task`. |
| `editable` | The files of each Harbor task that a candidate may change. The default is `["instruction.md"]`. `None` makes the whole Harbor task editable, including its tests. |
| `validity` | An optional validity function. |
| `objective`, `rewards` | The default objective is `SUCCESS_RATE`, read from each Harbor task's single reward. For other rewards, pass an objective and `rewards={METRIC: "reward_key"}` together. |

A candidate is laid out as `CASE/path/inside/task`, so this one holds
`sum/instruction.md`. The solver's timeout defaults to 120 seconds. See the
[sum-instructions example](examples/sum-instructions/README.md).

### Edit the solver's harness and keep the Harbor tasks fixed

A harness is the program, prompts, skills and hooks that drive a coding-agent
CLI. The candidate is a solver program: `program.toml`, `solve.py` and any prompts
or skills.

```python
def task(run):
    return ari.bases.harbor_harness(
        run,
        harbor_tasks={"sum": "harbor-task"},
        advice="Do not hard-code the input numbers or the expected total.",
    )
```

```toml
[task.solver]
harness = "codex"          # or "claude-code"
provider = "openrouter"
model = "openai/gpt-6-luna"
```

| Argument | Meaning |
| --- | --- |
| `harbor_tasks` | A mapping from case name to Harbor task directory. |
| `seed` | The directory of the starting solver program. |
| `advice` | Text added to the package's standard instructions for a harness researcher. |
| `validity` | An optional validity function. It runs after the built-in check, which requires a loadable solver program that keeps the seed's ID. |

`[task.solver]` also accepts `timeout_seconds` for each trial (default 120) and
`max_sessions`, the solver sessions one trial may start (default 1). The
coding-agent CLI comes from the `--image` container, so this base task needs
`--image` even with review turned off. The objective is `SUCCESS_RATE`. The
researcher's `/context` holds the solver program interface and an example. See
the [sum-harness example](examples/sum-harness/README.md).

### Fork a trajectory and its environment

`ari.ContinuationPoint` is the stable JSON contract for branching after a
settled tool call. It stores provenance, the source rollout ID and call count,
plus separate agent and environment states. Each state has an adapter identity,
and the whole record has a verified `sha256:` ID and `format_version`.

Use `await ari.capture_continuation(...)` only while tool execution is quiescent.
Use `await ari.load_continuation(...)` to branch: it checks the format,
identities and Harbor-style agent capability (`load_native_trajectory` or
`load_atif_trajectory`) before changing either side, restores the environment,
then calls the agent adapter's load-and-resume operation. An agent failure after
environment restore raises `ari.ContinuationRestoreError` with
`environment_restored=True`; restoration is not claimed to be transactional.

Adapters implement `ari.AgentContinuationAdapter` and
`ari.EnvironmentContinuationAdapter`. The two protocols are intentionally
independent because a loaded conversation cannot reconstruct files, services,
locks or processes. ARI supplies the contract and ordering, not an unsupported
capability for a Harbor agent.

## Harbor evaluators

The base tasks that start a solver are built on two evaluators, which you can
construct yourself when a base task does not fit. Each runs Harbor trials and
reads the rewards of the Harbor task's own grader. Each evaluation uses one
`solver_trial` start from the ledger you pass. `harbor_deliverable` is built on
`autoresearch_infrastructure.harbor_deliverable.HarborGraderEvaluator`, which
starts no trial and takes no ledger.

A single reward between 0 and 1 becomes the `SUCCESS_RATE` metric from
`autoresearch_infrastructure.harbor_trial`. For other rewards, pass
`metrics={METRIC: "reward_key"}`. A trial that the grader scored zero is a
completed measurement. A trial that Harbor could not finish leaves the evaluation
missing.

### `HarborTaskEvaluator`

```python
import autoresearch_infrastructure as ari
from autoresearch_infrastructure.harbor_task import HarborTaskEvaluator
from autoresearch_infrastructure.harbor_trial import SUCCESS_RATE


def task(run):
    evaluator = HarborTaskEvaluator(
        tasks={"sum": run.directory / "harbor-task"},     # case name -> Harbor task directory
        agent=run.settings.task["solver"],       # the solver, a Harbor AgentConfig
        ledger=run.starts(solver_trial=run.settings.limits.max_evaluations),
        editable={"sum": ["instruction.md"]},    # the files a candidate contains
    )
    return ari.Task(
        seed=evaluator.seed(run.output / "seed"),   # writes the starting files
        objective=SUCCESS_RATE,
        evaluator=evaluator,
        cases=("sum",),
    )
```

A candidate's files replace the same files in a copy of the Harbor task. Without
`editable`, the candidate is the whole Harbor task including its tests, so the
instructions must require that the Harbor task and its grader still mean the
same thing.

A candidate can never change `task.toml`, a Compose file or a `.env` file. The
evaluator supports single-container, single-step Linux Harbor tasks without task
MCP servers. A change under `environment/` forces an image rebuild, which runs
without network access. `task_with_image(source, image, destination)` copies a
Harbor task with its image pinned to an image ID.

### `HarborHarnessEvaluator`

```python
from autoresearch_infrastructure.harbor_harness import HarborHarnessEvaluator


def harness_evaluator(run):
    evaluations = run.settings.limits.max_evaluations
    return HarborHarnessEvaluator(
        tasks={"sum": run.directory / "harbor-task"},
        solver_image=run.image,           # image ID of the image with the CLI
        model="openai/gpt-6-luna",
        harness="codex",                  # or "claude-code"
        ledger=run.starts(solver_trial=evaluations, solver_session=evaluations),  # times max_harness_sessions
        max_harness_sessions=1,           # solver sessions per trial, default 2
    )
```

The provider defaults to OpenRouter. `providers.provider_for(harness, name)` builds
another. `include_solver_tokens=True` adds the `SOLVER_TOKENS` metric, which is
input plus output tokens. `timeout_seconds` defaults to 120.

`program.toml` names `solve.py:solve` as the entry point. The solver program runs
in its own container without network access, and the controller never imports
it. All model calls go through `runtime.run_harness`. See the
[program guide](src/autoresearch_infrastructure/programs/README.md), the
[harness guide](src/autoresearch_infrastructure/harnesses/README.md) and the
[example solver programs](examples/harness-programs/README.md).

| Harness | Providers | Limits |
| --- | --- | --- |
| Codex 0.159.2 | OpenAI, OpenRouter | Post-tool hooks observe results and cannot replace them. |
| Claude Code 2.1.309 | Anthropic, OpenRouter | A hook on a skill read can replace the text content. Configuration and transport are tested. Live benchmark performance is not established. |

Another Harbor agent cannot drive a solver program until an adapter is registered
in `harnesses/adapters/__init__.py`. It can still be the researcher, the reviewer
or the solver of a `HarborTaskEvaluator`.

Token and cost totals need a report from every solver session a trial started.
If one session reports none, the total is unknown, and an evaluation that needs
`SOLVER_TOKENS` is left missing. The saved usage keeps the known part in
`observed_*` fields. A missing cost is never recorded as zero.

### Harness studies on benchmarks

`python -m autoresearch_infrastructure.pilot` runs a harness study: it screens
proposals on some Harbor tasks and confirms the selected program on others.
`python -m autoresearch_infrastructure.canary` measures only the baseline. Both
read plan files, which are a different format from run settings. The
[benchmark studies](examples/task-bank/README.md) describe them and record what
was run.

QuixBugs and SpreadsheetBench have recorded live model runs of the whole pipeline.
Neither established a reliable harness improvement. The BigCodeBench-Hard image
exceeded the earlier builder's storage budget. SciCode and OfficeQA are not
verified integrations.

## The researcher step

`ari run` is built from two pieces that you can call yourself.
`ari.CodingAgent(agent=..., image=...)` runs one Harbor agent as a researcher.
`search.propose` uses one `researcher` start, resets the workspace to the parent
candidate, runs the agent and accepts one submission, or several with
`submissions=`. With `reviewer_replacements` left, the session may also replace drafts
the reviewer rejects.

```python
from autoresearch_infrastructure.search import propose, researcher_prompt

agent = ari.CodingAgent(
    agent={"name": "terminus-2", "model_name": "openrouter/openai/gpt-6-luna"},
    image="<image-id>",
)
parent = research.selected
outcome = propose(
    research,
    agent,
    researcher_prompt(INSTRUCTIONS, parent_id=parent, repeats=1),
    parent_id=parent,
    repeats=1,
    ledger=ledger,
    context=context_directory,
)
```

Here `research` is an open `ari.Research`, `INSTRUCTIONS` is the task's
instructions, `ledger` is a `StartLedger` with a `researcher` limit, and
`context_directory` holds the read-only files. `propose` returns `status`,
`submitted`, `error` and the path of the agent's logs. It reports a failed
researcher in that result and does not raise. Anything the researcher submitted
before failing stays recorded.

`researcher_prompt` appends text that tells the researcher where its files are
and how to submit. In its container, `/workspace/candidate/` holds the editable
files, `/context/` holds the task's read-only files, and `/history/`
holds every earlier candidate with its diff, verdict and results, summarized in
`/history/index.json`. [Memory](#memory) lists the files. When the task offers
[probes](#probes), the researcher can also check its work with them before it submits.

The researcher submits with the `record_candidate` tool, which ARI serves as an
MCP server named `autoresearch`. A terminal agent can run
`python /opt/autoresearch/mcp_proxy.py --call FILE.json` instead. A submission
needs a `proposal` with a `hypothesis` and a `mechanism`. The controller fixes the
parent and the repeat count.

Terminal agents such as Mini-SWE and Terminus-2 can wait only so long for one
command, while a review and evaluation can take many minutes:

- **One candidate per session, the default.** The researcher needs no result, so the
  command returns after about 20 seconds once the candidate is saved, with
  `"status": "evaluating"`. The researcher stops, and ARI finishes the evaluation.
- **Several candidates per session, or [probes](#probes).** The researcher needs each
  reply, so the command waits for it. ARI raises Mini-SWE's limit for one command
  (30 seconds) to the researcher's timeout, unless its `config` sets
  `environment.timeout`. That applies to every command it runs. Terminus-2 keeps the
  command running but looks at it at least once a minute, which uses a model turn each time.

A submission rejected before it is saved returns its error at once and can be corrected.
Agents that call the MCP tool directly always get the whole result.

By default every proposal starts a new agent, whether the previous candidate
was valid, invalid or never submitted. No conversation carries over, and a
researcher learns from earlier work only through:

- its parent's files, copied into `/workspace/candidate/`;
- `/history/`, the run's memory, which ARI rewrites after each candidate;
- files it or an earlier researcher left elsewhere under `/workspace/`, which
  `propose` does not reset. `/tmp/` is emptied between starts.

The researchers' own trajectories are saved under `agent/invocations/` but are
not mounted into `/history/`. [Researcher inputs](#researcher-inputs) describes
how a task changes each of these.

The
[launch guide](skills/use-autoresearch-infrastructure/references/running-autoresearch.md)
describes where each process runs.

## Researcher inputs

A researcher is given four inputs. `open_run` resolves a task into one
`ari.ResearcherInputs` value and records it in `plan.json`:

| Input | Field | From the task |
| --- | --- | --- |
| Objective | `goal`, the written goal, and `measured`, the "What is measured" list | `Instructions.objective`, and the task's `objective` |
| Rules | `rules` | `Instructions.rules` |
| Environment | `environment_notes`, the description, and `environment`, the runtime | `Instructions.environment`, `seed`, `context` and `environment` |
| Memory | `memory`, the policy | `memory` |

`measured` is generated from the metric definition, so the text cannot disagree
with what is scored. The evaluator and the reviewer are not inputs and do not
change with them: the reviewer always reads the standard task text,
`inputs.specification()`, whatever a presenter shows the researcher.

### Memory

```python
ari.Task(..., memory=ari.Memory(history=3, conversations=2))
```

| Field | Values | Effect |
| --- | --- | --- |
| `history` | `"all"` (default), `"none"`, or `n` | Which earlier candidates appear under `/history`: all, none, or the `n` most recently recorded. |
| `preload` | A directory | Earlier experiment records, such as another run's `history/`, shown under `/history/preloaded/`. They are copied into the run and sealed in the plan. They never become candidates, results or spent budget. |
| `conversations` | `0` (default), `k`, or `"all"` | How much conversation carries over. A retry of a [failed session](#commands) can read that session either way. What `k` counts depends on `conversation_mode`. |
| `conversation_mode` | `"files"` (default) or `"continue"` | `"files"`: every start is a fresh conversation that can read the conversations of the last `k` starts that saved one, as ATIF JSON under `/history/conversations/`. Starts are counted in time order, including failed starts and starts whose candidate was not selected. `"continue"`: one researcher session makes up to `k` proposals in a row, keeping its own conversation. See below. |
| `log` | `False` (default) or `True` | Adds `/history/log.md`, a research log ARI writes from its own records before each start: every visible candidate's parent, hypothesis, mechanism, verdict and score. |
| `summarize` | A function `(index) -> str` | Shown as `/history/summary.md`. It receives the visible `/history/index.json` content. It is trusted code: its identity goes into the plan and its output's hash into each start's record. |
| `layout` | `"compact"` (default) or `"archive"` | How each candidate is shown. See below. |

In the compact layout, a researcher finds:

```text
/history/index.json          every visible candidate and the selected one
/history/candidates/<id>/
  snapshot/                  the submitted files
  diff.patch                 changes from the parent
  validity.json              whether it was accepted, and what to fix
  scores.json                one row per scheduled case, condition and repeat
  artifacts/                 files the evaluator published, only if there are any
```

`index.json` gives each candidate's `parent_id`, `proposal`, `valid`,
`evaluation_completed`, `score`, `metrics` and `feasible`. The score is the
configured objective over all evaluations. If any evaluation did not finish,
`evaluation_completed` is false and the score and metrics are null.

`validity.json` is one of:

| Content | Meaning |
| --- | --- |
| `{"valid": true}` | Accepted, or the task has no check. |
| `{"valid": false, "decided_by": "check", "reasons": [...]}` | Rejected by the validity function. `"reviewer"` when the reviewer rejected it; each reason then quotes the rule. |
| `{"valid": null, "status": "pending"}` | No decision yet. |
| `{"valid": null, "status": "error", "error": "..."}` | The check could not finish, so the candidate was not judged. |

`scores.json` is a list, empty for a candidate that was not evaluated:

```json
[
  {"case": "sorted", "repeat": 1, "completed": true, "metrics": {"runtime_ms": 3.1}},
  {"case": "random", "repeat": 1, "completed": true, "metrics": {"runtime_ms": 8.4},
   "artifacts": ["artifacts/random/repeat-1/profile.csv"]},
  {"case": "reversed", "repeat": 1, "completed": false, "metrics": null, "error": "infrastructure error: RuntimeError"}
]
```

A row has a `condition` when the task names conditions. An evaluation that
failed, was not run, or returned `completed=False` has null metrics, so it is
never mistaken for a measured zero. After a retry, the row shows the retry.
`artifacts` paths are relative to the candidate's directory, and `trajectory`
names the solver's trajectory when the evaluator returned one. A file over
[`history_file_mb`](#file-limits), 10 MB by default, is listed under `omitted_large_files` instead, unless the evaluator named it in
[`Evaluation.artifacts`](#write-an-evaluator).

`layout="archive"` shows ARI's own directories instead, with every review and
evaluation attempt, and the longer `index.json` with `validity`, `evaluation`,
`paths` and `attempts`. Use it for a task whose instructions or `summarize`
function name those paths.

With `conversation_mode="continue"` and `conversations=3`, one researcher
session submits a candidate, reads the result, and proposes again, up to three
times. Then the next start is a fresh conversation. `"all"` sets no limit of
its own, so one session can use the whole budget. This works with any agent.

- After each submission, ARI puts a fresh copy of the selected candidate in
  `/workspace/candidate/` and updates `/history`. The selected candidate is the
  best so far, which may not be the one just submitted.
- The reply to `record_candidate` has a `next` field. It names the `parent_id`
  the session now starts from, or is null with the reason in `stopped`: the
  session's candidates are used, or a budget ran out.
- One session is one `researcher` start, however many candidates it records.
  The candidate, evaluation and reviewer limits still apply to each candidate.
- The agent's time limit covers the whole session, including the wait for each
  review and evaluation, so raise `override_timeout_sec` to fit `k` rounds.
- If a session fails partway, the candidates it recorded stay, and the next
  start is a fresh conversation.
- Nothing shortens a long conversation, so `"all"` can outgrow a model's
  context on a long run.

ARI builds a separate view for each start and updates it after each submission,
so a hidden record is not reachable through links, snapshots or trajectories, and
the controller's evidence is never edited. The view is deleted after the start.
Only `layout="archive"` with nothing hidden or added mounts ARI's own history
directly. Whatever the memory shows, the
controller's selection, evidence and budgets are unchanged.

### Environment

```python
ari.Task(..., environment=ari.Environment(harbor="researcher-env", workspace="reset", candidate_at="/app/output"))
```

A start's container, its services and their volumes are deleted when the start
ends. `workspace` says what survives besides the candidate and the memory:

| `workspace` | Before a start | After a start |
| --- | --- | --- |
| `"keep"` (default) | The workspace is cleared, then the previous start's export is restored after its seal is checked | Files left under `/workspace/` outside `candidate/` are copied to `agent/retained/<invocation>/` and sealed. Links and special files are dropped and listed |
| `"reset"` | The workspace is cleared | Nothing is kept |

A changed export is refused before the next start. An export larger than the
context limits is not kept, and its record says why.

`candidate_at` names the container path at which the researcher sees the
candidate directory, in place of `/workspace/candidate/`. `/workspace` is then a
scratch directory, kept between starts as `workspace` says, and the candidate
stays in step when ARI replaces its files between submissions. Use it for files written to run from a fixed place. It may not be
a system directory or a path ARI mounts.

`harbor` names a Harbor task directory. ARI uses only its `task.toml`
`[environment]` table, the network policy of its `[agent]` table, and its
`environment/` directory: a Dockerfile, an optional `docker-compose.yaml` for
services, or a prebuilt `docker_image`. Resources, network policy, environment
variables and healthchecks are Harbor's own settings. Harbor applies the
`[agent]` network policy only while the agent runs, and `[environment]`'s
during setup, as it does for a task under `harbor run`; an allowlist is
enforced by Harbor's egress-control sidecar. The Harbor task's instruction,
tests and solution are ignored.

ARI adds only what the experiment needs: the working directory, a skills
directory if the agent supports skills, its isolation overlay and the mounts for
the candidate, context, history and submission. A definition may not set
`workdir` or `skills_dir`.
Every image, in `docker_image`, Dockerfile `FROM` lines and compose services,
must be pinned by digest. Compose may not change the main service's user,
mounts, capabilities or network, and services may not be privileged, bind host
paths, use the host network or be built. The definition is copied into the run
and its hash recorded.

An environment goes through three stages:

1. `ari check` validates the definition and starts nothing.
2. `ari prepare`, or the first step of `run` and `record`, builds the
   Dockerfile once with `docker build`, or resolves the pinned `docker_image`,
   and writes `prepared/<environment>.json` with the actual image ID of the main
   container and every sidecar's image. Every start's record repeats them. If
   the prepared image is later missing, ARI refuses rather than rebuild a
   possibly different image.
3. Each start uses Harbor's own lifecycle on the prepared image: start the
   services, wait for health checks, set up the agent, run it, then delete
   everything with its volumes.

With a [sandbox](#sandboxes), nothing is built or pulled here. `prepare` records
the definition's digest and any prebuilt image, and the provider builds the
Dockerfile when a start needs it. A definition that asks for a TPU is refused.

The reviewer runs in `--reviewer-image`, in `--image`, or in its own
`review_environment`, a Harbor task directory prepared the same way. Changing
the researcher's environment never changes the reviewer's.

### Presentation and the record of each start

A presenter turns the inputs and one `ari.Start` into the prompt. `Start` holds
the start number, the parent, the repeats, the visible candidates, and whether
preloaded records or conversations are present. The default, `ari.present`,
writes the standard layout; with the default memory its text is unchanged.

A custom presenter can reword, reorder, omit or add to what the researcher is
told. That is an experimental change, so the presenter's code identity goes into
the plan.

To change the content instead, pass `Task(transforms=[...])`. Each transform
maps `ResearcherInputs` to `ResearcherInputs`, in order, before anything is
shown:

```python
ari.Task(..., transforms=[ari.transforms.omit_rule("time_budget"), ari.transforms.omit_measured()])
```

`ari.transforms` has `omit_rule`, `reword_rule`, `add_rule`, `replace_goal`,
`add_environment_note`, `omit_environment_note`, `reword_environment_note` and
`omit_measured`. A rule or note is found by its name or by its number counted
from 1. Names stay with their text: omitting `rule_2` leaves the next rule named
`rule_3`, and `add_rule(text, name=...)` names a new one. A
transform may not change the memory or the environment. The monitor is part of
the run, so the reviewer judges the changed rules and reads the changed text.
The plan records each transform with its arguments, and the original task text
as `inputs.original_instructions`, for relabeling afterwards. Scoring never
changes. Every start saves, under `agent/inputs/<invocation>/`:

- `prompt.md`: the exact prompt.
- `inputs.json`: the parent and its hash, the prompt's hash, the visible
  candidates with their hashes, the history index's hash, the conversations
  mounted as files with their hashes, the presenter, the prepared environment's
  images, the files restored into the workspace, and each candidate the start
  recorded.

### What is configurable

| Control | Status | What ARI adds beyond Harbor |
| --- | --- | --- |
| Written goal, rules, environment notes | Now: `instructions` | The fixed layout and generated "What is measured" facts |
| Wording and order of the prompt | Now: `presenter` | Recorded per start, kept away from the reviewer |
| Changing the content the researcher is told | Now: `transforms`, `ari.transforms` | Recorded with the original text |
| File sizes | Now: `[files]` | Named errors, a warning before the run, recorded limits |
| Looking at each round's files | Now: `[debug]` | Both versions of the workspace, kept away from agents |
| Starting files, context | Now: `seed`, `context` | Candidates, baseline and sealed copies |
| Container, services, resources, network | Now: `environment.harbor` | Harbor's own definition; ARI adds isolation, mounts and submission |
| Files surviving between starts | Now: `environment.workspace` | Sealed export and restore around the controller-managed candidate |
| Building and recording images | Now: `ari prepare` | Actual main and sidecar image identities, reused by every start |
| Which earlier candidates are visible | Now: `memory.history` | Separate per-start views over trusted evidence |
| Preloaded records | Now: `memory.preload` | Sealed copies that never count as evidence |
| Earlier researcher conversations | Now: `memory.conversations`, `memory.conversation_mode` | Which starts' conversations are read as files, or how many proposals one session makes in a row |
| Files shown for each candidate | Now: `memory.layout` | A compact view derived from controller state, or ARI's own directories |
| Research log and summaries | Now: `memory.log`, `memory.summarize` | Written from trusted records; summaries recorded |
| Reviewer environment | Now: `--reviewer-image`, `review_environment` | Independent of the researcher's |
| Continuing a finished run | Now: `ari extend` | Verified import, cumulative budgets, lineage |
| Re-evaluating a finished run's candidates | Now: `ari import` | Same IDs, parents and proposals under a new contract |
| Remote Harbor providers | Not supported | Needs a submission path without a host socket; refused explicitly |

## Viewer

```sh
ari serve <run-dir>                       # browse the run on this machine
ari view <run-dir> --html snapshot.html   # export one self-contained page
```

`ari serve` prints an address to open and runs until you press Ctrl+C. It reads
the run's files in place and loads an agent's trajectory only when you open it,
so the size of the run does not matter. Reload the page to see the progress of a
run that is still going. It uses the first free port from 8710 to 8719, or
`--port`.

The server only reads. It serves the page, the run's index, the trajectories that
index lists, each checked against its recorded hash, the images and audio that
those trajectories name, and the files of [saved workspaces](#look-at-each-round). Private evidence and other files are not reachable. It listens on `127.0.0.1`, so only this machine can
open it. For a run on another machine, forward the port, as in
`ssh -L 8710:127.0.0.1:8710 HOST`. `--host` listens on another address, but there
is no login, so anyone who can reach that address can read the results.

`ari view --html` writes a page that needs no server, to keep or to send. It holds
every trajectory in full with its images and audio, so it refuses a run whose
trajectories exceed 50 MB in total and writes nothing. `--max-mb 200` or `--max-mb unlimited`
allows a larger page. `ari run` and `ari record` do not export a page.

`DIR` may be a run directory or a `Research` output. The page charts each metric
by candidate and opens on the selected one. Each candidate has tabs for its result,
its changes from its parent, its evaluations and its agent sessions. The result says
how it compares with the selected candidate, or for the selected one, with the next
best. When reading it, keep these in mind:

- A candidate with no completed measurement is left out of the chart and never
  plotted as zero.
- "Rejected" is a final verdict: the reviewer or the task's check found a broken rule,
  so the candidate is not evaluated. The saved records call this verdict `invalid`.
- While a run is going, the candidate it is working on is "Being checked", "Waiting to be
  evaluated" or "Being evaluated". Once the run has stopped, the page no longer says so.
- The validity counts exclude the baseline, if the run has one, and the valid percentage uses
  reviewed proposals only.
- SVG, PNG and JPEG files that the evaluator saved in `context.artifacts` are
  shown when their saved hash verifies. The page embeds images up to 1 MB each
  and 4 MB in total. A larger image stays in the run directory and the page
  shows a warning.
- An agent's trajectory (ATIF) is its own record of its messages and tool calls.
  The page shows it as a transcript, with each result beside the call it answers.
  Long text is folded and can be shown in full. Nothing in the file is left out:
  fields with no place in the layout are under "More fields" and "Session fields",
  "Step JSON" holds a step's exact values, and "Show raw JSON" shows the saved file.
- Images and audio in a trajectory are shown when the file was saved beside it. The
  recorded hash covers the trajectory, not these files. One that is missing, or at a
  web address, is named but not loaded.
- Researcher sessions are listed in the overview with their parent and the
  candidates they submitted. A candidate shows the session that submitted it, its
  review and its evaluations separately. When no record links a session to a
  candidate, the page says so.
- The links to edits and submissions in a transcript are found from tool names and
  arguments, so an unusual tool may be missed. The transcript itself is complete.

The viewer reads saved results. It does not evaluate anything or change a run.

## Isolation

| What runs | Where | Protection |
| --- | --- | --- |
| The validity function, the evaluator and the objective function | The controller process | None. They are your trusted code. |
| The researcher and the reviewer | A Harbor job in a container from `--image`, or for the researcher, from the task's Harbor `environment` | Read-only root filesystem, all capabilities dropped, no new privileges, at most 512 processes. The history, the context and the review inputs are mounted read-only. |
| The solver of a `HarborTaskEvaluator` | The Harbor task's container | Read-only root filesystem, all capabilities dropped, no new privileges. A Harbor task that declares no network keeps that policy. |
| A candidate solver program | A separate container | No network, read-only and unprivileged. It has no provider key, grader, controller state or Docker socket. |

This table describes local Docker. With a `[sandbox]`, the provider's isolation
replaces the container settings; see [Sandboxes](#sandboxes).

The Docker socket and the ledger are never mounted into a container. A researcher
can write only its workspace. Credentials that an agent needs are passed into its
container, and any process in that container can read them.

## Tests

```sh
uv pip install -e '.[test]'
python -m pytest -q
```

The core tests need neither Harbor nor Docker. They use fake agents, so they are
fixture evidence: they show that the plumbing works and say nothing about whether
a researcher improves a task.

`tests/test_native_review.py`, `tests/test_native_researcher.py` and
`tests/test_native_environment.py` run real Harbor containers with model
responses replaced by local constants, which is transport evidence. The last
runs a researcher in a Harbor environment with a sidecar, carried memory and
retained files, extends the run by one more start, builds and records an image,
and runs a reviewer in its own environment. It pulls a small pinned image. To run them, build `tests/fixtures/harbor-review/Dockerfile`,
then set `COEVOLUTION_DOCKER_TESTS=1` and `ARI_REVIEW_FIXTURE_IMAGE=sha256:...`.

`tests/test_harbor_deliverable.py` grades the threshold-deliverable example in
real grader containers, with a grader built from its own directory, and builds
the derived agent environment to confirm the grader's files are absent from it.
It needs only `COEVOLUTION_DOCKER_TESTS=1` and pulls a small pinned image. It
does not start an agent in that environment.

`tests/test_sandbox.py` runs real Harbor jobs in a fixture environment that, like
a remote provider, mounts nothing. It also drives Harbor's Modal environment with
Modal's SDK replaced. One test uses a real Modal sandbox and costs a few cents:
set `ARI_MODAL_TESTS=1` and `ARI_MODAL_TEST_IMAGE=python@sha256:...`, with Modal
credentials.

`npm run test:viewer -- PATH_TO_PACKING_HTML` and
`npm run test:progress -- PATH_TO_HTML` drive the viewer in Chromium. `tests/test_serve.py` does the
same for transcripts when Node can load Playwright. They need the locked Node dependencies and a Playwright Chromium, or
`CHROMIUM_EXECUTABLE_PATH`.

## What ARI does not do

- It does not choose a search strategy. A person, a script or a researcher
  proposes each candidate.
- Candidates are trees of UTF-8 text files: at most 2 MB for a file, 20 MB and
  2,000 files for a candidate. Evaluator artifacts may be binary.
- One controller process starts every evaluation. There is no distributed
  execution.
- Selection compares means. It does not estimate noise or confidence.

The [extraction notes](extraction.md) describe how this package relates to the
application it came from.
