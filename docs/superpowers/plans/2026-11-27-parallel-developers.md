# Parallel Developers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Code runs one Developer per service in the change plan, all at once, each editing only its own service and coding against the plan's `contracts`; a service that finishes cleanly is kept, and only the rest rerun.

**Architecture:** Orientation's plan gains `contracts` (required, and checked, when it spans services). `CodeStage` starts one `Drafter` run per planned service in a thread pool (the `findings.Panel._parallel` pattern: `contextvars.copy_context().run`), each with its own session key, edit scope and answer check. Finished services are recorded in scratch `developed.json`, which survives Code's own retry but not a loop-back from a later stage (`BaseStage.progress`). After all finish, every design service's checks run against the baseline; services that regress leave `developed.json` and rerun.

**Tech Stack:** Python 3.13, `concurrent.futures`, `threading`, `contextvars`, `claude-agent-sdk` 0.2.186, pytest, ruff.

**Spec:** `docs/build_steps.md` Step 15, phase f, with the maintainer's decisions of 2026-11-27: contracts are `{provider, consumers, kind, name, definition}`; finished services are kept and only the rest rerun.

## Global Constraints

- A plan with one service behaves as today, through the same code path (one thread).
- Each Developer may edit only its own service (`CheckoutStage._edits([service], ...)`); it reads every service.
- Each service gets its own commit, with its own Developer's summary.
- Questions from several Developers are asked together, each prefixed `[<service>] `.
- The pipeline's checks after all Developers finish stay authoritative (phase d's answer check is per service).
- Never `git add` or `git commit` without the maintainer's go-ahead.

## Review Focus

1. Two Developers finishing at once must not lose each other's session (`sessions.json`) or answered comments (`answered.json`): both are read-modify-write files. (Task 3 thread test.)
2. Code failing (its own loop-back) keeps finished services; Review sending work back reruns all of them. (Task 4 orchestrator test.)
3. A service whose Developer changed nothing on a first attempt fails alone, not the whole stage. (Task 5 test.)
4. A Developer's answer check must not fail on another service's unfinished work: it runs only its own service's suites, plus the bug's reproduction only when the plan changes one service. (Task 5 test.)
5. A contract naming a service outside the plan, or a planned service no contract covers, is sent back to Orientation. (Task 2 tests.)

---

### Task 1: Probe that threaded runs overlap

- [ ] **Step 1:** In a scratch script, start two `ClaudeCodeRunner("claude-sonnet-5-5", 5).run(...)` calls in a `ThreadPoolExecutor` (each in an empty temp dir, prompt `Reply with OK.`), recording `time.monotonic()` before and after each, and the wall time of both.
- [ ] **Step 2: Decide by rule.** Overlap (wall time under 75% of the two durations summed, and each started before the other finished): go on. Otherwise stop and ask the maintainer (Step 15's fallback, a lead session with developer subagents, is a redesign).
- [ ] **Step 3:** Record the times in Step 15 row f.

### Task 2: Contracts in the change plan

**Files:** `validation/change-plan-schema.json`, `src/pipeline/stages/orientation.py` (`_INSTRUCTIONS`, `_validate`, `render`), `tests/test_code_stages.py`.

**Interfaces:**
- Produces: the plan's optional `contracts`: array of `{"provider": str, "consumers": [str, minItems 1], "kind": "http"|"event"|"function"|"schema", "name": str, "definition": str}` (all required, `minLength 1`, `additionalProperties: false`). `definition` describes "the exact interface: request and response, or payload, with field names and types".

- [ ] **Step 1: Tests:**
  - `test_plan_across_services_needs_contracts`: a plan changing `orders` and `billing` without `contracts` gets a repair run whose prompt holds `contracts: a plan across services must state the interfaces between them`.
  - `test_contract_must_name_planned_services`: a contract with provider `web` gives `contracts: web is not a service this plan changes`.
  - `test_every_planned_service_needs_a_contract`: `orders` and `billing` planned, and the only contract names `orders` as both provider and consumer: gives `contracts: billing is in no contract`.
  - `test_single_service_plan_needs_no_contracts`: the existing `PLAN` passes.
  - `test_plan_renders_its_contracts`: `render` of a plan with one contract holds `## Contracts\n- http GET /api/orders: orders-service -> web-app\n  <definition>`.
- [ ] **Step 2: Implement.** Schema property; `_validate` adds the three errors above (exact text) when the plan's services number more than one; `render` appends the section only when `contracts` is non-empty; `_INSTRUCTIONS` gains: "When the plan changes more than one service, Developers code each service at the same time without talking: state every interface between them in `contracts`, exact enough to code against (names, fields, types, errors)."
- [ ] **Step 3:** `uv run pytest tests/test_code_stages.py -q` passes.

### Task 3: Drafter safe for parallel runs

**Files:** `src/pipeline/stages/drafting.py`, `tests/test_drafting.py`.

**Interfaces:**
- Produces: `Drafter.draft(..., field_schema, update="", session_key="")`: sessions are stored under `session_key or field`. A module `_SCRATCH_LOCK = threading.Lock()` guards `_remember` (which re-reads `sessions.json` inside the lock before writing its key) and `ctx.mark_answered`.

- [ ] **Step 1: Tests:** `test_session_key_keeps_parallel_drafts_apart` (two drafts of field `result` with keys `result:a` and `result:b` both appear in `sessions.json`); `test_parallel_drafts_keep_both_sessions` (the same two drafts in two threads, started together with a `threading.Barrier(2)` inside the fake runner, both keys present).
- [ ] **Step 2: Implement; Step 3:** `uv run pytest tests/test_drafting.py -q` passes.

### Task 4: Progress that survives Code's own retry

**Files:** `src/pipeline/base_stage.py` (`BaseStage.progress: tuple[str, ...] = ()`), `src/pipeline/orchestrator.py` (`_loop_back` deletes each redone stage's `progress` files too, except the `failed` stage's), `tests/test_orchestrator.py`.

- [ ] **Step 1: Tests:** `test_stage_retrying_itself_keeps_its_progress` (a stage with `progress = ("developed.json",)` failing with `ON_FAILURE` to itself keeps the file; its `outputs` are deleted); `test_loop_back_from_a_later_stage_clears_progress` (Review failing back to Code deletes it).
- [ ] **Step 2: Implement; Step 3:** `uv run pytest tests/test_orchestrator.py -q` passes.

### Task 5: Code runs a Developer per service

**Files:** `src/pipeline/stages/code.py`, `tests/test_code_stages.py`.

**Interfaces:**
- Consumes: Tasks 2–4.
- Produces: `CodeStage.progress = ("developed.json",)`; `developed.json` = `{service: {"commit": sha | null, "summary": str}}`; `code.json` (`{service: sha}`) and `code.md` (`## Summary` with one `### <service>` per service, then Commits, Files outside the plan, Test suites) written only when every planned service is developed and every check passes.

- [ ] **Step 1: Tests** (the fake runner answers by the `## Your service` line in its prompt; a two-service fixture plans `orders` and `billing`, with `billing` a second toy repo like `with_unchanged_billing`):
  - `test_each_planned_service_gets_its_own_developer`: two runner calls, each prompt names one service, each `edit.folders` is that service.
  - `test_developers_run_at_the_same_time`: the fake runner waits on a `threading.Barrier(2, timeout=5)`; the stage succeeds (sequential runs would time out).
  - `test_each_service_is_committed_with_its_own_summary`.
  - `test_finished_service_is_kept_when_another_fails`: `billing`'s agent errors; the result is an error naming `billing`; `developed.json` holds only `orders`; a rerun calls the runner once, for `billing`.
  - `test_service_regressing_after_all_finish_reruns_alone`: `billing`'s suite fails after both finish; the error is `test suites failed` for billing; `developed.json` keeps `orders` only.
  - `test_questions_from_developers_are_asked_together`: both ask; `result.questions == ["[billing] Q2", "[orders] Q1"]` (sorted by service).
  - `test_first_attempt_that_changes_a_service_nothing_fails_that_service`.
  - `test_answer_check_runs_only_its_own_services_suites`: `billing`'s check passes while `orders`'s suite fails.
  - The existing single-service Code tests pass unchanged.
- [ ] **Step 2: Implement.** `run` reads the plan's services in order, skips those in `developed.json`, and runs the rest through `_parallel(ctx, runner, todo, prompt, baseline)` (a `ThreadPoolExecutor`; each job is `copy_context().run(self._develop, ...)`, which `logs.bind(service=...)` first). `_develop` returns `(StageResult, dict | None)` from a `Drafter(runner, ctx, clones.root, edit=self._edits([service], partial(self._answer_check, ctx, runner, [service], baseline, reproduce=len(planned) == 1)))` with `session_key=f"result:{service}"` and the prompt plus `## Your service\nYou change only {service}. {others} are changed at the same time by other Developers from the same plan: code against its contracts exactly, and never edit their folders.` (the `others` sentence only when there are others). Finished services are committed and written to `developed.json` as each result comes back; the combined result sums usage, joins errors as `<service>: <error>` and questions as above. When all are developed, `_run_suites(design services)` and `_checks_fail` run as today; each regressed service is removed from `developed.json`. Keep every function within ruff's complexity limit by splitting `run` by job.
- [ ] **Step 3:** `uv run ruff format . && uv run ruff check . && uv run pytest` passes; ask, then commit Tasks 2–5: `feat: a Developer per service, at once, against the plan's contracts`.

### Task 6: An eval across both toy services

**Files:** `evals/fixtures/` (`spec-spend.json`, `design-spend.json` with both services, `change-plan-spend.json` with the contract below, `test_spend_orders_service.py`, `test_spend_web_app.py`), `evals/harness.py` (`held_out(outcome, service="web-app", test="test_held_out.py")`), `evals/cases.py` (`SPEND` ticket, `code/builds-both-services-to-the-contract`), `tests/test_evals.py`.

- **Ticket:** "Show each customer's spend": the Orders page shows `Spend X.XX` right after the header: the sum of `total` over every order matching the customer filter, across pages; GET /api/orders returns it as `spend`.
- **Contract:** `{"provider": "orders-service", "consumers": ["web-app"], "kind": "http", "name": "GET /api/orders", "definition": "Adds \"spend\": float, the sum of `total` over every order matching the customer filter on all pages, next to \"total\"."}`.
- **Held-out tests:** orders-service: with `ORDERS` set to Ada 10.0, Grace 25.5, Ada 7.25, `list_orders("Ada")["spend"] == 17.25`; web-app: `"Spend 17.25"` is the line after `Orders` in `render("Ada")`.
- [ ] **Step 1:** A `tests/test_evals.py` test that the check passes on a good outcome and fails on a bad one (mocked runner), per the `run-evals` skill.
- [ ] **Step 2:** Run `uv run python -m evals code/` (billed). Expected: both `code/` cases pass.

### Task 7: Evals and record

- [ ] `uv run python -m evals` (all cases: Code and Orientation changed); compare with phase d's 9/9, $2.60. Record probe and results in Step 15 row f; ask, then commit `docs: Step 15 phase f done`.
