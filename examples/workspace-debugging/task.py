"""Label support messages by keyword: a small workspace to look at round by round.

The candidate is ``keywords.json``. The read-only reference is a separate
directory under ``/context`` with an index. Each evaluation saves one full trace
per message, and a short index that says which traces to open.
"""

import json
from pathlib import Path

import autoresearch_infrastructure as ari
from autoresearch_infrastructure.persistence import write_json

MESSAGES = [
    ("The invoice shows the wrong amount", "billing"),
    ("I want a refund", "billing"),
    ("A second charge appeared today", "billing"),
    ("I forgot my password", "access"),
    ("I am locked out", "access"),
    ("What are your opening hours?", "other"),
]
LABELS = {"billing", "access", "other"}
ACCURACY = ari.Metric("accuracy", minimum=0, maximum=1)
INSTRUCTIONS = """\
## Objective
Improve `keywords.json`, which maps a lower-case word to a label, so that more
support messages get the right label. The first keyword found in a message
decides, and a message without one is `other`. Start with `/context/reference/INDEX.md`.

## Constraints
### Rules
- Use general words, not whole messages.
"""


def validity(candidate, context):
    try:
        keywords = json.loads((candidate / "keywords.json").read_text())
    except (OSError, ValueError):
        return ari.Validity("invalid", ("keywords.json is not readable JSON",))
    if not isinstance(keywords, dict) or not all(isinstance(label, str) and label in LABELS
                                                 for label in keywords.values()):
        return ari.Validity("invalid", (f"Every keyword needs one of the labels {sorted(LABELS)}",))
    return ari.Validity()


def evaluate(candidate, context):
    keywords = json.loads((candidate / "keywords.json").read_text())
    wrong = []
    for number, (message, expected) in enumerate(MESSAGES, 1):
        found = next((word for word in keywords if word in message.lower()), None)
        label = keywords[found] if found else "other"
        trace = f"traces/{number:02d}.json"
        write_json(context.artifacts / trace, {"message": message, "matched": found, "label": label,
                                               "correct": label == expected})
        if label != expected:
            wrong.append(trace)
    # The researcher sees what went wrong. The expected labels stay with the controller.
    write_json(context.artifacts / "index.json", {"scored": len(MESSAGES), "wrong": wrong})
    write_json(context.private_artifacts / "expected-labels.json", dict(MESSAGES))
    # Naming the files copies them to /history whatever their size.
    return ari.Evaluation({ACCURACY: 1 - len(wrong) / len(MESSAGES)},
                          artifacts=(context.artifacts / "index.json", context.artifacts / "traces"))


def task(run):
    return ari.Task(
        objective=ACCURACY,
        evaluator=evaluate,
        validity=validity,
        instructions=INSTRUCTIONS,
        context={"reference": Path("reference")},
        expected_evidence=ari.ExpectedEvidence(files=len(MESSAGES) + 1, file_mb=0.001),
    )
