"""Runs the evals on config.toml's agents: `uv run python -m evals [prefix]`.

Each case is one real agent run (billed like a ticket's), so run them after
changing a prompt, a model or a contract, not on every commit. Only cases
whose name starts with `prefix` run, e.g. `review` or `code/`.
"""

import datetime
import json
import pathlib
import sys
import tempfile

from evals import cases
from evals import harness
from src import config

RESULTS = pathlib.Path(".sdlc") / "evals"


def _previous() -> dict[str, bool]:
    # Each case's latest result, since a run may cover only some cases.
    latest = {}
    for run in sorted(RESULTS.glob("*.json")):
        data = json.loads(run.read_text(encoding="utf-8"))
        latest.update((r["case"], r["passed"]) for r in data["cases"])
    return latest


def main(prefix: str = "") -> int:
    """Runs the selected cases and records them; returns the exit code."""
    selected = [case for case in cases.CASES if case.name.startswith(prefix)]
    if not selected:
        print(f"No case starts with {prefix!r}.")
        return 2
    settings = config.load()
    previous = _previous()
    records = []
    for case in selected:
        # Ignored cleanup errors: git leaves read-only files on Windows.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root:
            record = harness.run_case(case, settings, pathlib.Path(root))
        records.append(record)
        mark = "ok  " if record["passed"] else "FAIL"
        if previous.get(case.name) and not record["passed"]:
            mark = "REGRESSED"
        print(f"{mark} {case.name:40} ${record['cost_usd']:.2f}", flush=True)
        for failure in record["failures"]:
            print(f"     {failure}", flush=True)
    passed = sum(record["passed"] for record in records)
    cost = sum(record["cost_usd"] for record in records)
    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    path = RESULTS / f"{stamp}.json"
    path.write_text(
        json.dumps(
            {
                "models": {
                    name: agent.model for name, agent in settings.agents.items()
                },
                "efforts": {
                    name: agent.effort
                    for name, agent in settings.agents.items()
                },
                "cases": records,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"{passed}/{len(records)} passed · ${cost:.2f} · {path}")
    return 0 if passed == len(records) else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:2]))
