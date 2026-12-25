# Look at each researcher round

A small task to see what a researcher is given, what it changes, and what the next one
sees. It labels support messages by keyword, and needs no container or model:

```sh
python examples/workspace-debugging/rehearse.py --output runs/rehearsal
ari serve runs/rehearsal
```

`rehearse.py` replaces the researcher with a script that makes two rounds of edits.
Everything else is a real run. The page's section "Workspace by round" then shows:

| Round | Changes | Named in a tool call |
| --- | --- | --- |
| 1 | `analysis/first-look.md` added, `keywords.json` changed, `NOTES.md` deleted | `/context/reference/labels.md` |
| 2 | `analysis/first-look.md` and `keywords.json` changed | the `index.json` that round 1's evaluation published |

The three reference files are unchanged in both. The evaluator's expected labels are
private, so they appear in neither.

| File | Role |
| --- | --- |
| `task.py` | The evaluator, the instructions, and an estimate of what one evaluation saves |
| `seed/` | The starting files, copied to `/workspace/candidate` |
| `reference/` | Read-only files at `/context/reference`, with an index |
| `run.toml` | Limits, and `[debug] workspace = true` |
| `rehearse.py` | The scripted stand-in. Copy it beside your own task and change `ROUNDS`. |

The [setup guide](../../skills/use-autoresearch-infrastructure/references/workspace.md) says what
to check in each round and how to size the file limits.
