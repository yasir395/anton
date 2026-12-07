"""Checks a spec against the ticket contract (ticket-schema.json)."""

from validation import contract

_CONTRACT = contract.Contract("ticket-schema.json")
SCHEMA = _CONTRACT.schema


def validate(spec: dict) -> list[str]:
    """Returns every way `spec` breaks the contract; empty when it is valid.

    Each error names the field it is about, e.g.
    `acceptance_criteria: [] should be non-empty`.
    """
    return _CONTRACT.validate(spec)
