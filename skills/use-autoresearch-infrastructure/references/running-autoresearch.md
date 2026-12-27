# Configure and launch a run

A run needs a task directory containing `task.py`, run settings in `run.toml`,
and a container for its agents: the Harbor task's own, or an `--image`. The
[API reference](../../../reference.md) lists every run setting, command option
and saved file. This guide covers the choices you make: agents, budget, image and
credentials, and the order of commands. [Design a task](task-integration.md)
covers `task.py`.

Copy the run settings of the closest example:
[curve-fitting/run.toml](../../../examples/curve-fitting/run.toml) (researcher and reviewer),
[curve-fitting/local.toml](../../../examples/curve-fitting/local.toml) (no agents),
[sum-instructions/run.toml](../../../examples/sum-instructions/run.toml) and
[sum-harness/run.toml](../../../examples/sum-harness/run.toml) (with a solver).

Run settings have these tables:

| Table | Holds |
| --- | --- |
| `[limits]` | `candidates`, `reviewer_replacements`, `evaluations`, `repeats` and `parallel` |
| `[researcher]` | The agent that proposes candidates. Leave it out to propose them yourself with `ari record`. |
| `[reviewer]` | The agent that judges each candidate against the task's instructions |
| `[probes]` | How often a researcher may use each of the task's probes before each submission |
| `[files]` | How large saved and provided files may be; see the [file-budget checklist](workspace.md#file-budget-checklist) |
| `[debug]` | `workspace = true` saves each researcher's files at the start and end of its round |
| `[task]` | Values the task reads, such as the solver in `[task.solver]` |
| `[sandbox]` | Where containers run instead of local Docker, such as `type = "modal"` |

## Where each part runs

| Part | Where it runs | What its image must contain |
| --- | --- | --- |
| `ari`, the validity function and a Python evaluator | The host process | |
| Grader of an `ari.bases.harbor_deliverable` task | A new container for each evaluation, from the Harbor task's image | Whatever the task's grader script uses. It is built once from the task's Dockerfile. |
| Researcher and reviewer of an `ari.bases.harbor_deliverable` task | The Harbor task's container, without the grader's files | `python` on the path, and what the chosen agent needs. If the task's image lacks it, build an image from the task's own that adds it and pin its ID as `[task] image`. No `--image` is passed.  The task's `[agent]` network allowlist applies while they work: an agent that calls its provider from inside the container needs that host in it, or under `[task] allowed_hosts`. |
| Researcher | A container from `--image`, or from the task's Harbor `environment` | `python` on the path, for the submission client, and what the chosen agent needs: `tmux` for Terminus-2, the CLI for Codex or Claude Code |
| Reviewer | A container from `--reviewer-image` if given, else `--image`, or from the task's `review_environment` | What the chosen agent needs |
| Solver of an `ari.bases.harbor_harness` task | Its CLI sessions run in containers from `--image` | The `codex` or `claude` CLI |
| Solver of an `ari.bases.harbor_task_files` task | The Harbor task's own container | What the solver agent needs. Pin a prepared image with `[task] image`. |

The agent containers have a read-only root file system and no added privileges.
The researcher can write to `/workspace` and `/tmp`. It reads the task's context
at `/context` and earlier candidates at `/history`: each has a `validity.json` and a
`scores.json`. Graders, the ledger and the
Docker socket stay on the host. `/logs` is also writable, for the logs agents
write while they start. Only Harbor's own log directories in it are kept.

## Configure the agents

`[researcher]` and `[reviewer]` are ordinary Harbor `AgentConfig` tables.

```toml
[researcher]
name = "terminus-2"
model_name = "openrouter/openai/gpt-6-luna"
override_timeout_sec = 300
[researcher.kwargs]
record_terminal_session = false
```

Review is on by default. The reviewer judges each candidate against the task's
instructions, after the task's validity function if it has one.

- Without a `[reviewer]` table, the reviewer uses the researcher's agent. Add
  the table to give the reviewer its own harness, model or timeout.
- To turn review off, write `reviewer = false` at the top of `run.toml`. The
  task's validity function alone then decides validity. Without a validity function, every candidate is
  valid.
- ARI refuses settings that have no `[researcher]`, no `[reviewer]` and no
  `reviewer = false`. It also refuses to run without a settings file.
- The researcher must be a Harbor agent that supports MCP servers and writes
  ATIF trajectories. `codex`, `claude-code` and `terminus-2` qualify.
- `kwargs` holds the agent's own options. An unknown option is refused when the
  run opens, before any start.
- Most researchers submit a candidate and then wait while ARI reviews and
  evaluates it. Set its timeout long enough to cover that wait. The default is
  the task's own limit, such as a Harbor task's `[agent] timeout_sec`, or else
  600 seconds; the most is 86400, for one session that makes every proposal.
  A reviewer's most is 7200.
- The agent's own client also limits how long one tool call may take. For
  Codex, ARI sets the submission tool's `tool_timeout_sec` to the researcher's
  timeout, in the `config` it passes to Codex, so a long review and grading does
  not end the session. Mini-SWE and Terminus-2 submit from the shell: with one
  candidate per session, the submission returns once the candidate is saved, and ARI
  evaluates it after the session. With several candidates or probes, ARI raises
  Mini-SWE's limit for one command to the researcher's timeout, and Terminus-2 checks
  about once a minute. Other agents keep their client's limit. If the
  connection breaks anyway, ARI still finishes and saves the candidate, and the
  next start continues from it.

Each task defines what it reads from `[task]`. The two Harbor examples read
the solver from `[task.solver]` with different keys, described in
[Harbor tasks](harbor-harness.md).

## Size the budget

`[limits]` bounds candidates and evaluations in one run directory. Let `P` be
the number of proposals you want and `C` the number of cases.

| `[limits]` key | Set it to |
| --- | --- |
| `candidates` | At least `P + 1`, for the baseline, or `P` with `baseline = false`. |
| `reviewer_replacements` | How many drafts the reviewer rejected may be replaced without using up a candidate. It defaults to `candidates`; 0 makes every rejected draft count. |
| `evaluations` | Leave it out for no limit, so `candidates` and `repeats` bound the run. To cap the total, at least `candidates × C × repeats`. |
| `repeats` | How many times each candidate is measured on each case. The default is 1. |
| `parallel` | How many evaluations run at a time. The default is 1. |

```toml
[limits]             # the baseline plus two proposals, on one case
candidates = 3
evaluations = 3
```

A start is one launch of an agent or a Harbor trial. ARI counts it in
`starts.json` before the launch and does not refund it if the launch fails.
Starts are counts. They do not limit tokens or cost. You do not set them. They
follow from the limits:

| Start kind | Most starts in one run directory |
| --- | --- |
| `researcher` | `candidates - 1`, or `candidates` with `baseline = false`, plus the replacements used, times `max_attempts` |
| `reviewer` | `candidates` plus `reviewer_replacements`, because the baseline is reviewed too. With `trust_seed = true` under `[review]` the unchanged baseline uses none. |
| `solver_trial` | `evaluations`, in a task built with `ari.bases` |
| `solver_session` | `evaluations` × `max_sessions`, in an `ari.bases.harbor_harness` task |

A researcher session that ends without a candidate still uses its start. Raise
`candidates` by the number of failed sessions you want to allow for.

Before evaluating a candidate, ARI checks that all of its missing evaluations fit
the remaining budget. If they do not fit, it starts none of them and records the
evaluation as incomplete. `ari run` stops before a proposal it could not
evaluate.

## Prepare the image

Pass an immutable reference with `--image`: an image ID such as
`sha256:<64 hex digits>`, or `repository@sha256:<digest>`. A tag is refused,
because a tag can be moved to a different image during a study.

```sh
docker build --secret id=session_ca,src=/etc/ssl/certs/ca-certificates.crt \
  -t ari-solver:local autoresearch_infrastructure/docker/solver
docker image inspect ari-solver:local --format '{{.Id}}'
```

That [packaged image](../../../docker/solver/README.md) contains Python, tmux,
Codex and Claude Code. Runs without agents need no image.

The reviewer uses the same image unless you pass `--reviewer-image <image-id>`.

A task can instead give the researcher a Harbor environment with
`environment=ari.Environment(harbor="<harbor-task-directory>")`, and the
reviewer one with `review_environment=`. ARI reads only that directory's
`task.toml` `[environment]` table and its `environment/` directory: a
Dockerfile, an optional `docker-compose.yaml` for services, or a prebuilt
`docker_image`. Pin every image by digest. Such an agent needs no `--image`.
`ari check` validates the definition and builds nothing. Build before the paid
run, so a build failure costs no start:

```sh
ari prepare <task-directory> --output <run-directory>
```

It records the image IDs it built or resolved in `prepared/` inside the run
directory, and every start uses exactly those. Containers run on
local Docker unless `run.toml` has a `[sandbox]` table, such as `type = "modal"`.
Images must then be named as `repository@sha256:...` or built by the provider
from the Dockerfile; read [Sandboxes](../../../reference.md#sandboxes) first.

## Credentials

Set each provider's API key in the environment of the process that runs `ari`.
For `openrouter/...` model names the variable is `OPENROUTER_API_KEY`. The solver
of `HarborHarnessEvaluator` reads `OPENAI_API_KEY`, `OPENROUTER_API_KEY` or
`ANTHROPIC_API_KEY`, depending on its provider.

Do not write keys in `run.toml` or `task.py`. The settings are saved in
`plan.json`, and the task's context is shown to the researcher. Treat a key that
is passed into a container as readable by anything that runs in that container.

## Check, then launch

Run `ari check` first. It opens the task and the settings, saves the plan and
prints the budget. It starts and builds nothing, so this example needs no Docker
and no models:

```sh
uv run ari check autoresearch_infrastructure/examples/curve-fitting \
  --config autoresearch_infrastructure/examples/curve-fitting/local.toml \
  --output /tmp/curve-check
```

```text
Status: checked
Selected: None
Candidates: 0 of 5 used
Evaluations: 0 of 4 used
Review: the task's validity function
Workspace: /tmp/curve-check/research/sessions/research/workspace/candidate
Browse: ari serve /tmp/curve-check
```

With agents configured, the output also lists `Agent starts`: those used and the limit for each kind.
`Review:` names who decides validity: `the task's validity function, then a reviewer`,
`a reviewer`, `the task's validity function`, or `off`. A mistake in the settings, a missing
image or an unsupported agent makes the command fail before it creates anything.

Then use one of two commands:

- `ari record` saves the current workspace as a candidate, then reviews and
  evaluates it. Use it for edits you make yourself or from a script. The first
  call records the baseline.
- `ari run` measures the baseline, unless the settings say `baseline = false`, then starts researchers until a budget runs
  out. Each researcher starts from the selected candidate, which is the best
  valid, fully measured candidate so far, and may submit one candidate, or fix and
  resubmit a draft the reviewer rejected. This
  command may incur charges, so run it only with the user's approval.

```sh
ari run <task-directory> --output <run-directory> --image <image-id>
```

## Continue or start again

Running the same command again on the same run directory continues with the
budget that is left. Completed measurements are kept.

If the task, the run settings or the image changed, ARI refuses with
`Run plan changed; use a fresh output`. A new run directory has a new
`starts.json`, so its starts begin at zero. Add up the budgets of all the run
directories you report on.

Two commands start a new run directory from a finished one. Both only read the
source and start nothing themselves; follow each with `ari run` on the new
directory.

| The user wants | Command | What carries over |
| --- | --- | --- |
| More candidates than a finished run's limits allowed | `ari extend <task> --from <finished> --output <new> --config <larger-limits.toml>` | Candidates, reviews, measurements, selection and every start already used. Limits are cumulative totals. Nothing is evaluated again, so the task, reviewer and image must be unchanged. |
| The same candidates judged under a changed evaluator or rules | `ari import <task> --from <finished> --output <new>` | The candidates' files, parents and proposals. Each is reviewed and evaluated again, and the new run's limits pay for it. |

Report an extension's budget as cumulative: the source's usage is already
counted in the new directory.

## Read the results

`ari run` and `ari record` write `summary.json` in the run directory. It
lists each candidate's status, reasons, metrics and score, the selected candidate, and the budget and starts used. Its `stopped`
field names the budget that ended the run. `observed_cost_usd` is the sum of the
costs that agents reported. `total_cost_usd` is `null` when any start reported no
cost, because an unreported cost is unknown.

```sh
ari serve <run-directory>                         # browse in a web browser, until Ctrl+C
ari view <run-directory> --html <new-file.html>   # export one self-contained page
ari inspect <run-directory>                       # the same data as JSON
```

`ari serve` keeps running, so give the user the command instead of waiting for it.
The page shows candidates, diffs, verdicts, scores and transcripts of the researcher, the reviewer and any model-driven solver.

<a id="another-optimization-task"></a>

## Drive the loop from your own Python

`ari run` starts one researcher at a time from the selected candidate. For a
different loop, call the same functions from Python:
[`launch.open_run`](../../../src/autoresearch_infrastructure/launch.py) opens a
task with its settings, and
[`search.propose`](../../../src/autoresearch_infrastructure/search.py) runs one
researcher start. [Programmatic use](../../../docs/programmatic.md) describes the
Python interface.
