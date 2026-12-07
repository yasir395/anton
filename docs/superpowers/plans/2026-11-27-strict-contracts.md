# Strict Contracts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every drafting stage gives Claude Code its real contract as the structured-output schema, instead of a loose `{"type": "object"}` kept for other providers.

**Architecture:** `Drafter.draft` takes the drafted field's JSON Schema and nests it in the answer schema it passes as `output_format`. Each stage passes its contract. Each stage's `validate` stays: it checks what JSON Schema cannot (services in the repo map, files that exist, maintainer-owned repo-map fields), and it is the repair loop's source of errors.

**Tech Stack:** Python 3.13, `claude-agent-sdk` 0.2.186, pytest, ruff.

**Spec:** `docs/build_steps.md` Step 15, phase b.

## As built (2026-11-27)

- Task 1's probe failed every contract on its `$schema` key; the maintainer chose to drop the key in `ClaudeCodeRunner.run` (test `test_schema_draft_declaration_is_dropped_for_claude_code`).
- The parameter is `field_schema` (`drafting` imports the `schema` module), passed positionally after `validate`.
- Code's `RESULT` and Knowledge Update's `UPDATE` are contract files (`validation/code-result-schema.json`, `validation/knowledge-update-schema.json`) loaded as `CONTRACT`, per the constraint below; their summaries use `"pattern": "\\S"` (Code's old check rejected blank text). `CodeStage._validate` is gone; Knowledge Update's `_validate` starts with `CONTRACT.validate`.

## Global Constraints

- Contracts stay in `validation/*.json`, loaded with `contract.Contract`; no schema is copied by hand.
- The answer schema keeps `questions` required and the drafted field optional: a run that asks questions has no artifact, and JSON Schema cannot say "required only without questions" without `if`/`then`.
- Never `git add` or `git commit` without asking the maintainer first.

## Review Focus

1. A contract keyword Claude Code's structured output does not accept (`if`/`then`/`not` and `pattern` in `design-schema.json`, `minLength`, `uniqueItems`, `minimum`) must not break every Design run. (Task 1 probe, before any code changes.)
2. An answer with questions and no artifact must still validate against the answer schema. (Task 2 test.)
3. A run that exhausts Claude Code's structured-output retries (`error_max_structured_output_retries`) must surface as an agent error, not as "no output". (Task 4 test.)
4. Knowledge Update's `value` may be any JSON type (a string, a list of owned concepts). (Task 3: its schema leaves `value` untyped.)
5. Drafting's repair run must still fire for errors the schema cannot catch, such as a design naming a service outside the repo map. (Existing `tests/test_design_stage.py` repair tests still pass.)

---

### Task 1: Probe structured output with the real contracts

**Files:**
- Record: `docs/build_steps.md` Step 15, row b (one sentence per finding)

- [ ] **Step 1: Probe live.** For each of `ticket-schema.json`, `design-schema.json`, `change-plan-schema.json`, `rca-schema.json`, run `claude_code.ClaudeCodeRunner("claude-sonnet-5-5", 5).run("Reply with an example that fits the schema.", <empty tmp dir>, schema=contract.Contract(<file>).schema)` and record `error`, and whether `contract.Contract(<file>).validate(output)` is empty.
- [ ] **Step 2: Probe enforcement.** Run once with schema `{"type": "object", "additionalProperties": false, "required": ["word"], "properties": {"word": {"type": "string", "minLength": 12}}}` and prompt `Reply with {"word": "hi"}.` Record which happens: an output whose `word` has 12+ characters (enforced), `"hi"` (not enforced), or an `error_max_structured_output_retries` error.
- [ ] **Step 3: Decide by rule.** Any contract rejected or erroring in Step 1: stop and ask the maintainer (the fix is a schema change or a wrapper, a design call). Otherwise go on; whether keywords are enforced only changes how often `validate`'s repair run fires, not the code.
- [ ] **Step 4: Record** both results in Step 15 row b.

### Task 2: Drafter nests the field's schema

**Files:**
- Modify: `src/pipeline/stages/drafting.py` (`Drafter.draft`, `Drafter._run`)
- Test: `tests/test_drafting.py`

**Interfaces:**
- Produces: `Drafter.draft(prompt: str, field: str, validate: Callable[[dict], list[str]], schema: dict, update: str = "") -> tuple[StageResult, dict | None]`. The runner receives:
  `{"type": "object", "additionalProperties": False, "required": ["questions"], "properties": {"questions": {"type": "array", "items": {"type": "string"}}, "reply": {"type": "string"}, field: schema}}`.

- [ ] **Step 1: Write the failing tests** in `tests/test_drafting.py` (the fakes record `schema` in `calls`; `draft()` helper passes `schema=PLAN_SCHEMA = {"type": "object", "required": ["steps"], "properties": {"steps": {"type": "integer"}}}`):
  - `test_runner_gets_the_fields_contract_inside_the_answer_schema`: the recorded schema's `properties["plan"] == PLAN_SCHEMA`, `required == ["questions"]`, `additionalProperties is False`.
  - `test_questions_without_the_field_fit_the_answer_schema`: `jsonschema.validate({"questions": ["Which page?"]}, recorded_schema)` raises nothing.
  - `test_resumed_and_repair_runs_get_the_same_schema`: with `ResumingRunner` and a first artifact failing `validate`, both calls record the same schema.
- [ ] **Step 2: Run** `uv run pytest tests/test_drafting.py -q`. Expected: FAIL (`draft()` got an unexpected `schema`).
- [ ] **Step 3: Implement** `schema` as a required parameter, kept on the instance for `_run`; build the answer schema above.
- [ ] **Step 4: Run** `uv run pytest tests/test_drafting.py -q`. Expected: PASS. The stage tests fail until Task 3.

### Task 3: Each stage passes its contract

**Files:**
- Modify: `src/pipeline/stages/design.py` (module `PROPOSAL = {"type": "object", "additionalProperties": False, "required": ["spec", "design"], "properties": {"spec": contract.Contract("ticket-schema.json").schema, "design": contract.Contract("design-schema.json").schema}}`)
- Modify: `src/pipeline/stages/rca.py` (`schema=CONTRACT.schema`)
- Modify: `src/pipeline/stages/orientation.py` (`schema=CONTRACT.schema`)
- Modify: `src/pipeline/stages/code.py` (module `RESULT = {"type": "object", "additionalProperties": False, "required": ["summary"], "properties": {"summary": {"type": "string", "minLength": 1}}}`)
- Modify: `src/pipeline/stages/knowledge_update.py` (module `UPDATE = {"type": "object", "additionalProperties": False, "required": ["summary", "repo_map_changes"], "properties": {"summary": {"type": "string", "minLength": 1}, "repo_map_changes": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["service", "field", "value"], "properties": {"service": {"type": "string"}, "field": {"type": "string"}, "value": {}}}}}}`)
- Test: `tests/test_design_stage.py`, `tests/test_rca_stage.py`, `tests/test_code_stages.py` (their fakes record `schema`)

**Interfaces:**
- Consumes: `Drafter.draft(..., schema=...)` from Task 2.

- [ ] **Step 1: Write the failing tests**, one per stage, each asserting the runner's recorded `schema["properties"][<field>]` is that stage's contract: `test_design_drafts_against_the_spec_and_design_contracts` (`== design.PROPOSAL`), `test_rca_drafts_against_its_contract` (`== rca.CONTRACT.schema`), `test_orientation_drafts_against_the_change_plan_contract` (`== orientation.CONTRACT.schema`), `test_code_drafts_against_its_result_schema` (`== code.RESULT`), `test_knowledge_update_drafts_against_its_update_schema` (`== knowledge_update.UPDATE`), plus `test_update_schema_accepts_any_value` (`jsonschema.validate` passes an update whose `value` is `["orders", "x"]` and one whose `value` is `"Orders"`).
- [ ] **Step 2: Run** `uv run pytest tests/test_design_stage.py tests/test_rca_stage.py tests/test_code_stages.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** the constants above and pass `schema=` at each `draft` call (`design.py:158`, `rca.py:135`, `orientation.py:140`, `code.py:184`, `knowledge_update.py:115`).
- [ ] **Step 4: Run** `uv run ruff format . && uv run ruff check . && uv run pytest -q`. Expected: all pass.
- [ ] **Step 5: Ask the maintainer**, then commit Tasks 2 and 3 together (Task 2 alone leaves the stages failing): `feat: drafting stages answer against their real contracts`.

### Task 4: Structured-output retries are an agent error

**Files:**
- Test: `tests/test_claude_code.py`

- [ ] **Step 1: Write the test** `test_exhausted_structured_output_retries_is_an_error`: `run(result_message(subtype="error_max_structured_output_retries", is_error=True, errors=["output did not match"]), schema={"type": "object"})` gives `result.error == "error_max_structured_output_retries: output did not match"`.
- [ ] **Step 2: Run** it. Expected: PASS with no code change (`_to_result` treats every subtype but `success` as an error). If it fails, fix `_to_result` so it does.
- [ ] **Step 3: Ask the maintainer**, then commit: `test: exhausted structured-output retries are an agent error`.

### Task 5: Evals and record

- [ ] **Step 1: Run** with the maintainer's approval (billed): `uv run python -m evals`. Expected: 9/9 pass; compare cost with the 2026-11-27 phase a run ($4.38).
- [ ] **Step 2: Record** in Step 15 row b: done, with the pass count and cost.
- [ ] **Step 3: Ask the maintainer**, then commit: `docs: Step 15 phase b done`.
