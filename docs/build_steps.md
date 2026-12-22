# Agentic SDLC — Detailed Build Steps

Assumes **polling** for Linear.
Each step lists **what to do** and **how**, in the order to implement.

---

## Step 1 — Ticket state machine + Linear integration

The backbone. Everything else moves tickets through this.

### 1a. Model the states and transitions

States (Linear workflow statuses): `Triage, Backlog, Todo, In Progress, In Review, In Testing, Done, Canceled, Duplicate`.

The Linear status reflects coarse state; a **separate `stage` field** (custom field or label) tracks fine-grained pipeline position. Stages map onto statuses:

| Status | Stages |
|---|---|
| In Progress | design → rca (bugs) → orientation → code → review → knowledge update → pull request |
| In Review | merge (a person reviews and merges the pull requests) |
| In Testing | a person tests |
| Done | — (end of pipeline) |

(Supersedes the earlier spec/test stages and review under In Review; see Steps 7, 9 and 12.)

Define the legal transition table explicitly:

| From | Allowed to | Trigger |
|---|---|---|
| Triage | Backlog, Todo, Duplicate, Canceled | triage outcome (Canceled = not an issue) |
| Backlog | Todo, Duplicate, Canceled | prioritized |
| Todo | In Progress, Duplicate, Canceled | orchestrator picks up |
| In Progress | In Review, Todo, Canceled | pull requests opened (Linear's GitHub automation, or the pipeline after verifying) / sent back by a human |
| In Review | In Testing, In Progress, Canceled | a person merged every pull request, which holds the knowledge-update commit (Linear's automation, or the merge stage after verifying) / a rework that needs Design, RCA or Orientation |
| In Testing | Done, In Progress | tests pass / tests fail |
| Done | Todo | regression found |
| Duplicate | (terminal) | — |
| Canceled | (terminal) | — |

**How:** write this as a Python dict/enum, e.g. `TRANSITIONS: dict[State, set[State]]`. Any transition not in the table raises. This single structure is the guardrail that prevents illegal moves.

### 1b. Build the state machine class

**What:** a `TicketStateMachine` that validates and applies transitions, and emits an event on every change (for logging in Step 6).

**How:**
- `can_transition(frm, to) -> bool`
- `change_status(client, ticket, to_state, reason) -> None` — validates against table, updates local state, calls the Linear client to persist, appends a log event.
- Keep it pure/testable: the Linear write is injected (a client object), so you can unit-test transitions with a fake client.

### 1c. Linear API client (read + write)

**What:** thin wrapper over Linear's GraphQL API to: list issues by state, read one issue (full description), update issue status, post a comment, read/write the `stage` field.

**How:**
- Auth: create a **personal API key** in Linear settings; store in env var `LINEAR_API_KEY`. Never commit it.
- Use the GraphQL endpoint `https://api.linear.app/graphql` with header `Authorization: <key>`.
- Map Linear's workflow-state IDs to your state enum once at startup (fetch team states, build a name→id lookup). Linear stores states as IDs, not names.
- Methods: `list_issues(state)`, `get_issue(id)`, `set_state(id, state)`, `comment(id, body)`, `create_issue(...)`, and `attach_document(id, title, url)`. `attach_document` creates a URL-based attachment; it does not upload local files. Stage read/write methods can be added when the stage field is selected.

**Decided:** `stage` is a label from the single-select **"Stage" label group** in Linear (children: `spec, design, orientation, code, review, knowledge-update, test`, mirrored by `schema.Stage`). `set_stage` removes the previous stage label and adds the new one. Every fetched `Ticket` carries it as `ticket.stage`.

### 1d. Polling loop

**What:** periodically pull actionable tickets and hand them to the orchestrator.

**How:**
- Loop every N seconds (start with 30–60s).
- Query issues in states the pipeline acts on (`Todo`, plus `In Progress` / `In Review` / `In Testing` tickets whose stage isn't terminal).
- De-dupe: track which ticket IDs are already being processed so a slow stage isn't re-triggered on the next poll (in-memory set, or a `processing` flag).
- This loop only *detects and dispatches* — it does not run stage logic itself.

### 1e. Test it

Unit-test the transition table (legal + illegal moves) with a fake Linear client. Then one integration smoke test against a real Linear test project: move a ticket Todo→In Progress and confirm it reflects in Linear.

---

## Step 2 — Orchestrator skeleton

The thin hierarchical owner that drives the pipeline.

### 2a. Define the stage interface

**What:** a common contract every stage implements, so the orchestrator treats them uniformly.

**How:** a base class in `src/pipeline/base_stage.py` (same pattern as `base_client.IssueTrackerClient`):
```
class BaseStage:
    name: schema.Stage
    def run(self, ctx: TicketContext) -> StageResult: ...
```
- `TicketContext` carries the `ticket` and its `scratch_dir` (`.sdlc/tickets/<id>/`). Stages read inputs (e.g. `spec.json`) from and write artifacts to that folder; add `config` when 2d lands. Modules log via `logging.getLogger(__name__)`, so there is no logger in the context.
- `StageResult` carries `success`, `error`, `artifacts`, and `tokens_in`/`tokens_out`. It does **not** name the next stage: the 2b router owns routing.
- Expected failures (e.g. a rejected review) return `success=False` with an `error`; bugs and outages raise. Missing details return `questions` (3b).
- `run` must be idempotent: if its artifact already exists in `scratch_dir`, return it instead of redoing the work.

### 2b. Define the stage sequence + routing

**What:** the ordered pipeline and the branching rules (e.g. `bug` skips design).

**How:** tables in `src/pipeline/routing.py`:
- `PIPELINE`: spec → design → orientation → code → review → knowledge-update → test.
- `SKIPS[TicketType]`: `Bug` skips design. Orientation is never skipped (rule 4).
- `ON_FAILURE[Stage]`: review → code, test → code. A stage not listed there is halted by the run loop.
- `STAGE_STATUS[Stage]`: the Linear status a stage runs under; the run loop transitions when it changes. A test asserts every routed status change is legal in `STATE_TRANSITIONS`.
- `next_stage(current, ticket_type)` covers success only: first stage when `current` is None, None when done.

`ticket.type` (`schema.TicketType`: Bug / Feature / Improvement) comes from the tracker; Linear reads it from the labels of the same name. Zero or several type labels → `type is None`; the Spec stage asks for one (3b). Until then nothing is skipped.

### 2c. The run loop

**What:** given a dispatched ticket, run stages in order, applying gates and state transitions between them.

**How:** `orchestrator.implement_ticket(client, ticket, stages)`, called by the poller with a picked-up or resumed ticket. `main.make_stages(settings)` maps each built `schema.Stage` to its implementation; a missing one halts the run.
1. Fetch the comment thread into `TicketContext.comments`.
2. Create `scratch_dir` (`.sdlc/tickets/<id>/`), then from the first stage: `TicketFSM.start_stage` (status change if `STAGE_STATUS` needs it, `set_stage`, `ticket.stage`, `stage_started` log) → `stage.run(ctx)` → `stage_finished` log.
3. On result:
   - questions → `orchestrator.ask`: one numbered comment via `client.ask`, `stage_waiting` log, stop; the ticket waits at its stage (3b).
   - success → `routing.next_stage`; none left → transition to `Done`.
   - stage in `ON_FAILURE` and fewer than `MAX_LOOP_BACKS` (3) loop-backs this run → loop back.
   - anything else (incl. a stage with no implementation) → `halt`: comment, `client.put_on_hold` (Linear: `on-hold` label, status kept), `pipeline_halted` log. A human removes the label to release it.
4. Exceptions from a stage propagate; the poller logs `poll_failed` and the ticket stays at its stage.
5. Not yet: gates between stages (Step 4).

### 2d. Configuration

**What:** central config for gate toggles, poll interval, model settings, repo paths.

**How:** `config.toml` at the repo root, read at startup by `config.load()` (stdlib `tomllib`, no dependency) into a frozen `config.Settings`. Secrets stay in `.env` (`config.Config`).
- Now: `poll_interval` (used by `main.poll`) and `[gates.senior_agent]` / `[gates.human]` `enabled` (read now, used in Step 4).
- Fails loudly at startup: a missing key raises `KeyError`; a non-bool `enabled` or a non-positive/non-int `poll_interval` raises `ValueError`.
- Per-agent provider/model (`[agents.<name>]`) joins in 3a; repo paths when a stage needs them.

### 2e. Crash-resumability

**What:** if the process dies mid-ticket, it resumes cleanly.

**How:** Linear's status + stage label are the checkpoint; nothing else is persisted.
- `get_assigned_tickets` returns Todo and in-flight (In Progress / In Review / In Testing) tickets, unblocked, not on hold, and labelled `Anton`. The pipeline polls as the maintainer's own Linear user, so the label is the opt-in that keeps it off tickets worked by hand (and moved by Linear's GitHub automation). Verified live: `some` and `every` label conditions in one filter both apply. (Linear ignores a label condition inside an `or` filter, so the stage check is done in the core.)
- `pick_up_next_ticket` prefers an **interrupted run**: an in-flight ticket with a stage. In-flight tickets without a stage are human-owned and ignored. Logs `ticket_resumed`.
- Otherwise it takes the top Todo ticket, clears any stale stage label from an earlier run (e.g. a reopened ticket), and moves it to In Progress.
- `implement_ticket` starts at `ticket.stage` (or the first stage) and reruns it, so stages must be idempotent (re-running spec shouldn't duplicate work).
- A human releasing a halted ticket (removing `on-hold`) resumes it the same way.
- Resuming needs the ticket's scratch folder on this machine: a ticket with a stage but no folder (cloned elsewhere, or `.sdlc` deleted) halts before anything runs or is written. A person copies the folder over, or moves the ticket to Todo to start over.
- A ticket awaiting a reply (3b) is skipped until its newest comment is not the pipeline's; then `clear_awaiting_reply` and resume. Waiting tickets don't block lower-priority work.
- Limits: the loop-back count restarts at 0 on resume.

---

## Step 3 — One stage end-to-end: Spec (via Claude Code)

Prove the execution engine before building all stages.

### 3a. Agent runners: how the orchestrator invokes a model

**What:** run any agent (stage or gate) on the provider and model its config names: Claude Code on the subscription, or an API-key provider (Anthropic, OpenAI, Gemini, Grok).

**How:**
- **Config:** one block per agent in `config.toml`, validated at startup by `config.load()`:
  ```toml
  [agents.spec]
  provider = "claude-code"      # or "anthropic", "openai", "gemini", "xai"
  model = "claude-opus-5-5"
  max_turns = 30
  ```
  API keys stay in `.env` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY`); startup fails if a configured provider's key is missing.
- **Interface:** `AgentRunner.run(prompt, cwd, schema=None) -> AgentResult` (`output`: text or parsed JSON, `error`, `tokens_in`, `tokens_out`, `cost_usd`, `duration_ms`). Stages depend on the interface; `main.py` builds runners from config, like the tracker client.
- **`ClaudeCodeRunner`** (subscription, full agent: reads/edits files, runs commands), via `claude-agent-sdk` (bundles its own `claude.exe`):
  - `claude_agent_sdk.query(prompt, ClaudeAgentOptions(cwd, model, max_turns, permission_mode, output_format={"type": "json_schema", ...}))`, wrapped in `asyncio.run` because the orchestrator is sync. The SDK also gives `can_use_tool` (per-call permission checks in Python) for the code stage.
  - Failure: `is_error`, `subtype != "success"`, or a missing `structured_output` when a schema was given. After an error result the SDK raises `ResultError`; the runner keeps the result it already received.
  - Usage from `ResultMessage.usage` (input incl. cache tokens / output), `total_cost_usd`, `duration_ms`.
  - Auth guard: `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` / cloud-provider vars are blanked in `options.env` (headless, a key always beats the login; the SDK merges env, so blank, not remove), and at startup `claude auth status` must report `authMethod == "claude.ai"`.
  - Always set `permission_mode`: headless runs without one deny tool calls needing approval.
- **`LoopRunner`** (API keys: Anthropic, OpenAI, Gemini, Grok; full agent): our own agent loop in its own module, outside the orchestrator.
  - LiteLLM normalizes the four providers' tool calling, so one loop serves all of them (`anthropic/…`, `openai/…`, `gemini/…`, `xai/…`).
  - Loop: send messages + tools → execute each requested tool call → append results → repeat until the model answers without tool calls or `max_turns` is hit (→ error).
  - Tools: `read_file`, `edit_file` (exact-string replace), `list_files`, `grep`, `run_command`.
  - Safety: every path resolved and confined to `cwd`; `run_command` only runs allowlisted commands (from config), with a timeout; no network tools.
  - Long tool output (files, test logs) is truncated before it goes back to the model. History compaction waits until a real ticket needs it.
  - Schema: the final answer is validated against the schema; one repair turn on failure, then error.
  - Usage: tokens and cost summed across turns from LiteLLM's responses.
  - Provider quirks to test once against each real API: reasoning content passed back between turns (Anthropic thinking blocks, Gemini thought signatures), parallel tool calls, prompt caching.
- Both runners are full agents, so any stage can use any provider.
- **Built (part 1):** `config.AgentSettings` / `Settings.agents` (provider checked against `config.PROVIDER_KEYS`, key required in env), `src/agents/base_runner.py` (`AgentRunner`, `AgentResult`), `src/agents/claude_code.py` (`ClaudeCodeRunner` on the Agent SDK, `check_subscription_auth`, called by `main` when any agent uses `claude-code`). `permission_mode="dontAsk"`; `setting_sources=["project"]`, `strict_mcp_config`, `--disable-slash-commands` (~39k → ~26k input tokens, and the agent sees the target repo's settings, not the maintainer's); sessions are kept and `session_id` is logged in `agent_finished`. Live smoke run with a schema passed, also with a fake `ANTHROPIC_API_KEY` set (blanking works).
- **Built (part 2):** `src/agents/tools.py` (`Workspace`: the five tools, paths confined to the root, `run_command` without a shell, allowlist matched by prefix, 300s timeout; tool errors go back to the model as text), `src/agents/loop.py` (`LoopRunner`: LiteLLM with `num_retries=3`, assistant messages appended as is so reasoning survives, tool output over 20k chars keeps both ends, one schema repair turn, cost from `litellm.completion_cost` or 0 with a `cost_unknown` warning for unpriced models), `config.AgentSettings.allowed_commands` (API-key agents only; rejected for `claude-code`), `main.make_runner`.
- **Open:** the live check against each provider (needs its API key), tool permissions for `claude-code` agents (allowlist or `can_use_tool`, with the code stage), timeouts for a hung run, history compaction.
- Subscription terms: personal use of your own Claude Code login is fine; if the pipeline is offered to others, switch those agents to API keys.

### 3b. Spec stage: ticket → `spec.json`, asking when details are missing

**What:** turn the human-written ticket (`docs/ticket-template.md`) into `spec.json` (`validation/ticket-schema.json`). When details are missing, ask the human on the ticket and wait for their reply instead of guessing or bouncing.

**How:**
1. **Tracker: comments and asking.** `schema.Comment(body, by_pipeline)`; `Ticket.awaiting_reply` (Linear: `awaiting-reply` label, mapped in `_to_ticket`); client `get_comments(issue_id)`, `ask(issue_id, body)` (comment + `awaiting-reply`), `clear_awaiting_reply(issue_id)`. → verify: Linear client tests for the three methods; the `awaiting-reply` label exists in Linear. **Done.**
2. **Core: a stage can ask.** `StageResult.questions: list[str]`. The orchestrator posts them as one numbered comment via `client.ask`, logs `stage_waiting`, and stops; the ticket stays at its status and stage. `TicketContext.comments` carries the thread, fetched once per run. The type-label check moves from `implement_ticket` into the Spec stage. Remove `bounce_malformed` and `client.mark_malformed`: every gap is now a question. → verify: orchestrator test that questions post one comment and no later stage runs. **Done.**
3. **Poller: resume on reply.** An in-flight ticket with `awaiting_reply` is skipped unless its newest comment is not the pipeline's; then `clear_awaiting_reply` and resume at its stage (2e). → verify: tests that a ticket without a reply is skipped and one with a reply resumes. **Done.**
4. **Validator.** `validation/ticket_validator.py`: `validate(spec) -> list[str]` of errors against the schema. → verify: a valid sample passes; each missing required field is reported. **Done.**
5. **Spec stage.** If `spec.json` exists, reuse it (idempotent). If the ticket has no single type label, ask for one. Otherwise run the Spec agent (`config.agents.spec`) with the template, the schema, the description and the comment thread. It answers `{"spec": {...}}` or `{"questions": [...]}` and must ask rather than invent missing details. A Bug without `reproduction` is a question. A spec failing the validator gets one repair turn, then the stage fails (halt). Write `.sdlc/tickets/<id>/spec.json`. → verify: stage tests with a fake runner (spec written, questions returned, bug without reproduction asks). **Done:** `src/pipeline/stages/spec.py` (`SpecStage`), built from `config.agents.spec` by `main.make_stages`. The agent's answer schema is loose (`questions` + `spec` object) because providers' structured-output modes support different JSON Schema features; `ticket_validator` is the strict check. `spec.json` is the contract later stages read; the stage also renders it as `spec.md` (template sections), the artifact gates review and humans see. `spec.md` is written last, so it marks a finished spec. Live run: a complete ticket gave a valid spec; a vague one gave six specific questions.

### 3c. Capture usage

**What:** record tokens/cost/duration for this run (feeds Step 6).

**How:** every `AgentResult` carries tokens, cost and duration; the stage copies them to `StageResult` (and the provider/model into the `stage_finished` log). **Done:** `StageResult.cost_usd` / `agent_duration_ms` summed over a stage's agent runs; `stage_finished` logs them plus the stage's wall-clock `duration_ms`. Per-run provider/model/session are in each runner's `agent_finished` log.

### 3d. Test end-to-end

Feed a real templated ticket → confirm valid `spec.json` is produced and the state moved correctly. **Done:** on two `test:` tickets the pipeline asked questions, picked up threaded replies, asked follow-ups, then wrote a valid `spec.json` and halted at Design (`on-hold`, no stage built yet). It caught a wrong comment mutation (`issueCommentCreate` → `commentCreate`); all Linear operations now validate against the live schema. Shortcut: the pipeline shares its maintainer's Linear account, so its comments end with a `- Jarvis` footer to tell them from human replies; detect by author once it has its own account.

---

## Step 4 — Gate mechanism (both gates, independently toggleable)

### 4a. Gate interface

**What:** a uniform `Gate` with `check(ctx, artifact) -> GateResult` (approved / rejected / changes-requested + notes).

**How:** two implementations behind the same interface: `SeniorAgentGate`, `HumanGate`. The orchestrator runs whichever are enabled in config, in order (senior agent first, then human).

1. **Gated stages as data.** `routing.GATED = {Stage.DESIGN}`. **Done.**
2. **Interface.** `base_gate.Gate.check(ctx, stage, artifacts) -> GateResult(approved, notes, request, artifacts, usage)`. Two verdicts, not three: "rejected" would only mean halt, which `MAX_LOOP_BACKS` already does. `request` is a comment for a human; the ticket then waits like a stage's questions. **Done.**
3. **Orchestrator.** After a gated stage succeeds, `orchestrator.review` runs the enabled gates in order and logs `gate_verdict`. Changes requested: post the notes as a pipeline comment (stages read the thread, so the rerun sees them), delete the stage's artifacts and earlier gates' approval files, rerun the stage as a loop-back. → verify: orchestrator tests with fake gates. **Done.**
4. **Senior-agent gate** (4b): runs on `[agents.senior_agent]`, saves its approval to scratch so a resumed run does not review again. → verify: gate tests with a fake runner. **Done:** `src/pipeline/gates/senior_agent.py` (`SeniorAgentGate`), built by `main.make_gates` when enabled. The rubric checks acceptance criteria, scope, invented details and simplicity against `spec.json`. Changes without notes, or an agent failure, are a `GateResult.error`, which halts. Offline live run: a design adding unrequested PDF/email exports was rejected with actionable notes.
5. **Human gate** (4c): reuses `client.ask` + `awaiting-reply`; the newest reply decides: one starting with `approved` passes, any other makes all the replies change notes. → verify: gate tests on comment threads. **Done:** `src/pipeline/gates/human.py` (`HumanGate`), built by `main.make_gates` after the senior gate. The request comment starts with `Human review of the <stage> stage` and carries the artifacts. The verdict is the replies after the newest pipeline comment, if that is this gate's request; a newer pipeline comment (another gate's notes) means the artifacts changed, so it asks again. No approval file: the thread is the record.
6. **Live check:** gate Spec on a `test:` ticket from the script only; approve once, request changes once. **Done** (PUR-779): senior approved → human asked for a wording change → Spec reran with the note, senior re-reviewed and approved, human asked again → `approved` → past the gates, halted at Design (`on-hold`). Resumes reused `spec.json` and the senior approval, so no agent ran twice for the same artifact. Requests fence non-Markdown artifacts so Linear renders them.

New-service proposals forcing the human gate on (rule 2) needs a flag in the Design artifact: built in 5a.

### 4b. Senior-agent gate

**What:** a higher-capability Claude Code agent reviews the design proposal against the ticket contract and standards.

**How:** prompt it with the artifact + acceptance criteria + a review rubric; it returns a structured verdict. Rejection routes back to the producing stage with notes. When the change belongs to the spec or design instead (e.g. the author's answer to an Orientation question adds acceptance criteria), the gate sets `redo_design` and the ticket loops back to Design, which reruns with the notes in its thread (`GateResult.redo`). At Design no code is checked out, so the gate is told to judge against the ticket, its comments and the service docs, and leave code claims to Orientation.

### 4c. Human gate

**What:** a person approves/rejects in a channel they already use.

**How (polling-friendly):** post the proposal as a Linear comment via `client.ask` (sets `awaiting-reply`). The poller resumes the ticket on a reply (3b): a reply starting with `approved` passes, any other reply is change notes. No new label or webhook; the human gate is async and non-blocking.

### 4d. Toggle behavior

**What:** each gate independently on/off.

**How:** read `gates.senior_agent.enabled` / `gates.human.enabled`. A disabled gate is skipped entirely (auto-pass). Log which gates ran.

### 4e. Test

With both off → straight through. Each on individually → verify it blocks/passes correctly.

---

## Step 5 — Remaining stages (design, code, review, knowledge update, test)

Now that one stage + gates work, build the rest against the same interfaces.

### 5a. Design stage
**What:** produce a design proposal from the spec, **including routing (which repo) and a
decomposition decision (extend / new module / new service).** This is the stage gated by both gates.
**How:** Claude Code agent reads `spec.json` + `repo-map.yaml`, matches `in_scope`/`technical_notes`
against each service's `owns` to route, and proposes extend/new-module/new-service using the
criteria in `knowledgebase.md`. Emits `.sdlc/tickets/<id>/design.md` recording the routing +
decomposition decision. Then gates run.
**Force human gate on new service:** if `decision == new_service`, the router sets
`human.enabled = true` regardless of the global toggle. (Figma MCP plugs in here later.)

1. **Repo map.** `repo-map.yaml` (path in `config.toml` → `repo_map`) lists every service: `repo`, `responsibility`, `owns` required; `language`, `depends_on`, `api` optional. Plug and play: a person or an agent fills it in against `validation/repo-map-schema.json`, and `config.load` rejects an invalid map at startup with every error. Ships with example services. → verify: config tests for invalid maps. **Done.**
2. **Design contract.** `validation/design-schema.json`: `decision` (`extend` / `new_module` / `new_service`), `services`, `rationale`, `approach`, `interfaces`, `data_changes`, `alternatives` (`option`, `rejected_because`), `risks`, `self_review`, and `new_service` (`name`, `justification`) exactly when the decision is `new_service`. `validation/design_validator.py` also checks every service is in the repo map, except the proposed new one, which must be listed and not exist yet. Shared schema checking lives in `validation/contract.py`. → verify: validator tests. **Done.**
3. **Design stage.** Like Spec: reuse `design.md` if present; the agent gets `spec.md`, the repo map and the decomposition criteria (extend is the default), may ask questions, gets one repair run; writes `design.json` (contract) then `design.md` (rendered, the gated artifact). → verify: stage tests with a fake runner. **Done:** `src/pipeline/stages/design.py` (`DesignStage`), built from `config.agents.design` with the repo map by `main.make_stages`. Its agent loop (questions, usage, one repair run) is shared with Spec in `src/pipeline/stages/drafting.py`. Comments marked `[pipeline]` include gate review notes, which the agent must address. Before replying, the agent challenges its own draft (failure modes, simpler options, security, performance, operations), revises it, and records what it found in `self_review`, so the gates see a design that has already been critiqued once.
4. **Force the human gate.** `StageResult.needs_human` when the decision is `new_service`; `main` always builds the human gate with its `enabled` flag, and `orchestrator.review` runs a disabled human gate when the stage needs it. → verify: with the human gate off, a new-service design still waits for a human. **Done:** a disabled gate auto-passes and logs `gate_skipped`; a gate's `human` flag marks the one a stage can force. A reused `design.md` re-reads `design.json`, so a resumed new-service design still needs a human.
5. **Live check:** Design on PUR-779 (spec exists) → gates → halt at Orientation. Folded into the Step 5 live check below.

### 5b0. Orientation step (front of code stage)
**What:** establish current state and scope the change *before* writing code.
**How:** load target repo's `code-map.json` → targeted reads of the relevant files (Tier 2) →
produce a **change plan** artifact (`.sdlc/tickets/<id>/change-plan.md`): files/symbols to touch,
current behavior, intended change. The change plan is reviewable — a checkpoint for the
senior-agent gate to catch "wrong module" before a line changes. See `knowledgebase.md`.
**Done:** `src/pipeline/stages/orientation.py`. The agent runs read-only from the checkouts folder and answers `change-plan.json` (`validation/change-plan-schema.json`): per file the service, path, action (modify / create / delete), symbols, current behaviour and change, plus risks. The stage checks the plan against the checkouts (a file to modify or delete must exist, one to create must not), then renders `change-plan.md`. `routing.GATED` has the senior-agent gate review it, and the human gate when enabled. A plan that changes more than one service sets `needs_human`, so a human approves it even when the human gate is off.

**Checkouts (shared by 5b0–5e):** `repos_dir` in `config.toml` holds one clone per service (`src/repos.py`), on the ticket's Linear branch name (`branchName`; was `sdlc/<ticket-id>` until 2026-11-23). The first stage to need a service clones it, fetches, and creates the branch from the latest base branch (`Repos.base_branch`: the repo map's `base_branch`, else `origin/HEAD`; see Step 7), never from whatever the clone has checked out, which is another ticket's unmerged branch; `base.json` in scratch records each branch's starting commit so diffs cover the whole ticket. Agents run from the checkouts folder, one run for every service the design names. A design naming a service with no repo yet fails as `fatal` (halts) until a human creates it and adds it to the repo map. Agents only edit when the stage asks (`AgentRunner.run(edit=True)`: Claude Code gets Edit/Write, the loop gets `edit_file`); `allowed_commands` apply to Claude Code too, as `Bash` and `PowerShell` permission rules for the command with or without arguments.

### 5b. Code stage
**What:** implement against the approved design + change plan on a branch.
**How:** Claude Code agent works in the repo (using `code-map.json` to navigate, live reads for
ground truth), creates a feature branch `sdlc/<ticket-id>`, commits. Scope it strictly to
`in_scope`; the `out_of_scope` list goes in the prompt as guardrails.
**Done:** `src/pipeline/stages/code.py`. The agent edits with the spec, design and change plan, the out-of-scope guardrail, and the thread (review and test failures from loop-backs). The pipeline, not the agent, commits each service; changing nothing fails the stage.

### 5c. Review stage
**What:** open a PR and transition the ticket to `In Review`; run review (this is where the senior-agent + human review of *code* happens if you want gating here too).
**How:** push branch, open GitHub PR via API, post PR link to Linear. Approval merges the PR and moves on to Knowledge Update; changes requested → back to `In Progress` / code stage.
**Done (no PR yet; superseded by Step 7's pull-request stage):** `src/pipeline/stages/review.py`. A read-only reviewer agent gets each service's diff since `base.json` and approves or lists the changes needed; a rejection fails the stage, so `ON_FAILURE` loops back to Code. Pushing, the PR and merging belong to the GitHub integration (future scope); the work stays on the local `sdlc/<ticket-id>` branches.

### 5d. Knowledge Update stage (after review/merge)
**What:** keep the knowledge base fresh — a mandatory stage, not documentation goodwill.
**How:** agent diffs the merged PR and updates affected artifacts:
- `code-map.json` — auto-regenerated in CI (deterministic, not the agent's job; see 7e).
- `AGENTS.md`/`CLAUDE.md` — if architecture/conventions/modules changed.
- `repo-map.yaml` — if responsibilities/ownership/deps shifted or a new service was created.
- `docs/decisions/` — a decision-log entry capturing **why**.

Curated updates ship as a small, reviewable PR (a bad KB edit is worse than none).
**Hard gate:** the ticket cannot move `In Review` → `In Testing` until this KB-update PR is merged.
See `knowledgebase.md`.
**Done (no PR yet; superseded by Step 7: its commit rides in the ticket's pull request, so merging it is the hard gate):** `src/pipeline/stages/knowledge_update.py`. The agent edits each service's CLAUDE.md / AGENTS.md and adds a `docs/decisions/` entry; the pipeline commits them as their own commit, and `knowledge-update.md` shows that diff plus any proposed `repo-map.yaml` change (applied by a human; the map is outside the checkouts). The hard gate is `routing.ALWAYS_HUMAN`: a human approves it even when the human gate is disabled, and only then does Test (`In Testing`) start.

### 5e. Test stage
**What:** generate/run tests derived from acceptance criteria while the ticket is `In Testing`.
**How:** convert each Given/When/Then into a test; run the suite. Pass → `Done`; failures → back to `In Progress` / code stage.
**Done:** `src/pipeline/stages/test.py`. The agent writes acceptance tests per criterion; the pipeline commits them, then runs each service's `test_command` (repo map) itself, so a pass cannot be claimed without one. A failing suite fails the stage with its output, which loops back to Code; a service without `test_command` is `fatal`.

### 5f. Per-stage artifacts + idempotency
Each stage writes to `.sdlc/tickets/<id>/` so reruns and audits are clean.
Keep per-ticket scratch separate from the persistent KB — feed KB in, write updates back only at the end.
**Done:** each stage names its files in `BaseStage.outputs` and reuses them on a rerun. A loop-back (`orchestrator.loop_back`) posts the failure to the ticket, then deletes the outputs and gate approvals of every stage from the retried one to the failed one, so they all run again. `StageResult.fatal` halts instead of looping back. KB updates go to the services' repos, never scratch.

---

## Step 6 — Logging layer + dashboard

### 6a. Structured event log

**What:** every state transition, stage start/end, gate verdict, and token usage as structured records.

**How:** emit JSON-line events (`event`, `ticket_id`, `stage`, `tokens_in/out`, `duration`, `verdict`, `ts`) to a local file and/or SQLite. SQLite is worth it here — the dashboard can query it.
**Done:** `logs.configure()` also writes every event to `.sdlc/events.db` (`logs.SqliteHandler`, table `events`). `orchestrator.implement_ticket` binds the ticket ID, title and current stage, and `logs.ContextFilter` stamps them on every event, including each agent run's `agent_finished` (model, tokens, cost).

### 6b. What to capture
Per ticket + per stage: tokens in/out, wall-clock duration, model used, gate outcomes, retries, current state/stage, errors.
**Done:** `stage_finished`, `agent_finished`, `gate_verdict`, `gate_skipped`, `stage_loop_back`, `stage_waiting`, `pipeline_halted`, `ticket_transition`, `stage_started`.

### 6c. Dashboard

**What:** a view of live activity, token totals, per-ticket timeline.

**How:** simplest free path — a small local web app (Flask/FastAPI + a single HTML page, or Streamlit) reading the SQLite log. Show: active tickets and their stage, token/cost rollups per ticket and total, recent events, gate queue (what's awaiting human review).
**Done:** `uv run python -m src.dashboard` serves http://127.0.0.1:8765 (stdlib only, this machine only): today's totals, the human queue, each ticket's start, stage, status, cost and loop-backs (those active today, newest first; older ones behind "Show more"), and recent events, refreshed every 5s.

### 6d. Test
Run a ticket through and confirm the dashboard reflects each transition and token count.
**Done** (with the Step 5 live check): PUR-779 ran Spec → Design → Orientation → Code → Review → Knowledge Update → Test → `Done` on a toy `web-app` repo, with the human gate auto-approving in the test script only. Code committed the change, Review approved it, the senior gate sent the knowledge update back once and approved the redo, and the Test stage's acceptance tests passed (12 tests). The dashboard showed the ticket `done` with its stage, tokens and cost, and an empty human queue. The run found and fixed two runner bugs: `dontAsk` denies even reading unless Read/Glob/Grep are allowed, and a Windows short path (`USERNA~1`) makes Claude Code deny every edit, so cwd is resolved.

---

## Step 7 — GitHub Actions deploy stage

**Base branch per service (decided 2026-12-01, after PUR-886 and PUR-889 planned on ps-platform-backend's `main` while its work merges into `dev`).** `base_branch` in `repo-map.yaml` (optional, maintainer-owned like `repo` and the commands, so Knowledge Update cannot change it) names the branch a service's tickets start from and its pull requests target; without it, the GitHub default branch. `Repos.base_branch` resolves it; `checkout` branches from `origin/<base>`, `base_file` and `feature_titles` read it, `github.open_pull_request` passes `--base`, and `Repos.push` refuses both the base and the default branch. Changing the GitHub default branch instead was rejected: it changes every person's pull requests too. ps-platform-backend uses `dev` until it is in production. → verify: `tests/test_repos.py` (`on_dev`), `tests/test_github.py`, `tests/test_pull_request_stages.py`. **Done.**

**Linear branches and automation (decided 2026-11-23, after the PUR-695 run; spec `docs/superpowers/specs/2026-11-23-pipeline-noise-design.md`; supersedes the identifier stripping below).** Each ticket works on its Linear `branchName` (fixed in scratch `branch.txt`). The pull request title is `<identifier>: <title>` so Linear links it, and Linear's team automation moves the ticket forward (PR opened: In Review, merged: In Testing); the pipeline verifies before moving, skips a move Linear already made (`fsm.change_status` no-op, `routing.ALSO_RUNS_IN`) and alone moves a ticket back. Before each push the pull-request stage squashes the service's unpushed commits into one (`Repos.squash`; never a force-push), so a PR gets one commit when it opens and one per rework round; Code and Knowledge Update commit with messages from their summaries. `merge` waits quietly (`StageResult.waiting`, checked every poll by `Poller.poll_once`, so it never blocks other tickets) and no longer asks for a `merged` reply: change requests come from GitHub only. A review with line comments, or `CHANGES_REQUESTED`, becomes a scratch note for Code and the rework runs Code → Review → Knowledge Update → pull-request with the ticket still In Review, then the PR gets one `addressed in <sha>` comment; summary-only reviews and ticket comments get one reply from the Reviewer agent. `Repos.push` and `github.open_pull_request` refuse `main`, `master`, `dev`, `develop` and the default branch (since 2026-12-01 `Repos.push` also refuses the base branch). The Linear thread holds only review requests, questions, one reply per person's comment and one-line halts; gate notes and loop-back reasons are scratch notes. The original 2026-11-22 decision follows.

**Built as pull requests, never deploys (decided 2026-11-22, after PUR-695 reached In Testing with no PR).** After Knowledge Update passes its gates, `pull-request` (`src/pipeline/stages/pull_request.py`, In Progress) pushes `sdlc/<ticket-id>` of every service whose branch moved past its `base.json` commit (`Repos.push`, an explicit `<branch>:refs/heads/<branch>` refspec) and opens one pull request each (`github.open_pull_request`, which refuses any branch outside `sdlc/`), or reuses the branch's open one so a rework's commits land on it. Title: the ticket title with Linear identifiers stripped; body: Code's summary, the review and the Linear document links, never the identifier or ticket URL, so Linear's GitHub automation cannot move the ticket. `merge` (`src/pipeline/stages/merge.py`) then runs **In Review**: a service is merged when a merged pull request's head (fetched as `pull/<n>/head`, so a deleted branch still counts) holds its branch's current commit (squash merges and a reviewer's commits on GitHub, e.g. "Update branch", count; commits after a merge need a new one); until all are, it asks on the ticket and waits like any question. Moving the ticket back to In Progress with a comment sends it to Code (`routing.REWORK`). The pipeline has no merge function, never runs `gh workflow run`, never pushes to `main`/`dev` and never deploys; GitHub running a repo's own `pull_request` checks when a pull request opens is accepted (ps-platform-backend and sera run lint and tests; their deploy jobs need a push to `dev`). Merging deploys through each service's own workflow, so 7a–7c are dropped, and 7e is replaced by `src/retrieval.py`. → verify: `tests/test_pull_request_stages.py`, github, repos, routing and orchestrator tests. **Done.**

**Done early — PR review on request:** `src/pr_review.py` + `src/github.py`. Each poll, `gh search prs --review-requested=@me --draft=false` lists open, non-draft pull requests awaiting the maintainer's review (the `gh` login). For each, a triage agent (`[agents.pr_review] roles.triage`, Haiku) first skips automated and obviously correct ones; the rest are reviewed by the review panel (Step 8 item 8, without the spec reviewer) in a clone under `repos_dir/.reviews`, detached at the head the poll listed (`pr.head`), with that head's diff from GitHub's compare API, with the Linear ticket named in the title or branch, its parent ticket, its own and its project's documents (`get_background`, where the designs live), and the GitHub conversation as context. The result follows `validation/review-schema.json`, and the pipeline posts it rendered in the review format as a comment-only review pinned to that head (reviews API, `commit_id`, `event: COMMENT`), which never approves or blocks and answers the request; a push during the review no longer moves the review onto code it never read (2026-12-19, improvements row 24). A head an agent failed on, or triage skipped, is not looked at again until a new commit. The reviewer runs in its own thread with its own Linear client: a gql client serves one request at a time, and sharing the poller's failed both threads' calls (2026-12-19, improvements row 25). → verify: `test_pr_review.py`, `test_github.py`.

### 7a. Trigger
**What:** deploy when a PR merges.
**How:** a GitHub Actions workflow on `push` to main / PR merge.

### 7b. Pipeline
**What:** build → test → deploy steps.
**How:** standard Actions YAML; run the test suite as a gate, then your deploy step (target TBD — depends on where the app runs).

### 7c. Close the loop back to Linear
**What:** report deploy results to the ticket while it is `In Testing`; a failed deploy routes back to `In Progress`.
**How:** a final Actions step calls your Linear client (reuse Step 1) with a deploy-bot key, or the orchestrator's poll detects the result and transitions.

### 7d. Secrets
Store `LINEAR_API_KEY`, GitHub token, deploy creds as GitHub Actions secrets — never in the repo.

### 7e. code-map regeneration (CI)
**What:** keep each repo's `code-map.json` always fresh.
**How:** a workflow step on merge to main runs the static-analysis generator (AST/tree-sitter)
and commits the updated `code-map.json`. Deterministic, seconds to run, no tokens. This is what
makes the map "never more stale than the last merge." See `knowledgebase.md` Tier 1.

---

## Step 8 — Ideas taken from yasir323/ai-sdlc

A comparison with that platform listed what it does better. Taken regardless of design
rules 3 and 6; an item that breaks one updates the rule when it is built.

**Done:**
1. **A real high-level design.** `design.json` adds interfaces, data changes, alternatives and risks. → verify: validator and render tests. **Done.**
2. **Design self-critique.** The agent challenges and revises its own draft before the gates, recorded in `self_review`. → verify: the prompt asks for it; the field is required. **Done.**
3. **A human gate on the change plan.** Orientation is in `GATED` for both gates; a plan across services forces the human gate. → verify: stage and orchestrator tests. **Done.**

4. **Billing / model tiers.** Orientation rates the change's `complexity` (low / medium / high) in `change-plan.json`; Code runs on `agents.code.tiers[complexity]`, else its `model`. `code.complexity` raises a low rating on more than 3 files or more than one service to medium. Strong models stay on every other agent and gate. A Code rerun after review or tests sent the ticket back (the branch already has commits past its base) always runs on `model`, so a failed cheap run is retried on the strong one. Each choice logs `model_tier_selected` (rated and used complexity, and whether it was a retry). → verify: config, policy and Code stage tests. **Done.**
5. **Knowledge write-back.** Knowledge Update writes the ticket's spec, design and change plan to `docs/features/<ticket-id>.md` in each service and commits it with the knowledge-base edits, so the human approving the update sees it. Orientation reads earlier tickets' documents there. → verify: Knowledge Update tests. **Done** for the document; refreshing `code-map.json` after merge waits for Step 7e.

**On a separate branch, merged if needed:**
6. **Concurrency.** Run several tickets at once, each in its own checkout (git worktree) so branches never collide.

**Done with Step 9:**
7. **Findings into retries.** Code reads the `[pipeline]` comments carrying the review findings and test failures that sent it back. **Done.**
8. **Structured review findings, from a review panel.** `src/findings.py`: severity, verification, file:line, problem and fix; only verified Critical/High block. `findings.Panel` is shared by the Review stage and the PR reviewer and follows Claude Code's `/code-review`. The pipeline lists the CLAUDE.md/AGENTS.md files in each changed file's folder and the folders above it, in Python rather than with an agent. Independent reviewers then run in parallel (threads that carry `logs.bind`), each with one focus and the same high-signal bar (certain, introduced by the change, no nitpicks, style or linter issues): two CLAUDE.md-compliance reviewers quoting the rule, bugs from the diff alone, problems in the introduced code (security, PII, logic, broken callers, removed guards), and performance and tests; each checked finding logs its reviewer's name; the Review stage adds a spec reviewer for acceptance criteria and scope. Findings on the same file:line are merged, keeping the most severe; then, when more than one is left, one agent (`roles.dedupe`, Haiku) groups the findings that name the same problem on other lines or files, and only the most severe of each group is checked (2026-12-19, improvements row 22: one problem was posted twice, and raised four times in one round). A fresh agent then checks each finding, and only those it confirms are kept, marked verified; the rest are dropped, so a finding no longer stays as a plausible note. Models: `[agents.review|pr_review] roles` puts the convention reviewers and their checks on Sonnet, and PR triage and the duplicate grouping on Haiku; everything else runs on `model` (Opus). The Review stage no longer drafts: it asks no questions, answers no comments (a later drafting stage does), and starts fresh each round, reading the earlier findings in the pipeline notes. A PR re-review reports open findings again and no longer lists which earlier ones were fixed. **Done.**
9. **Acceptance-criteria check.** The Developer writes a test per criterion and lists each criterion with its tests; the Reviewer flags any criterion not met. **Done** in the prompts; there is no separate coverage check.

**Backlog:**
10. **Resume the agent's session** on a change request instead of starting over. `drafting.draft` keeps each artifact's latest Claude Code session in the scratch folder's `sessions.json` (session ID, how many comments it had seen, the description it was given). Every rerun of that stage (gate notes, a human's change request or answers, review findings or test failures looping back to Code, a rerun after a crash) resumes it, sent only what is new: later comments, the description if it changed, and the stage's `update` (Review used to; since item 8's panel it starts fresh each round). The contract-repair run resumes with only the errors. A session that is gone (`base_runner.SessionNotFoundError`, e.g. cleaned up after 30 days) starts a fresh run from the full prompt. Only runners that `resumes` do this (Claude Code); LiteLLM agents always get the full prompt. Gates do not resume: each review stays independent. Within Claude Code's one-hour cache a resume is cheap; after a long human wait the session is re-cached, about what a fresh run spends re-reading the code. → verify: drafting, runner and review tests; a live check resumed a real session through `draft`. **Done.**
11. **Timeouts and stuck-agent detection.** Every agent run stops after `[agents.<name>] timeout_minutes` (default 60; `base_runner.TIMEOUT_MINUTES`) with `error="timed_out: ..."`, which takes the usual failure path (Code loops back, other stages halt). Claude Code is stopped through an anyio cancel scope so the SDK terminates its process; the LiteLLM loop stops at the deadline. git and gh calls time out after 10 minutes and raise. Human waits are not chased on Linear (the poller comments as the maintainer, so Linear would not notify them, and a newer pipeline comment resets the human gate); instead the dashboard shows when each wait began, marks it overdue after 24 hours, and warns when no event has been logged for the agent timeout plus 30 minutes (the poller stopped or hung). → verify: runner, config, main, repos, github and dashboard tests. **Done.**
12. **Eval harness.** `uv run python -m evals [prefix]` runs each case in `evals/cases.py`: one stage (or the senior gate on a stage's artifacts) on the agents in `config.toml`, against fresh git copies of two toy services (`evals/toy/`: web-app, orders-service), with the scratch folder seeded from `evals/fixtures/` as earlier stages would have left it. No tracker: stages and gates only read the `TicketContext`. Every case is the same feature ("Showing N orders"), graded by code, never by a model: Design routes the clear ticket to web-app alone and asks about a vague one; Orientation plans `pages/orders.py` and leaves orders-service alone; Code passes held-out tests it never saw (including paging); Review blocks a planted paging bug that passes its own tests, and passes the clean change; the senior gate approves the sound design and rejects one with invented scope. Each run prints pass/fail and cost, marks cases that passed last time as REGRESSED, and keeps a record in `.sdlc/evals/`. Real agent runs are billed, so run it after changing a prompt, model or contract, not on every commit; `tests/test_evals.py` checks the harness and fixtures with fake agents. → verify: `tests/test_evals.py`. **Done**; the first live run passed 8/8 for $0.88 at API prices, after the sound-design fixture was fixed (the senior gate rightly rejected a spec detail the ticket never stated).
13. **Code retrieval.** `src/retrieval.py`, before Orientation and Code: each service the design names is indexed (every file git lists, tracked or untracked-not-ignored; skipped if binary or over 500 KB) into chunks, tree-sitter definitions where `tree-sitter-language-pack` has a grammar (found generically: node types like `*_definition` / `*_declaration` with a `name` field), plus windows of up to 60 of the lines outside them (all of a file without a grammar), so it works for every language and code outside a definition (a TSX `const` component, a module-level table) is still found. Chunks are ranked by BM25+ (Okapi zeroes words found in half the chunks) over identifiers split into words. Each service's index is `.sdlc/index/<service>.json`, refreshed for files whose content hash changed, so a fresh clone or worktree reuses it; refreshes hold a lock and write the file atomically. `[retrieval] enabled` (on by default) is the feature flag. An A/B on three real tickets (21 Nov 2026) found it never hurt accuracy and helped on the largest change. Embeddings showed no gain over BM25, cost an hour-long first build per service, and live on branch `feat/code-retrieval-embeddings`. The best `top_k` chunks across services (interleaved by rank) go into the prompt as "Code that may be relevant". Design rule 3 is rewritten accordingly. → verify: `tests/test_retrieval.py`, stage and config tests. **Done.**
14. **Ticket detail page and pipeline board** on the dashboard with live updates. The board (`/pipeline`, `dashboard.pipeline`) has one column per stage, then In Testing (and an `other` column only while an old ticket sits in a retired stage): each ticket as a card linking to its page, and per stage its average run time (the stage itself, from `stage_finished`, not gates or human waits), how often it sent work back, and how often its gates asked for changes (waiting requests and gate errors are not verdicts). Each ticket's title on the dashboard links to `/ticket/<id>`, which refreshes every 5 seconds: its status and totals, cost per stage (agent runs, tokens, cost, agent seconds, gates included in the stage they reviewed), the stage documents from its scratch folder (`*.md`, in the order written, collapsible), and every event newest first with its fields as details. Pull request reviews get the same page. Only ids in the event log are served, and documents only from a folder directly under `.sdlc/tickets`. → verify: dashboard tests, including the routes on a live server. **Done.**
15. **Docker deployment** for the poller and dashboard. One image (`Dockerfile`: Python 3.13 and uv, git, gh from GitHub's apt repository, a non-root user), run by `compose.yaml` as two services:
    - **poller:** `python -m src.main`.
    - **dashboard:** binds `0.0.0.0` inside the container through `DASHBOARD_HOST`, published only on the host's `127.0.0.1:8765`.

    Volumes keep `.sdlc` (event log, scratch, clones) and `~/.claude` (sessions, for resuming). `config.toml` and `repo-map.yaml` are mounted from the host, the repo map writable for Knowledge Update.

    Credentials come only from `.env`, which `.dockerignore` keeps out of the image:
    - **Claude Code:** a `claude setup-token` subscription token (`CLAUDE_CODE_OAUTH_TOKEN`). `check_subscription_auth` now accepts its `oauth_token` method alongside `claude.ai`, still never an API key (rule 8).
    - **GitHub:** `GH_TOKEN`, used by gh and, through gh's git credential helper, by git; `git@github.com:` URLs are rewritten to HTTPS.
    - **Commit identity:** the `GIT_*` variables.

    The check now runs the SDK's bundled Claude Code binary, the one the agents use; the image has no other. A service's `test_command` needing another toolchain needs it added to the image. → verify: the image builds; inside it, the poller refuses to start without a token; the compose dashboard serves on 127.0.0.1 only. **Done**; an agent run inside the container waits for a `claude setup-token` token.
16. **Audit hashes** of each prompt and response. Every agent run's `agent_finished` event carries `prompt_sha256` (what was sent: with a resumed session, the follow-up message; in the LiteLLM loop, the task plus its schema instructions) and `output_sha256` (the answer; JSON with sorted keys, so equal answers hash equally), from `base_runner.digest`. The text itself is never logged. The event log only appends, and with the Claude Code `session_id` already in the event, a saved transcript can be checked against what the agent was really given; equal prompt hashes with different output hashes show where a model answered the same input differently. → verify: base runner, Claude Code and loop runner tests. **Done.**

---

## Step 9 — Three roles: Architect, Developer, Reviewer

Replaces the seven single-purpose agents of Step 5 (fewer runs, ~30k tokens each just to start) with three roles over five stages. Where Step 5 differs, this wins.

| Stage (Linear label) | Role | What runs | Model | Gates | Status |
|---|---|---|---|---|---|
| `design` | Architect | Spec + design in one run. Each service's CLAUDE.md / AGENTS.md from its base branch is copied to `service-docs/<service>/` in scratch for the Architect to read for the candidate services (not pasted into the prompt: a dozen services' docs were ~50k tokens); the prompt keeps the repo map and each service's `docs/features` titles. Asks on every gap. | Opus | Senior + human; bugs senior only (`routing.NO_HUMAN`), unless a new service | In Progress |
| `orientation` | Architect | The pipeline runs each suite once as `baseline.json`; then the plan with its complexity. | Opus | Senior + human; a plan across services always needs a human | In Progress |
| `code` | Developer | Acceptance tests first, then code; may run each service's `test_command` / `lint_command`. The pipeline commits, reruns the suites and `lint_command`, fails only on failures the baseline did not have, compared per failing test or package (reruns Code with the output), and lists files outside the plan in `code.md`. | Sonnet; Opus on high or a rerun | — | In Progress |
| `review` | Reviewer | Findings from the review panel (`findings.Panel`, `validation/review-schema.json`); the pipeline sends verified Critical/High back to Code and keeps the rest in `review.md`. | Opus; Sonnet for conventions | — | In Progress (Step 7) |
| `knowledge-update` | Architect | KB edits, decision record, `docs/features/<id>.md` (spec, design, plan, review) in each service the ticket changed (a commit since its base other than Knowledge Update's own), so an unchanged service gets no docs-only pull request, structured `repo-map.yaml` edits checked against its schema. `finish` applies them once every gate passed, keeping the file's header. | Sonnet | Senior + human (always) | In Progress (Step 7) |
| `pull-request`, `merge` | pipeline, then a person | Step 7: push and open the pull requests, then wait In Review until a person merged them all. | — | — | In Progress, then In Review |
| end | — | `routing.FINAL_STATUS`: In Testing. A person tests and moves it to Done. The poller resumes only tickets in a status a stage runs in (In Progress, In Review), so the stage label a finished ticket keeps never sends it round again. A tester who finds a bug moves it back to In Progress with a comment: a ticket In Progress at an In Review stage is one a person sent back, so the orchestrator loops it back to `routing.REWORK` (Code), which writes a test reproducing their report and fixes it; Review and Knowledge Update then run again. | — | — | In Testing |

The Reviewer is also the senior gate (sees the ticket's description and thread; reads the checkouts for the plan and the knowledge update; checks the complexity rating) and the PR reviewer (`github_org` only). Every Linear comment and PR review starts `Anton: ` (`linear.PIPELINE_PREFIX`); old `- Jarvis` comments are still read as the pipeline's. Old `spec` / `test` stage labels halt with "no implementation" if a ticket still carries one. → verify: routing, orchestrator, stage, gate, config and main tests. **Done.**

**Design docs as Linear Documents.** After each Architect stage succeeds, and before its gates run, `orchestrator.publish` puts its Markdown on the ticket as one Linear Document per stage (`routing.PUBLISHED`: "Design" with spec + design, "Change plan", "Knowledge update"), titled `<ticket title>: <name>`, through `IssueTrackerClient.publish_document` (Linear: `documentCreate` with `issueId`, then `documentUpdate`). The document's ID, URL and content hash are kept in the scratch folder's `documents.json`, so a rerun updates the same document and unchanged content is not republished. The human gate's request links the document (`Human review of the design stage: [Design](url)`) instead of pasting it, and still waits for an "approved" reply; stages without a document are still pasted. → verify: orchestrator, human gate and Linear client tests. **Done**; create, update in place and skip-when-unchanged were checked against Linear on a test ticket.

## Step 10 — Code style: classes, complexity, thin entry point

Overrides earlier steps' module and function names where they differ.

- **Classes own their helpers.** A helper only one class uses is its private method; never `@staticmethod` (Google 2.17). Module functions stay only for stateless helpers several classes or modules share (`checkouts.failures` / `regressions` / `report`, `design.render`, `orientation.render`, `spec.render`, `retrieval.tokens` / `chunks`, `claude_code.check_subscription_auth`). Stateless function modules (`github`, `config`, `logs`, `dashboard`, `findings`, `spec`) stay as they are.
- **`orchestrator.Orchestrator(client, stages, gates, scratch_root)`** replaces the `orchestrator` functions: `implement(ticket)`, `halt`, `publish`; asking, gating, loop-backs and finishing are private methods.
- **`poller.Poller(client, pipeline, interval, reviewer)`** holds the poll loop, ticket pick-up and the PR-review thread; **`wiring.py`** holds `make_runner` / `make_stages` / `make_gates` / `make_reviewer`; **`main.py`** only builds the Linear client and starts the poller.
- **`drafting.Drafter(runner, ctx, cwd, edit).draft(prompt, field, validate, update)`** replaces `drafting.draft`; `drafting.thread` stays a shared function.
- **`checkouts.CheckoutStage(runner, clones)`** is the base of Orientation, Code, Review and Knowledge Update: `prepare`, `baseline`, and private `_documents`, `_service_docs`, `_run_suites`, `_failed`.
- **Checks:** ruff selects `C90` (max complexity 10) and `PL`; tests ignore `PLR2004`.

→ verify: `uv run ruff check .` passes with `C90` and `PL`; `grep -rn @staticmethod src` finds nothing; `main.py` has only `main()`; the full test suite passes.

## Step 11 — Root cause analysis for bugs and production issues

Built 2026-11-22 (plan: `docs/superpowers/plans/2026-11-22-complete-pipeline.md`). Where earlier steps differ for bugs, this wins.

**Why a stage, not an Orientation prompt line:** Orientation only reads code. A root cause needs evidence: the bug reproduced by a failing test, the data or trace checked against the code, the commit that introduced it. PUR-695 showed the cost of lacking it: the agents could not check dev data and kept asking the author to run SQL.

**Bugs run `design → rca → orientation → …`** (`routing.ONLY_FOR`: RCA runs only for `Bug`; `next_stage(current, ticket_type)` skips it otherwise). Design still writes the spec and names every service that may hold the cause, since the checkouts and the acceptance tests need them; for a bug it chooses no fix ("Root cause analysis decides the fix"). This replaces the first draft, where RCA replaced Design.

**Evidence sources:** the ticket (steps, pasted traces, when it started), the code and its git history, the services' test, lint and dev commands, and **read-only queries on dev databases** (no prod for now). Each `[databases.<name>]` in `config.toml` names the `.env` variable holding its URL and says what it holds; only the RCA agent may list the ones it queries (`[agents.rca] databases = [...]`; `config.DATABASE_AGENTS`). At startup every configured URL is read and then removed from the process environment, so agents, their shell commands and the test suites never inherit it. Two layers keep it read-only: the maintainer's read-only role (`ALTER ROLE ... SET default_transaction_read_only = on`, checked at startup by `ReadOnlyDatabase.check`, which stops the poller otherwise) and `src/databases.py`, which runs one SELECT/WITH/EXPLAIN/SHOW/TABLE/VALUES statement per call in a read-only transaction with a 10 s connect timeout, a 30 s statement timeout and 200 rows, closing the connection on every path. URLs never reach a prompt, log, error or scratch file; each query logs `db_query` (database, SQL hash, rows, duration), never its rows. Claude Code agents get it as the in-process MCP tool `mcp__db__query`, LiteLLM agents as `query_db`.

**The RCA stage** (`src/pipeline/stages/rca.py`, Architect, a `CheckoutStage`, `edit=True`): baseline first; the agent writes a test reproducing the bug, and the pipeline commits it as `Reproduce: <title>` (Code ignores that commit when deciding whether it is a retry). It answers `rca.json` (`validation/rca-schema.json`: symptom, reproduced, reproduction, root cause service/file/symbols/explanation, evidence by kind, introducing commit, blast radius, `fix_type` code or data_or_ops, fix direction, services to change, confidence verified or plausible), rendered to `rca.md` and published as "Root cause". The stage enforces:
- a claimed reproduction must fail a test the baseline did not, else the ticket halts;
- `data_or_ops` halts with the fix direction (no code change fixes it);
- a cause in a service the design did not name loops back to Design (`ON_FAILURE`); any other RCA failure (agent error, broken contract) halts, so it never reruns an approved design;
- `plausible` forces the human gate; without evidence the agent asks, never guesses;
- on a halt the analysis goes in the halt comment and no `rca.md` is kept, so releasing the ticket reruns RCA instead of continuing.

**Downstream:** Orientation, Code, Review and Knowledge Update read `rca.md`; Code must make the reproduction test pass; Knowledge Update adds "Root cause" to `docs/features/<id>.md`. `GATED` senior + human (the senior gate reads the checkouts); model `[agents.rca]` on Opus.

→ verify: `tests/test_rca_stage.py`, `tests/test_databases.py`, routing, config, wiring, runner and loop tests; eval case `rca/finds-the-planted-bug`. **Done**; the live check waits for read-only dev credentials.

## Step 12 — What PUR-695 exposed

PUR-695 (22 Nov 2026) reached In Testing with Go code nobody compiled, an unanswered question and no pull request. Fixed:
1. **A check that cannot run never passes.** Docker was down, so the baseline and the post-Code run both failed naming no failure, and `checkouts.regressions` excused them. Now a failing check that names no failure always regresses, and `baseline` halts the ticket ("<check> failed naming no failure before any change") without recording it, so a retry after fixing the environment runs it again. `checkouts.failures` also reads tsc's `file(line,col): error`, `npm ERR!` and ruff format's `Would reformat:`, so those services' existing failures are compared, not mistaken for a check that cannot run.
2. **The Developer may run focused checks.** It was denied `gofmt`, `go vet` and `go test` because only the full `test_command`/`lint_command` strings were allowed. The repo map's maintainer-owned `dev_commands` (e.g. `go test`, `gofmt`) widen that for the Developer and RCA; Knowledge Update may not edit them. Claude Code under `dontAsk` denies every `cd <service> && ...` (probed live; `git -C` too unless spelled out), and test commands like `docker run -v .:/src ...` must run from the service's folder, so the Developer and RCA run them through the pipeline's **run tool** (`tools.ServiceShell`; Claude Code's in-process `mcp__repo__run`, LiteLLM's `run_in_service`): only that service's test, lint and dev commands plus the agent's own `allowed_commands` (e.g. RCA's `git log`), from its folder, with added arguments refused if they hold shell operators. Both prompts list the exact commands per service ("Commands you may run"). Without this the live RCA eval wrote the right test but never ran it; with it the eval passes.
3. **Questions get answers in the thread.** A question in a human gate's reply was answered inside the change plan and leaked into `docs/features/`. The drafter asks for answers in `reply`; the orchestrator posts them as a comment before the gates run again.
4. **No In Testing without merged pull requests:** Step 7.

→ verify: code-stage, wiring, config, drafting and orchestrator tests. **Done.**

## Step 13 — LSP code intelligence for Claude Code agents

Decided 2026-11-27. Adds to rule 3 (retrieval) and Step 3a; skills stay off.

**Why:** grep and BM25 find text. A language server resolves it: definitions, references, implementations, call hierarchy, and diagnostics after each edit. That is more exact for Orientation's plan, RCA's blast radius, Code's edits and Review's checks, and it surfaces errors like PUR-695's uncompiled Go during the run, before the pipeline's checks. Accuracy first, so it is worth the image size.

**Why not skills or marketplace plugins:** the agents load nothing from the machine: `setting_sources` excludes the user's `~/.claude`, and `--disable-slash-commands` turns off every skill. That keeps runs the same on any host, and it stays. Skills like TDD would repeat what the prompts and the pipeline's checks already enforce, and the agent decides on its own whether to load one, so runs would vary. The language servers come from a plugin in this repo, not a marketplace, so the deployed image has exactly what the code expects.

**What:**
1. **Plugin, in the repo:** `src/agents/lsp/.claude-plugin/plugin.json` (not under `.claude/`, which `.dockerignore` excludes), its only component `lspServers`:
   ```json
   {
     "name": "sdlc-lsp",
     "lspServers": {
       "pyright": {"command": "pyright-langserver", "args": ["--stdio"],
                   "extensionToLanguage": {".py": "python"}},
       "gopls": {"command": "gopls", "extensionToLanguage": {".go": "go"},
                 "env": {"GOTOOLCHAIN": "local"}},
       "typescript": {"command": "typescript-language-server", "args": ["--stdio"],
                      "extensionToLanguage": {".ts": "typescript", ".tsx": "typescriptreact"}}
     }
   }
   ```
   `GOTOOLCHAIN=local`: a `go.mod` toolchain line must not make gopls download a Go toolchain.
2. **Runner (`ClaudeCodeRunner.run`):** when `repo_settings` is on, pass `plugins=[{"type": "local", "path": str(<plugin dir>.resolve())}]` and add `"LSP"` to the allowed tools. When `repo_settings` is off (PR review of untrusted code), neither: a language server runs the repo's build tooling (`go list`). `setting_sources`, `strict_mcp_config` and `--disable-slash-commands` stay as they are.
3. **Startup check:** when any agent uses `claude-code`, every repo-map `language` in `LANGUAGE_SERVERS = {"python": "pyright-langserver", "go": "gopls", "typescript": "typescript-language-server"}` must have its binary on PATH (`shutil.which`), and gopls also needs `go`. Otherwise raise `RuntimeError` naming the language and binary, so a host without them fails at startup instead of running agents that see less.
4. **Prompts (Orientation, RCA, Code, Review):** one line: "LSP diagnostics are hints (pyright may not see a service's virtualenv); the service's test and lint commands decide."
5. **Image:** install pinned versions of Node, `pyright`, `typescript-language-server` + `typescript` (npm), Go and `gopls` (`go install golang.org/x/tools/gopls@<version>`), all on the `sdlc` user's PATH.

**As built (2026-11-28, Step 15 phase e):** the probe answered the open question: a plugin passed through `plugins` loads with `setting_sources=["project"]` and `--disable-slash-commands` (no skills or commands come with it), and `LSP` `findReferences` works through pyright on Windows. It also found that the host can add plugins: the Orca terminal sets `CLAUDE_CODE_PLUGIN_DIRS`, so every agent started under it loaded Orca's plugin. The runner now blanks that variable, as it blanks the API-key ones; only `sdlc-lsp` and Claude Code's built-in plugins load. Item 4's line is the runner's system prompt when LSP is on (without one the SDK sends Claude Code an empty system prompt), so no stage prompt changed and the PR reviewer, without LSP, never sees it. Item 3 is `claude_code.check_language_servers`, called by `main`; it reads the servers from `plugin.json` rather than a second table.

**Open, checked by the first verify:** the docs do not say whether `--disable-slash-commands` or `setting_sources=[]` stop a plugin passed through `plugins`. If either does, stop and record what was found here before changing either option.

→ verify, in order:
1. A live probe: a `ClaudeCodeRunner` on `evals/toy/orders-service` with the plugin; the SDK's `system`/`init` message lists the `LSP` tool and the `sdlc-lsp` plugin, and no other plugins or skills; asked for a function's references, the agent calls `LSP`.
2. Runner tests: the options carry the plugin and `"LSP"` with `repo_settings` on, and neither with it off.
3. A startup test: a repo map with a `go` service and no `gopls` on PATH raises, naming both.
4. `docker compose build`, then `docker compose run --rm poller sh -c "pyright --version; gopls version; typescript-language-server --version"` prints three versions.
5. The eval cases still pass.

## Step 14 — Cleanup pass after Code

Decided 2026-11-27. Adds to Step 9's `code` row.

**Why:** the Developer writes until the tests pass; nothing then removes what a person would not have written (comments restating the code, defensive checks a trusted path never needs, casts around types, a new helper duplicating an existing one, one-use abstractions). Review keeps those as Low findings in `review.md` and never sends them back. A fresh agent that sees only the plan, the diff and the rules catches more than the author does in its own session.

**Why a prompt, not the `/simplify` skill:** `/simplify` reviews one git repo's changes, but Code's working folder holds several service checkouts and is not a repo itself, and which diff it reads (uncommitted or against a branch) is not documented. It also starts subagents, which need the `Agent` tool under `dontAsk` (unproven). The same rules in our own prompt are measured by the evals. Skills stay off (Step 15's Not adopted).

**What:**
1. **Config:** `[agents.simplify]` (Developer role; Opus, since judging what is unnecessary takes judgement; `max_turns = 30`). `wiring.make_stages` builds its runner with Code's `service_commands`, so it can run focused checks, and passes it to `CodeStage` as `simplifier`. Required, like every other stage's agent.
2. **`Repos.reset(service, commit)`:** `git reset --hard <commit>` on the local checkout. Only ever used on the cleanup's own commit, which is never pushed, so nothing pushed is rewritten.
3. **`CodeStage._simplify(ctx, bases, baseline) -> str`**, called in `run` once `_checks_fail` returns None (`code.py:201`). It returns the "Cleanup" line for `code.md`:
   - records each service's `head`;
   - runs `simplifier` fresh (no `resume`), `edit=self._edits(<services with commits>)`, with `_SIMPLIFY`, then `change-plan.md`, then `Repos.diff(service, base)` for each service with commits, and schema `{"summary": string}` (1–3 sentences);
   - agent error → log `simplify_failed`, return `"skipped: <error>"`;
   - commits each service with `checkouts.commit_message("Simplify: " + summary)`; nothing committed → return `"nothing to remove"`;
   - reruns `_run_suites` and `_checks_fail` against the same baseline; a failure → `Repos.reset` every service to its recorded head, log `simplify_reverted` with the error, return `"reverted: <error>"`;
   - otherwise returns the summary.

   A cleanup never fails Code. Its tokens and cost are added to Code's `StageResult`. `code.md` gets a `## Cleanup` section with the returned line.
4. **`_SIMPLIFY`** (in `code.py`): its own lines below, then the text of `src/pipeline/stages/slop.md`, read once at import (`pathlib.Path(__file__).with_name("slop.md")`). `slop.md` is the single copy of the slop rules: this repo's CLAUDE.md imports it too (`@src/pipeline/stages/slop.md`), so Claude sessions on this repo and the cleanup agent follow the same list. Edit the rules there, never in either consumer.
   - You are the Developer, removing what a careful person would not have written in the diff below. Change only lines the diff added, only in files the plan names. Never change behaviour; never edit or delete a test's assertions.
   - Also remove dead code and unused imports and parameters the diff added; use an existing helper instead of a new one that duplicates it; inline an abstraction used once; prefer the codebase's existing pattern.
   - If nothing needs changing, change nothing.

**Limit:** the cleanup runs after the checks, so a cleanup that removes a check no test covers can still pass. Review runs afterwards on the cleaned-up diff and sends a verified Critical/High back to Code.

**As built (2026-11-28, on Step 15):** one cleanup run after all of Code's Developers (phase f), on the services with commits, which its edit scope (phase d) is limited to; `effort = "xhigh"`. `_simplify(round_, result, runs)` returns the line and the checks' runs after it, so `code.md` shows the suites that were kept. Its prompt also lists those services' commands. Its answer is Code's contract (`code-result-schema.json`), and a malformed one is skipped like an agent error. The recheck includes a bug's reproduction. 642 tests; `code/` evals 3/3 ($1.15), `code/removes-slop` included. That case cannot tell whether the Developer or the cleanup removed the slop.

→ verify:
1. `tests/test_code_stages.py`: a clean cleanup is committed and `code.md` shows its summary; a cleanup that breaks a test is reset to the recorded head and Code still succeeds with "reverted: …"; an agent error leaves the code and Code succeeds with "skipped: …"; no edits make no commit.
2. `tests/test_repos.py`: `reset` moves the branch back and drops the commit. Config and wiring tests for `[agents.simplify]`. A test that `_SIMPLIFY` contains the text of `slop.md`.
3. Eval case `code/removes-slop`: the ticket's `change` plants a correct change with a `try/except Exception: pass` around a trusted call and a `# increment the count` comment over `count += 1`; the check fails if either is still in the final diff or the held-out tests fail. `code/passes-held-out-tests` still passes.

## Step 15 — Claude Code only, using its harness

Decided 2026-11-27 on branch `yasir395/claude-code-harness`. Overrides design rule 8's provider list, Step 3a's `LoopRunner`, the LiteLLM halves of Steps 11 and 12, and Step 13's LiteLLM limit.

**Why:** every agent in `config.toml` runs on `claude-code`. The LiteLLM path is unused, yet every feature is built twice or ships with an exception for it (the run tool, the query tool, LSP, skills). The harness features that most improve accuracy (hooks, LSP, subagents, effort) exist only on Claude Code.

**What stays:** the orchestrator is plain Python, never an agent; Linear is the source of truth; the gates; the pipeline (not an agent) runs the checks and decides; scratch contracts; `AgentRunner` stays as the seam tests fake. Agents run on the subscription and never silently on an API key. Per-token billing through the SDK with `ANTHROPIC_API_KEY` stays a later, explicit option: the docs forbid offering claude.ai login or rate limits in a product built on the SDK without approval, and do not address single-owner internal automation (Step 3a's note stands).

**Phases, in order.** Each gets its own plan in `docs/superpowers/plans/` before it is built; each ends with its verify.

| | Phase | What changes | → verify |
|---|---|---|---|
| a | **Claude Code only** | Delete `LoopRunner`, LiteLLM, `tools.Workspace` and the LiteLLM tool specs, the `provider` setting and `AgentRunner.resumes`. Probe that `Read(./**)` really keeps an agent inside its folder (the docs only show `/path` and `//path`): done 2026-11-27 on Windows, a read of `../outside/secret.txt` by relative and by absolute path was denied under `dontAsk`. Plan: `docs/superpowers/plans/2026-11-27-claude-code-only.md`. | No `litellm` anywhere; full suite; evals pass. **Done** 2026-11-27: 564 tests, 9/9 evals ($4.38). |
| b | **Strict contracts** | Drafting passes each stage's real contract schema (wrapped with `questions` / `reply`) as `output_format`, instead of the loose schema kept for other providers' structured-output modes. `validate` stays for rules JSON Schema cannot state. `error_max_structured_output_retries` is an agent error. Code's result and Knowledge Update's update became contracts too (`validation/code-result-schema.json`, `knowledge-update-schema.json`), replacing their hand-written shape checks. Probe (2026-11-27): Claude Code rejects a schema declaring draft 2020-12 (`$schema`), so the runner drops that key; without it all four contracts, `if`/`then`/`not` and `pattern` included, are accepted and their outputs validate. Keywords are enforced, but literally (asked for `"hi"` under `minLength: 12`, the model padded it to 12 characters), so `validate` still matters. Plan: `docs/superpowers/plans/2026-11-27-strict-contracts.md`. **Done** 2026-11-27: 577 tests, 9/9 evals ($4.33). | Drafting and runner tests; all evals. |
| c | **Effort per agent** | `effort` (low…max) in `[agents.*]`, inherited by the block's tiers and roles; `xhigh` on design, rca, orientation, review and senior_agent (decided 2026-11-27). Plan: `docs/superpowers/plans/2026-11-27-effort-per-agent.md`. **Done** 2026-11-27: Opus 5.5 and Sonnet 5.5 accept `xhigh` (probe); 585 tests, 9/9 evals ($2.34, from $4.33). The drop is not effort's doing: Code, which kept the default, fell by as much, so it is most likely run-to-run variance. | Config, runner and wiring tests; all evals. |
| d | **Hooks** | (1) Audit: a PostToolUse / PostToolUseFailure hook logs `tool_call` (tool, ok, duration; never inputs or outputs) to the dashboard. (2) Code checks itself: when the Developer submits its result, a PreToolUse hook on `StructuredOutput` runs the services' checks against the baseline (and a bug's reproduction) and denies the answer with the failures, at most 3 times, saying so; then the answer is accepted as it is. The Developer fixes them in-session instead of through a loop-back; an answer with questions is not checked. The pipeline still checks afterwards: hooks may not fire when `max_turns` runs out. A Stop hook cannot do this: probed 2026-11-27, Claude Code ends a structured-output run at the answer and ignores a Stop block (without a schema the block works). Denying the answer works, and the agent sees the reason; told the checks are bounded it fixes or explains, while one that thinks it can never pass gives up with no answer. (3) Edit scope: `edit` names the folders an agent may edit (`base_runner.EditScope`); a PreToolUse hook denies, with its reason, Edit/Write outside them: for Code the services the plan names, for RCA the design's services, for Knowledge Update the changed services. Plan: `docs/superpowers/plans/2026-11-27-hooks.md`. **Done** 2026-11-27: 603 tests, 9/9 evals ($2.60); a live `code/` run logged 11 `tool_call`s and one `answer_checked`. Whether Code loops back less shows only on real tickets. | Hook tests with recorded inputs; `code/` evals; fewer Code loop-backs on the dashboard. |
| e | **LSP** | Step 13, without its LiteLLM limit. **Done** 2026-11-28 (Step 13's "As built"): the plugin loads under the runner's options, the host's `CLAUDE_CODE_PLUGIN_DIRS` is blanked, the image has pyright 1.1.402, gopls v0.24.0, typescript-language-server 4.3.4 and Go 1.27.4, plus golangci-lint v2.14.0 for ps-analytics-backend's `lint_command` (Go and gopls raised the same day from 1.24.4 and v0.18.1: that service's go.mod needs 1.26.4, with `GOTOOLCHAIN=local` an older Go cannot load it, and gopls v0.24.0 needs Go 1.27); 629 tests, 10/10 evals ($5.48). | Step 13's verify. |
| f | **Parallel developers** | Several `query()` runs at once in one process are not documented, but `findings.Panel` already runs them in threads (one CLI process each, `contextvars` carrying `logs.bind`); reuse that pattern. A live panel run passed both `review/` eval cases on 2026-11-27 ($2.38); it did not record whether the sessions overlapped in time, so the phase's probe checks that from the agents' start and finish times. Then one Developer run per service in the plan, at the same time, each allowed to edit only its own service (d.3). Orientation's plan gains `contracts` (the interfaces between services), which the human gate already approves for plans across services. Every service's checks run after all finish, and only failing services rerun. If the probe fails: one lead session with a developer subagent per service (documented: up to 20 at once), at the cost of no per-subagent `cwd` or structured output. Decided 2026-11-27: a contract is `{provider, consumers, kind (http, event, function, schema), name, definition}`, required and checked when a plan spans services (every contract names planned services, every planned service is in one; amended 2026-12-01 after PUR-889, the same fix in two services that never call each other: `[]` states that the changes do not interact and passes, the gates judge that claim, and effects outside the plan, e.g. on a frontend, go in `risks`); a service that finishes with passing checks is kept (scratch `developed.json`, which survives Code's own retry but not a loop-back from a later stage) and only the rest rerun. Plan: `docs/superpowers/plans/2026-11-27-parallel-developers.md`. **Done** 2026-11-27: the probe's two threaded runs overlapped fully (8.5 s wall, 16.8 s summed); 623 tests; 10/10 evals ($4.74, over two runs after one was stopped for low memory), the new `code/builds-both-services-to-the-contract` included ($0.20). | Probe; tests; an eval case over both toy services. |
| g | **Subagents for wide reading** | Review's parallel reviewers are done: `findings.Panel` (Step 8 item 8) fans them out from Python, one session each with its own structured answer, then checks every finding. It stays in Python rather than becoming a `/code-review`-style command whose lead agent starts subagents: Python guarantees every reviewer and every check runs, validates each answer against the contract, logs each verdict, and is unit-tested with fake runners; a lead agent decides that for itself and returns subagents' work as text. Left for this phase: a read-only explorer subagent on a cheaper model for Orientation and RCA, kept only where an eval case improves; with it, tokens come from `ResultMessage.model_usage`, since `usage` counts only the main loop and would miss subagents. **Done** 2026-11-28. Probe: an explorer subagent (Haiku, Read/Glob/Grep) ran under `dontAsk` with `Agent` allowed; its reads of `../outside/secret.txt`, by relative and absolute path, were denied (it inherits `./**`); the audit hook saw its calls with an `agent_id`. `usage` turned out to be only the last model call (166 output tokens, against 741 for the main loop and 1,432 for the subagent in `model_usage`), so every run undercounted tokens; `total_cost_usd` was already the sum. Tokens now sum `model_usage` over every model (overrides Step 3a's usage line). The explorer is not adopted (see below). | Evals before and after. |
| h | **Sandboxed PR review** | The untrusted PR reviewer runs with `sandbox` (bubblewrap and socat in the image, `failIfUnavailable = true`, network denied), so it can use LSP and run commands. Linux, macOS and WSL2 only: native Windows has no sandbox. **Not adopted** 2026-11-28 (see below); the PR reviewer stays read-only, with no LSP and no commands. | A probe in the Docker image: a denied write or network call fails. |

Step 14's cleanup pass is done (2026-11-28). The optional per-service `integration_command` is independent and can go in any time.

**Not adopted:** file checkpointing (git already does this, and it misses Bash edits); `fallback_model` (a silent model change breaks the tiers, and its exact behaviour is undocumented); session forking; skills in the pipeline (Step 13's reasons still hold); `max_budget_usd` (the subscription charges no dollars, and `max_turns` and `timeout_minutes` already bound each run); an explorer subagent for Orientation and RCA (decided 2026-11-28: agents have a 1M-token context, a cheaper model summarising code for the Architect risks accuracy, and the toy eval repos cannot show a gain; revisit with an eval on a large repo); the sandboxed PR review, phase h (decided 2026-11-28 from the sandboxing docs, code.claude.com/docs/en/sandboxing: the sandbox wraps shell commands only, while "LSP servers ... run with your full access", so it cannot make LSP safe on an untrusted pull request; in an unprivileged container such as our image bubblewrap needs `enableWeakerNestedSandbox`, which "considerably weakens security"; sandboxed commands inherit the environment's tokens and can read most of the machine unless denied; and with the network denied a fresh checkout cannot install dependencies, so most test commands could not run. Revisit if the poller runs where bubblewrap works at full strength and a review needs commands).

## Step 16 — What PUR-886 and PUR-889 exposed

PUR-886 and PUR-889 (1–2 Dec 2026, two services each) took about 20 hours, posted 34 comments and cost $131 (the dashboard showed $259). Fixed, in addition to Step 7's base branch and Step 15 f's `contracts: []`:
1. **Linear's automation is not a person.** Linear's "PR opened" rule moves a ticket to In Progress, so the second pull request bounced it back after the merge stage moved it to In Review, and the pipeline reran Code three times for nothing. A ticket In Progress at merge is a rework (`Orchestrator._sent_back`) only when it had finished (a tester moved it back) or a person's comment is unanswered; otherwise the merge stage resumes and moves it back to In Review. This restores the 2026-11-22 rule "moving it back to In Progress *with a comment* sends it to Code". Linear's "On PR open" should still be In Review.
2. **One reply per person's comment.** The human gate marks the replies it approves on as answered (change notes stay unanswered, so the rerun answers their questions), and of Code's parallel Developers only the first answers comments (`Drafter(answers=...)`).
3. **The machine's failures are not Code's.** Overrides Step 12 item 1 after Code: a check that fails naming no failure is still Code's fault, unless it also fails on the ticket's base commit (`CodeStage._cannot_run`, `Repos.switch`); then Code halts with "cannot run" instead of being sent back. A Claude Code process that crashes (not an error result) runs once more, as does a failed `git fetch`.
4. **Smaller fixes.** Orientation and the senior gate get 60 turns, RCA 120 (an RCA run used up 60 in 5 minutes on 2026-12-02 and halted); the question limits are in the answer schema; a rejected answer posts no reply; `swag` is in the image; the dashboard shows a ticket ready for testing once its merge stage succeeds, even when Linear moved it first.

→ verify: orchestrator, human gate, drafting, code-stage, repos, runner and dashboard tests. **Done.** Open: recorded cost counts a resumed session's whole usage on every run (`model_usage` and `total_cost_usd` are cumulative); record each run's increase instead.

---

## Step 17 — Faster checks, and a retrospective after every run

Measured on PUR-886, PUR-889 and PUR-931 (2026-12-02): the pipeline worked about 2.5 hours per ticket of 20+ elapsed; the rest was waiting for a person. Of the working time, Code (150 min) and Orientation (82 min) led, mostly on the checks: a set of suites took 8–9 minutes and Code ran it up to four times per run, one service after the other.
1. **A check that passed is not run again on the same files.** `CheckoutStage._run_suites` remembers each check's last passing run by `Repos.tree` (the git tree of the files as they are, the same before and after the commit) and its command. The run after Code's agents repeats their answer checks only where something changed. A failing check always runs again.
2. **Services' checks run at once**, a service's own checks in order (fe-poc's `npm ci` must not run under its lint).
3. **Timing events.** `check_finished` (check, passed, cached, duration_ms), `checkouts_prepared` and `code_searched`.
4. **Retrospective.** `uv run python -m src.retro [days] [ticket]` prints, per ticket, where the time went, each stage's runs and every anomaly (`retro.ANOMALIES`). Then, without a ticket filter, the PR reviewer's summary (`retro.Reviews`): reviews and re-reviews with their cost, findings confirmed of checked per reviewer, duplicates merged, and failures by their last error line (2026-12-19, improvements row 26). What is worth fixing goes in `docs/improvements.md`, the ledger of findings and their state; read both after each run. When a ticket finishes (In Testing), the orchestrator publishes its retrospective as the ticket's "Retrospective" document (`Orchestrator._retrospect`), updated in place if it finishes again after a rework.

→ verify: code-stage, repos and retro tests. Open in the ledger: the Go build cache (repo map), the stale spec after Orientation's questions, the drafter's self-review against the gate's checks.

---

## Step 18 — An integration-test stage before the pull requests

Decided 2026-12-02. No check ran the services' integration tests: `test_command` leaves them out because they take too long for the baseline, Code's answer checks and its reruns (Code ran 11 times on two tickets). A stage, not a step inside Code or pull-request: the orchestrator already sends a failed stage back to Code, its result is kept in scratch so a restart does not repeat a long run, and the ticket shows where it is.
- **Stage** `integration-test` (`schema.Stage.INTEGRATION_TEST`, `stages/integration_test.py`), after `knowledge-update` and before `pull-request`; In Progress; no agent, no gate. The Linear **Stage** group needs an `integration-test` label.
- **Command** `integration_command` in the repo map (optional, the maintainer's; agents never run it). It runs for each service the ticket changed that has one, one after the other; a ticket with none passes through.
- **Failure.** The failed services' tests run again on the ticket's base commit. Failures the base lacks go back to Code (`routing.ON_FAILURE`); a run that fails there too, or cannot run there either, halts the ticket.
- **Once.** `integration-test.md` records the pass; a loop-back to Code deletes it, so the tests run again only after the code changed.

→ verify: `tests/test_integration_test_stage.py`, routing, orchestrator and dashboard tests.

---

## Suggested repo layout

```
.
├── config.toml
├── orchestrator/
│   ├── state_machine.py
│   ├── linear_client.py
│   ├── poller.py
│   ├── orchestrator.py
│   ├── gates/
│   │   ├── base.py
│   │   ├── senior_agent.py
│   │   └── human.py
│   └── stages/
│       ├── base.py
│       ├── spec.py
│       ├── design.py          # routing + decomposition decision
│       ├── orientation.py     # change plan before code
│       ├── code.py
│       ├── test.py
│       ├── review.py
│       └── knowledge_update.py
├── knowledge-base/
│   ├── repo-map.yaml          # cross-repo index (curated + agent-updated)
│   └── codemap_gen.py         # static-analysis generator (AST/tree-sitter)
# per repo (in each service repo, not here):
#   CLAUDE.md / AGENTS.md      # orientation, conventions, gotchas
#   code-map.json              # regenerated in CI every merge
#   docs/decisions/            # decision log (why)
#   docs/features/             # each ticket's spec, design and plan (pipeline-written)
├── validation/
│   ├── ticket-schema.json
│   └── ticket_validator.py
├── dashboard/
│   └── app.py
├── .sdlc/tickets/<id>/      # per-ticket artifacts
├── .github/workflows/deploy.yml
└── docs/
    ├── build_steps.md
    ├── knowledgebase.md
    └── ticket-template.md
```