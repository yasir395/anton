# Agentic SDLC

An automated software development lifecycle: a Linear ticket goes from spec
to tested code, ready for a person to test by hand, driven by three Claude
Code agent roles, with configurable senior-agent and human oversight gates.

## What it does

Given a well-formed Linear ticket assigned to `LINEAR_USER_ID` and labelled
`Anton`, three roles take it through these stages:

1. **Design** (Architect): turns the ticket into `spec.json` and routes it
   to services in `repo-map.yaml` (extend one, add a module, or propose a
   new service) in `design.json`, reading each service's CLAUDE.md /
   AGENTS.md. It asks on the ticket when details are missing, or when its
   design would leave part of the problem unsolved.
   - **RCA** (Architect, bugs only): proves the bug's root cause before
     anyone plans a fix, with a failing reproduction test, git history and
     read-only queries on configured dev databases. A cause no code change
     fixes (stale data, a stalled job) halts the ticket with what to do.
2. **Orientation** (Architect): the pipeline runs each service's tests as a
   baseline; the Architect reads the code and writes a change plan, rating
   how hard the code is to write.
3. **Code** (Developer): writes acceptance tests from the criteria, then
   the code, on the ticket's Linear branch in each service's checkout,
   editing only the services the plan names. Before accepting its answer
   the pipeline runs the suites and sends failures back to it, at most 3
   times. Then it commits, runs every suite against the baseline, and flags
   files outside the plan; a new test or lint failure sends it back to Code.
   Once they pass, a fresh agent removes the slop the diff added
   (`slop.md`); a cleanup that breaks a check is reset.
4. **Review** (Reviewer): reviews the diff in separate passes
   (correctness, removed behaviour, callers, security, sensitive data,
   performance, tests, docs, simplicity, conventions) and rates each
   finding by severity; any verified Critical or High finding sends the
   code back to Code.
5. **Knowledge Update** (Architect): updates each service's CLAUDE.md /
   AGENTS.md and decision log, writes the ticket's `docs/features/` record,
   and proposes `repo-map.yaml` edits; a human must approve it (hard gate),
   and the pipeline then applies the edits.
6. **Pull request** (pipeline): squashes each changed service's new
   commits into one, pushes the ticket's Linear branch and opens one pull
   request per service named after the ticket. Linear's GitHub automation
   moves the ticket to **In Review**.
7. **Merge** (a person): reviews on GitHub and merges each pull request.
   Line comments in a review send the work back to Code while the ticket
   stays In Review; merging moves it to In Testing. The pipeline never
   merges, runs a workflow or deploys; merging deploys through each
   service's own workflow.

The Architect's work (the design, the change plan, the knowledge update) is
published as Linear Documents on the ticket and updated in place; review
requests link them, and a question asked in a review reply is answered in
the thread. Once every pull request is merged the ticket moves to **In
Testing** for a person to test and close. A pull request reviewer or tester
who wants changes moves it back to In Progress with a comment, and Code
fixes what they report (then Review, Knowledge Update and the pull request
run again).

Separately, when someone in `github_org` requests a review from the
maintainer's GitHub account (the `gh` login), the Reviewer reads the pull
request's head and diff, its Linear ticket if the branch or title names
one, and its whole conversation (so a re-requested review says which of
its earlier findings were fixed), and posts a comment-only review in the severity format, starting
`Anton: ` like the pipeline's Linear comments (`src/pr_review.py`; turn it
off by removing `[agents.pr_review]` from `config.toml`). Reviews run in
their own queue, a second thread, so a ticket's long stage never holds them
up.

Gates review some stages' output (`routing.GATED`): the **senior-agent gate**
reviews the design, the change plan and the knowledge update; the
**human gate** reviews the same three. Both are independently toggleable;
new-service designs, change plans across services and knowledge updates
always need a human.

## Architecture at a glance

```
Linear (source of truth for tickets + states)
      │
      ▼
Orchestrator (Python)  ── owns state machine, gate config, logging
      │
      ├─ Design → (RCA) → Orientation → Code → Review → Knowledge Update
      │    → Pull request → In Review (a person merges) → In Testing
      │  (Architect, Developer, Reviewer; gates between stages, toggleable)
      ▼
GitHub Actions (CI/CD, deploy, code-map regeneration)
      │
      ▼
Dashboard (logs, tokens, activity)
```

- **Orchestration:** thin hierarchical orchestrator driving a pipeline of stages.
- **Execution engine:** Claude Code via the Agent SDK (subscription), with a model per agent
  from config.
- **Ticketing:** Linear, polling-based (zero infrastructure; webhooks are a later optimization).
- **Knowledge base:** structural code-map + curated context files + live file reading.
  RAG is deferred to a later phase, for unstructured history only.

## Stack

| Concern | Choice |
|---|---|
| Language | Python |
| Model | Claude Code via Agent SDK (subscription), a model per agent |
| CI/CD | GitHub Actions |
| Ticketing | Linear |
| Docs | Local Markdown (in-repo) |
| Design (future) | Figma MCP |

## Ticket states

`Triage → Backlog → Todo → In Progress → In Review → In Testing → Done`, plus
`Duplicate` and `Canceled`. The orchestrator owns the transition table;
illegal transitions raise. Fine-grained pipeline position is tracked separately from
the coarse Linear status.

## Repo layout

```
.
├── config.toml                 # poll interval, gates, repo map path, agents
├── repo-map.yaml               # the services the pipeline may change
├── src/
│   ├── main.py                 # entry point: Linear client + poller
│   ├── poller.py, wiring.py    # poll loop; runners, stages, gates
│   ├── config.py, logs.py, repos.py, dashboard.py
│   ├── agents/                 # Claude Code (SDK) runner and the run tool
│   ├── ticket_tracking/        # Linear client, ticket FSM
│   └── pipeline/
│       ├── orchestrator.py, routing.py
│       ├── gates/              # senior_agent, human
│       └── stages/             # design, orientation, code, review,
│                               # knowledge_update, checkouts
├── validation/                 # JSON Schema contracts + validators
├── .sdlc/
│   ├── tickets/<id>/           # per-ticket artifacts (spec.md, design.md,
│   │                           # change-plan.md, code.md, review.md, ...)
│   ├── repos/                  # service checkouts
│   └── events.db               # event log the dashboard reads
└── docs/
```

## Running

- Poller: `uv run python -m src.main` (moves real Linear tickets).
- Dashboard: `uv run python -m src.dashboard`, then open http://127.0.0.1:8765;
  click a ticket for its cost and tool calls per stage, documents and
  events, or open the
  board by stage (`/pipeline`).
- Evals: `uv run python -m evals [prefix]` runs real agents on saved cases
  against toy repos (`evals/`), to catch prompt regressions; billed per run.

## Docker

`compose.yaml` runs the poller and the dashboard from one image
(`Dockerfile`).

1. Copy `.env.example` to `.env` and fill it in:
   - **Linear:** the same values as for a local run.
   - **`CLAUDE_CODE_OAUTH_TOKEN`:** run `claude setup-token` and paste the
     token. It uses your subscription; the poller refuses to start on
     anything else.
   - **`GH_TOKEN`:** clones, pushes and reviews. `repo-map.yaml`'s
     `git@github.com:` URLs go over HTTPS with this token.
   - **The `GIT_*` identity:** who the pipeline's commits are by.
2. `docker compose up -d`, then open http://127.0.0.1:8765 (this machine
   only).

`config.toml` and `repo-map.yaml` are mounted from this folder, and
Knowledge Update's repo-map edits land there. Volumes keep the rest:
- `sdlc`: the event log, ticket scratch and service clones.
- `claude`: Claude Code's sessions, for resuming.

The image has Python, uv, git, gh, Node and Go, and the agents' language
servers (pyright, gopls, typescript-language-server; Step 13). A service
whose `test_command` needs another toolchain needs it added to the
`Dockerfile`. Outside Docker, the poller refuses to start unless each
repo-map `language`'s server is on PATH.

## Documentation

- `docs/build_steps.md` — step-by-step implementation guide and living
  decision record.
- `docs/knowledgebase.md` — how agents understand the codebase and keep knowledge fresh.
- `docs/ticket-template.md` — the Linear issue template agents can parse.

## Status

Steps 1–6, 8 (in part), 9, 11 and 12 are built: every stage, both gates,
the event log, the dashboard, the three roles, RCA for bugs and the pull
request stages. Of Step 7 only pull requests are built: deploys stay with
each service's own workflow, run when a person merges.
Per-step detail lives in `docs/build_steps.md`.

## Configuration

Settings live in `config.toml` (poll interval, gates, `repo_map`,
`repos_dir`, and one `[agents.<name>]` block per agent with its model,
turn limit, allowed commands, an optional `effort` (low to max) and an
optional `timeout_minutes`, default 60). A `[retrieval]` block sets the code search
(`enabled`, `top_k`). Services live in `repo-map.yaml`;
its header and `validation/repo-map-schema.json` describe the format.

## Environment

- `LINEAR_API_KEY` — Linear personal API key (never commit).
- In Docker, also `CLAUDE_CODE_OAUTH_TOKEN`, `GH_TOKEN` and the `GIT_*`
  identity; `.env.example` lists them all.
- Deploy credentials — stored as GitHub Actions secrets (Step 7).