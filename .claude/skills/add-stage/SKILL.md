---
name: add-stage
description: Checklist for adding or reshaping a pipeline stage in ai-sdlc (a new schema.Stage, its routing, gates, contract, agent config, wiring, tests and eval). Use when planning, specifying or reviewing a new stage, moving a stage in the pipeline, or changing which gates, statuses or loop-backs a stage has.
---

# Adding a pipeline stage

A stage touches about a dozen places, and nothing fails loudly if one is
missed: a stage left out of `PUBLISHED` simply never shows on the ticket.
Work through this list for the plan, and again when reviewing the diff.
Use RCA (`src/pipeline/stages/rca.py`, commit `4a6a274`) as the worked
example: it is the most recent stage and touches almost every row.

## Before any code

1. **Record the decision** as a new step in `docs/build_steps.md`: why a
   stage and not a prompt line on an existing one, where it sits, who runs
   it, what it writes and how it fails. Later steps win over earlier ones,
   so say which earlier step it overrides.
2. **Write the plan** in `docs/superpowers/plans/`, with every row below
   that applies, its exact file and symbol.

## Checklist

| # | Where | What |
|---|---|---|
| 1 | `src/ticket_tracking/schema.py` `Stage` | New value equal to the Linear label name (kebab-case). |
| 2 | Linear, label group **Stage** | Create the label on the team. `LinearAPIClient.set_stage` raises without it. Not in code, so name it in the plan as a manual step. |
| 3 | `src/pipeline/routing.py` `PIPELINE` | Position, with a `# Role: what it does` comment. |
| 4 | `routing.ONLY_FOR` | Only if some ticket types skip it. |
| 5 | `routing.ON_FAILURE` | Where a non-fatal failure loops back. No entry means every failure halts. |
| 6 | `routing.GATED`, `NO_HUMAN`, `ALWAYS_HUMAN` | Which gates review it. Rule 2: a new service and a plan across services always force the human gate (`StageResult.needs_human`). |
| 7 | `routing.PUBLISHED` | Architect stages only: the Linear Document title. |
| 8 | `routing.STAGE_STATUS`, `ALSO_RUNS_IN` | The status it runs under. Every stage needs a `STAGE_STATUS` entry (`fsm.py` indexes it). |
| 9 | `gates/senior_agent.py` `READS_CODE` | If its artifact makes claims about the code. |
| 10 | `validation/<stage>-schema.json` | The JSON contract, loaded with `contract.Contract("<stage>-schema.json")`. |
| 11 | `src/pipeline/stages/<stage>.py` | The stage class: see "The stage class" below. |
| 12 | `config.toml` `[agents.<stage>]` | provider, model, max_turns, allowed_commands; also `config.DATABASE_AGENTS` if it may query databases. Document it in the README's config section. |
| 13 | `src/wiring.py` `make_stages` | Build it with its runner. Give it `service_commands` only if it runs service commands. |
| 14 | `src/dashboard.py` `ROLES` | Its role (Architect / Developer / Reviewer). |
| 15 | Later stages' prompts | Each one that must read its Markdown: `self._documents(ctx, ..., "<stage>.md")` in Orientation, Code, Review, Knowledge Update. |
| 16 | `knowledge_update.py` `_FEATURE_PARTS` | If its Markdown belongs in `docs/features/<id>.md`. |
| 17 | `CLAUDE.md` | The state-machine paragraph and conventions, if the flow changed. |

## The stage class

- Subclass `checkouts.CheckoutStage` if it works in the service checkouts
  (Orientation onward), else `base_stage.BaseStage`.
- `name = schema.Stage.X`; `outputs = ("<stage>.json", "<stage>.md")`.
- **Idempotent:** if the Markdown exists, return it as a success without
  running the agent. A loop-back deletes `outputs`, so it reruns.
- Run the agent through `drafting.Drafter(...).draft(prompt, field,
  CONTRACT.validate)`, which handles `questions`, `reply` and the
  contract's repair turn. Never guess missing details; ask.
- `fatal=True` when no rerun can fix it (missing config, a checkout that
  cannot be prepared). Otherwise `ON_FAILURE` decides.
- Write the JSON contract for later stages and a `render(found) -> str`
  Markdown module function for gates and humans; list the Markdown in
  `artifacts`.
- `edit=self._edits(services)` only if the agent must write files, naming
  only the services it may change. The pipeline commits, never the agent.
- Prompt: a module `_INSTRUCTIONS` string that starts with the role, then
  the schema, the ticket, earlier documents, then `drafting.thread(ctx)`
  last.
- Log through `logging.getLogger(__name__)` with a snake_case event name;
  the orchestrator already binds the ticket and stage.

## Tests and evals

- `tests/test_<stage>_stage.py`: idempotent rerun, questions, contract
  failure, each `fatal` path, each check the stage enforces. Mock the
  runner, never real agents.
- `tests/test_routing.py`: position, `ONLY_FOR`, `ON_FAILURE`, gates.
- `tests/test_wiring.py` and `tests/test_config.py` for the new agent.
- One eval case in `evals/cases.py` named `<stage>/<what it checks>`, with
  its fixtures, plus a unit test in `tests/test_evals.py` that its check
  passes and fails as intended. Then run it with the `run-evals` skill.

→ verify: `uv run ruff format . && uv run ruff check . && uv run pytest`,
then the new eval case passes live.
