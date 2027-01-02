# Design a task

Most tasks are a Harbor task directory with a short `task.py` that calls
`ari.bases.harbor_deliverable`; [Harbor tasks](harbor-harness.md) covers that
layout. The decisions in this guide are the same either way: the objective, the
evaluator (for a Harbor task, its grader script), validity, the instructions
and how to test. Where it says "evaluator", a Harbor task's grader script plays
that part, and returns its numbers by writing the reward file.

Underneath, a task is a Python file, `task.py`, whose `task(run)` function
returns an `ari.Task`. A task has four parts:

| Part | What it is |
| --- | --- |
| `seed` | The directory of starting files. Each saved version of them is a candidate. |
| `instructions` | The goal and every constraint, as one text |
| `objective` | The metric to improve |
| `evaluator` | Trusted code that measures one candidate on one case |

Three optional parts refine them: `validity`, `cases` and `context`. The
[API reference](../../../reference.md) lists every signature. This guide is
about the decisions behind them. Start from the closest example:

- [curve-fitting/task.py](../../../examples/curve-fitting/task.py): a Harbor task
  graded by its own script, with extra metrics, a validity function and a plot.
- [threshold-deliverable/task.py](../../../examples/threshold-deliverable/task.py):
  a Harbor task with a score that is held out from the researcher.
- [packing/task.py](../../../examples/packing/task.py): the shortest task with a
  Python evaluator and no container.
- [sum-instructions/task.py](../../../examples/sum-instructions/task.py) and
  [sum-harness/task.py](../../../examples/sum-harness/task.py): tasks measured on
  Harbor tasks, each built with one call to `ari.bases`. See
  [Harbor tasks](harbor-harness.md).

## The objective

State the goal in one sentence, then name the one metric that measures it and
its direction. Pass that sentence as the objective's description, so that the
saved run and the viewer show the goal.

```python
import autoresearch_infrastructure as ari

RMSE = ari.Metric("rmse", direction="min")
MAX_ERROR = ari.Metric("max_error", direction="min")
OBJECTIVE = ari.Objective(
    RMSE, metrics=(RMSE, MAX_ERROR),
    description="Fit a polynomial to the observations",
)
```

- A single `ari.Metric` is a complete objective when the evaluator reports
  nothing else.
- To record other useful numbers, list every metric the evaluator reports in
  `metrics`. Only the first argument and the tie-breakers affect ranking.
- Use a tie-breaker for a secondary goal, such as fewer tokens at equal success.
- Use a bound (`minimum`, `maximum`) for a hard limit. A candidate outside a
  bound is measured but can never be selected. The packing task does this for
  its weight limit.

ARI averages each metric over all cases and repeats, then ranks candidates by
the score of those averages.

### When a goal has several parts

Start by looking for one metric that measures what the user wants. It can combine
measurements, for example as a weighted average. A tie-breaker or a bound often covers a secondary goal or a hard limit.
If the parts keep pulling against each other, the metric may be missing what the user cares
about, so revisit it before splitting the task.

Separate searches are an option when the parts are different deliverables that
can be judged on their own. They need separate budgets, and someone has to check that
the results work together.

## The evaluator

The evaluator is trusted code that measures one saved candidate on one case.
Decide how it ends in each situation:

| Situation | What to do | What ARI records |
| --- | --- | --- |
| The candidate was measured, however badly it did | Return an `ari.Evaluation` | A completed measurement. A wrong answer is a low score. |
| The measurement did not finish, but there is something to keep, such as a partial trajectory | Return an `ari.Evaluation` with `completed=False` | No score, whatever its metrics say. The candidate cannot be selected, and `ari run` stops if it is the baseline. |
| The measurement could not be made | Raise an exception | An incomplete evaluation with no score. The candidate cannot be selected. |

ARI tries each evaluation once. If some failures are flukes, such as a rate limit, give the
task a `retry` function that returns `"final"`, `"retry"` or `"pause"`, and set
`evaluation_attempts` under `[limits]`. Return `"pause"` when the work may still be
running, so that ARI never starts a duplicate; a person then settles it with `ari resolve`.
Do not retry a timeout that a slow candidate can cause. See
"Retry failed evaluations" in `reference.md`.

ARI never imports or runs candidate files. If your evaluator executes candidate
code, it must isolate that execution itself, for example in a container. Parsing
a candidate's JSON on the host, as the packing evaluator does, is safe. A Harbor
task's grader always runs in its own container, so it may execute the
deliverable.

Save files that explain a score, such as plots or logs, under
`context.artifacts`. The researcher can read them in later sessions. A Harbor
grader writes them under `/logs/artifacts`, and the task passes
`feedback_artifacts=True`.

## Validity: the function and the reviewer

Validity answers one question: is this candidate allowed? ARI decides it before
any evaluation and never evaluates a candidate that is not allowed. Quality is
the evaluator's separate question, so an allowed candidate can score badly.

Two mechanisms decide validity, in this order:

| Mechanism | What it enforces | Cost |
| --- | --- | --- |
| The task's `validity` function, optional | The constraints a function can decide exactly: file names, schema, value ranges | None |
| The reviewer, an agent | Every rule in the instructions, including those that need judgment, such as "does not hard-code answers for specific cases" | One `reviewer` start for each candidate that passes the validity function, including the baseline |

Review is on by default. The reviewer is given each rule under Constraints,
Rules as a separate check, and its verdict names the rule a candidate broke. It
also reads the whole instructions the researcher read, to understand what each
rule refers to, but it enforces only the rules. Write every rule into the instructions, including the ones
the validity function also enforces. A rule that exists only in your head or only in a README
is not enforced. With review on, instructions that list no rules are refused.

A list of item names can be fully checked by a function. Code needs the
reviewer, because valid syntax does not show that the code avoids hard-coded
answers.

Write constraints about facts the reviewer can see in the candidate and baseline
files. The reviewer cannot see graders or hidden data. A missing, malformed or
uncertain verdict counts as invalid.

Run settings can turn review off with `reviewer = false`. The validity function alone then
decides validity, and without a validity function every candidate is valid.

## Cases and repeats

Each name in `cases` is one fixed input, and every candidate is evaluated on
every case. Use more than one repeat (`repeats` in the run settings' `[limits]`)
when the measurement is noisy, as it is with a model-driven solver.

With fixed repeats, every measured candidate gets the same budget. If most
candidates fall well short, the designer may want to consider a custom evaluator
or Python search loop that can
[spend more rollouts on promising candidates](low-fidelity.md#spend-more-rollouts-on-promising-candidates).

The researcher can study the results of these cases. To test a result on cases
the researcher never saw, see [Screen and confirm](low-fidelity.md).

## The instructions and the context

Write the instructions in two sections.

- **Objective** describes the work, why it matters and how it is measured.
  A suggestion about approach can close it.
- **Constraints** has two lists. **Rules** are conditions the reviewer can
  use to reject a candidate. **Environment** describes what the sandbox
  enforces regardless of the researcher's choices.

[cpu-llm-decode-throughput.md](import-examples/cpu-llm-decode-throughput.md)
is a complete example. The same three things can be given in Python as
`ari.Instructions(objective=..., rules=[...], environment=[...])`. For a Harbor
task, `instruction.md` is the Objective and `task.py` passes the Rules as a
list, as [curve-fitting/task.py](../../../examples/curve-fitting/task.py) does.

ARI lays the instructions out the same way for every task and adds what the task already knows: the starting files, the metric and its direction, tie-breakers, bounds, and the number of cases and repeats. Do not restate the direction in prose. Any other heading at those levels is refused, so a misplaced
section is never silently ignored.

Leave out the file layout and how to submit. ARI adds
[that part](../../../src/autoresearch_infrastructure/researcher-protocol.md) for
every researcher.

The researcher can read everything in `context` and in the starting files. Keep
graders, expected answers and credentials out of both. Telling the
researcher not to read a file does not prevent it.

### Write for someone seeing the problem for the first time

Assume the researcher has never seen the conversation where you designed
the experiment. Open the Objective with what they have, what to produce and what
would make it useful. Include the key fact they need to understand the job
even if the full source is available in a file. Explain a term before using
its short name.

For example, this opening assumes the reader already knows the system.

> Improve `search.py`. Minimize p95 on the replay set. Keep results identical.

Here is the same assignment with the user and the problem first.

> You're given the search program for a public library's catalog. Most searches
> finish quickly, but some take several seconds, and visitors at the front desk
> give up waiting. Make the slow searches faster by editing `search.py`.
>
> We run a fixed list of real searches and time each one. The score is the
> 95th percentile time (p95): 95 out of 100 searches finish at least this fast.
> Every search must still return the same books in the same order.

Take the approach from this example, not its structure. A simple task may need
only two or three sentences.

### Explain how to interpret the result

If it is not obvious how the score ranks candidates, show a choice between two
drafts. In the example above, suppose one draft averages 40 ms with a p95 of
900 ms, and another averages 60 ms with a p95 of 200 ms. The second draft wins,
because the score looks at the slow searches and not at the average.

Where you can, explain what a researcher can learn from a disappointing result.
In the same example, if the average improves and p95 does not, the change helped
searches that were already fast. Look at which searches are still slow and what
they have in common.

### Check the assembled prompt

Read the first message as the researcher will see it, including text ARI
adds. To get it without starting a researcher,
[rehearse the task](workspace.md#rehearse-without-a-model) and open a `prompt.md`
under `<run-directory>/research/sessions/research/agent/inputs/`.
`ari instructions --rendered` prints only the task's own instructions.

Check that the reader can identify the first useful action, explain why
one draft beats another and distinguish a rejected draft from a low score.
Replace strings of questions with direct guidance. Remove advice for other
assignments and any duplicate instructions that disagree about the same step.

## Fixed inputs

ARI refuses to reopen a run directory after the task file, the run settings, the
instructions, the context, the starting files or the evaluator's source file
change. A change then requires a fresh run directory, so old and new
measurements are never mixed.

An input that lives elsewhere, such as a dataset or a dependency, is not
detected. Write its version or hash as a constant in `task.py`. Updating the
constant changes the task file, which ARI does detect.

## Test the task before a search

1. Run `ari check`. It loads the task and the run settings and starts nothing.
2. Run `ari record` with run settings that have no agents and say
   `reviewer = false`, like
   [curve-fitting/local.toml](../../../examples/curve-fitting/local.toml). The
   first call measures the baseline and prints the workspace directory. For a
   Harbor task it also builds the grader's image, so it needs Docker.
3. Edit the workspace and record again for each of these. A known good change
   should score better. A forbidden change should be rejected by the validity function. A
   poor but allowed change should be measured with a low score.
4. If the evaluator can fail for reasons outside the candidate, make it fail once
   and confirm that the evaluation is recorded as incomplete.

These are fixture tests of your own code. They do not test the constraints
that only the reviewer judges. The first run with real agents tests the
instructions, the image and the reviewer, so keep its budget small.
