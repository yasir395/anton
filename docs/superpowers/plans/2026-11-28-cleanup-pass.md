# Cleanup Pass Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Once Code's Developers finish and the checks pass, a fresh agent removes the slop the diff added; a cleanup that breaks a check is undone, and a cleanup never fails Code.

**Architecture:** `CodeStage` gains a `simplifier` runner (`[agents.simplify]`, built in `wiring.make_stages` with Code's service commands). `CodeStage._simplify(round_, result, runs)` runs it once over every service with commits, with an edit scope of those services, a prompt of its own lines plus `slop.md`, the change plan and each service's diff, and Code's result contract (`{"summary"}`) as its schema. It commits `Simplify: <summary>` per service, reruns the checks, and `Repos.reset`s every service it committed to on a failure.

**Tech Stack:** Python 3.13, `claude-agent-sdk` 0.2.186, pytest, ruff.

**Spec:** `docs/build_steps.md` Step 14, revised 2026-11-28 for Step 15: one cleanup run after all of a ticket's Developers (phase f), with an edit scope (phase d), `effort = "xhigh"` (phase c), on Claude Code only.

## Global Constraints

- A cleanup never fails Code: an agent error or a malformed answer is `skipped: <why>`, a broken check is `reverted: <first line>`.
- `Repos.reset` is only ever used on the cleanup's own unpushed commits.
- `slop.md` stays the single copy of the slop rules; `_SIMPLIFY` reads it at import.
- `CodeStage(simplifier=None)` runs no cleanup and writes no `## Cleanup` section (tests construct Code without it); `wiring` always passes one, and `[agents.simplify]` is required in config.
- Never `git add` or `git commit` without the maintainer's go-ahead.

## Review Focus

1. A cleanup that breaks a test leaves every service exactly at its pre-cleanup commit. (test)
2. A malformed answer (no `summary`) does not crash Code. (test)
3. The cleanup may edit only services with commits. (test)
4. `code.md`'s test suites section shows the checks after a kept cleanup. (test)
5. The cleanup's cost is added to Code's result. (test)

---

### Task 1: `Repos.reset`, config and wiring

**Files:** `src/repos.py` (`reset(service, commit)`: `git reset --hard <commit>`), `config.toml` (`[agents.simplify]`: `claude-opus-5-5`, `effort = "xhigh"`, `max_turns = 30`), `src/wiring.py` (`code.CodeStage(..., simplifier=make_runner(settings.agents["simplify"], service_commands=in_services["code"]))`), tests: `tests/test_repos.py::test_reset_drops_the_commits_after_it`, `tests/test_wiring.py::test_code_gets_a_simplifier_that_may_run_the_services_commands`, `tests/test_evals.py` (`AGENTS` gains `simplify`).

### Task 2: `CodeStage._simplify`

**Files:** `src/pipeline/stages/code.py` (`_SIMPLIFY`, `simplifier` constructor argument, `_simplify`, `## Cleanup` in `code.md`), `tests/test_code_stages.py`.

- Tests: `test_cleanup_is_committed_and_shown_in_code_md`, `test_cleanup_that_breaks_a_test_is_reset`, `test_cleanup_agent_error_is_skipped`, `test_cleanup_without_a_summary_is_skipped`, `test_cleanup_that_changes_nothing_makes_no_commit`, `test_cleanup_may_edit_only_changed_services`, `test_cleanup_cost_counts_toward_code`, `test_simplify_prompt_holds_the_slop_rules`.

### Task 3: Eval `code/removes-slop`

**Files:** `evals/fixtures/orders_slop.py` (the correct count line, plus `try:`/`except Exception: pass` around the API call and `# increment the count` over a `count += 1`), `evals/cases.py`, `tests/test_evals.py`.

- The case commits `orders_slop.py` and `test_count_line.py` as the ticket's change, then runs Code. Check: Code succeeded, `pages/orders.py` holds neither `except Exception` nor `# increment the count`, and the held-out tests pass.

### Task 4: Docs and evals

- Step 14 revised as above; CLAUDE.md's Code description and README mention the cleanup; `uv run python -m evals code/` then the rest; record in Step 14 and Step 15.
