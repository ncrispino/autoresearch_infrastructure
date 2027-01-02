# Screen and confirm

A researcher that studies the results of its own cases can fit them. To learn
whether an improvement holds in general, use two sets of cases:

- The screen panel is small and cheap. The researcher sees its results and
  proposes candidates against it.
- The confirmation panel is separate. No researcher sees it. It measures the
  baseline and the selected candidate once the search is over.

## Choose the panels

- Keep the panels disjoint and fix both before the search. Do not choose them
  from scores.
- Say what makes the screen panel cheaper: fewer cases, less data, fewer repeats
  or a shorter simulation.
- Keep the solver, the model and the grader the same on both panels. A smaller
  model is a different solver, and its results do not predict the larger one.
- Check that the screen panel can tell candidates apart. If the baseline already
  succeeds on every screen case, there is nothing to improve. A very small
  dataset can also reverse a ranking, for example when query cost depends on
  table size.
- The instructions and the validity function apply on both panels. A smaller panel does not
  permit a forbidden edit.

## Run the two panels

Each panel is its own run directory with its own cases. Metrics are averaged
over all cases of a run, so two panels in one run would be mixed into one score.

1. Run the search on the screen panel.
2. Fix the choice before looking at any confirmation result: the selected
   candidate, and the hash of its files.
3. In the confirmation run, measure the baseline first. Then measure the selected
   candidate from its exact saved files, with the same repeat count.
4. Report both panels separately, with every failure and every case that got
   worse. Do not average screen and confirmation scores together.

If confirmation results lead to more search, the confirmation panel has become
development data. Reserve new cases before making a final claim.

### With the harness study

For solver programs on Harbor benchmarks,
[the harness study](harbor-harness.md#the-benchmark-harness-study) does all four
steps and counts the starts of both panels in one ledger.

### With `ari`

`ari run` searches one panel. For a confirmation run, make the task choose its
cases from the run settings, for example from a `[task] panel` value that
`task.py` reads through `run.settings.task`. Keep the confirmation cases out of
the screen run's context. Then:

```sh
# Search on the screen panel.
ari run <task-directory> --config screen.toml --output <screen-run> --image <image-id>

# Confirmation: the first record measures the baseline.
ari record <task-directory> --config confirm.toml --output <confirm-run> --image <image-id>

# Replace the confirmation workspace with the selected candidate's saved files.
rm -r <confirm-run>/research/sessions/research/workspace/candidate
cp -r --no-preserve=mode <screen-run>/research/sessions/research/history/candidates/<selected-id>/snapshot \
  <confirm-run>/research/sessions/research/workspace/candidate

# The second record measures it as candidate-0002.
ari record <task-directory> --config confirm.toml --output <confirm-run> --image <image-id>
```

`confirm.toml` needs no `[researcher]`. Give it `candidates = 2`. If you also
set `evaluations`, allow for two candidates on the confirmation cases. Without a
researcher, the settings must also say who reviews. A `[reviewer]` table reviews
both candidates again and uses two `reviewer` starts. `reviewer = false` relies
on the task's validity function and on the review that the selected candidate passed in the
screen run.

Each run directory counts its own starts. The budget of the study is the sum of
both settings files, so state both to the user before the first paid start. To
count both panels in one ledger, build the two `Research` objects in Python with
a shared `StartLedger`, as
[`pilot.py`](../../../src/autoresearch_infrastructure/pilot.py) does.

## Spend more rollouts on promising candidates

Suppose each evaluation runs an LLM solver on one case. A rollout is one
fresh attempt by the solver. Four successes in four attempts might be luck,
but paying for eight attempts on every weak candidate can leave little
budget for new ideas.

One option is to start small and spend more only on candidates that look
promising. It is not required, and whether it helps depends on the task. Raise
it with the person designing the task, explain the tradeoff and let them decide.
Fixed repeats are simpler and may be the better fit if small differences matter
or nearly every candidate would advance. A small first batch can discard good
candidates, and an extra batch can add latency even when the search uses fewer
calls overall.

If they want to try it, choose the rule for spending more before the search. For
example, give each candidate four attempts. If it succeeds at least three times,
run four more on the same saved files with the same inputs, solver settings and
grader. Give the baseline all eight attempts regardless of its first score.
Keep both batches and rank eligible candidates on all eight attempts.
A candidate that goes from 4/4 to 1/4 scores 5/8. Wait for the second
batch before stopping on a perfect score. Keep an incomplete batch out of
selection and report why it stopped.

### Test whether it helps

The designer can check a rule on their own task before relying on it. Run all
eight attempts on a few candidates of varied quality, then apply the rule to
the first four of each. Count the calls it would have saved and the good
candidates it would have dropped. A few candidates give only a rough answer,
so keep fixed repeats if the result is unclear or the saving is small.

### Choose how to run the extra attempts

- **Fixed repeats.** In `ari run`, [`[limits] repeats`](../../../reference.md#repeats)
  applies to every measured candidate. ARI does not decide which ones deserve more.
- **Python search loop.** With [`Research`](../../../reference.md#add-repeats),
  set `max_repeats=8` and `selection_repeats=8` in `ari.Limits`. Start with
  `first = research.record_candidate(total_repeats=4)`. Your loop inspects
  `first["evidence"]` and, for a candidate that advances, calls
  `research.record_candidate(first["candidate_id"], total_repeats=8)`.
  Eight is the total, so this adds four.
- **Custom evaluator.** If one evaluation already runs several solver calls,
  the evaluator can run both batches internally. Keep ARI repeats at one.
  For example, if a candidate must clear a threshold on two models, the
  designer might try the cheaper one first and skip the second when the first
  falls short. That saves calls but leaves no result on the second model.
  Record each batch and why you stopped. If a required comparison is missing,
  [return an unfinished evaluation](task-integration.md#the-evaluator).
  An unfinished baseline stops `ari run`, so measure the baseline in full.

If the evaluator skips work on purpose and returns `completed=False`, ARI cannot
tell that from a failure. The candidate has no score and the results page labels
it "Incomplete evaluation". If the task also has a
[`retry` function](../../../reference.md#retry-failed-evaluations), ARI asks it what
to do next. If it answers `"retry"` and attempts remain, ARI runs the evaluation
again and spends the calls you meant to save. To avoid that, put the reason in the
evaluation's `metadata`, for example `{"stopped_early": True}`, and have `retry`
return `"final"` when `attempt.metadata` contains it. The label stays the same.

### Budget and confirm

For 20 measured candidates including the baseline, the first batch costs
80 calls. If five candidates including the baseline get the extra four,
that makes 100 calls. Allow up to 160 if all advance. Multiply by the number
of cases and solver conditions, then budget separately for retries and
confirmation. Count calls inside a custom evaluator as well as ARI evaluations.

Freeze the winner before checking it with fresh attempts. Keep those scores
separate from both search batches. Repeating the same inputs tests whether
the result holds across solver attempts. To check whether it holds on new
inputs, use [separate cases](#choose-the-panels).

## Probe before submitting

Two panels compare finished candidates. A probe is smaller: the researcher runs it
on unfinished work, sees the result, changes its files and only then submits.

```python
ari.Task(..., probes={"quick": ari.Probe(quick, "Score two easy cases.", limit=5)})
```

- Give each kind of check its own name and `limit`, which counts uses before each
  submission. `[probes]` in `run.toml` changes the limits.
- Give a probe that reads an input file a `check` that raises an error for a bad one.
  A refused input uses nothing.
- Probe with cases you do not score. A probe that matches the real evaluation lets the
  researcher tune against the grader.
- Do not compare models, harnesses or runs by their number of evaluations when probes
  are on. Probes test ideas that are not counted there. Report the probes used as well.

The [reference](../../../reference.md#probes)
has every field.

### Explore before building a candidate

Many tasks need no probe. When building a complete candidate is the costly part, one
option is a probe around the first decision the researcher needs to make. A score may be unnecessary.
For example, suppose the task is to speed up a library's catalog search, and a full
evaluation builds an index of every book. A probe could take a few searches from the
researcher, run them on a small sample of the catalog and return the time spent in
each step. The researcher can see where the time goes before writing a new index.

If you add one, give the researcher a reason to use it and a way to interpret the result.
For this task, the Objective could include this advice.

> Try a few different kinds of searches, such as a title, an author and a common
> word. Find the step that takes the most time before you change anything.
> Come back to the probe if later scores stop changing or surprise you.

These observations suggest different next steps.

| What the probe shows | What to try next |
| --- | --- |
| Most of the time goes to reading records | Try reading fewer records for each search. |
| Most of the time goes to sorting the matches | Try keeping only the best matches while searching. |
| Every search is fast on the sample | The sample may be too small to show the problem. Try a search that matches many books. |

Keep this advice optional. A probe limit is a ceiling. If the researcher
already has a promising idea, it can submit directly. A faster probe earns no
credit by itself. Only the full evaluation counts.

#### Probe limits and costs

A probe can run any code the task needs, from a file check to a simulation or an
agent. ARI tracks how often each probe is used and applies its limit. What the
probe does inside is up to the task. If it uses something paid, such as a model
API, tell the user before they approve the run.

Do not write limits into the Objective. ARI fills each probe's limit into the
researcher's prompt from the task and `[probes]` in `run.toml`, and `ari check`
prints the same limits for the user.
