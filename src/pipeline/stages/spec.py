"""The spec: the Architect's contract for what the ticket must deliver."""

import pathlib

TEMPLATE_PATH = (
    pathlib.Path(__file__).parents[3] / "docs" / "ticket-template.md"
)

TYPE_QUESTION = (
    "Please add exactly one type label to this ticket: Bug, Feature or"
    " Improvement."
)
REPRODUCTION_QUESTION = (
    "This is a bug: please add the steps to reproduce it, what you expected"
    " to happen, and what happens instead."
)


def _items(values: list[str]) -> str:
    return "\n".join(f"- {value}" for value in values) or "None"


def render(spec: dict) -> str:
    """Returns `spec` as Markdown laid out like the ticket template."""
    text = (
        f"## Summary\n{spec['summary']}\n\n"
        f"## Acceptance criteria\n{_items(spec['acceptance_criteria'])}\n\n"
        f"## In scope\n{_items(spec['in_scope'])}\n\n"
        f"## Out of scope\n{_items(spec['out_of_scope'])}\n\n"
        f"## Technical notes\n{spec['technical_notes'] or 'None'}\n"
    )
    if "reproduction" in spec:
        reproduction = spec["reproduction"]
        steps = "\n".join(
            f"{number}. {step}"
            for number, step in enumerate(reproduction["steps"], start=1)
        )
        text += (
            f"\n## Reproduction\n{steps}\n\n"
            f"Expected: {reproduction['expected']}\n\n"
            f"Actual: {reproduction['actual']}\n"
        )
    return text
