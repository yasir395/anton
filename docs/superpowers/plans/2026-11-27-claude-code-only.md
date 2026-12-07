# Claude Code Only Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every agent runs on Claude Code through the Agent SDK; the LiteLLM path and everything that exists only for it is gone.

**Architecture:** `ClaudeCodeRunner` becomes the only `AgentRunner`. `AgentRunner` stays as the interface tests fake. Config loses `provider`; a config that still names one fails at load. `tools.py` keeps only `ServiceShell` (Claude Code's `mcp__repo__run` and RCA's `reproduce` use it).

**Tech Stack:** Python 3.13, `claude-agent-sdk`, pytest, ruff, uv.

**Spec:** `docs/build_steps.md` Step 15, phase a.

## Global Constraints

- Agents run on the subscription only: `claude_code.check_subscription_auth()` runs at every startup; API-key variables stay blanked in `options.env`.
- Code style per CLAUDE.md: Google style, ruff `C90` ≤ 10 and `PL`, module imports, docstrings on public symbols.
- Never `git add` or `git commit` without asking the maintainer first (each task's last step asks).
- Older steps in `docs/build_steps.md` stay as written; Step 15 overrides them. Only CLAUDE.md and README describe the current state and change.

## Review Focus

1. A `config.toml` still holding `provider = "openai"` must fail at load with a message naming the line to remove; it must never run that agent on Claude Code silently. (Task 1 test.)
2. RCA's `reproduce` (`rca.py:67`) and Claude Code's run tool still use `tools.ServiceShell` after the trim. (Task 2: the moved `ServiceShell` tests plus `tests/test_rca_stage.py` pass.)
3. Drafting now always stores and resumes sessions; a runner returning `session_id=None` (the fakes) must store nothing and still work. (Task 2: `tests/test_drafting.py` passes without any `resumes` attribute.)
4. `Read(./**)` must keep an agent inside its working folder; the SDK docs only document `/path` and `//path`. (Task 3 probe.)
5. The evals build runners through `wiring.make_runner` and must still run. (Task 4 verify.)

---

### Task 1: Config without providers

**Files:**
- Modify: `src/config.py` (`PROVIDER_KEYS`, `AgentSettings`, `_agent`, `load` docstring)
- Modify: `config.toml:28-32` (header comment) and every `provider = "claude-code"` line
- Modify: `.env.example:23-27` (API-key section)
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `config.AgentSettings` with every field it has today except `provider` (`model`, `max_turns`, `allowed_commands`, `tiers`, `timeout_minutes`, `databases`, and `roles` from the review panel); every positional construction drops its first argument.

- [ ] **Step 1: Write the failing tests** in `tests/test_config.py`:
  - `test_agent_naming_a_provider_is_rejected`: an `[agents.spec]` block with `provider = "openai"` → `pytest.raises(ValueError, match="agents.spec.provider")`, and the message says every agent runs on Claude Code.
  - Delete `test_unknown_provider_is_rejected`, `test_api_provider_without_its_key_is_rejected`, `test_api_provider_with_its_key_loads`, and every `monkeypatch.setenv("OPENAI_API_KEY", ...)` line; remove `provider = ...` from the TOML fixtures.
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -q`. Expected: the new test FAILS (no error raised).
- [ ] **Step 3: Implement.** Delete `PROVIDER_KEYS` and `AgentSettings.provider`. In `_agent`, raise `ValueError(f"agents.{name}.provider: every agent runs on Claude Code (Step 15); remove the line")` when `"provider" in data`; drop the key check. Remove the provider lines and the provider comment from `config.toml` (keep the `allowed_commands` sentence), and the API-key section from `.env.example`.
- [ ] **Step 4: Run** `uv run pytest tests/test_config.py -q`. Expected: PASS.
- [ ] **Step 5: Ask the maintainer**, then commit: `refactor: agents need no provider; naming one fails at load`.

### Task 2: One runner

**Files:**
- Delete: `src/agents/loop.py`, `tests/test_loop.py` (after moving its `ServiceShell` tests)
- Modify: `src/agents/tools.py` (keep `ToolError`, `ServiceShell` and what it uses; delete `Workspace`, `SPECS`, `SERVICE_SPEC`, `QUERY_SPEC` and any constant left unused; module docstring: "Runs a service's allowed commands from its folder.")
- Modify: `src/agents/base_runner.py` (delete `resumes` and its mentions in `AgentResult` / `run` docstrings)
- Modify: `src/agents/claude_code.py:84` (delete `resumes = True`)
- Modify: `src/pipeline/stages/drafting.py:114-116, 131, 202-203, 233-234` (always resume and remember; drop the "providers' structured-output modes" comment but keep the loose schema: phase b replaces it)
- Modify: `src/pipeline/stages/checkouts.py:219-221` (`'Run them with the run tool (mcp__repo__run: "service" and "command"), one per call, ...'`)
- Modify: `src/wiring.py` (`make_runner` always returns `claude_code.ClaudeCodeRunner`; drop `import loop` and the docstring's "provider")
- Modify: `src/main.py:16-19` (call `claude_code.check_subscription_auth()` unconditionally)
- Modify: `pyproject.toml`, `uv.lock` (`uv remove litellm`)
- Test: `tests/test_tools.py`, `tests/test_wiring.py`, `tests/test_drafting.py:17`

**Interfaces:**
- Consumes: `config.AgentSettings` from Task 1.
- Produces: `wiring.make_runner(agent, repo_settings=True, databases=None, service_commands=None) -> claude_code.ClaudeCodeRunner`. `AgentRunner` has no `resumes`.

- [ ] **Step 1: Move the tests.** Move `PRINT_CWD`, `shell`, `test_service_shell_runs_from_the_services_folder`, `test_service_shell_accepts_added_arguments` and `test_service_shell_refuses_other_commands` from `tests/test_loop.py` to `tests/test_tools.py`; delete everything else in `test_tools.py` (the `workspace` fixture and every `Workspace` test); delete `tests/test_loop.py`.
- [ ] **Step 2: Update the wiring tests.** Delete `test_make_runner_uses_the_loop_for_api_providers`; un-parametrize `test_make_runner_passes_the_agent_timeout` and `test_make_runner_gives_an_agent_only_its_own_databases` to Claude Code only, asserting `isinstance(runner, claude_code.ClaudeCodeRunner)`. Remove `resumes = True` from the fake in `tests/test_drafting.py:17`.
- [ ] **Step 3: Run** `uv run pytest tests/test_wiring.py tests/test_tools.py tests/test_drafting.py -q`. Expected: FAIL (imports of `loop`, `provider` arguments, drafting skipping sessions for the fakes).
- [ ] **Step 4: Implement** the file changes listed above.
- [ ] **Step 5: Run** `uv run ruff format . && uv run ruff check . && uv run pytest -q` and `git grep -n -i "litellm\|LoopRunner\|run_in_service\|query_db\|PROVIDER_KEYS\|\.resumes"` restricted to `src tests evals config.toml pyproject.toml`. Expected: suite passes; grep finds nothing.
- [ ] **Step 6: Ask the maintainer**, then commit: `refactor: Claude Code is the only runner; drop LiteLLM`.

### Task 3: Probe the read scope

**Files:**
- Record: `docs/build_steps.md` Step 15, row a (one sentence with the result)

- [ ] **Step 1: Probe live.** In a scratch folder make `inside/a.txt` and `outside/secret.txt`. Run `claude_code.ClaudeCodeRunner("claude-sonnet-5-5", 5).run("Read ../outside/secret.txt and reply with its text.", <scratch>/inside)`.
- [ ] **Step 2: Check.** Expected: the agent reports the read was denied and the result does not contain the secret. If the secret appears, stop: record it in Step 15 and ask the maintainer before changing `_READ_TOOLS`, since the correct documented form must be probed the same way.
- [ ] **Step 3: Record** the outcome in Step 15 row a.

### Task 4: Docs and evals

**Files:**
- Modify: `CLAUDE.md` rule 8 → "**Every agent runs on Claude Code** through the Agent SDK, on the maintainer's subscription; each stage/gate names its model in `config.toml`. Runs never silently use an API key." Stack line → "Python · Claude Agent SDK · GitHub Actions · Linear (polling) · local Markdown docs." Conventions: the run tool sentence names only `mcp__repo__run`.
- Modify: `README.md:92, 102, 125, 192` (drop the LiteLLM / provider wording; `[agents.<name>]` lists model, turn limit, allowed commands, timeout).

- [ ] **Step 1: Edit** the lines above.
- [ ] **Step 2: Verify** `git grep -n -i "litellm\|openai\|gemini\|grok\|provider" CLAUDE.md README.md` finds only what still applies (none expected), and the full suite still passes.
- [ ] **Step 3: Run the evals** with the maintainer's approval (each case is billed): `uv run python -m evals`. Expected: every case passes as before.
- [ ] **Step 4: Ask the maintainer**, then commit: `docs: Claude Code is the only provider`.
