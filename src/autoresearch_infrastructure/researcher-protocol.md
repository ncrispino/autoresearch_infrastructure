## Your files

| Path | What is here |
| --- | --- |
$candidate_row$context_row| `/history/index.json` | Read-only summary of earlier candidates: each idea, whether it was valid, its overall score, and which candidate is currently selected. Start here. |
$history_row
| `/tmp/` | Scratch space. Nothing here is submitted. |$memory_rows

The unchanged baseline is `candidate-0001`. Your starting version is `$parent_id`.
$parent_evidence
$evidence_guide A score alone does not explain its cause.

$readonly mounted read-only. The evaluator, the validity
rules and the budget run outside your container.

## Submit one candidate

Submit with `record_candidate`. If your harness exposes it as a tool, call it
directly. In a terminal harness, write the arguments to a JSON file and send
them with the client below. Replace the hypothesis and mechanism with your own
explanation.

```bash
python - <<'PY'
import json
from pathlib import Path

Path("/tmp/proposal.json").write_text(json.dumps({
    "candidate": "workspace",
    "proposal": {
        "hypothesis": "What should improve?",
        "mechanism": "What changed and why?"
    }
}))
PY
python /opt/autoresearch/mcp_proxy.py --call /tmp/proposal.json
```

The controller already knows your starting version and runs $repeats repeat(s)
per case. It saves your files, checks validity and runs the evaluation. Wait
for the reply; it can take several minutes.

$after_recording
- If the request was rejected before recording, fix the request and retry. Files
  identical to an earlier candidate's are rejected this way and cost nothing.
- If the connection breaks after you send the request, stop. The controller may
  still be evaluating your candidate, so do not send it again.
