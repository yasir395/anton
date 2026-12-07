# Linear branches, a quiet ticket, clean commits — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Tickets run on their Linear branch with Linear's automation moving them forward, the Linear thread shows only documents and questions, change requests come from GitHub reviews while the ticket stays In Review, and each PR gets one commit per round.

**Architecture:** Ticket identity (`identifier`, `branch_name`, comment ids) comes from Linear at the boundary. `Repos` works on a named branch and squashes unpushed commits. Pipeline-only notes (gate notes, loop-back reasons, GitHub review comments) move from Linear comments to scratch, read by agents through `TicketContext`. The merge stage polls GitHub reviews silently, and the poller checks waiting merges each poll without blocking other tickets.

**Tech Stack:** Python 3.13, pytest, ruff, pyright, `gh` CLI, git, Linear GraphQL (gql).

**Spec:** `docs/superpowers/specs/2026-11-23-pipeline-noise-design.md`

## Global Constraints

- Never merge, never run a GitHub workflow, never push `main`/`master`/`dev`/`develop` or a service's default branch, never force-push.
- Never `git add` or commit in ai-sdlc without asking the maintainer; tasks end with green checks, not commits.
- Never print or read env values.
- Pipeline comments on Linear and GitHub start `Anton: ` (Linear: `linear.PIPELINE_PREFIX`).
- Code style per `CLAUDE.md` (Google style, ruff, complexity ≤ 10, classes own helpers, rules as data, `logger.info("snake_case", extra=...)` on every new boundary).
- Every task ends with: `uv run ruff format . && uv run ruff check . && uv run pyright && uv run pytest -q` all green.
- Run `gitnexus_impact` on each existing symbol before editing it and report HIGH/CRITICAL to the maintainer.
- In-flight `sdlc/<uuid>` tickets (PUR-695) are not migrated.

## Review Focus

1. A ticket waiting at `merge` for days must not stop Todo tickets being picked up (Task 3 test `test_waiting_merge_does_not_block_todo`).
2. Linear's automation moving the ticket to In Review / In Testing before the pipeline does must never raise `InvalidStateError` (Task 3 tests).
3. After a human-gate rejection and rerun, the gate must ask again, not re-read the old rejection reply now that no gate notes are posted (Task 4 `test_rejection_then_rerun_asks_again`).
4. A rework push squashes only commits not yet on `origin/<branch>`, and no git call ever carries `--force` (Task 2 tests).
5. The pipeline's own `Anton:` PR comments and reviews are never change requests, and one review is handled once across polls (Task 6 tests).

---

### Task 1: Ticket identity from Linear

**Files:**
- Modify: `src/ticket_tracking/schema.py` (`Ticket`, `Comment`)
- Modify: `src/ticket_tracking/linear.py` (`_TICKET_FIELDS`, `get_comments`, `_to_comment`, `_to_ticket`)
- Test: `tests/test_linear.py`

**Interfaces:**
- Produces: `schema.Ticket.identifier: str = ""`, `schema.Ticket.branch_name: str = ""` (appended after `awaiting_reply`); `schema.Comment.id: str = ""` (appended after `by_pipeline`).

- [ ] **Step 1: Failing tests** in `tests/test_linear.py`, mocking `_execute` as the file already does:
  - `test_ticket_has_identifier_and_branch_name`: an issue payload with `"identifier": "PUR-7"`, `"branchName": "yasir/pur-7-fix-login"` → `ticket.identifier == "PUR-7"` and `ticket.branch_name == "yasir/pur-7-fix-login"`.
  - `test_comments_carry_their_ids`: comment nodes `{"id": "c1", "body": "Anton: hi", "createdAt": "..."}` and `{"id": "c2", "body": "ok", ...}` → `[c.id for c in comments] == ["c1", "c2"]`, by_pipeline `[True, False]`.
- [ ] **Step 2:** `uv run pytest tests/test_linear.py -q` → both FAIL.
- [ ] **Step 3:** Add `identifier` and `branchName` to `TicketFields`; add `id` to the `IssueComments` nodes; `_to_comment(self, node: dict) -> schema.Comment` takes the node and sets `id`; `_to_ticket` maps `identifier`, `branchName`. Update existing test payloads that now miss these keys.
- [ ] **Step 4:** Task checks green.

### Task 2: Branches, squash and GitHub reviews (`repos`, `github`)

**Files:**
- Modify: `src/repos.py`, `src/github.py`
- Test: `tests/test_repos.py`, `tests/test_github.py`

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `repos.PROTECTED_BRANCHES = frozenset({"main", "master", "dev", "develop"})`; `BRANCH_PREFIX` and `Repos.branch` are deleted.
  - `Repos.default_branch(service: str) -> str` (from `git symbolic-ref --short refs/remotes/origin/HEAD`, minus `origin/`).
  - `Repos.checkout(service: str, branch: str) -> pathlib.Path` (was `ticket_id`). The WIP-commit guard becomes `current != branch and current != self.default_branch(service)`.
  - `Repos.push(service: str, branch: str) -> None`: raises `ValueError` if `branch in PROTECTED_BRANCHES` or `branch == self.default_branch(service)`; same explicit refspec, no `--force`.
  - `Repos.squash(service: str, branch: str, base: str, subject: str) -> str | None`: squashes the commits since the last pushed commit (`refs/remotes/origin/<branch>` if it exists, else `base`) into one commit with message `subject` + blank line + `- <subject>` per squashed commit, oldest first, skipping subjects starting `WIP:`. Returns the new head, or None when there is nothing unpushed. Uses `git reset --soft <from>` then `commit`.
  - `github.open_pull_request(path, head, title, body)`: guard becomes `head in repos.PROTECTED_BRANCHES` → `ValueError`.
  - `@dataclasses.dataclass class github.Review: id: int; login: str; state: str; body: str; comments: list[str]` (each `"<path:line>: <body>"`, via `_where`).
  - `github.reviews(path: pathlib.Path, number: int) -> list[Review]`: submitted reviews of PR `number` (skip those without `submitted_at`), each with its inline comments (`pull_request_review_id == review.id`). Uses `gh api repos/{owner}/{repo}/...` with `cwd=path` (gh fills owner/repo); give `_items` a `cwd: pathlib.Path | None = None` parameter.
  - `github.comment(path: pathlib.Path, number: int, body: str) -> None`: `gh pr comment <n> --body-file -`, `cwd=path`.

- [ ] **Step 1: Failing tests** (real git in `tmp_path` like the existing repos tests, with a bare origin):
  - `test_checkout_creates_named_branch_from_default`: `checkout("svc", "yasir/pur-7-x")` → `git branch --show-current == "yasir/pur-7-x"`.
  - `test_push_refuses_protected_and_default` (parametrize `"main"`, `"dev"`, and the clone's default) → `pytest.raises(ValueError)`.
  - `test_squash_before_first_push_folds_all`: base + 3 commits (`Reproduce: x`, `Add y`, `WIP: z`) → one commit since base; message body has `- Reproduce: x` and `- Add y`, not `WIP`.
  - `test_squash_after_push_keeps_pushed_commits`: squash+push, then 2 new commits, squash again → `git log base..HEAD` has 2 commits; the first is unchanged.
  - `test_squash_with_nothing_unpushed_returns_none`.
  - `test_no_git_call_forces` : patch `Repos._git` with a spy around a full checkout/commit/squash/push cycle → no arg contains `--force`.
  - github (mock `_gh` like the existing tests): `test_reviews_groups_inline_comments`, `test_reviews_skips_pending`, `test_open_pull_request_refuses_protected` (parametrize `main`, `dev`).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the interfaces above. Update callers in the same task so the suite stays green: `checkouts.CheckoutStage.prepare` (`checkout(service, ctx.ticket.branch_name)`), `pull_request.changed_services`, `PullRequestStage.run`, `MergeStage._merged` (`ctx.ticket.branch_name` wherever `branch(ctx.ticket.id)` was). Existing tests that build `Ticket(...)` for these stages set `branch_name="t-branch"`.
- [ ] **Step 4:** Task checks green.

### Task 3: Status rules, branch resolution, finished marker, poller

**Files:**
- Modify: `src/pipeline/routing.py`, `src/ticket_tracking/fsm.py`, `src/pipeline/orchestrator.py`, `src/poller.py`
- Test: `tests/test_routing.py`, `tests/test_fsm.py`, `tests/test_orchestrator.py`, `tests/test_poller.py`

**Interfaces:**
- Consumes: `Ticket.branch_name` (Task 1).
- Produces:
  - `routing.ALSO_RUNS_IN: dict[Stage, set[TicketStatus]]` = `{CODE, REVIEW, KNOWLEDGE_UPDATE, PULL_REQUEST: {IN_REVIEW, IN_TESTING}, MERGE: {IN_TESTING}}` with a comment: a rework from GitHub reviews keeps the ticket where Linear's automation put it; Design, RCA and Orientation always move it back to In Progress.
  - `fsm.start_stage`: no status change when `ticket.state == STAGE_STATUS[stage]` or `ticket.state in ALSO_RUNS_IN.get(stage, set())`.
  - `fsm.change_status`: returns without calling the client when `ticket.state == to_state` (Linear already moved it).
  - `Orchestrator._implement` resolves the branch before any stage: scratch `branch.txt` if present, else `ticket.branch_name`; empty → `halt(ticket, "Linear gave no branch name")`; writes `branch.txt`; sets `ctx.ticket.branch_name`. (`_start_fresh` already deletes it.)
  - `Orchestrator.FINISHED = "finished"`; `_finish` writes `scratch/<id>/finished` last; `Orchestrator.finished(ticket: schema.Ticket) -> bool`; the rework branch of `_first_stage` deletes the marker.
  - `Poller.poll_once() -> None`: one `get_assigned_tickets()` call; first runs every ticket from `waiting_merges(tickets)` through `_implement_or_hold`, then `pick_up_next_ticket(tickets)` and runs it. `run()` calls `poll_once()` in its loop.
  - `Poller.waiting_merges(tickets: list[Ticket]) -> list[Ticket]`: stage `MERGE`, state In Review or In Testing, not `awaiting_reply`, not `pipeline.finished(ticket)`.
  - `Poller.pick_up_next_ticket(tickets: list[Ticket]) -> Ticket | None`: as today but takes the list and excludes tickets at stage `MERGE` in In Review/In Testing.

- [ ] **Step 1: Failing tests:**
  - fsm: `test_start_rework_stage_keeps_in_review` (ticket In Review, `start_stage(CODE)` → `update_ticket_status` not called); `test_start_design_from_in_review_moves_to_in_progress`; `test_start_merge_in_testing_keeps_it`; `test_change_status_to_current_is_noop`.
  - orchestrator: `test_branch_from_linear_saved_and_reused` (second run with a different `branch_name` keeps the saved one); `test_no_branch_name_halts`; `test_finish_writes_marker`; `test_rework_from_in_progress_clears_marker`.
  - poller: `test_waiting_merge_does_not_block_todo` (one In Review ticket at MERGE + one Todo → both implemented in one `poll_once`); `test_finished_in_testing_ticket_not_resumed`; `test_unverified_in_testing_merge_is_checked`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; update existing poller tests to `poll_once` / `pick_up_next_ticket(tickets)`.
- [ ] **Step 4:** Task checks green.

### Task 4: A quiet Linear thread

**Files:**
- Modify: `src/pipeline/base_stage.py` (`TicketContext`), `src/pipeline/orchestrator.py` (`_review`, `_loop_back`, `halt`), `src/pipeline/gates/human.py`, `src/pipeline/stages/drafting.py`, `src/pipeline/stages/code.py` and `knowledge_update.py` (instruction text only)
- Test: `tests/test_orchestrator.py`, `tests/test_drafting.py`, `tests/test_human_gate.py` (or where `HumanGate` is tested today)

**Interfaces:**
- Produces on `TicketContext` (scratch-backed; none match a `{stage}-*` glob, so loop-backs keep them):
  - `add_note(self, text: str) -> None` / `notes(self) -> list[str]` — `pipeline-notes.json`, a JSON list, oldest first.
  - `answered(self) -> set[str]` / `mark_answered(self, ids: abc.Iterable[str]) -> None` — `answered.json`.
- `drafting.thread(ctx)` returns the tagged comments, then `## Pipeline notes` with each note when any exist.
- `Drafter.draft`: `unanswered = [c for c in ctx.comments if not c.by_pipeline and c.id not in ctx.answered()]`. Appends `REPLY_RULE` plus a `## Comments to answer` list only when `unanswered` is non-empty; after the agent ran (any outcome but an agent error) `ctx.mark_answered(c.id for c in unanswered)`. `_follow_up` news also includes notes past `earlier["notes_seen"]` (new key in `sessions.json`, default 0).
- `drafting.MAX_QUESTIONS = 5`, `drafting.MAX_QUESTION_CHARS = 400`: more or longer questions are a contract error sent back through the existing repair run ("ask at most 5 questions of one or two sentences").
- Orchestrator: a gate's change notes and `_loop_back`'s message go to `ctx.add_note(...)` and a log event (`gate_notes`, `stage_loop_back` already exists); neither calls `comment_on_ticket` or appends to `ctx.comments`. `halt` posts `The pipeline stopped: <first line of reason, cut to 300 chars>` and logs the full reason.
- `HumanGate.check`: finds its newest request (newest pipeline comment starting with `_header(stage)`), takes the human replies after it, drops those up to the id saved in scratch `human-gate.json` (`{stage: last consumed comment id}`); none left → ask again. On a verdict it saves the newest reply's id. Pipeline comments after the request (replies, other stages) no longer reset it.
- Code and Knowledge Update instructions: replace "Comments marked [pipeline] include review findings…" with "Pipeline notes list review findings, gate notes and test failures from earlier runs, and GitHub review comments; fix every one." Code adds: "When the notes hold GitHub review comments, write the summary as one line per review comment saying what you changed, and answer any question asked there."

- [ ] **Step 1: Failing tests:**
  - `test_gate_rejection_posts_nothing_and_notes_it` (client `comment_on_ticket` not called; `ctx.notes()[-1]` holds the notes).
  - `test_loop_back_posts_nothing`.
  - `test_halt_posts_one_short_line` (a 5,000-char multi-line reason → posted body ≤ 330 chars, one line).
  - `test_rejection_then_rerun_asks_again` (request, human "change X", verdict rejects; same comments, check again → returns a `request`).
  - `test_stage_reply_after_request_does_not_reset_gate` (request, pipeline reply, human "approved" → approved).
  - drafting: `test_reply_rule_only_with_unanswered_comments`; `test_comment_answered_once` (two drafts in a row: the second prompt has no `Comments to answer`); `test_thread_includes_notes`; `test_six_questions_repaired`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; update tests that asserted the old posted notes.
- [ ] **Step 4:** Task checks green.

### Task 5: Commit messages and the pull-request stage

**Files:**
- Modify: `src/pipeline/stages/checkouts.py`, `code.py`, `knowledge_update.py`, `pull_request.py`
- Test: `tests/test_code_stages.py`, `tests/test_pull_request_stages.py`

**Interfaces:**
- Consumes: `Repos.squash`, `Repos.push(service, branch)`, `github.comment` (Task 2); `Ticket.identifier` (Task 1).
- Produces:
  - `checkouts.commit_message(summary: str) -> str`: subject = the summary's first line, cut at a word to ≤ 72 chars; then a blank line and the full summary.
  - Code commits `commit_message(answer["summary"])`; Knowledge Update commits `commit_message("Knowledge update: " + update["summary"])`. RCA keeps `Reproduce: ` subjects.
  - `PullRequestStage.run`, per changed service: `squash(service, branch, bases[service], f"{identifier}: {title}")`, then `push`, then reuse or open the PR. Title `f"{ctx.ticket.identifier}: {ctx.ticket.title}"`. Body: Code's summary, the review, the document links; `_IDENTIFIER` and all stripping are deleted. Then for each service in scratch `github-reviews.json` → `reply_to` (written by Task 6), post `github.comment(path, number, f"Anton: addressed in {sha}\n\n{code summary}")` and clear `reply_to`.

- [ ] **Step 1: Failing tests:**
  - `test_commit_message_cuts_subject` ("A" * 100 + " tail" → subject ≤ 72, body has the full text).
  - `test_code_commit_uses_summary` (subject from the agent's summary, not the ticket title).
  - `test_pull_request_title_names_identifier` (`"PUR-7: Fix login"`).
  - `test_pull_request_squashes_before_push` (fake `Repos`: `squash` called before `push`).
  - `test_rework_replies_on_reviewed_pr` (`github-reviews.json` with `reply_to: {"svc": 12}` → `github.comment` called with `addressed in`; `reply_to` empty after).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; delete identifier-stripping tests.
- [ ] **Step 4:** Task checks green.

### Task 6: Merge stage: silent wait, GitHub change requests, replies

**Files:**
- Modify: `src/pipeline/base_stage.py` (`StageResult.waiting`), `src/pipeline/orchestrator.py`, `src/pipeline/stages/merge.py`, `src/wiring.py`, `src/pipeline/routing.py` (comment on `ON_FAILURE[MERGE]`)
- Test: `tests/test_pull_request_stages.py`, `tests/test_orchestrator.py`, `tests/test_wiring.py`

**Interfaces:**
- Consumes: `github.reviews`, `github.comment`, `github.pull_requests` (Task 2); `TicketContext.add_note/answered/mark_answered` (Task 4).
- Produces:
  - `StageResult.waiting: bool = False`: the orchestrator returns quietly (log `stage_waiting_quietly`), no comment, no label.
  - `MergeStage(clones: repos.Repos, runner: base_runner.AgentRunner)`; `wiring.make_stages` passes the `review` agent's runner. `ASK`, `_MERGED`, `_ASKED`, `_changes_asked` are deleted.
  - Scratch `github-reviews.json`: `{"handled": [review ids], "reply_to": {service: pr number}}`.
  - `MergeStage.run` order: (1) all merged (today's `_merged`) → write `merge.md`, success. (2) New reviews on each open PR (`github.reviews`, not handled, body not starting `Anton:`): a review with inline comments or state `CHANGES_REQUESTED` is a change request; all of them are noted in one `ctx.add_note` (`GitHub review by <login> on <service> PR #<n>:` + body + inline comments), marked handled, `reply_to[service] = number`, and the stage returns `success=False, error="changes requested in GitHub reviews; see the pipeline notes"` (non-fatal: `ON_FAILURE[MERGE] = CODE`). (3) Otherwise, summary-only reviews and unanswered Linear comments are answered by one runner call (schema `{"ticket_reply": str, "pr_replies": {review id: str}}`, prompt: the reviews, the comments, `pull-requests.md`, "answer briefly; change nothing"); PR replies posted with `github.comment` prefixed `Anton: `, the ticket reply returned as `result.reply`; reviews marked handled, comments `mark_answered`. (4) Return `waiting=True` with the run's usage.

- [ ] **Step 1: Failing tests** (mock `github` functions and the runner):
  - `test_merge_waits_silently` (open PR, no reviews → `waiting`, no questions, client not called).
  - `test_inline_review_sends_to_code` (review with one inline comment → error result, note contains the path:line and text, `reply_to` set).
  - `test_changes_requested_without_inline_sends_to_code`.
  - `test_pipeline_review_ignored` (body `Anton: ...` → waiting).
  - `test_review_handled_once` (same review on the second run → waiting, runner not called).
  - `test_summary_only_review_gets_pr_reply` (`github.comment` called once, no note).
  - `test_linear_comment_in_review_gets_one_reply` (`result.reply` set; second run → none).
  - orchestrator: `test_waiting_result_posts_nothing`; `test_github_change_request_reworks_in_review` (ticket In Review: Code starts without a status change, via Task 3's rule).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Task checks green.

### Task 7: Docs

**Files:**
- Modify: `docs/build_steps.md` (Step 1a table rows for In Review/In Testing; Step 7 paragraph; checkouts paragraph's `sdlc/<ticket-id>`), `CLAUDE.md` (conventions: branch, pull-request stage, "never the Linear identifier", In Review rework), `README.md` if it names `sdlc/` or `merged`.

- [ ] **Step 1:** Rewrite those passages to the spec (Linear branch name; automation moves forward, pipeline verifies and alone moves back; GitHub reviews drive rework In Review; quiet thread; one commit per round; no force-push).
- [ ] **Step 2:** `grep -rn "sdlc/<ticket\|reply \`merged\`\|never the Linear identifier\|BRANCH_PREFIX" docs CLAUDE.md README.md src` → only historical "superseded" mentions remain.
- [ ] **Step 3:** Task checks green; `gitnexus_detect_changes()` lists only the symbols in Tasks 1–6.

### Task 8: Maintainer's live setup (not code)

- [ ] Linear team settings → Workflow → GitHub: "PR opened → In Review", "PR merged → In Testing"; leave other triggers unset.
- [ ] Decide PUR-695 (merge PR #177 and finish by hand, or close it and redo as a new ticket).
- [ ] A new small ticket end to end; check: branch name matches Linear, ticket moves by itself on PR open/merge, thread has only review requests/questions/replies, one commit on the PR, an inline GitHub comment produces one new commit and one `addressed in` reply with the ticket still In Review.
