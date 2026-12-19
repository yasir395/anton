import json
import subprocess
from unittest import mock

import pytest

from src import github

PR = github.PullRequest("org/orders", 7, "t", "u", head="abc", base="main")


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_review_requests_reads_each_pull_requests_head(monkeypatch):
    search = [
        {
            "number": 7,
            "title": "Order count",
            "url": "https://github.com/org/orders/pull/7",
            "repository": {"name": "orders", "nameWithOwner": "org/orders"},
        }
    ]
    view = {
        "body": "Adds it",
        "headRefName": "pur-1-x",
        "headRefOid": "abc",
        "baseRefName": "main",
    }
    run = mock.Mock(
        side_effect=[completed(json.dumps(search)), completed(json.dumps(view))]
    )
    monkeypatch.setattr(subprocess, "run", run)

    (pr,) = github.review_requests("org")

    assert pr == github.PullRequest(
        "org/orders",
        7,
        "Order count",
        search[0]["url"],
        "Adds it",
        "pur-1-x",
        "abc",
        "main",
    )
    search_args = run.call_args_list[0].args[0]
    assert "--review-requested=@me" in search_args
    assert "--draft=false" in search_args
    assert "--owner=org" in search_args


def test_post_review_sends_a_comment_only_review_on_the_reviewed_head(
    monkeypatch,
):
    run = mock.Mock(return_value=completed())
    monkeypatch.setattr(subprocess, "run", run)

    github.post_review(PR, "### 1. Bug")

    args = run.call_args.args[0]
    assert args[:4] == ["gh", "api", "--method", "POST"]
    assert "repos/org/orders/pulls/7/reviews" in args
    assert json.loads(run.call_args.kwargs["input"]) == {
        "commit_id": "abc",
        "event": "COMMENT",
        "body": "### 1. Bug",
    }


def test_diff_is_the_reviewed_head_against_the_base(monkeypatch):
    run = mock.Mock(return_value=completed("diff --git a/x b/x"))
    monkeypatch.setattr(subprocess, "run", run)

    assert github.diff(PR) == "diff --git a/x b/x"
    assert "repos/org/orders/compare/main...abc" in run.call_args.args[0]


def test_checkout_detaches_at_the_reviewed_head(monkeypatch, tmp_path):
    (tmp_path / "org__orders" / ".git").mkdir(parents=True)
    run = mock.Mock(return_value=completed())
    monkeypatch.setattr(subprocess, "run", run)

    path = github.checkout(tmp_path, PR)

    assert path == tmp_path / "org__orders"
    assert run.call_args.args[0] == [
        "git",
        "checkout",
        "--quiet",
        "--detach",
        "--force",
        "abc",
    ]


def test_checkout_of_a_head_gone_after_a_force_push_raises(
    monkeypatch, tmp_path
):
    (tmp_path / "org__orders" / ".git").mkdir(parents=True)
    run = mock.Mock(
        side_effect=[completed(), completed(returncode=128, stderr="bad")]
    )
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError, match="git checkout abc failed: bad"):
        github.checkout(tmp_path, PR)


def test_conversation_merges_comments_reviews_and_line_comments(monkeypatch):
    comments = [
        {
            "user": {"login": "bob"},
            "created_at": "2026-11-20T10:00:00Z",
            "body": "Why a new table?",
        }
    ]
    reviews = [
        {
            "user": {"login": "yasir"},
            "submitted_at": "2026-11-20T09:00:00Z",
            "state": "COMMENTED",
            "body": "Anton: ### 1. Bug",
        },
        {"user": {"login": "yasir"}, "state": "PENDING", "body": "draft"},
    ]
    line_comments = [
        {
            "user": None,
            "created_at": "2026-11-20T11:00:00Z",
            "path": "app.py",
            "line": None,
            "original_line": 12,
            "body": "Fixed.",
        }
    ]
    run = mock.Mock(
        side_effect=[
            completed(json.dumps([page]))
            for page in (comments, reviews, line_comments)
        ]
    )
    monkeypatch.setattr(subprocess, "run", run)

    text = github.conversation(github.PullRequest("org/orders", 7, "t", "u"))

    assert text == (
        "**yasir** (review, commented, 2026-11-20T09:00:00Z):\n"
        "Anton: ### 1. Bug\n\n"
        "**bob** (comment, 2026-11-20T10:00:00Z):\nWhy a new table?\n\n"
        "**ghost** (on app.py:12, 2026-11-20T11:00:00Z):\nFixed."
    )
    assert run.call_args_list[1].args[0] == [
        "gh",
        "api",
        "--paginate",
        "--slurp",
        "repos/org/orders/pulls/7/reviews",
    ]


def test_gh_that_hangs_raises_once_timed_out(monkeypatch):
    run = mock.Mock(side_effect=subprocess.TimeoutExpired("gh", 600))
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError, match="gh api .* timed out"):
        github.diff(PR)
    assert run.call_args.kwargs["timeout"] == github.GH_TIMEOUT_SECONDS


def test_gh_failure_raises_with_the_reason(monkeypatch):
    run = mock.Mock(return_value=completed(returncode=1, stderr="not found"))
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError, match="gh api .* failed: not found"):
        github.diff(PR)


@pytest.mark.parametrize(
    ("line", "original_line", "expected"),
    [(5, 3, "app.py:5"), (None, 3, "app.py:3"), (None, None, "app.py")],
)
def test_line_comment_names_its_line_or_only_its_file(
    line, original_line, expected
):
    comment = {"path": "app.py", "line": line, "original_line": original_line}

    assert github._where(comment) == expected


def test_pull_requests_lists_by_branch_and_state(monkeypatch, tmp_path):
    found = [{"url": "u", "headRefOid": "abc"}]
    run = mock.Mock(return_value=completed(json.dumps(found)))
    monkeypatch.setattr(subprocess, "run", run)

    assert github.pull_requests(tmp_path, "yasir/pur-1-a", "merged") == found
    args = run.call_args.args[0]
    assert args[:3] == ["gh", "pr", "list"]
    assert args[3:7] == ["--head", "yasir/pur-1-a", "--state", "merged"]
    assert run.call_args.kwargs["cwd"] == tmp_path


def test_open_pull_request_returns_the_url_and_sends_the_body(
    monkeypatch, tmp_path
):
    run = mock.Mock(
        return_value=completed("Creating...\nhttps://github.com/o/r/pull/9\n")
    )
    monkeypatch.setattr(subprocess, "run", run)

    url = github.open_pull_request(
        tmp_path, "yasir/pur-1-a", "dev", "Count", "Body"
    )

    assert url == "https://github.com/o/r/pull/9"
    args = run.call_args.args[0]
    assert args[:3] == ["gh", "pr", "create"]
    assert args[args.index("--base") + 1] == "dev"
    assert "--title" in args
    assert args[args.index("--title") + 1] == "Count"
    assert run.call_args.kwargs["input"] == "Body"


@pytest.mark.parametrize("head", ["main", "dev"])
def test_open_pull_request_refuses_a_shared_branch(monkeypatch, tmp_path, head):
    run = mock.Mock()
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(ValueError, match="never"):
        github.open_pull_request(tmp_path, head, "main", "Count", "Body")
    run.assert_not_called()


def test_reviews_groups_inline_comments_and_skips_pending(
    monkeypatch, tmp_path
):
    reviews = [
        {
            "id": 1,
            "user": {"login": "yasir", "type": "User"},
            "author_association": "OWNER",
            "submitted_at": "2026-11-20T09:00:00Z",
            "state": "COMMENTED",
            "body": "",
        },
        {"id": 2, "user": {"login": "yasir"}, "state": "PENDING", "body": "d"},
    ]
    inline = [
        {
            "pull_request_review_id": 1,
            "path": "app.py",
            "line": 3,
            "original_line": 3,
            "body": "Rename this.",
        },
        {
            "pull_request_review_id": 2,
            "path": "app.py",
            "line": 4,
            "original_line": 4,
            "body": "draft",
        },
    ]
    run = mock.Mock(
        side_effect=[
            completed(json.dumps([page])) for page in (reviews, inline)
        ]
    )
    monkeypatch.setattr(subprocess, "run", run)

    found = github.reviews(tmp_path, 7)

    assert found == [
        github.Review(
            1, "yasir", "COMMENTED", "", ["app.py:3: Rename this."], True
        )
    ]
    assert run.call_args_list[0].args[0][-1] == (
        "repos/{owner}/{repo}/pulls/7/reviews"
    )
    assert run.call_args.kwargs["cwd"] == tmp_path


def test_comment_posts_on_the_pull_request(monkeypatch, tmp_path):
    run = mock.Mock(return_value=completed())
    monkeypatch.setattr(subprocess, "run", run)

    github.comment(tmp_path, 7, "Anton: done")

    assert run.call_args.args[0][:4] == ["gh", "pr", "comment", "7"]
    assert run.call_args.kwargs["input"] == "Anton: done"
    assert run.call_args.kwargs["cwd"] == tmp_path


@pytest.mark.parametrize(
    ("user", "association", "trusted"),
    [
        ({"login": "bob", "type": "User"}, "MEMBER", True),
        ({"login": "bob", "type": "User"}, "COLLABORATOR", True),
        ({"login": "bob", "type": "User"}, "CONTRIBUTOR", False),
        ({"login": "copilot", "type": "Bot"}, "MEMBER", False),
        (None, "NONE", False),
    ],
)
def test_only_people_in_the_repo_are_trusted(
    monkeypatch, tmp_path, user, association, trusted
):
    found = [
        {
            "id": 1,
            "user": user,
            "author_association": association,
            "submitted_at": "2026-11-20T09:00:00Z",
            "state": "COMMENTED",
            "body": "x",
        }
    ]
    run = mock.Mock(
        side_effect=[completed(json.dumps([found])), completed("[[]]")]
    )
    monkeypatch.setattr(subprocess, "run", run)

    [review] = github.reviews(tmp_path, 7)

    assert review.trusted is trusted


def test_replies_in_a_line_thread_are_not_review_comments(
    monkeypatch, tmp_path
):
    found = [
        {
            "id": 1,
            "user": {"login": "bob", "type": "User"},
            "author_association": "MEMBER",
            "submitted_at": "2026-11-20T09:00:00Z",
            "state": "COMMENTED",
            "body": "",
        }
    ]
    reply = {
        "pull_request_review_id": 1,
        "in_reply_to_id": 99,
        "path": "app.py",
        "line": 3,
        "original_line": 3,
        "body": "thanks",
    }
    run = mock.Mock(
        side_effect=[
            completed(json.dumps([found])),
            completed(json.dumps([[reply]])),
        ]
    )
    monkeypatch.setattr(subprocess, "run", run)

    [review] = github.reviews(tmp_path, 7)

    assert review.comments == []
