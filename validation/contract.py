"""Checks data against one of the JSON Schema contracts in this folder."""

import json
import pathlib

import jsonschema


def _describe(error: jsonschema.ValidationError) -> str:
    if not error.absolute_path:
        return error.message
    field = ".".join(str(part) for part in error.absolute_path)
    return f"{field}: {error.message}"


class Contract:
    """A JSON Schema loaded from `validation/<filename>`."""

    def __init__(self, filename: str) -> None:
        path = pathlib.Path(__file__).parent / filename
        self.schema = json.loads(path.read_text(encoding="utf-8"))
        self._validator = jsonschema.Draft202012Validator(self.schema)

    def validate(self, data: dict) -> list[str]:
        """Returns every way `data` breaks the contract; empty when valid.

        Each error names the field it is about, e.g.
        `acceptance_criteria: [] should be non-empty`.
        """
        errors = sorted(
            self._validator.iter_errors(data), key=lambda e: e.json_path
        )
        return [_describe(error) for error in errors]
