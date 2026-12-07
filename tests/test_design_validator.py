import jsonschema
import pytest

from validation import design_validator

REPO_MAP = {
    "services": {
        "orders-service": {"repo": "x", "responsibility": "y", "owns": ["o"]},
        "web-app": {"repo": "x", "responsibility": "y", "owns": ["pages"]},
    }
}
EXTEND = {
    "decision": "extend",
    "services": ["orders-service", "web-app"],
    "rationale": "Orders already owns exports.",
    "approach": "Add GET /api/orders/export; add an Export button.",
    "interfaces": ["GET /api/orders/export"],
    "data_changes": [],
    "alternatives": [],
    "risks": [],
    "self_review": "Nothing to change.",
}
NEW_SERVICE = {
    **EXTEND,
    "decision": "new_service",
    "services": ["reports-service", "web-app"],
    "new_service": {"name": "reports-service", "justification": "Own store."},
}


def validate(design):
    return design_validator.validate(design, REPO_MAP)


def test_schema_is_valid_json_schema():
    jsonschema.Draft202012Validator.check_schema(design_validator.SCHEMA)


@pytest.mark.parametrize("design", [EXTEND, NEW_SERVICE])
def test_valid_design_has_no_errors(design):
    assert validate(design) == []


def test_unknown_decision_is_rejected():
    errors = validate({**EXTEND, "decision": "rewrite"})

    assert errors[0].startswith("decision: 'rewrite' is not one of")


def test_design_must_record_its_self_review():
    design = {k: v for k, v in EXTEND.items() if k != "self_review"}

    assert validate(design) == ["'self_review' is a required property"]


def test_new_service_decision_needs_its_name_and_justification():
    design = {**EXTEND, "decision": "new_service"}

    assert validate(design) == ["'new_service' is a required property"]


def test_new_service_details_are_rejected_for_other_decisions():
    design = {**EXTEND, "new_service": NEW_SERVICE["new_service"]}

    assert validate(design) != []


def test_service_missing_from_the_repo_map_is_rejected():
    design = {**EXTEND, "services": ["orders-service", "billing"]}

    assert validate(design) == ["services: 'billing' is not in repo-map.yaml"]


def test_new_service_must_not_exist_already():
    design = {
        **NEW_SERVICE,
        "services": ["web-app"],
        "new_service": {"name": "web-app", "justification": "x"},
    }

    assert validate(design) == ["new_service.name: 'web-app' already exists"]


def test_new_service_must_be_listed_in_services():
    design = {**NEW_SERVICE, "services": ["web-app"]}

    assert validate(design) == [
        "services: must include the new service 'reports-service'"
    ]
