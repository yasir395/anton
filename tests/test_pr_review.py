import logging
from unittest import mock

import claude_agent_sdk
import jsonschema
import pytest

from src import findings
from src import github
from src import logs
from src import pr_review
from src.agents import base_runner
from src.ticket_tracking import schema

PR = github.PullRequest(
    repo="org/orders",
    number=7,
    title="Show the order count (PUR-720)",
    url="https://github.com/org/orders/pull/7",
    body="Adds the count.",
    branch="yasir/pur-720-order-count",
    head="abc123",
)
FINDING = {
    "title": "Count ignores paging",
    "severity": "High",
    "verified": True,
    "file": "app.py",
    "line": 12,
    "problem": "Shows 50 on page 2.",
    "fix": "Use total.",
}
CANDIDATE = {k: v for k, v in FINDING.items() if k != "verified"}
REVIEW = {
    "findings": [FINDING],
    "recommendation": "Fix the Critical and High findings before merging.",
}


class FakeRunner(base_runner.AgentRunner):
    """Triage answers `needed`; reviewers report `found` or fail; checks pass.

    `crash_on` raises for any prompt holding it, like a dying CLI.
    """

    def __init__(self, found=(CANDIDATE,), needed=True, error=None):
        self.found = list(found)
        self.needed = needed
        self.error = error
        self.crash_on = None
        self.prompts = []
        self.schemas = []

    def run(self, prompt, cwd, schema=None, edit=False):
        self.prompts.append(prompt)
        self.schemas.append(schema)
        if self.crash_on and self.crash_on in prompt:
            raise claude_agent_sdk.ProcessError("cli died")
        properties = schema["properties"]
        if "review" in properties:
            return base_runner.AgentResult(
                {"review": self.needed, "reason": "a bump"}
            )
        if "valid" in properties:
            return base_runner.AgentResult({"valid": True, "reason": "real"})
        if self.error:
            return base_runner.AgentResult(None, error=self.error)
        return base_runner.AgentResult({"findings": self.found})


@pytest.fixture
def gh(monkeypatch, tmp_path):
    fake = mock.Mock()
    fake.review_requests.return_value = [PR]
    fake.checkout.return_value = tmp_path
    fake.diff.return_value = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "+count = len(page)\n"
    )
    fake.conversation.return_value = ""
    for name in (
        "review_requests",
        "checkout",
        "diff",
        "conversation",
        "post_review",
    ):
        monkeypatch.setattr(github, name, getattr(fake, name))
    return fake


def make_reviewer(tmp_path, runner=None, ticket=None, roles=None):
    tracker = mock.Mock()
    tracker.get_ticket_by_id.return_value = ticket
    tracker.get_background.return_value = []
    runner = runner or FakeRunner()
    return (
        pr_review.PRReviewer(runner, tracker, tmp_path, "org", roles),
        runner,
        tracker,
    )


def test_schema_is_valid_json_schema():
    jsonschema.Draft202012Validator.check_schema(findings.CONTRACT.schema)


def test_render_groups_findings_by_severity_in_the_review_format():
    low = {**FINDING, "title": "Rename", "severity": "Low", "verified": False}

    text = findings.render(
        {"findings": [low, FINDING], "recommendation": "Fix 1 before merging."}
    )

    assert text == (
        "### 1. Count ignores paging — High · Verified\n"
        "`app.py:12`\n"
        "**Problem:** Shows 50 on page 2.\n"
        "**Fix:** Use total.\n"
        "\n### 2. Rename — Low · Plausible\n"
        "`app.py:12`\n"
        "**Problem:** Shows 50 on page 2.\n"
        "**Fix:** Use total.\n"
        "\nFix 1 before merging.\n"
    )


def test_render_without_findings_says_so():
    text = findings.render({"findings": [], "recommendation": "Merge."})

    assert text == "No issues found.\n\nMerge.\n"


def test_requested_review_is_posted(gh, tmp_path):
    reviewer, runner, _ = make_reviewer(tmp_path)

    reviewer.review_requested()

    gh.review_requests.assert_called_with("org")
    gh.post_review.assert_called_once_with(
        PR, "Anton: " + findings.render(REVIEW)
    )
    assert all("+count = len(page)" in prompt for prompt in runner.prompts)
    assert all("Adds the count." in prompt for prompt in runner.prompts)


def test_pull_request_gets_every_reviewer_but_the_spec_one(gh, tmp_path):
    reviewer, runner, _ = make_reviewer(tmp_path, FakeRunner(found=[]))

    reviewer.review(PR)

    # One triage, then the panel; nothing found, so nothing to check.
    assert len(runner.prompts) == 1 + len(findings.REVIEWERS)


def test_reviewers_get_the_docs_over_the_changed_files(gh, tmp_path):
    (tmp_path / "CLAUDE.md").write_text("rules")
    reviewer, runner, _ = make_reviewer(tmp_path)

    reviewer.review(PR)

    assert "- CLAUDE.md\n" in runner.prompts[-1]


def test_prompt_carries_the_whole_github_conversation(gh, tmp_path):
    gh.conversation.return_value = "**bob** (comment, t):\nWhy a new table?"
    reviewer, runner, _ = make_reviewer(tmp_path)

    reviewer.review(PR)

    gh.conversation.assert_called_once_with(PR)
    assert all(
        "## Conversation, oldest first\n**bob** (comment, t):\nWhy a new table?"
        in prompt
        for prompt in runner.prompts
    )


def test_prompt_says_when_there_is_no_conversation(gh, tmp_path):
    reviewer, runner, _ = make_reviewer(tmp_path)

    reviewer.review(PR)

    assert "## Conversation, oldest first\n(none)" in runner.prompts[0]


def test_no_agent_gets_a_schema_naming_its_draft(gh, tmp_path):
    # The Claude Code CLI rejects a --json-schema that names its draft.
    reviewer, runner, _ = make_reviewer(tmp_path)

    reviewer.review(PR)

    assert all("$schema" not in schema for schema in runner.schemas)


def test_review_events_are_stamped_with_the_pull_request(gh, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(logs.ContextFilter())
    reviewer, _, _ = make_reviewer(tmp_path)

    reviewer.review_requested()
    logging.getLogger("after").warning("unrelated")

    posted = next(r for r in caplog.records if r.msg == "pr_review_posted")
    unrelated = caplog.records[-1]
    assert (posted.ticket_id, posted.ticket_title) == (
        PR.url,
        "PR: Show the order count (PUR-720)",
    )
    assert not hasattr(unrelated, "ticket_id")


def test_prompt_carries_the_linked_ticket(gh, tmp_path):
    ticket = schema.Ticket(
        "id-1", "Order count", "Show N orders", schema.TicketStatus.IN_REVIEW
    )
    reviewer, runner, tracker = make_reviewer(tmp_path, ticket=ticket)

    reviewer.review_requested()

    tracker.get_ticket_by_id.assert_called_once_with("PUR-720")
    assert "## Ticket PUR-720: Order count\nShow N orders" in runner.prompts[0]


def test_prompt_carries_the_tickets_parent_and_documents(gh, tmp_path):
    ticket = schema.Ticket(
        "id-1", "Order count", "Show N orders", schema.TicketStatus.IN_REVIEW
    )
    reviewer, runner, tracker = make_reviewer(tmp_path, ticket=ticket)
    tracker.get_background.return_value = [
        schema.Background("Parent PUR-700: Orders page", "Pages of 50."),
        schema.Background("Design", "Counts come from the API."),
    ]

    reviewer.review_requested()

    tracker.get_background.assert_called_once_with("PUR-720")
    assert (
        "## The ticket's parent and documents\n"
        "### Parent PUR-700: Orders page\nPages of 50.\n\n"
        "### Design\nCounts come from the API.\n\n"
    ) in runner.prompts[0]


def test_triage_runs_on_its_own_model(gh, tmp_path):
    cheap = FakeRunner()
    reviewer, runner, _ = make_reviewer(tmp_path, roles={"triage": cheap})

    reviewer.review(PR)

    assert len(cheap.prompts) == 1
    assert all("review" not in s["properties"] for s in runner.schemas)


def test_pull_request_triage_skips_is_never_reviewed(gh, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    reviewer, runner, _ = make_reviewer(tmp_path, FakeRunner(needed=False))

    reviewer.review_requested()
    reviewer.review_requested()

    gh.post_review.assert_not_called()
    assert len(runner.prompts) == 1
    assert any(r.msg == "pr_review_skipped" for r in caplog.records)


def test_failed_review_posts_nothing_and_is_not_retried(gh, tmp_path):
    reviewer, runner, _ = make_reviewer(tmp_path, FakeRunner(error="max turns"))

    reviewer.review_requested()
    calls = len(runner.prompts)
    reviewer.review_requested()

    gh.post_review.assert_not_called()
    assert len(runner.prompts) == calls


def test_new_commit_after_a_failure_is_reviewed(gh, tmp_path):
    runner = FakeRunner(error="max turns")
    reviewer, _, _ = make_reviewer(tmp_path, runner)
    reviewer.review_requested()

    runner.error = None
    gh.review_requests.return_value = [
        github.PullRequest(**{**vars(PR), "head": "def456"})
    ]
    reviewer.review_requested()

    gh.post_review.assert_called_once()


def test_agent_crash_on_one_pull_request_does_not_stop_the_others(gh, tmp_path):
    other = github.PullRequest(**{**vars(PR), "number": 8, "url": "u8"})
    gh.review_requests.return_value = [PR, other]
    reviewer, runner, _ = make_reviewer(tmp_path)
    runner.crash_on = PR.url

    reviewer.review_requested()

    gh.post_review.assert_called_once_with(
        other, "Anton: " + findings.render(REVIEW)
    )


def test_broken_pull_request_does_not_stop_the_others(gh, tmp_path):
    other = github.PullRequest(**{**vars(PR), "number": 8, "url": "u8"})
    gh.review_requests.return_value = [PR, other]
    gh.checkout.side_effect = [RuntimeError("clone failed"), tmp_path]
    reviewer, _, _ = make_reviewer(tmp_path)

    reviewer.review_requested()

    gh.post_review.assert_called_once_with(
        other, "Anton: " + findings.render(REVIEW)
    )
