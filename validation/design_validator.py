"""Checks a design against design-schema.json and the repo map."""

from validation import contract

_CONTRACT = contract.Contract("design-schema.json")
SCHEMA = _CONTRACT.schema


def validate(design: dict, repo_map: dict) -> list[str]:
    """Returns every way `design` breaks the contract; empty when valid.

    Beyond the schema, every service must be in `repo_map`, except the
    proposed new service, which must be listed and must not exist yet.
    """
    errors = _CONTRACT.validate(design)
    if errors:
        return errors
    known = repo_map["services"]
    new = design.get("new_service", {}).get("name")
    errors = [
        f"services: {service!r} is not in repo-map.yaml"
        for service in design["services"]
        if service not in known and service != new
    ]
    if new in known:
        errors.append(f"new_service.name: {new!r} already exists")
    if new and new not in design["services"]:
        errors.append(f"services: must include the new service {new!r}")
    return errors
