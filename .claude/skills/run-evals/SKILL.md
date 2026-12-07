---
name: run-evals
description: Run and read ai-sdlc's agent evals (evals/, real agents on toy repos), or add a case. Use after changing a stage prompt, a model in config.toml, a JSON contract or the runners, when asked whether a change made the agents better or worse, or when adding an eval case.
---

# Running the evals

Each case runs one real stage (or the senior gate) on the agents in
`config.toml`, against the toy services in `evals/toy/`, and grades the
result. **Every case is billed like a ticket's run**, so ask before running
more than the cases the change touches.

## Which cases

Cases are named `<stage>/<what it checks>` (`evals/cases.py` `CASES`). The
argument is a name prefix:

| Changed | Run |
|---|---|
| One stage's prompt or contract | `uv run python -m evals <stage>/`, e.g. `review/` |
| The senior gate's rubric | `uv run python -m evals senior/` |
| A model in `[agents.<name>]` | that agent's stage prefix |
| A runner, `drafting`, `checkouts` or the tools | all: `uv run python -m evals` |

## Reading the result

Each line is `ok`, `FAIL` or `REGRESSED` (it passed in the latest earlier
run that included it), with its cost and the check's failures indented
below. The last line gives the pass count, the total cost and the record
in `.sdlc/evals/<timestamp>.json`, which also stores each agent's model.

- **REGRESSED** after a prompt or model change: the change caused it until
  shown otherwise. Read the failure, then rerun that one case once. Agents
  vary between runs, so a single failure is a signal, not proof; two in a
  row is a regression.
- **crashed:** a harness or wiring error, not the agent's. Fix the code,
  not the prompt.
- Report as: cases run, pass count, each failure with its reason, cost.

## Adding a case

1. Fixtures in `evals/fixtures/`: the scratch files earlier stages would
   leave (`design.json`, `change-plan.json`, ...; Markdown is rendered
   from them), and any file the case commits as the ticket's `change`.
2. A check function in `evals/cases.py` returning the list of failures
   (empty means passed), and a `harness.Case(...)` in `CASES`.
3. A unit test in `tests/test_evals.py` showing the check passes on a good
   outcome and fails on a bad one, with a mocked runner. That runs free on
   every `pytest`.

→ verify: `uv run pytest tests/test_evals.py`, then the new case live once.
