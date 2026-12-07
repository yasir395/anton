# CLAUDE.md

Context for Claude Code working in this repository. Read this before acting.

## What this project is

An agentic SDLC: a thin Python orchestrator drives a pipeline of Claude Code agent
stages that take a Linear ticket from spec to deploy, with two configurable oversight
gates (senior-agent + human). This repo contains the **orchestrator and its stages**,
not the product services it operates on.

## How the maintainer works with you

- **The maintainer implements the code. Your role is architecture decisions,
documentation, and step-by-step guidance — not writing the implementation for them,
unless explicitly asked.**
- Everything is specified upfront before implementation. Bias toward planning,
schemas, and contracts over premature code.
- Answers should be on point and concise; elaborate only when asked.
- When something warrants a document, offer to create one rather than dumping it in chat.

## Read these first (source of truth)

- `docs/build_steps.md` — the ordered implementation guide and the living decision
record. **Any architectural decision must be consistent with this; update it when a
decision changes** (a later step overrides an earlier one where they differ).
- `docs/knowledgebase.md` — how the system understands codebases and keeps knowledge fresh.
- `docs/ticket-template.md` + `validation/ticket-schema.json` — the ticket contract.

## Non-negotiable design rules

1. **Linear is the source of truth** for ticket state. The orchestrator owns the
 transition table; illegal transitions must raise, never silently pass.
2. **Two gates, independently toggleable** (`config.toml` → `gates`). A disabled gate is
 skipped (auto-pass). **New-service proposals and change plans across services always force the human gate on**,
 regardless of the toggle.
3. **Code retrieval is local and works for every language.** Before
 Orientation and Code the pipeline searches the design's services
 (`src/retrieval.py`): tree-sitter definitions where a grammar exists,
 line windows otherwise, ranked by BM25, behind `[retrieval] enabled`
 (on by default). No embeddings and no vector database; agents still
 confirm by reading files.
4. **Orient before editing.** The Orientation step must produce a change plan (which
 files/symbols, current behavior, intended change) before any code is written.
5. **Knowledge Update is a hard gate.** A ticket cannot move `In Review` → `In Testing` until its
 knowledge-update PR merges.
6. **Keep the orchestrator thin.** Push complexity to design-time artifacts (schemas,
 contracts), not runtime orchestration.
7. **Per-ticket scratch (`.sdlc/tickets/<id>/`) is separate from the persistent knowledge
 base.** Feed KB in; write updates back only at the end. Never let scratch leak into the KB.
8. **Every agent runs on Claude Code** through the Agent SDK, on the maintainer's
 subscription (Step 15); each stage/gate names its model in `config.toml`. Runs must
 never silently use an API key.

## Stack

Python · Claude Agent SDK · GitHub Actions · Linear (polling) · local Markdown docs.
Figma MCP is deferred. Webhooks are a deferred latency optimization — assume polling.

## Ticket state machine

States (Linear statuses): `Triage, Backlog, Todo, In Progress, In Review, In Testing, Done, Canceled, Duplicate`. Main flow: `Todo → In Progress → In Review → In Testing → Done`. Coarse state lives in Linear status; fine-grained pipeline position
(design/rca/orientation/code/review/knowledge-update/integration-test/pull-request/merge) is tracked
in a separate `stage` field. Everything up to opening the pull requests runs In
Progress; In Review means the pull requests exist and await a person; In Testing
follows once a person merged them all. The pipeline stops at In Testing; a person
tests and moves the ticket to Done.
Validate every transition against the explicit table in `docs/build_steps.md`
(Step 1a).

## Conventions

- Stages implement a common interface (`run(ctx) -> StageResult`); the orchestrator
treats them uniformly. Keep stages idempotent so a crash can resume from Linear state.
- Ticket contract validation uses `validation/ticket_validator.py` against
`ticket-schema.json`. A stage missing details returns `StageResult.questions`: the
orchestrator posts them via `client.ask` (Linear: comment + `awaiting-reply` label) and
the ticket waits at its stage until a human replies. A halted ticket gets
`client.put_on_hold` (status kept + `on-hold`); the poller skips it until a human
removes the label. Never guess missing details or feed them downstream.
- Secrets (`LINEAR_API_KEY`, GitHub token, deploy creds) come from env / Actions secrets.
Never commit them; never put sensitive data in URLs.
- Emit a structured log event on every transition, stage boundary, gate verdict, and
token-usage record (feeds the dashboard). Use `logging.getLogger(__name__)` with a
snake\_case event name and fields in `extra`, e.g.
`logger.info("ticket_transition", extra={"ticket_id": ..., "to_state": ...})`.
`src/logs.py` renders them as JSON lines and stores them in `.sdlc/events.db` for the
dashboard (`src/dashboard.py`); only entry points call `logs.configure()`. The
orchestrator `logs.bind`s the ticket and stage, so every event is attributed.
- Each stage writes a JSON contract (for later stages) and a Markdown rendering (what
gates and humans review) to scratch, and lists them in `BaseStage.outputs`; a
loop-back deletes them so the stage reruns. Which gates review which stage is
`routing.GATED`; `routing.ALWAYS_HUMAN` holds the hard human gates.
- From Orientation on, stages work in the service checkouts (`src/repos.py`, one clone
per `repo-map.yaml` service under `repos_dir`) on the ticket's Linear branch
name (`branchName`, fixed in scratch `branch.txt` on first use). The
pipeline commits, never the agent. Agents only edit files inside the folders
of the stage's `edit` (`base_runner.EditScope`; a hook denies the rest), and
run only `allowed_commands`. Code's scope also checks its answer: the suites
run against the baseline before it is accepted, at most 3 times.
- The `pull-request` stage squashes each changed service's unpushed commits
into one (one per round; nothing pushed is rewritten, nothing is
force-pushed), pushes and opens one pull request per service titled
`<identifier>: <title>`, so Linear links it. Linear's GitHub automation
moves the ticket forward (PR opened: In Review, merged: In Testing); the
pipeline verifies before it moves (`routing.ALSO_RUNS_IN`) and alone moves
it back. `merge` waits quietly (`StageResult.waiting`; the poller checks
waiting merges every poll) until a person merged them all. A GitHub review
with line comments, or "Request changes", sends the work to Code with the
ticket still In Review; other reviews and ticket comments get one reply.
The pipeline never merges, runs a GitHub workflow, pushes
`main`/`dev`/a default branch or deploys: merging deploys through each
service's own workflow.
- The Linear thread holds only review requests, questions, one reply per
person's comment and one-line halts. Gate notes, loop-back reasons and
GitHub review comments are scratch notes (`TicketContext.add_note`) that
agents read after the comments.
- Bugs run `rca` after Design (`routing.ONLY_FOR`): the Architect proves the cause
with a failing reproduction test (commit subject `Reproduce:` ), git history and
read-only queries, before Orientation plans the fix. `[databases.<name>]` in
config names the env variable holding a dev database URL (a read-only role,
checked at startup, then removed from the environment agents inherit) and only
`[agents.rca]` may list the ones it queries; `src/databases.py` also forces
read-only transactions, one SELECT-like statement, timeouts and a row cap. URLs
never appear in prompts, logs, errors or scratch.
- A stage answers a person's question in the thread (`StageResult.reply`), never
in its artifact. The Developer and RCA run each service's `test_command`,
`lint_command` and `dev_commands` (repo map; maintainer-owned like the others)
through the pipeline's run tool (`tools.ServiceShell`), which runs them from the
service's folder: Claude Code denies `cd <service> && ...`.
A check that fails naming no failure cannot run: the baseline halts the ticket;
after Code it is Code's fault unless it fails on the base commit too, which
halts the ticket (Step 16).
- Integration tests are too long for `test_command`: the
`integration-test` stage runs each changed service's
`integration_command` once, after Knowledge Update and before the pull
requests. A failure the base commit lacks goes back to Code; one it has
too halts the ticket (Step 18).
- After a ticket finishes or halts, `uv run python -m src.retro` shows where
its time went and its anomalies (a finished ticket gets it as its
"Retrospective" document); findings and their state live in
`docs/improvements.md` (Step 17). Read it before proposing a pipeline fix.
- Three agent roles: the **Architect** (Design: spec + design; RCA; Orientation:
plan; Knowledge Update), the **Developer** (Code: acceptance tests first, then code) and
the **Reviewer** (Review, the senior gate, PR reviews). The orchestrator is plain
Python, never an agent. Each step has its own `[agents.<step>]` model in config.
- The pipeline, not an agent, runs each service's `test_command`: a baseline before
planning, then after Code, failing Code only on failures the baseline did not
have (compared per failing test or package). It runs `lint_command` the same
way. Review findings come from `findings.Panel` (independent reviewers in
parallel, then a fresh agent checks each finding; unconfirmed ones are
dropped); only verified Critical/High send the code back.
- The Architect's work is published as Linear Documents on the ticket
(`routing.PUBLISHED`, `Orchestrator.publish`), updated in place; the human gate
links them rather than pasting them into comments.
- The pipeline takes only tickets labelled `Anton`: it polls as the maintainer's
Linear user. Its Linear comments and PR reviews start with `Anton:` .
`src/pr_review.py` answers GitHub review requests to the maintainer (`gh` login)
in `github_org` with a comment-only review; it never approves or blocks.
- Code's model follows the change plan's `complexity` (`agents.code.tiers`); a rerun
uses `model`. Once Code's checks pass, one fresh `[agents.simplify]` run removes
the slop the diff added (`slop.md`), committed as `Simplify:`; a cleanup that breaks
a check is reset (`Repos.reset`) and never fails Code. Knowledge Update commits each ticket's spec, design, plan and review
to the service's `docs/features/<ticket-id>.md`; its `repo-map.yaml` edits are
applied by `BaseStage.finish` once the ticket has passed every gate.

## Code style

**Google Python Style Guide**, enforced by ruff (config in `pyproject.toml`).
Before finishing any change: `uv run ruff format . && uv run ruff check . && uv run pytest`.

- 80-char lines, 4-space indent, double quotes (ruff format).
- Import modules, not classes/functions: `from src.ticket_tracking import schema` →
`schema.TicketStatus`. One import per line, absolute from the `src` package root.
- Every public module, class, and function has a Google-style docstring: one line
unless it has non-obvious `Args:`/`Returns:`/`Raises:`. Private helpers (`_name`)
need none if obvious.
- Type-annotate every signature; use `X | None`, built-in generics (`list[str]`).
- **Classes own their helpers.** A helper that only one class uses is a private
method on it (`def _render(self, ...)`); a function module with shared state
becomes a class holding it (`Orchestrator(client, stages, gates)`, `Poller`,
`checkouts.CheckoutStage`). Module functions are only for stateless helpers that
several classes or modules share (`checkouts.failures`, `design.render`).
Never `@staticmethod` (Google 2.17).
- **Complexity ≤ 10** per function (ruff `C90`) and ruff's pylint rules (`PL`):
split a function by job when it grows past them.

### Maintainer's patterns (match these)

- **Minimal and self-explanatory.** Names carry the meaning; no comments unless they
explain a *why* the code can't show. No speculative abstractions or options.
- **Rules as data.** Express rules as tables (e.g. `STATE_TRANSITIONS: dict[Status, set[Status]]`), not branching logic.
- **Enums mirror external names.** `StrEnum` values equal the external system's names
(`TicketStatus.IN_REVIEW = "In Review"`), so no translation layer for Linear.
- **Thin entry point.** `main.py` only builds the Linear client and starts the
`poller.Poller`; `wiring.py` builds runners, stages and gates from config.
- **Tracker-agnostic core.** Only `main.py` imports `linear`; `src/pipeline/`
and `fsm.py` depend on `schema` + `base_client` only. Tracker specifics (status names,
label groups, type labels) are mapped inside the client's `_to_ticket`, so another
tracker (e.g. Jira) is a new `IssueTrackerClient`, not a core change.
- **Dataclasses for data** (`schema.Ticket`); convert API payloads at the boundary with
a small private helper (`_to_ticket`), never pass raw dicts inward.
- **Interface + vendor implementation.** `base_client.IssueTrackerClient` defines the
contract; `linear.LinearAPIClient` implements it. Callers depend on the interface.
- **Thin API clients.** Named GraphQL operations with `$variables` (never string
interpolation), one private `_execute` that raises `RuntimeError` with context, and
`_mutation_payload` to check `success`.
- **Fail loudly.** Guard clauses raise early (`ValueError` for bad input,
`RuntimeError` for remote failures); never swallow errors or return empty defaults
on failure. Optional params default to instance config (`team_id or self.team_id`).
- **Tests:** pytest, one behaviour per test with a descriptive name, `unittest.mock`
for remote clients (`side_effect` to sequence responses), `pytest.raises(match=...)`,
`parametrize` for tables. Never hit the real Linear API in tests.

## Working principles

These apply to the guidance, plans, and docs you produce, and to code when you are asked
to write it. They bias toward caution over speed; for trivial tasks, use judgment.

### 1. Think before answering

- State your assumptions explicitly. If uncertain, ask, one clarifying question at a time.
- Defend your design, if no changes are required, say so.
- DO NOT go for easy fix and patches, unless asked specifically. Fix the root cause and issues.
- Follow YAGNI and DRY
- Simplicity over over-explanation, the code, its design, the choice of names should be self-explanatory. Only write comments as a last resort and keep them short.
- If a request has multiple interpretations, present them; don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If a request conflicts with a design rule above or with `docs/build_steps.md`, flag it
before proceeding.

### 2. Simplicity first

- Recommend the minimum that solves the problem. No features, abstractions,
configurability, or error handling for scenarios nobody asked for.
- Test for every design or plan: would a senior engineer call it overcomplicated? If
yes, simplify. (This is design rule 6 applied everywhere, not just the orchestrator.)

### 3. Surgical changes

- Touch only what the request needs. Don't "improve" adjacent code, docs, comments, or
formatting, and match the existing style.
- Mention unrelated dead code or doc drift; don't fix it unless asked.
- Remove only the orphans your own change created.
- Every changed line should trace to the request.

### 4. Goal-driven steps

- Every step you give the maintainer ends with a verifiable check, e.g. "add transition
validation → verify: a test for an illegal transition raises".
- For multi-step work, give a brief plan in that form:
`1. [step] → verify: [check]`.
- Prefer test-first criteria ("write a test that reproduces the bug, then make it pass")
over vague ones ("make it work").

### 5. Remove AI code slop
After the code is done, check the diff against main and follow these rules
(shared with the pipeline's cleanup agent, Step 14):

@src/pipeline/stages/slop.md

<!-- gitnexus:start -->
# GitNexus — Code Intelligence

This project is indexed by GitNexus as **ai-sdlc** (3302 symbols, 6216 relationships, 98 execution flows). Use the GitNexus MCP tools to understand code, assess impact, and navigate safely.

> If any GitNexus tool warns the index is stale, run `npx gitnexus analyze` in terminal first.

## Always Do

- **MUST run impact analysis before editing any symbol.** Before modifying a function, class, or method, run `gitnexus_impact({target: "symbolName", direction: "upstream"})` and report the blast radius (direct callers, affected processes, risk level) to the user.
- **MUST run `gitnexus_detect_changes()` before committing** to verify your changes only affect expected symbols and execution flows.
- **MUST warn the user** if impact analysis returns HIGH or CRITICAL risk before proceeding with edits.
- When exploring unfamiliar code, use `gitnexus_query({query: "concept"})` to find execution flows instead of grepping. It returns process-grouped results ranked by relevance.
- When you need full context on a specific symbol — callers, callees, which execution flows it participates in — use `gitnexus_context({name: "symbolName"})`.

## Never Do

- NEVER edit a function, class, or method without first running `gitnexus_impact` on it.
- NEVER ignore HIGH or CRITICAL risk warnings from impact analysis.
- NEVER rename symbols with find-and-replace — use `gitnexus_rename` which understands the call graph.
- NEVER commit changes without running `gitnexus_detect_changes()` to check affected scope.

## Resources

| Resource | Use for |
|----------|---------|
| `gitnexus://repo/ai-sdlc/context` | Codebase overview, check index freshness |
| `gitnexus://repo/ai-sdlc/clusters` | All functional areas |
| `gitnexus://repo/ai-sdlc/processes` | All execution flows |
| `gitnexus://repo/ai-sdlc/process/{name}` | Step-by-step execution trace |

## CLI

| Task | Read this skill file |
|------|---------------------|
| Understand architecture / "How does X work?" | `.claude/skills/gitnexus/gitnexus-exploring/SKILL.md` |
| Blast radius / "What breaks if I change X?" | `.claude/skills/gitnexus/gitnexus-impact-analysis/SKILL.md` |
| Trace bugs / "Why is X failing?" | `.claude/skills/gitnexus/gitnexus-debugging/SKILL.md` |
| Rename / extract / split / refactor | `.claude/skills/gitnexus/gitnexus-refactoring/SKILL.md` |
| Tools, resources, schema reference | `.claude/skills/gitnexus/gitnexus-guide/SKILL.md` |
| Index, status, clean, wiki CLI commands | `.claude/skills/gitnexus/gitnexus-cli/SKILL.md` |

<!-- gitnexus:end -->
