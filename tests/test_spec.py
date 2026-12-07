from src.pipeline.stages import spec

SPEC = {
    "summary": "Let users export orders as CSV.",
    "acceptance_criteria": ["Export downloads a CSV of the visible orders"],
    "in_scope": ["Orders page export button"],
    "out_of_scope": [],
    "technical_notes": "",
}
REPRODUCTION = {
    "steps": ["Open orders", "Click export"],
    "expected": "A CSV downloads",
    "actual": "Nothing happens",
}


def test_render_lays_out_the_template_sections():
    assert spec.render(SPEC) == (
        "## Summary\nLet users export orders as CSV.\n\n"
        "## Acceptance criteria\n"
        "- Export downloads a CSV of the visible orders\n\n"
        "## In scope\n- Orders page export button\n\n"
        "## Out of scope\nNone\n\n"
        "## Technical notes\nNone\n"
    )


def test_render_adds_reproduction_for_bugs():
    text = spec.render({**SPEC, "reproduction": REPRODUCTION})

    assert text.endswith(
        "## Reproduction\n1. Open orders\n2. Click export\n\n"
        "Expected: A CSV downloads\n\nActual: Nothing happens\n"
    )
