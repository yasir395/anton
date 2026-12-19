"""Pull requests through the GitHub CLI (`gh`), logged in as the maintainer."""

import dataclasses
import json
import pathlib
import subprocess

from src import repos

# Who may ask for changes in a review: people with access to the repo.
_MEMBERS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# Long enough to clone a large repo; a stalled call must not hang the poller.
GH_TIMEOUT_SECONDS = 600


@dataclasses.dataclass
class Review:
    """A submitted review of a pull request, with its line comments."""

    id: int
    login: str
    state: str  # e.g. COMMENTED, CHANGES_REQUESTED, APPROVED
    body: str
    comments: list[str]  # each "<path:line>: <text>"
    # A person with access to the repo, not a bot or an outsider; only
    # their reviews may ask the pipeline for changes.
    trusted: bool = False


@dataclasses.dataclass
class PullRequest:
    """An open pull request someone asked the maintainer to review."""

    repo: str  # owner/name
    number: int
    title: str
    url: str
    body: str = ""
    branch: str = ""
    head: str = ""
    base: str = ""  # the branch it merges into


def _gh(*args: str, cwd: pathlib.Path | None = None, stdin: str = "") -> str:
    try:
        completed = subprocess.run(
            ["gh", *args],
            cwd=cwd,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh {' '.join(args[:3])} timed out") from exc
    if completed.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args[:3])} failed: {completed.stderr.strip()}"
        )
    return completed.stdout


def review_requests(owner: str) -> list[PullRequest]:
    """Returns `owner`'s open pull requests awaiting the maintainer's review.

    Raises:
        RuntimeError: A gh command failed.
    """
    found = json.loads(
        _gh(
            "search",
            "prs",
            "--review-requested=@me",
            "--state=open",
            "--draft=false",
            f"--owner={owner}",
            "--json",
            "number,title,url,repository",
        )
    )
    requests = []
    for pr in found:
        repo = pr["repository"]["nameWithOwner"]
        details = json.loads(
            _gh(
                "pr",
                "view",
                str(pr["number"]),
                "--repo",
                repo,
                "--json",
                "body,headRefName,headRefOid,baseRefName",
            )
        )
        requests.append(
            PullRequest(
                repo=repo,
                number=pr["number"],
                title=pr["title"],
                url=pr["url"],
                body=details["body"],
                branch=details["headRefName"],
                head=details["headRefOid"],
                base=details["baseRefName"],
            )
        )
    return requests


def diff(pr: PullRequest) -> str:
    """Returns the pull request's diff at `pr.head`, as GitHub shows it."""
    return _gh(
        "api",
        f"repos/{pr.repo}/compare/{pr.base}...{pr.head}",
        "--header",
        "Accept: application/vnd.github.diff",
    )


def _items(path: str, cwd: pathlib.Path | None = None) -> list[dict]:
    pages = json.loads(_gh("api", "--paginate", "--slurp", path, cwd=cwd))
    return [item for page in pages for item in page]


def _login(item: dict) -> str:
    # A deleted account's comments keep a null user.
    return (item["user"] or {"login": "ghost"})["login"]


def _where(comment: dict) -> str:
    # An outdated comment keeps only original_line; a file comment has none.
    line = comment["line"] or comment["original_line"]
    return f"{comment['path']}:{line}" if line else comment["path"]


def conversation(pr: PullRequest) -> str:
    """Returns the pull request's comments, reviews and line comments.

    Returns:
        Each entry with its author, kind and time, oldest first; empty
        when nobody has said anything yet.
    """
    base = f"repos/{pr.repo}"
    entries = [
        (c["created_at"], _login(c), "comment", c["body"])
        for c in _items(f"{base}/issues/{pr.number}/comments")
    ]
    entries += [
        (
            r["submitted_at"],
            _login(r),
            f"review, {r['state'].lower()}",
            r["body"],
        )
        for r in _items(f"{base}/pulls/{pr.number}/reviews")
        # A pending review is an unsent draft, with no submitted_at.
        if r.get("submitted_at")
    ]
    entries += [
        (c["created_at"], _login(c), f"on {_where(c)}", c["body"])
        for c in _items(f"{base}/pulls/{pr.number}/comments")
    ]
    return "\n\n".join(
        f"**{login}** ({kind}, {at}):\n{body}"
        for at, login, kind, body in sorted(entries)
    )


def _detach(path: pathlib.Path, commit: str) -> None:
    completed = subprocess.run(
        ["git", "checkout", "--quiet", "--detach", "--force", commit],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
        timeout=GH_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git checkout {commit} failed: {completed.stderr.strip()}"
        )


def checkout(root: pathlib.Path, pr: PullRequest) -> pathlib.Path:
    """Puts `pr.head` in its repo's clone under `root`.

    The head listed when the poll began, not a newer push, so the review
    reads what it is posted on.

    Returns:
        The clone, detached at `pr.head`.
    """
    path = root / pr.repo.replace("/", "__")
    if not (path / ".git").exists():
        root.mkdir(parents=True, exist_ok=True)
        _gh("repo", "clone", pr.repo, str(path.resolve()))
    _gh("pr", "checkout", str(pr.number), "--detach", "--force", cwd=path)
    _detach(path, pr.head)
    return path


def post_review(pr: PullRequest, body: str) -> None:
    """Posts `body` on `pr.head` as a comment-only review.

    A comment-only review never approves or blocks, and it answers the
    maintainer's review request.
    """
    _gh(
        "api",
        "--method",
        "POST",
        f"repos/{pr.repo}/pulls/{pr.number}/reviews",
        "--input",
        "-",
        stdin=json.dumps(
            {"commit_id": pr.head, "event": "COMMENT", "body": body}
        ),
    )


def pull_requests(path: pathlib.Path, head: str, state: str) -> list[dict]:
    """Returns the pull requests from branch `head` of the repo at `path`.

    Args:
        path: A clone of the repo; gh finds the repo from its origin.
        head: The branch the pull requests are from.
        state: "open", "merged" or "closed".

    Returns:
        Each pull request's `url`, `number` and `headRefOid` (its head
        commit).

    Raises:
        RuntimeError: gh failed.
    """
    return json.loads(
        _gh(
            "pr",
            "list",
            "--head",
            head,
            "--state",
            state,
            "--json",
            "url,number,headRefOid",
            cwd=path,
        )
    )


def open_pull_request(
    path: pathlib.Path, head: str, base: str, title: str, body: str
) -> str:
    """Opens a pull request from `head` to `base`.

    There is no merge counterpart: a person merges (merging deploys).

    Returns:
        Its URL.

    Raises:
        ValueError: `head` is a shared branch, e.g. main.
        RuntimeError: gh failed.
    """
    if head in repos.PROTECTED_BRANCHES:
        raise ValueError(f"the pipeline never opens a pull request from {head}")
    output = _gh(
        "pr",
        "create",
        "--head",
        head,
        "--base",
        base,
        "--title",
        title,
        "--body-file",
        "-",
        cwd=path,
        stdin=body,
    )
    return output.strip().splitlines()[-1]


def reviews(path: pathlib.Path, number: int) -> list[Review]:
    """Returns pull request `number`'s submitted reviews, oldest first.

    Args:
        path: A clone of the repo; gh fills in its owner and name.
        number: The pull request.

    Raises:
        RuntimeError: gh failed.
    """
    base = f"repos/{{owner}}/{{repo}}/pulls/{number}"
    submitted = _items(f"{base}/reviews", cwd=path)
    lines = _items(f"{base}/comments", cwd=path)
    return [
        Review(
            review["id"],
            _login(review),
            review["state"],
            review["body"] or "",
            [
                f"{_where(line)}: {line['body']}"
                for line in lines
                if line["pull_request_review_id"] == review["id"]
                # A reply in a line thread answers, it asks nothing new.
                and not line.get("in_reply_to_id")
            ],
            _trusted(review),
        )
        for review in submitted
        # A pending review is an unsent draft, with no submitted_at.
        if review.get("submitted_at")
    ]


def _trusted(review: dict) -> bool:
    user = review["user"] or {}
    return (
        user.get("type") == "User"
        and review.get("author_association") in _MEMBERS
    )


def comment(path: pathlib.Path, number: int, body: str) -> None:
    """Posts `body` as a comment on pull request `number`.

    Raises:
        RuntimeError: gh failed.
    """
    _gh("pr", "comment", str(number), "--body-file", "-", cwd=path, stdin=body)
