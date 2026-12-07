# Complete the pipeline: PUR-695 fixes, pull requests, RCA

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix what PUR-695 exposed. A ticket reaches In Review only once its pull requests exist, and In Testing only once a person has merged them. Bugs get a root cause analysis (RCA) stage that can query dev databases read-only.

**Architecture:** Three phases, each shippable alone. Phase 1 changes existing stages, the orchestrator and the drafter. Phase 2 adds two stages after Knowledge Update: `pull-request` (pushes and opens PRs, In Progress) and `merge` (In Review, waits for a person to merge). Phase 3 adds read-only database access and an `rca` stage, run on bugs between Design and Orientation.

**Tech Stack:** Python 3.13, Claude Agent SDK (in-process MCP tool), LiteLLM loop, `gh` CLI, git, psycopg 3, pytest, ruff.

**Spec:** the decisions below, made on 2026-11-22 after the PUR-695 run. `docs/build_steps.md` records them in Task 11.

## Decisions (made by the maintainer, do not re-decide)

| # | Decision |
|---|---|
| D1 | In Review means "pull requests exist and need review". Code, Review and Knowledge Update run In Progress. |
| D2 | One PR per changed service, holding the code commits and the knowledge-update commit (same `sdlc/<ticket-id>` branch). Merging it satisfies design rule 5. |
| D3 | A person merges. The pipeline never merges, never runs `gh workflow run`/`gh run`, never pushes to `main`/`dev`, never deploys. GitHub running a repo's own `pull_request` checks when a PR opens is accepted (ps-platform-backend, sera: lint/test only; their deploy jobs need a push to `dev`). |
| D4 | RCA queries **dev databases only**, through **read-only roles** the maintainer provides, with the pipeline also forcing read-only transactions (two layers). |
| D5 | Connection URLs live only in `.env`, referenced by variable name in `config.toml`. No URL appears in a prompt, log, error, scratch file or test output. |
| D6 | Bugs run `design → rca → orientation → …`. Design still writes the spec and names the candidate services (checkouts need them). For bugs it does not choose a fix. RCA finds and proves the cause. (This changes Step 11's "RCA replaces Design": without Design there is no `spec.json`/`design.json` for checkouts and acceptance tests.) |

## Global Constraints

- Code style per `CLAUDE.md`: Google style, ruff `C90`/`PL`, module imports, docstrings, `X | None`, classes own their helpers, no `@staticmethod`.
- Before editing a symbol, run `gitnexus_impact` on it (repo `CLAUDE.md`). Before each commit, run `gitnexus_detect_changes`.
- Every task ends green: `uv run ruff format . && uv run ruff check . && uv run pytest -q`.
- Tests never call real GitHub, Linear or a database: mock `subprocess.run`, the client and `psycopg.connect`. Git tests use the local bare-origin fixtures in `tests/test_repos.py`/`tests/test_code_stages.py`.
- Branches stay `sdlc/<ticket-uuid>`. A PR title or body never contains a Linear identifier (`[A-Z]{2,}-\d+`) or the ticket URL, so Linear's GitHub automation cannot move the ticket.
- Never print or read `.env` values, in code or while implementing.
- Ask the maintainer before any `git add`/`git commit` in this repo (standing rule). The "Commit" steps below mean "propose the commit".

## Review Focus

1. **A PR closed without merging.** It must not count as merged. The merge stage lists it as waiting, and the pull-request stage opens a new PR on the next run. → test in Task 5.
2. **Rework after the PR is open.** A person moves the ticket back to In Progress, Code adds commits, and the pull-request stage pushes them to the same open PR. A merge only counts if the merged PR's `headRefOid` equals the branch's current head. → tests in Tasks 4 and 5.
3. **A DB error carrying the URL.** A connection failure must never echo the URL or password. Errors name the database key only. → test in Task 7.
4. **A check that can't run, after the change.** For example, Docker stops mid-ticket. It must fail Code, not pass. → test in Task 1.
5. **A ticket title containing `PUR-123`.** It is stripped from the PR title. → test in Task 5.

---

## Phase 1: what PUR-695 exposed

### Task 1: A check that cannot run never passes

PUR-695 passed Code with zero tests run. Docker was down, so the baseline and the post-Code run both failed without naming a failure, and `regressions` excused both.

**Files:**
- Modify: `src/pipeline/stages/checkouts.py` (`regressions`, `CheckoutStage.baseline`)
- Test: `tests/test_code_stages.py`

**Interfaces:**
- Produces: `CheckoutStage.baseline` raises `ValueError` matching `"cannot run"` when any check failed and names no failure. It writes nothing for that run, so a retry after fixing the environment runs it again.

- [ ] **Step 1: Failing tests**

```python
def test_regressions_blames_a_failing_check_that_names_no_failure():
    down = {"passed": False, "output": "exit 1\ndocker down", "failures": []}
    assert checkouts.regressions({"svc": down}, {"svc": down}) == {"svc": down}

def test_baseline_halts_when_a_check_cannot_run_and_records_nothing(...):
    # stage._run_suites patched to return {"orders": down}
    with pytest.raises(ValueError, match="orders cannot run"):
        stage.baseline(ctx, ["orders"])
    assert not (ctx.scratch_dir / "baseline.json").exists()

def test_baseline_keeps_a_check_that_fails_with_named_failures(...):
    # {"passed": False, "failures": ["FAIL pkg"]} is recorded, no raise
```

- [ ] **Step 2:** `uv run pytest tests/test_code_stages.py -q -k "names_no_failure or cannot_run or named_failures"` → the first two FAIL.
- [ ] **Step 3:** In `regressions`, a failing run with an empty `failures` list always regresses; drop the "if neither run names any" excuse and update the docstring. In `baseline`, after `_run_suites(missing)` and before writing, raise `ValueError(f"{name} cannot run before any change; fix the environment (e.g. start Docker), then take the ticket off hold:\n{run['output']}")` for the first such check. Orientation, Code and RCA already turn `ValueError` into a fatal halt.
- [ ] **Step 4:** Rerun the step 2 command, then the full suite → PASS.
- [ ] **Step 5: Commit** `fix: a check that cannot run halts the ticket instead of passing Code`

### Task 2: The Developer can run focused checks

The PUR-695 transcript shows the Developer ran `cd ps-analytics-backend && gofmt -l …; go vet …; go test …`, and both shells were denied. Only the full `test_command`/`lint_command` strings are allowed. Go is installed on this machine.

**Files:**
- Modify: `validation/repo-map-schema.json` (new optional `dev_commands`), `repo-map.yaml`, `src/wiring.py:61-71`, `src/pipeline/stages/code.py` (`_INSTRUCTIONS`)
- Test: `tests/test_wiring.py`, `tests/test_config.py`

**Interfaces:**
- Produces: repo-map service key `dev_commands: list[str]`, command prefixes the Developer (and RCA in Task 9) may run. `wiring.service_commands(repo_map: dict) -> tuple[str, ...]` returns every `test_command`, `lint_command` and `dev_commands` entry. It is a stateless module helper, because Tasks 2 and 9 share it.

- [ ] **Step 1: Failing tests:** `test_developer_may_run_each_services_dev_commands` (the Code runner's `allowed_commands` contains `"go test"` from a map with `dev_commands: ["go test"]`), and `test_repo_map_rejects_dev_commands_that_are_not_a_list_of_strings`.
- [ ] **Step 2:** Run them → FAIL.
- [ ] **Step 3:**
  - In the schema, add `dev_commands`: an array of non-empty strings, described as "Command prefixes the Developer and RCA may run from the service's folder, e.g. go test".
  - In `repo-map.yaml`:
    - ps-analytics-backend: `dev_commands: ["go test", "go vet", "gofmt", "golangci-lint run"]`
    - every service whose `test_command` starts with `uv run`: `["uv run pytest", "uv run ruff", "uv run mypy"]`
    - leave the others without `dev_commands`.
  - Add `service_commands` and use it in `make_stages`.
  - Add one Code instruction bullet: "Run one command per call, from the service's folder: `cd <service> && <command>`, with nothing else chained (no `;`, `&&` or pipes after it). You may run its test_command, lint_command and dev_commands."
- [ ] **Step 4:** Rerun → PASS, then the full suite.
- [ ] **Step 5: Commit** `fix: the Developer may run each service's focused dev commands`

### Task 3: A question in a review reply gets an answer in the thread

On PUR-695 the human gate's "Is this just data staleness?" was answered inside the change plan. The thread got only a new "reply approved" request, and the Q&A then leaked into `docs/features/<id>.md` (design rule 7).

**Files:**
- Modify: `src/pipeline/base_stage.py` (`StageResult.reply`), `src/pipeline/stages/drafting.py` (answer schema, `_FOLLOW_UP`, `_artifact`), `src/pipeline/orchestrator.py` (`_implement`)
- Test: `tests/test_drafting.py`, `tests/test_orchestrator.py`

**Interfaces:**
- Produces: `StageResult.reply: str | None = None`. The Drafter answer schema gains an optional `"reply": {"type": "string"}`.

- [ ] **Step 1: Failing tests**
  - `test_draft_returns_the_agents_reply_to_a_question`: the fake runner outputs `{"questions": [], "plan": {...}, "reply": "Not only staleness: …"}`; expect `result.reply == "Not only staleness: …"` and the artifact returned unchanged.
  - `test_a_stage_reply_is_posted_before_its_gates_run`: a fake stage returns `success=True, reply="Answer"`, and a fake human gate returns a request. `client.comment_on_ticket` is called with `"Answer"` before `client.ask`, and `ctx.comments` holds it as a pipeline comment.
- [ ] **Step 2:** Run them → FAIL.
- [ ] **Step 3:**
  - Append to `_FOLLOW_UP` and to the prompt `draft` sends: "If an author's comment asks you a question, answer it in "reply", plain text for the ticket thread. Keep the answer out of the artifact itself."
  - `_artifact` copies `output.get("reply")` onto `result` (also when there are questions).
  - In `_implement`, right after `_run_stage`, if `result.reply`, post it with `comment_on_ticket` and append it to `ctx.comments` as `by_pipeline=True`, logging `stage_replied`. The human gate then asks again after it. That order is correct, because its request must be the newest pipeline comment.
- [ ] **Step 4:** Rerun → PASS, then the full suite.
- [ ] **Step 5: Commit** `feat: stages answer a reviewer's question in the thread, not in the artifact`

---

## Phase 2: pull requests (In Review = PRs exist)

Adapted from `.sdlc/handoff/plan-github-merge.md`, whose `MergeStage` tests carry over.

### Task 4: Push the ticket's branch and open PRs

**Files:**
- Modify: `src/repos.py`, `src/github.py`
- Test: `tests/test_repos.py`, `tests/test_github.py`

**Interfaces:**
- Produces:
  - `Repos.push(service: str, ticket_id: str) -> None` runs `git push --set-upstream origin <branch>:refs/heads/<branch>`, with `<branch> = self.branch(ticket_id)`. The explicit refspec means it can never push another ref.
  - `github.pull_requests(path: pathlib.Path, head: str, state: str) -> list[dict]` returns `[{url, headRefOid}]`, from `gh pr list --head <head> --state <state> --json url,headRefOid`.
  - `github.open_pull_request(path: pathlib.Path, head: str, title: str, body: str) -> str` returns the URL, from `gh pr create --head <head> --title <title> --body-file -`. It raises `ValueError` if `head` doesn't start with `repos.BRANCH_PREFIX`.
  - No merge function exists, on purpose (D3).

- [ ] **Step 1: Failing tests**
  - `test_push_publishes_the_ticket_branch`: the origin has `sdlc/issue-1` after a commit and a push.
  - `test_push_again_updates_the_remote_branch`: a second commit and push, and the origin's `sdlc/issue-1` equals the local head.
  - `test_pull_requests_lists_by_branch_and_state`: the args include `"--head", "sdlc/t1", "--state", "merged"` and `cwd` is the path.
  - `test_open_pull_request_returns_the_url_and_sends_the_body`: stdout `"Creating…\nhttps://github.com/o/r/pull/9\n"` → that URL, with `input` equal to the body.
  - `test_open_pull_request_refuses_a_branch_outside_the_pipelines`: `head="main"` raises `ValueError`.
- [ ] **Step 2:** Run them → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS, then the full suite.
- [ ] **Step 5: Commit** `feat: push a ticket's branch and open its pull request through gh`

### Task 5: `pull-request` and `merge` stages, new routing

**Files:**
- Modify: `src/ticket_tracking/schema.py` (`Stage.PULL_REQUEST = "pull-request"`, `Stage.MERGE = "merge"`), `src/pipeline/routing.py`, `src/wiring.py` (`make_stages`)
- Create: `src/pipeline/stages/pull_request.py`, `src/pipeline/stages/merge.py`
- Test: create `tests/test_pull_request_stages.py`; update `tests/test_routing.py`, `tests/test_orchestrator.py` (stage sequences now end `…, KNOWLEDGE_UPDATE, PULL_REQUEST, MERGE`) and `tests/test_dashboard.py` (board columns gain `"pull-request"`, `"merge"`)

**Interfaces:**
- Consumes: Task 4's `Repos.push`, `github.pull_requests` and `github.open_pull_request`.
- Produces:
  - `routing.PIPELINE` = design, orientation, code, review, knowledge-update, pull-request, merge.
  - `STAGE_STATUS`: everything up to and including pull-request is `IN_PROGRESS`; merge is `IN_REVIEW`.
  - `PullRequestStage(clones: repos.Repos)` has outputs `("pull-requests.json", "pull-requests.md")`.
  - `MergeStage(clones: repos.Repos)` has outputs `("merge.md",)`.
  - Both read the services from `base.json` (no runner, so they are `BaseStage`s) and call `clones.checkout(service, ticket.id)` before reading a head.

**Behaviour:**
- **`PullRequestStage`:**
  - For each service whose head differs from its `base.json` commit: push. Reuse the open PR for the branch if there is one; otherwise open a new one.
  - **Title:** `ctx.ticket.title` with `\b[A-Z]{2,}-\d+\b` removed and whitespace collapsed.
  - **Body:** `code.md`'s `## Summary`, then `review.md`, then links to the Linear documents in `documents.json` (document URLs only, never the issue URL), then the line "Opened by the pipeline. A person reviews and merges; merging deploys."
  - Writes `{service: url}` and a Markdown list.
  - A `RuntimeError`/`ValueError` gives `fatal=True`.
- **`MergeStage`:**
  - A service is merged when any `merged` PR from the branch has `headRefOid ==` its current head.
  - **Not all merged:** return `questions=[ "Review and merge these pull requests, then reply here. To ask for changes instead, comment on the PR and move this ticket to In Progress with what to change:\n- <service>: <url>" ]`. Open and closed-unmerged PRs are both listed as waiting.
  - **All merged:** write `merge.md` listing the merged URLs; success. The orchestrator then moves the ticket to In Testing (`FINAL_STATUS`).
  - Moving the ticket back to In Progress at `merge` already loops back to `REWORK` (Code) through `_first_stage`. No change there.

- [ ] **Step 1: Failing tests** (fixtures copied from `tests/test_code_stages.py`; `gh` faked by monkeypatching the two `github` functions)
  1. `test_changed_service_is_pushed_and_gets_one_pull_request`
  2. `test_an_open_pull_request_is_reused_after_rework` (new commit pushed, nothing created)
  3. `test_pull_request_title_drops_linear_identifiers` (`"PUR-695 BE: tiles show 0"` → `"BE: tiles show 0"`)
  4. `test_pull_request_body_never_links_the_ticket` (no `linear.app/…/issue/` and no identifier)
  5. `test_merge_waits_with_the_pull_request_links_until_merged`
  6. `test_merge_finishes_when_the_current_head_was_merged`
  7. `test_merge_of_an_older_head_does_not_count` (Review Focus 2)
  8. `test_a_closed_unmerged_pull_request_is_still_waiting` (Review Focus 1)
  9. `test_a_gh_failure_halts_the_ticket` (`fatal`, error text kept)
  10. In `tests/test_routing.py`: `test_only_the_merge_stage_runs_in_review`, plus the existing "every routed status change is legal" test still passing.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement and wire both stages in `make_stages`. **Step 4:** Run → PASS, then the full suite.
- [ ] **Step 5: Commit** `feat: open pull requests before In Review and move to In Testing only once a person merged them`

---

## Phase 3: root cause analysis with read-only dev databases

**Maintainer prerequisite:** create a read-only Postgres role per dev database, with only `SELECT` granted and `ALTER ROLE <role> SET default_transaction_read_only = on`. Put each URL in `.env` as `RCA_<NAME>_DB_URL`, e.g. `RCA_GOLD_DEV_DB_URL`. Tell the implementer the names only.

### Task 6: `psycopg` and `[databases]` config

**Files:**
- Modify: `pyproject.toml` (`uv add "psycopg[binary]>=3.2"`), `src/config.py`, `config.toml`, `.env.example`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `config.DatabaseSettings(env: str, description: str)` (frozen dataclass) and `Settings.databases: dict[str, DatabaseSettings]`.
  - `AgentSettings.databases: tuple[str, ...]`, from `[agents.<name>] databases = [...]`.
- `config.toml` gains a commented example, `# [databases.gold_dev]` with `env = "RCA_GOLD_DEV_DB_URL"` and `description = "dev gold layer (ps_gold_candidate)"`. `.env.example` gains `RCA_GOLD_DEV_DB_URL=`.

- [ ] **Step 1: Failing tests**
  - `test_database_needs_its_url_variable_in_the_environment`: `pytest.raises(ValueError, match="RCA_GOLD_DEV_DB_URL")`, and the message never contains a value.
  - `test_agent_databases_must_be_configured_databases`.
  - `test_no_databases_section_means_none`.
- [ ] **Steps 2–4:** FAIL → implement → PASS, then the full suite.
- [ ] **Step 5: Commit** `feat: configure read-only databases by env variable name`

### Task 7: `ReadOnlyDatabase`

**Files:**
- Create: `src/databases.py`
- Test: `tests/test_databases.py` (mocks `psycopg.connect`)

**Interfaces:**
- Produces: `class ReadOnlyDatabase(name: str, url: str, timeout_seconds: int = 30, max_rows: int = 200)`, with:
  - `check() -> None`: raises `RuntimeError` naming the role fix when `SHOW default_transaction_read_only` isn't `on`.
  - `query(sql: str) -> str`: a Markdown table, or `"query failed: <primary message>"`. Raises `ValueError` for a statement it refuses.
- **Rules:**
  - One statement only: one trailing `;` is allowed and any other `;` is refused.
  - The first keyword must be `select`, `with`, `explain`, `show`, `table` or `values`.
  - Each query runs in a fresh connection with `read_only = True` and `statement_timeout`, and fetches at most `max_rows + 1` rows (it says "first 200 rows" when cut).
  - Logs `db_query` with `database`, `sql_sha256`, `rows` and `duration_ms`, never the SQL text's results or the URL.
  - `psycopg.Error` → only `error.diag.message_primary` or the class name.

- [ ] **Step 1: Failing tests**
  - `test_query_runs_read_only_with_a_timeout_and_returns_a_table`
  - `test_query_refuses_a_write` (`"DELETE FROM t"`)
  - `test_query_refuses_a_second_statement` (`"SELECT 1; DROP TABLE t"`)
  - `test_query_cuts_rows_at_the_limit`
  - `test_a_failure_never_shows_the_url`: the URL `postgresql://u:s3cret@h/db` and a connect error whose text contains it; neither the returned text nor `caplog.text` contains `"s3cret"` or `"@h"`.
  - `test_check_rejects_a_role_that_can_write`
- [ ] **Steps 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** At startup (`wiring`, where runners are built), call `check()` once for every database an agent uses, so a writable role stops the poller loudly. Add a test in `tests/test_wiring.py`.
- [ ] **Step 6: Commit** `feat: read-only database access with SELECT-only, read-only transactions and capped rows`

### Task 8: The `query` tool for agents

**Files:**
- Modify: `src/agents/claude_code.py`, `src/agents/loop.py`, `src/agents/tools.py`, `src/wiring.py` (`make_runner(agent, repo_settings, databases)`)
- Test: `tests/test_claude_code.py`, `tests/test_loop.py`, `tests/test_wiring.py`

**Interfaces:**
- Consumes: Task 7's `ReadOnlyDatabase.query`.
- Produces: both runners take `databases: dict[str, ReadOnlyDatabase] | None`.
  - **Claude Code:** passes `mcp_servers={"db": claude_agent_sdk.create_sdk_mcp_server("db", tools=[query])}` and allows `"mcp__db__query"`, where the tool's input is `{"database": str, "sql": str}`.
  - **`Workspace`:** gains a `query_db(database, sql)` tool, listed only when databases are given.
  - A `ValueError` from `query` goes back to the model as text, like other tool errors.
- [ ] **Step 1: Failing tests**
  - `test_claude_code_offers_the_query_tool_only_with_databases`
  - `test_loop_routes_query_db_to_the_named_database`
  - `test_query_db_on_an_unknown_database_is_a_tool_error`
  - `test_make_runner_gives_an_agent_only_its_own_databases`
- [ ] **Steps 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Commit** `feat: agents configured with databases get a read-only query tool`

### Task 9: RCA stage

**Files:**
- Modify:
  - `src/ticket_tracking/schema.py` (`Stage.RCA = "rca"`)
  - `src/pipeline/routing.py`
  - `src/pipeline/orchestrator.py` (calls `next_stage(stage, ctx.ticket.type)`)
  - `src/pipeline/stages/checkouts.py` (`_service_docs` treats a missing `change-plan.json` as no paths)
  - `src/pipeline/stages/design.py` (one bug-specific bullet)
  - orientation/code/review/knowledge-update (add `"rca.md"` to the documents they read and, in Knowledge Update, to `docs/features/<id>.md`)
  - `src/wiring.py`, `config.toml` (`[agents.rca]` on `claude-opus-5-5`, `max_turns = 60`, `allowed_commands = ["git log", "git blame", "git show"]`, `databases = [...]`)
- Create: `src/pipeline/stages/rca.py`, `validation/rca-schema.json`
- Test: create `tests/test_rca_stage.py`; update `tests/test_routing.py`

**Interfaces:**
- Routing:
  - `PIPELINE` inserts `RCA` after `DESIGN`.
  - `ONLY_FOR: dict[Stage, set[TicketType]] = {Stage.RCA: {TicketType.BUG}}`.
  - `next_stage(current, ticket_type: TicketType | None)` skips stages whose `ONLY_FOR` excludes the type.
  - `ON_FAILURE[RCA] = DESIGN`; `GATED[RCA] = {"senior_agent", "human"}`; `PUBLISHED[RCA] = "Root cause"`; `STAGE_STATUS[RCA] = IN_PROGRESS`.
- `rca-schema.json` requires:
  - `symptom` (str), `reproduced` (bool), `reproduction` (str)
  - `root_cause` {`service`, `file`, `symbols[]`, `explanation`}
  - `evidence[]` (min 1) of {`kind`: test|query|trace|code|commit, `detail`}
  - `introduced_by` (str|null), `blast_radius` (str)
  - `fix_type`: code|data_or_ops, `fix_direction` (str)
  - `services[]` (min 1), `confidence`: verified|plausible
- `RCAStage(checkouts.CheckoutStage)` has outputs `("rca.json", "rca.md")`.

**Behaviour (the stage enforces, the prompt asks):**
- **How it runs:** prepare, then baseline, then the agent runs with `edit=True`. The prompt includes spec.md and design.md, the service docs, and each configured database name with its description (never the URL). The pipeline commits `Reproduce: <title>`.
- **Reproduced:** if `reproduced` is true, the suites must show a failure the baseline didn't have; otherwise fatal "the reproduction test passes; the bug is not reproduced".
- **Plausible cause:** `confidence == "plausible"` sets `needs_human`.
- **No code fix:** `fix_type == "data_or_ops"` writes `rca.md` and returns fatal `"No code change fixes this: <fix_direction>"`. The halt comment carries it.
- **Service the design missed:** `services` not within design.json's services gives a non-fatal error naming the service, so `ON_FAILURE` reruns Design with it.
- **Missing evidence:** no evidence possible → the agent asks (questions), never guesses.
- **Design prompt (bugs):** "For a Bug the cause is not known yet: list every service that may hold it in `services`, write the approach as 'Root cause analysis decides the fix', and choose no fix."

- [ ] **Step 1: Failing tests**
  - `test_a_bug_runs_rca_after_design` and `test_other_types_never_run_rca`
  - `test_rca_commits_the_reproduction_test`
  - `test_reproduced_without_a_new_failure_halts`
  - `test_plausible_cause_needs_a_human`
  - `test_data_or_ops_cause_halts_with_the_fix_direction`
  - `test_cause_outside_the_designs_services_reruns_design`
  - `test_rca_without_root_cause_breaks_the_contract`
  - `test_rca_prompt_names_databases_but_never_their_urls`
- [ ] **Steps 2–4:** FAIL → implement → PASS, then the full suite.
- [ ] **Step 5: Commit** `feat: RCA stage proves a bug's cause with a reproduction test and read-only dev queries`

### Task 10: RCA eval case

**Files:** `evals/cases.py`, `evals/fixtures/orders_drops_last.py` (orders-service's `list_orders` returning `orders[:-1]`), `tests/test_evals.py`
- [ ] Add the case `finds_the_planted_bug`, built like `plans_the_orders_page`. It passes when `rca.json`'s `root_cause.symbols` contains `"list_orders"` and `reproduced` is true. `tests/test_evals.py` checks the harness with a fake agent. Run `uv run pytest tests/test_evals.py -q` → PASS. The live eval (billed) is in Task 12.
- [ ] **Commit** `test: eval case for RCA on a planted bug`

---

## Phase 4: record, prove, finish

### Task 11: Docs

- [ ] **`docs/build_steps.md`:**
  - **1a table:** In Progress→In Review is triggered by "pull requests opened (pull-request stage)". In Review→In Testing is triggered by "a person merged every PR (merge stage)". The stage↔status table moves review and knowledge-update under In Progress, and pull-request and merge under In Review.
  - **5c/5d:** mark "no PR yet" as superseded by Phase 2.
  - **Step 7:** built as the pull-request + merge stages; services deploy themselves on merge; the pipeline never merges, dispatches or deploys (D3). 7a–7c are dropped; 7e is replaced by `src/retrieval.py`.
  - **Step 9 table:** statuses per D1.
  - **Step 11:** rewrite with D4–D6 (Design → RCA for bugs, dev-only read-only DBs, two layers), replacing "No logs or observability integration … evidence is what the reporter puts in the ticket".
  - Add the Task 1–3 fixes as Step 12 "PUR-695 findings".
- [ ] **`CLAUDE.md`:**
  - Ticket state machine paragraph: In Review = PRs open.
  - Conventions:
    - one bullet for the pull-request/merge stages
    - one for `dev_commands`
    - one for `[databases]` (dev only, read-only role + read-only transactions, URLs only in env)
    - one for stage replies.
- [ ] **`README.md`:** the stage list and status.
- [ ] **`.sdlc/handoff/TODO.md`:** replace "GitHub / Step 7, last, if at all" with this plan's Task 12/13.
- [ ] Verify: `grep -n "no PR yet\|future scope" docs/build_steps.md` shows only the lines marked superseded.

### Task 12: Live checks (maintainer-run; nothing here merges or dispatches)

1. Start Docker Desktop. Run `PYTHONPATH=. uv run python .sdlc/handoff/verify_suites.py repo-map.yaml .sdlc/verify ps-analytics-backend` → passes.
2. In Linear, add the Stage-group labels `pull-request`, `merge` and `rca`. → verify: `set_stage` works on a test ticket.
3. **PUR-695:** move it to In Progress with the comment "Tests never ran (Docker was down); run them and fix what fails."
   - It loops back to Code. In the Code session transcript, `go test`/`gofmt` are allowed.
   - Review and Knowledge Update run.
   - `pull-request` opens one PR in ps-analytics-backend (that repo runs no `pull_request` workflow), and the ticket moves to In Review.
   - You review and merge on GitHub (merging to main deploys, which is your call), then reply on the ticket → In Testing.
4. **A question in a gate reply:** ask one in the change-plan gate on a test ticket → an `Anton:` answer comment appears, and the plan doc has no Q&A.
5. **RCA:** a Bug ticket on dev data (e.g. a staleness case like PUR-695's 2026-11-20 gap) → `rca.md` cites the queries it ran; `.sdlc/events.db` has `db_query` events and no URL. Run `grep -r "RCA_" .sdlc/tickets` → nothing.
6. Run `uv run python -m evals finds_the_planted_bug` (billed) → PASS.

### Task 13: The rest of the project (separate plans, in this order)

From `.sdlc/handoff/TODO.md`, unchanged by this plan:
1. `claude setup-token` in `.env`; prove an agent runs in the container.
2. Concurrency with the agent view (`feat/concurrency` exists; merge `main` into it, add the agent view, then decide whether to merge).
3. EC2 deployment of the pipeline itself: the image needs Go, golangci-lint, Node and Docker access for the Postgres and Go suites. This is a manual deploy of the orchestrator, not a GitHub workflow.
4. lenel-data-pipeline: its team applies `lenel-data-pipeline-conftest.patch` and fixes its 10 stale tests. With Task 1, its unrunnable baseline now halts tickets that touch it, instead of excusing them.

**Not planned (YAGNI):** the provider-by-provider live check and history compaction (Step 3a "Open"), deploy reporting back to Linear (7c), and code-map CI (7e, replaced by retrieval).
