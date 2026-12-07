# Effort per Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Each `[agents.*]` block may set Claude Code's `effort`; the judgment agents run at `xhigh`.

**Architecture:** `AgentSettings.effort` (validated in `config._agent`) flows through `wiring.make_runner` to `ClaudeCodeRunner`, which passes it as `ClaudeAgentOptions.effort`. Tiers and roles are built with `dataclasses.replace(agent, model=...)`, so they inherit it. Unset keeps Claude Code's default for the model.

**Tech Stack:** Python 3.13, `claude-agent-sdk` 0.2.186 (`effort: Literal["low", "medium", "high", "xhigh", "max"] | None`), pytest, ruff.

**Spec:** `docs/build_steps.md` Step 15, phase c, as decided 2026-11-27: `effort = "xhigh"` on design, rca, orientation, review and senior_agent; `max_budget_usd` dropped (no dollars are charged on the subscription, and `max_turns` and `timeout_minutes` already bound every run).

## Global Constraints

- Allowed values: `low`, `medium`, `high`, `xhigh`, `max`; anything else (including a non-string) is a `ValueError` naming `agents.<name>.effort`.
- `src/config.py` does not import the SDK; it keeps its own `EFFORTS` tuple.
- code, knowledge_update and pr_review keep the default (no `effort` line).
- Never `git add` or `git commit` without asking the maintainer first.

## Review Focus

1. A model that rejects `effort` must not fail every run of an agent. Review's `conventions` role runs on Sonnet with review's `xhigh`. (Task 1 probe, before any code.)
2. A role or tier runner gets its agent's effort, not the default. (Task 2 wiring test.)
3. An eval comparison across this change must show the effort each agent ran at. (Task 2: the eval record gains `efforts`.)
4. `effort = true` or `effort = 3` in TOML must be rejected, not passed to the CLI. (Task 2 parametrized config test.)
5. The evals' pass count must not drop; cost and time are expected to rise. (Task 4.)

---

### Task 1: Probe `xhigh` on the configured models

- [ ] **Step 1: Probe live.** In a scratch script, for `claude-opus-5-5` and `claude-sonnet-5-5`, build `claude_agent_sdk.ClaudeAgentOptions(model=..., effort="xhigh", max_turns=1, permission_mode="dontAsk", allowed_tools=[])` and run `claude_agent_sdk.query(prompt="Reply with OK.", options=...)`. Record each `ResultMessage`'s `subtype`, `is_error` and `total_cost_usd`.
- [ ] **Step 2: Decide by rule.** Either model errors: stop and ask the maintainer (the fix is per-role effort or a different level, a design call). Otherwise continue.

### Task 2: Effort from config to the runner

**Files:**
- Modify: `src/config.py` (`EFFORTS`, `AgentSettings.effort: str | None = None`, `_agent`)
- Modify: `src/agents/claude_code.py` (`ClaudeCodeRunner.__init__` keyword-only `effort: str | None = None`; `run` passes `effort=self.effort`; `agent_started` logs `"effort"`)
- Modify: `src/wiring.py` (`make_runner` passes `effort=agent.effort`)
- Modify: `evals/__main__.py` (the record gains `"efforts": {name: agent.effort for ...}` next to `"models"`)
- Test: `tests/test_config.py`, `tests/test_claude_code.py`, `tests/test_wiring.py`

**Interfaces:**
- Produces: `config.EFFORTS = ("low", "medium", "high", "xhigh", "max")`; `AgentSettings.effort`; `ClaudeCodeRunner(..., effort=...)`, `.effort`.

- [ ] **Step 1: Write the failing tests:**
  - `test_config.py::test_agent_effort_defaults_to_none_and_can_be_set`: `VALID` gives `effort is None`; `VALID + 'effort = "xhigh"\n'` gives `"xhigh"`.
  - `test_config.py::test_bad_agent_effort_is_rejected`, parametrized over `'"huge"'`, `"3"`, `"true"`: `pytest.raises(ValueError, match="agents.spec.effort")`.
  - `test_claude_code.py::test_run_passes_the_effort`: the `run` helper takes `**settings` for the constructor; `run(result_message(), effort="xhigh")` gives `options.effort == "xhigh"`.
  - `test_claude_code.py::test_effort_is_left_to_claude_code_by_default`: `run(result_message())` gives `options.effort is None`.
  - `test_wiring.py::test_make_runner_passes_the_agent_effort`: `AgentSettings("m", 10, effort="xhigh")` gives `make_runner(agent).effort == "xhigh"`.
  - `test_wiring.py::test_roles_inherit_their_agents_effort`: `make_roles(AgentSettings("m", 10, roles={"conventions": "s"}, effort="xhigh"))["conventions"].effort == "xhigh"`.
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py tests/test_claude_code.py tests/test_wiring.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** as listed under Files. `_agent` rejects with `f"agents.{name}.effort must be one of {list(EFFORTS)}"` when `"effort" in data` and `data["effort"] not in EFFORTS` (a bool or int is never in the tuple).
- [ ] **Step 4: Run** `uv run ruff format . && uv run ruff check . && uv run pytest -q`. Expected: all pass.

### Task 3: Configure the judgment agents and the docs

**Files:**
- Modify: `config.toml` (`effort = "xhigh"` under `[agents.design]`, `[agents.rca]`, `[agents.orientation]`, `[agents.review]`, `[agents.senior_agent]`; the header comment gains one sentence: agents may set `effort` (low, medium, high, xhigh, max), unset keeps Claude Code's default, and a block's tiers and roles run at its effort)
- Modify: `README.md` Configuration (the agent block list gains "an optional `effort`")

Step 15 row c and **Not adopted** were updated with this plan.

- [ ] **Step 1: Edit** as above.
- [ ] **Step 2: Run** `uv run pytest tests/test_wiring.py -q` (it loads the real `config.toml`). Expected: PASS.
- [ ] **Step 3: Ask the maintainer**, then commit Tasks 2 and 3: `feat: effort per agent; xhigh on the judgment agents`.

### Task 4: Evals and record

- [ ] **Step 1: Run** with the maintainer's approval (billed): `uv run python -m evals`. Expected: 9/9; compare cost with phase b's $4.33.
- [ ] **Step 2: Record** in Step 15 row c: done, with tests, pass count and cost. Any failure: rerun that case once (`run-evals` skill) before calling it a regression.
- [ ] **Step 3: Ask the maintainer**, then commit: `docs: Step 15 phase c done`.
