"""The pull-request and merge stages, on real git repos with gh faked."""

import json
import subprocess

import pytest

from src import github
from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline import routing
from src.pipeline.stages import merge
from src.pipeline.stages import pull_request
from src.ticket_tracking import schema

URL = "https://github.com/o/orders/pull/1"


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def origin(tmp_path):
    path = tmp_path / "origin"
    path.mkdir()
    git(path, "init", "--initial-branch", "main")
    (path / "app.py").write_text("x = 1\n")
    git(path, "add", "--all")
    git(path, "commit", "--message", "init")
    return path


@pytest.fixture
def clones(tmp_path, origin):
    repo_map = {
        "services": {
            "orders": {"repo": str(origin), "responsibility": "x", "owns": []}
        }
    }
    return repos.Repos(tmp_path / "repos", repo_map)


@pytest.fixture
def ctx(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "code.md").write_text("## Summary\nx is 2.\n\n## Commits\n- a")
    (scratch / "review.md").write_text("No blocking findings.")
    (scratch / "documents.json").write_text(
        json.dumps(
            {"design": {"id": "d", "url": "https://linear.app/doc/d", "x": 1}}
        )
    )
    ticket = schema.Ticket(
        "issue-1",
        "Set x",
        None,
        schema.TicketStatus.IN_PROGRESS,
        identifier="PUR-1",
        branch_name="yasir/pur-1-a",
    )
    return base_stage.TicketContext(ticket, scratch)


class FakeGh:
    """Stands in for gh: pull requests by state, and the ones opened."""

    def __init__(self):
        self.merged = []
        self.open = []
        self.closed = []
        self.created = []
        self.comments = []
        self.reviews = {}
        self.error = None

    def pull_requests(self, path, head, state):
        if self.error:
            raise self.error
        return getattr(self, state)

    def comment(self, path, number, body):
        self.comments.append((number, body))

    def list_reviews(self, path, number):
        return self.reviews.get(number, [])

    def open_pull_request(self, path, head, base, title, body):
        self.created.append(
            {"head": head, "base": base, "title": title, "body": body}
        )
        self.open.append({"url": URL, "headRefOid": "new"})
        return URL


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(github, "pull_requests", fake.pull_requests)
    monkeypatch.setattr(github, "open_pull_request", fake.open_pull_request)
    monkeypatch.setattr(github, "comment", fake.comment)
    monkeypatch.setattr(github, "reviews", fake.list_reviews)
    return fake


def changed(ctx, clones, text="x = 2\n"):
    """Commits `text` on the ticket's branch; records its base once."""
    path = clones.checkout("orders", ctx.ticket.branch_name)
    base_path = ctx.scratch_dir / "base.json"
    if not base_path.exists():
        base_path.write_text(json.dumps({"orders": clones.head("orders")}))
    (path / "app.py").write_text(text)
    return clones.commit("orders", text)


def test_changed_service_is_pushed_and_gets_one_pull_request(
    ctx, clones, gh, origin
):
    changed(ctx, clones)

    result = pull_request.PullRequestStage(clones).run(ctx)

    assert result.success
    head = clones.head("orders")
    assert git(origin, "rev-parse", "yasir/pur-1-a").strip() == head
    [created] = gh.created
    assert created["head"] == "yasir/pur-1-a"
    assert created["base"] == "main"
    saved = json.loads((ctx.scratch_dir / "pull-requests.json").read_text())
    assert saved == {"orders": URL}
    assert URL in (ctx.scratch_dir / "pull-requests.md").read_text()


def test_pull_request_squashes_each_service_into_one_commit(
    ctx, clones, gh, origin
):
    changed(ctx, clones)
    changed(ctx, clones, "x = 3\n")
    base = json.loads((ctx.scratch_dir / "base.json").read_text())["orders"]

    pull_request.PullRequestStage(clones).run(ctx)

    log = git(origin, "log", "--format=%B%x00", f"{base}..yasir/pur-1-a")
    messages = [m.strip() for m in log.split("\x00") if m.strip()]
    assert messages == ["PUR-1: Set x\n\n- x = 2\n- x = 3"]


def test_an_open_pull_request_is_reused_after_rework(ctx, clones, gh, origin):
    changed(ctx, clones)
    pull_request.PullRequestStage(clones).run(ctx)
    first = clones.head("orders")
    for name in pull_request.PullRequestStage.outputs:
        (ctx.scratch_dir / name).unlink()
    gh.created = []
    changed(ctx, clones, "x = 3\n")

    pull_request.PullRequestStage(clones).run(ctx)

    assert gh.created == []
    head = clones.head("orders")
    assert git(origin, "rev-parse", "yasir/pur-1-a").strip() == head
    assert git(origin, "rev-parse", "yasir/pur-1-a~1").strip() == first
    saved = json.loads((ctx.scratch_dir / "pull-requests.json").read_text())
    assert saved == {"orders": URL}


def test_pull_request_title_names_the_ticket(ctx, clones, gh):
    changed(ctx, clones)

    pull_request.PullRequestStage(clones).run(ctx)

    assert gh.created[0]["title"] == "PUR-1: Set x"


def test_pull_request_body_has_the_summary_review_and_documents(
    ctx, clones, gh
):
    changed(ctx, clones)

    pull_request.PullRequestStage(clones).run(ctx)

    body = gh.created[0]["body"]
    assert "x is 2." in body
    assert "No blocking findings." in body
    assert "https://linear.app/doc/d" in body


def test_rework_replies_on_the_reviewed_pull_request(ctx, clones, gh):
    changed(ctx, clones)
    (ctx.scratch_dir / "github-reviews.json").write_text(
        json.dumps({"handled": [5], "reply_to": {"orders": 1}})
    )

    pull_request.PullRequestStage(clones).run(ctx)

    [(number, body)] = gh.comments
    assert number == 1
    assert body.startswith(f"Anton: addressed in {clones.head('orders')}")
    assert "x is 2." in body
    saved = json.loads((ctx.scratch_dir / "github-reviews.json").read_text())
    assert saved == {"handled": [5], "reply_to": {}}


def test_service_the_ticket_did_not_change_gets_no_pull_request(
    ctx, clones, gh
):
    clones.checkout("orders", ctx.ticket.branch_name)
    (ctx.scratch_dir / "base.json").write_text(
        json.dumps({"orders": clones.head("orders")})
    )

    result = pull_request.PullRequestStage(clones).run(ctx)

    assert result.success
    assert gh.created == []


def test_a_gh_failure_halts_the_ticket(ctx, clones, gh):
    changed(ctx, clones)
    gh.error = RuntimeError("gh pr list failed: offline")

    result = pull_request.PullRequestStage(clones).run(ctx)

    assert result.fatal
    assert "offline" in (result.error or "")


def opened(ctx):
    (ctx.scratch_dir / "pull-requests.json").write_text(
        json.dumps({"orders": URL})
    )


def merged(clones, origin, sha, number=1):
    """GitHub's view of a merged pull request whose head is `sha`."""
    clones.push("orders", "yasir/pur-1-a")
    git(origin, "update-ref", f"refs/pull/{number}/head", sha)
    return {"url": URL, "headRefOid": sha, "number": number}


class ReplyRunner(base_runner.AgentRunner):
    """Answers the merge stage's replies; records each prompt."""

    def __init__(self, output=None, error=None):
        self.output = output or {"ticket_reply": "", "pr_replies": {}}
        self.error = error
        self.prompts = []

    def run(self, prompt, cwd, schema=None, edit=False, resume=None):
        self.prompts.append(prompt)
        return base_runner.AgentResult(self.output, error=self.error)


def stage(clones, runner=None):
    return merge.MergeStage(clones, runner or ReplyRunner())


def waiting_on_review(ctx, clones, gh, *found):
    """An open, unmerged pull request #1 with `found` reviews."""
    changed(ctx, clones)
    opened(ctx)
    gh.open = [{"url": URL, "headRefOid": "x", "number": 1}]
    gh.reviews = {1: list(found)}


def review(review_id=7, state="COMMENTED", body="", comments=(), trusted=True):
    return github.Review(
        review_id, "yasir", state, body, list(comments), trusted
    )


def test_merge_waits_silently_until_merged(ctx, clones, gh):
    runner = ReplyRunner()
    waiting_on_review(ctx, clones, gh)

    result = stage(clones, runner).run(ctx)

    assert result.waiting
    assert not result.success
    assert not result.questions
    assert result.reply is None
    assert runner.prompts == []
    assert not (ctx.scratch_dir / "merge.md").exists()


def test_merge_finishes_when_the_current_head_was_merged(
    ctx, clones, gh, origin
):
    head = changed(ctx, clones)
    opened(ctx)
    gh.merged = [merged(clones, origin, head)]

    result = stage(clones).run(ctx)

    assert result.success
    assert f"orders: {URL}" in (ctx.scratch_dir / "merge.md").read_text()


def test_merge_of_an_older_head_does_not_count(ctx, clones, gh, origin):
    old = changed(ctx, clones)
    gh.merged = [merged(clones, origin, old)]
    changed(ctx, clones, "x = 3\n")
    opened(ctx)

    result = stage(clones).run(ctx)

    assert result.fatal
    assert "no open pull request" in (result.error or "")


def test_a_pull_request_closed_unmerged_halts_the_ticket(ctx, clones, gh):
    head = changed(ctx, clones)
    opened(ctx)
    gh.closed = [{"url": URL, "headRefOid": head}]

    result = stage(clones).run(ctx)

    assert result.fatal
    assert "orders has no open pull request" in (result.error or "")


def test_merge_gh_failure_halts_the_ticket(ctx, clones, gh):
    changed(ctx, clones)
    opened(ctx)
    gh.error = RuntimeError("gh pr list failed: offline")

    result = stage(clones).run(ctx)

    assert result.fatal
    assert "offline" in (result.error or "")


def test_merge_counts_commits_a_reviewer_added_on_github(
    ctx, clones, gh, origin
):
    changed(ctx, clones)
    on_github = changed(ctx, clones, "x = 3\n")
    gh.merged = [merged(clones, origin, on_github)]
    git(clones.path("orders"), "reset", "--hard", "HEAD~1")
    opened(ctx)

    result = stage(clones).run(ctx)

    assert result.success


def reviews_file(ctx):
    return json.loads((ctx.scratch_dir / "github-reviews.json").read_text())


def test_inline_review_comments_send_the_work_to_code(ctx, clones, gh):
    waiting_on_review(
        ctx, clones, gh, review(comments=["app.py:1: Name it total."])
    )

    result = stage(clones).run(ctx)

    assert not result.success
    assert not result.fatal
    assert not result.waiting
    assert "GitHub reviews" in (result.error or "")
    [note] = ctx.notes()
    assert "GitHub review by yasir on orders PR #1" in note
    assert "app.py:1: Name it total." in note
    assert reviews_file(ctx) == {"handled": [7], "reply_to": {"orders": 1}}


def test_changes_requested_without_inline_comments_send_to_code(
    ctx, clones, gh
):
    waiting_on_review(
        ctx, clones, gh, review(state="CHANGES_REQUESTED", body="Use v2.")
    )

    result = stage(clones).run(ctx)

    assert "GitHub reviews" in (result.error or "")
    assert "Use v2." in ctx.notes()[0]


def test_the_pipelines_own_review_is_ignored(ctx, clones, gh):
    runner = ReplyRunner()
    waiting_on_review(
        ctx,
        clones,
        gh,
        review(body="Anton: ### 1. Bug", comments=["app.py:1: Anton: x"]),
    )

    result = stage(clones, runner).run(ctx)

    assert result.waiting
    assert runner.prompts == []


def test_a_review_from_outside_the_repo_is_ignored(ctx, clones, gh):
    runner = ReplyRunner()
    waiting_on_review(
        ctx, clones, gh, review(comments=["app.py:1: x"], trusted=False)
    )

    result = stage(clones, runner).run(ctx)

    assert result.waiting
    assert runner.prompts == []
    assert ctx.notes() == []


@pytest.mark.parametrize(
    ("state", "body"),
    [
        ("APPROVED", ""),
        ("APPROVED", "LGTM"),
        ("COMMENTED", ""),
        ("DISMISSED", ""),
    ],
)
def test_reviews_asking_nothing_get_no_reply(ctx, clones, gh, state, body):
    runner = ReplyRunner()
    waiting_on_review(ctx, clones, gh, review(state=state, body=body))

    result = stage(clones, runner).run(ctx)

    assert result.waiting
    assert runner.prompts == []
    assert gh.comments == []
    assert reviews_file(ctx)["handled"] == [7]


def test_a_review_is_handled_once(ctx, clones, gh):
    waiting_on_review(ctx, clones, gh, review(comments=["app.py:1: Fix."]))
    stage(clones).run(ctx)
    runner = ReplyRunner()

    result = stage(clones, runner).run(ctx)

    assert result.waiting
    assert runner.prompts == []
    assert len(ctx.notes()) == 1


def test_summary_only_review_gets_one_reply_on_the_pull_request(
    ctx, clones, gh
):
    runner = ReplyRunner(
        {"ticket_reply": "", "pr_replies": {"7": "It deploys on merge."}}
    )
    waiting_on_review(ctx, clones, gh, review(body="When does it deploy?"))

    result = stage(clones, runner).run(ctx)

    assert result.waiting
    assert gh.comments == [(1, "Anton: It deploys on merge.")]
    assert "When does it deploy?" in runner.prompts[0]
    assert ctx.notes() == []
    assert reviews_file(ctx)["handled"] == [7]


def test_a_reply_already_marked_as_the_pipelines_is_marked_once(
    ctx, clones, gh
):
    runner = ReplyRunner(
        {"ticket_reply": "", "pr_replies": {"7": "Anton: On merge."}}
    )
    waiting_on_review(ctx, clones, gh, review(body="When does it deploy?"))

    stage(clones, runner).run(ctx)

    assert gh.comments == [(1, "Anton: On merge.")]


def test_linear_comment_while_in_review_gets_one_reply(ctx, clones, gh):
    runner = ReplyRunner({"ticket_reply": "Yes, v2.", "pr_replies": {}})
    waiting_on_review(ctx, clones, gh)
    ctx.comments = [schema.Comment("Is this v2?", False, "c1")]

    first = stage(clones, runner).run(ctx)
    second = stage(clones, runner).run(ctx)

    assert first.reply == "Yes, v2."
    assert second.reply is None
    assert len(runner.prompts) == 1


def test_a_failed_reply_is_not_retried_every_poll(ctx, clones, gh):
    runner = ReplyRunner(error="max turns")
    waiting_on_review(ctx, clones, gh, review(body="Why?"))

    stage(clones, runner).run(ctx)
    stage(clones, runner).run(ctx)

    assert len(runner.prompts) == 1
    assert gh.comments == []


def test_merge_changes_go_back_to_code():
    assert routing.ON_FAILURE[schema.Stage.MERGE] == schema.Stage.CODE
