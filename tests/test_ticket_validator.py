import jsonschema
import pytest

from validation import ticket_validator

VALID = {
    "summary": "Let users export orders as CSV.",
    "acceptance_criteria": ["Export downloads a CSV of the visible orders"],
    "in_scope": ["Orders page export button"],
    "out_of_scope": [],
    "technical_notes": "",
}


def test_schema_is_valid_json_schema():
    jsonschema.Draft202012Validator.check_schema(ticket_validator.SCHEMA)


def test_valid_spec_has_no_errors():
    assert ticket_validator.validate(VALID) == []


def test_valid_spec_with_reproduction_has_no_errors():
    spec = {
        **VALID,
        "reproduction": {
            "steps": ["Open orders", "Click export"],
            "expected": "A CSV downloads",
            "actual": "Nothing happens",
        },
    }

    assert ticket_validator.validate(spec) == []


@pytest.mark.parametrize(
    "field",
    [
        "summary",
        "acceptance_criteria",
        "in_scope",
        "out_of_scope",
        "technical_notes",
    ],
)
def test_each_missing_required_field_is_reported(field):
    spec = {key: value for key, value in VALID.items() if key != field}

    assert ticket_validator.validate(spec) == [
        f"'{field}' is a required property"
    ]


def test_errors_name_the_field():
    spec = {**VALID, "acceptance_criteria": []}

    assert ticket_validator.validate(spec) == [
        "acceptance_criteria: [] should be non-empty"
    ]


def test_every_error_is_reported_at_once():
    errors = ticket_validator.validate({"summary": ""})

    assert len(errors) == 5


def test_unknown_fields_are_rejected():
    errors = ticket_validator.validate({**VALID, "priority": "high"})

    assert errors == [
        "Additional properties are not allowed ('priority' was unexpected)"
    ]


def test_incomplete_reproduction_is_reported_with_its_path():
    spec = {**VALID, "reproduction": {"steps": [], "expected": "x"}}

    assert ticket_validator.validate(spec) == [
        "reproduction: 'actual' is a required property",
        "reproduction.steps: [] should be non-empty",
    ]
