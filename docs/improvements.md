# Improvements ledger

What each pipeline run taught us. After a ticket finishes or halts, run
`uv run python -m src.retro 7` and add a row for each anomaly or slow spot
that is not here yet; change a row's state when it is fixed. A finding stays
`open` until a later run shows it gone.

States: `open`, `fixed` (commit or step), `verified` (a later run confirmed it),
`wontfix` (with the reason).

| # | Seen | Ticket | Finding | Root cause | Fix | State |
|---|---|---|---|---|---|---|
| 1 | 2026-12-01 | PUR-886, 889 | Code reran three times after the merge | Linear's "PR opened" rule moved the ticket to In Progress; read as a person's rework | `Orchestrator._sent_back` (Step 16) | fixed d74219d |
| 2 | 2026-12-01 | PUR-886, 889 | Several replies to one comment | Gate approval and each parallel Developer answered | Step 16 item 2 | fixed d74219d |
| 3 | 2026-12-01 | PUR-886 | Code blamed for Docker stopping | A check that cannot run counted as a regression | `CodeStage._cannot_run` (Step 16) | fixed d74219d |
| 4 | 2026-12-02 | PUR-889 | 9.3 h on hold overnight | Claude Code process crashed once | Crash and `git fetch` run once more (Step 16) | fixed d74219d |
| 5 | 2026-12-01 | PUR-886, 889 | Orientation halted 4 times on its contract | Question limits and the contracts rule checked only after the answer | Limits in the answer schema; `contracts: []` | fixed |
| 6 | 2026-12-01 | PUR-886, 889, 931 | Agents ran out of turns (3 halts) | 30 turns for Orientation and the gate, 60 for RCA | 60 and 120 | fixed 6dccc01 |
| 7 | 2026-12-02 | all | Code runs the same suites up to 4 times, 8–9 min each | Run after the agents repeats their answer checks | Passed checks reused per tree (Step 17) | fixed, verify on next run |
| 8 | 2026-12-02 | PUR-931 | 13 min of baseline before RCA started | Five services' checks ran one after the other | Services run at once (Step 17) | fixed, verify on next run |
| 9 | 2026-12-02 | all | Go suite takes 395 s every run; 63 s with a build cache | `docker run --rm` drops Go's build cache | Add `-v ps-analytics-gocache:/root/.cache/go-build` to the repo map's `test_command` (maintainer) | open |
| 10 | 2026-12-02 | all | ~1.5 min before Code's agent starts, unexplained | No timing logged | `checkouts_prepared`, `code_searched`, `check_finished` events (Step 17) | open: read the next run |
| 11 | 2026-12-01 | PUR-889 | Design, gate, Orientation, gate ran again (~25 min) | Orientation's question changed the spec, which only Design may edit; the gate found the stale spec later | Send the ticket to Design as soon as such an answer arrives | open: design first |
| 12 | 2026-12-01 | PUR-886, 889 | Senior gate rejected 10 drafts (Design 4, Orientation 4, Knowledge Update 2) | Drafts invented requirements or misread the code; the gate was right each time | Give the drafter the gate's checks as a self-review | open: design first |
| 13 | 2026-12-02 | PUR-931 | A run out of turns halts and wastes the run ($4.40) | No last answer asked for | Resume once: "answer now with what you have" | open |
| 14 | 2026-12-02 | PUR-931 | Docker down found 13 min into the baseline | No preflight | Check Docker before the checks when a command uses it | open |
| 15 | 2026-12-02 | PUR-931 | Design asked about a screenshot it cannot see | Linear images are not downloaded | Put the ticket's images in scratch | open |
| 16 | 2026-12-02 | all | Dashboard cost about twice the real cost | A resumed session reports its whole usage each run | Record each run's increase | open |
| 17 | 2026-12-02 | PUR-889 | Review reran on an unchanged diff | No check that the diff changed | Skip Review when the diff is the one it passed | open |
| 18 | 2026-12-02 | PUR-931 | RCA asked a person for a log line and a database row | No dev database or CloudWatch access configured | Set `[databases]` credentials (maintainer) | open |
| 19 | 2026-12-02 | fe-poc | `npm run lint` runs twice per check set; `npm ci` reinstalls every time | `test_command` includes the lint; `npm ci` | Drop the lint from `test_command`; `npm install --prefer-offline` (maintainer) | open |
| 20 | 2026-12-02 | all | No check ran integration tests | Too long for `test_command`, which runs many times per ticket | `integration-test` stage, once before the pull requests (Step 18); needs `integration_command` in the repo map and the Linear label | fixed, verify on next run |
| 21 | 2026-12-19 | PR review: kafka-producer#6, silver#96, 102, 118, 119, 120 | 35 of 56 first reviews found nothing; teammates then found a retry loop, design-scope bugs, a High boundary bug, an Airflow trigger rule | Reviewer sees only the ticket description, not the parent ticket or designs; no focus on failure modes (retries, timeouts, DAG rules, missing-key defaults) | Parent ticket and ticket/project documents in `PRReviewer._ticket` (`get_background`): `pr_review/applies-the-parent-design` failed before, passes after. No failure-modes reviewer: `pr_review/flags-the-endless-retry` passes without it; each finding now logs its `reviewer` | fixed (design context); failure modes: watch the next PRs |
| 22 | 2026-12-19 | PR review: silver#119, reports#66 | Same finding posted twice (#1 High, #2 Medium); one raised 4 times in a round | `Panel._unique` keys on file and line only | One Haiku call (`roles.dedupe`, `Panel._merged`) groups candidates by problem before the check; live on PR 119's pair and PR 108's five distinct findings it grouped right ($0.009) | fixed, verify: `review_findings_merged` on the next PRs |
| 23 | 2026-12-19 | PR review: all | Re-reviews cost $279 of $504 (median $5.57 vs $3.52 first); Opus xhigh $428; 6 reviews hit the 5-hour limit | Each re-review reads the whole diff again, generated files included (PR 218: $84) | Re-review the diff since the last reviewed head, full diff as context; drop generated files; measure with item 21's evals | open: evals first |
| 24 | 2026-12-19 | PR review: ps-analytics#218 | Review attached to a newer commit than it read (1 of 96) | `checkout` and `diff` take the latest head; `post_review` pins no commit | Check out `pr.head`; diff from the compare API at `pr.head` (matches `gh pr diff` on silver#124); post through the reviews API with `commit_id` | fixed, verify: every review's `commit_id` equals its logged `head` |
| 25 | 2026-12-19 | all | `TransportAlreadyConnected` (5 polls, 1 review) | Poller and reviewer threads share one gql transport | The reviewer gets its own `LinearAPIClient` (`main._linear_client`); live: two threads on one client failed 15 of 30 calls, on two clients none | fixed |
| 26 | 2026-12-19 | PR review: all | Retro shows none of the 96 reviews | `retro` drops `https://` ticket ids | `retro.Reviews`: reviews and re-reviews with cost, findings per reviewer, duplicates merged, failures; on the log it matches the manual count (96 reviews, $504) | fixed |
| 27 | 2026-12-19 | PUR-886, 889 | Merge replies posted as "Anton: Anton: …" (4 times) | The agent's reply opened with the prefix and `comment_on_ticket` added it again; GitHub replies the same | The client and `MergeStage._post` add the prefix only when the text lacks it | fixed |
