# Linear branches, a quiet ticket, clean commits

Decided with the maintainer 2026-11-23, from the PUR-695 run (38 pipeline
comments, 40k characters; PR #177 with 8 commits for one small change; a
`sdlc/<uuid>` branch Linear could not link).

## Why

The maintainer reviews tickets in Linear and pull requests on GitHub. Both
must show only what a person needs: the documents to approve, the
questions to answer, and a pull request that reads like a person wrote it.
Linear's own GitHub automation should move tickets forward, as it does for
hand-worked tickets.

## Goals

1. **Linear branch and automation.** Each ticket's changes live on the
   ticket's Linear branch name (Linear's `branchName`, e.g.
   `yasir/pur-695-...`) in every service. The pull request title carries
   the identifier so Linear links it. Linear's team automation (set by the
   maintainer, not the pipeline) moves the ticket: PR opened → In Review,
   PR merged → In Testing.
2. **A quiet ticket.** The thread holds only: review requests (short, with
   document links), questions, one reply per human comment, and halts.
3. **Clean commits.** One commit per changed service when a pull request
   first opens; one commit per rework run after that.

## Non-goals and anti-goals

- No migration of in-flight `sdlc/<uuid>` branches; PUR-695 is decided
  separately (merge it or redo it as a new ticket).
- No new Linear document for pipeline notes. Gate notes and loop-back
  reasons are not shown in Linear at all.
- Anti-goal: the pipeline still never merges, never runs a workflow, never
  pushes to `main`/`dev` or any branch other than the ticket's own, and
  never force-pushes a branch whose pull request is open.
- Anti-goal: an agent losing a gate's critique or a loop-back's reason
  because it left the thread.

## 1. Linear branch and automation

**Who moves the ticket.** The automation moves it forward only. The
pipeline verifies before it moves, moves only when the ticket is not
already there, and is the only one that moves it back (gate rejection,
rework). A move the automation made is never treated as illegal.

- **Branch.** `schema.Ticket` gains `branch_name` (Linear `branchName` in
  `TicketFields`). `Repos.branch` and every caller use it instead of
  `sdlc/<ticket-id>`. `github.open_pull_request` and `Repos.push` refuse
  any head other than the ticket's branch name (replacing the `sdlc/`
  prefix check), and always refuse `main`, `master`, `dev` and each
  service's default branch.
- **pull-request stage.** Title: the ticket title prefixed with the
  identifier (`PUR-695: <title>`); stop stripping identifiers from title
  and body. Body: Code's summary and the document links. After opening (or
  reusing) each service's PR, it checks every PR exists on GitHub; only
  then does the ticket go to In Review, skipped if Linear already moved it.
- **merge stage.** Verifies every service's PR is merged with today's
  check (merged PR head contains the branch head, fetched as
  `pull/<n>/head`). When all are, the ticket goes to In Testing, skipped
  if Linear already moved it. It no longer asks the maintainer to reply
  `merged` (`ASK`, `_MERGED`, `_changes_asked` go); it waits silently and
  re-checks on each poll.
- **Change requests come from GitHub only, and the ticket stays In
  Review.** Code review happens on GitHub. The pipeline opens PRs as the
  maintainer's `gh` user, and GitHub forbids an author to "Request
  changes" or "Approve", so the maintainer can only leave "Comment"
  reviews. On each poll the merge stage reads every open PR's submitted
  reviews:
  - A review by anyone but the pipeline (its comments start `Anton: `)
    that has inline comments, or whose state is `CHANGES_REQUESTED`
    (a teammate), is a change request. Its summary and inline comments
    (path, line, text) are written to scratch for Code, and the stages
    Code → Review → Knowledge Update → pull-request run again **with the
    ticket staying In Review** (`STAGE_STATUS` does not force In Progress
    on a rework from `merge`). The round lands as one new commit on the
    same PR, then the merge stage waits again.
  - Afterwards the pipeline posts one short PR comment: `Anton: addressed
    in <sha>` followed by Code's summary, which the Developer is told to
    write per review comment and to answer any questions in the review.
  - A "Comment" review with only a summary (no inline comments, e.g.
    "LGTM" or a question) is not a change request: it gets one PR reply
    from the Reviewer agent, nothing else.
  - Handled review ids are kept in scratch `reviews.json`; a review is
    handled once.
  - Linear comments while In Review get one reply and never start rework.
- **Moves back to In Progress are rare.** The pipeline moves an In Review
  ticket back only when a rework cannot be done inside the open PRs (a
  gate or Code sends it to Design, Orientation or RCA). A tester moving an
  In Testing ticket back to In Progress still sends it to Code (today's
  `routing.REWORK`); that move is a person's.
- **Poller.** Today it never resumes In Testing tickets. It now also
  resumes In Testing tickets whose stage is `merge` (the automation moved
  them before the merge stage verified); every other In Testing ticket
  stays the tester's.
- **FSM.** No new transitions needed (In Progress → In Review → In
  Testing, and back to In Progress, already exist). Moving to the status
  the ticket already has is a no-op, not an error.
- **Docs.** `docs/build_steps.md` Step 7 and the CLAUDE.md conventions
  (branch `sdlc/<ticket-id>`, "never the Linear identifier") are rewritten
  to this decision.

## 2. A quiet ticket

| Comment | Change |
|---|---|
| Replies | One per human comment. Linear comment ids are read (`schema.Comment.id`); scratch `answered.json` lists answered ids. A stage is asked to reply only when unanswered human comments exist, and the prompt names them. |
| Gate change notes | Not posted. Appended to scratch `pipeline-notes.md` and logged as an event. |
| "X runs again" notices | Not posted. Appended to `pipeline-notes.md` and logged. |
| Review requests | Two or three lines: what to approve, how to reply, document links. Nothing pasted. |
| Questions | At most five per ask, one or two sentences each, enforced in the answer schema / validation (the agent is asked again if it exceeds). |
| Halts | Kept: one line, why it stopped and what the person must do. |

**Agents still see everything.** Every prompt that today reads `[pipeline]`
comments for gate notes and loop-back reasons reads `pipeline-notes.md`
instead (a "## Pipeline notes" section, newest last). A loop-back deletes a
stage's outputs, never `pipeline-notes.md` or `answered.json`.

## 3. Clean commits

- Each Code and Knowledge Update run's commit message is written from that
  run: subject from the agent's summary (one line, ≤ 72 chars), body the
  rest. No more identical "<ticket title>" subjects.
- **Before the PR first opens**, the pull-request stage squashes each
  service's branch to one commit since its `base.json` commit, message:
  the ticket title, then a short list of what changed. RCA's `Reproduce:`
  commit is folded in. It pushes normally; nothing is ever force-pushed
  (see "One commit per round" below).
- **After the PR is open**, nothing already pushed is rewritten. Each
  rework round adds one commit with its own message; the maintainer
  squash-merges on GitHub.

## Approaches considered

- Ticket moves: (A) automation moves, pipeline follows; (B) pipeline
  moves, automation as backup; **chosen: automation moves forward,
  pipeline verifies before moving and alone moves back** (maintainer).
- Rework commits: (A) new commits on top after the PR opens; (B) always
  squash and force-push. **Chosen A**: keeps review history and any
  commits the reviewer pushed.
- Change requests while In Review: a Linear comment (any, or with the
  ticket moved to In Progress), or GitHub reviews. **Chosen: GitHub only,
  ticket stays In Review** (maintainer: code review happens on GitHub).
  Rule: inline comments or `CHANGES_REQUESTED` mean change; summary-only
  reviews get a reply (maintainer approved).
- Gate notes: a "Pipeline notes" Linear document, or a one-line pointer
  comment. **Chosen: neither**; Linear shows only documents and questions.

## Calls made after the builder check (author's, open to correction)

- **Partial merge in In Testing.** If Linear moved the ticket to In
  Testing but not every service's PR is merged yet (multi-service ticket),
  the merge stage keeps waiting silently in In Testing; `start_stage`
  accepts In Review or In Testing for `merge`. If a merged PR's head lacks
  the branch head (commits after the merge), the pull-request stage opens
  a new PR for the rest, with the ticket staying where it is.
- **Finished tickets.** `_finish` writes a `finished` marker in scratch
  after moving to In Testing; the poller resumes In Testing tickets at
  `merge` only without it. (Not "remove the stage label": a tester moving
  the ticket back to In Progress needs the `merge` label to send it to
  Code.) Rework from that move deletes the marker.
- **Waiting never blocks other tickets.** Tickets waiting at `merge` are
  checked on every poll before a working ticket is picked, so a ticket
  waiting days for review never starves Todo tickets.
- **One commit per round, never a force-push.** The pull-request stage
  squashes only the local commits not yet on the remote into one commit
  per service, then pushes normally. Before the first PR that is the whole
  branch (RCA's `Reproduce:` commit included); after that it is one rework
  round (Code, its retries and Knowledge Update together); after a merged
  or closed PR it is only the new work. Per-run commit messages feed the
  squashed message's change list. `--force-with-lease` is not needed.
- **Answered comments.** Each human comment is "new" to exactly one stage
  run: the first that runs after it is posted. That run may reply to it;
  its id then goes into `answered.json` whether or not it replied, and
  later runs see it only as history. The human gate stops relying on gate
  notes being the newest pipeline comment and compares a hash of the
  artifacts it last asked about (in scratch) instead.
- **Branch name fixed on first use.** The ticket's `branchName` is read
  when the ticket is picked up and saved in scratch `branch.txt`; a later
  title edit in Linear does not move the work.

## Left to the builder

File layout of the new scratch files, the exact review-request wording,
how the merge stage's silent wait is expressed (it must not post on each
poll), and test structure.
