"""Pull-request stage: pushes the ticket's branches and opens their PRs."""

import json

from src import github
from src import repos
from src.pipeline import base_stage
from src.ticket_tracking import schema

_FOOTER = (
    "Opened by the pipeline. A person reviews and merges; merging deploys."
)
# Reviews the merge stage sent to Code, and the pull requests to answer
# once the rework is pushed; written by the merge stage.
REVIEWS = "github-reviews.json"


def changed_services(
    ctx: base_stage.TicketContext, clones: repos.Repos
) -> dict[str, str]:
    """Returns each service the ticket changed, with its branch's head.

    Puts each service the ticket worked on (base.json) on its branch first.

    Raises:
        ValueError: There is no base.json; no stage worked in a checkout.
        RuntimeError: A git command failed.
    """
    heads = {}
    for service, base in _bases(ctx).items():
        clones.checkout(service, ctx.ticket.branch_name)
        head = clones.head(service)
        if head != base:
            heads[service] = head
    return heads


def _bases(ctx: base_stage.TicketContext) -> dict[str, str]:
    base_path = ctx.scratch_dir / "base.json"
    if not base_path.exists():
        raise ValueError("no base.json; Code runs before pull requests")
    return json.loads(base_path.read_text(encoding="utf-8"))


class PullRequestStage(base_stage.BaseStage):
    """Pushes each changed service's branch and opens one pull request each.

    The commits not yet pushed become one per service, so a pull request
    gets one commit when it opens and one per rework round; nothing pushed
    is rewritten. An open pull request from the branch is reused. Its title
    names the Linear ticket, so Linear links it and moves the ticket.
    """

    name = schema.Stage.PULL_REQUEST
    outputs = ("pull-requests.json", "pull-requests.md")

    def __init__(self, clones: repos.Repos) -> None:
        self.clones = clones

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Pushes and opens the pull requests; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "pull-requests.md"
        if markdown_path.exists():
            return base_stage.StageResult(
                success=True, artifacts=[markdown_path]
            )
        try:
            urls = self._publish(ctx)
            self._answer_reviews(ctx)
        except (ValueError, RuntimeError) as error:
            return base_stage.StageResult(
                success=False, error=str(error), fatal=True
            )
        (ctx.scratch_dir / "pull-requests.json").write_text(
            json.dumps(urls, indent=2), encoding="utf-8"
        )
        listed = "\n".join(f"- {s}: {url}" for s, url in urls.items())
        markdown_path.write_text(
            f"## Pull requests\n{listed or 'No service changed.'}\n",
            encoding="utf-8",
        )
        return base_stage.StageResult(success=True, artifacts=[markdown_path])

    def _publish(self, ctx: base_stage.TicketContext) -> dict[str, str]:
        """Squashes, pushes and opens or reuses each service's pull request.

        Returns:
            Each changed service's pull request URL.
        """
        branch = ctx.ticket.branch_name
        bases = _bases(ctx)
        urls = {}
        for service in changed_services(ctx, self.clones):
            self.clones.squash(
                service, branch, bases[service], self._title(ctx)
            )
            self.clones.push(service, branch)
            path = self.clones.path(service)
            still_open = github.pull_requests(path, branch, "open")
            urls[service] = (
                still_open[0]["url"]
                if still_open
                else github.open_pull_request(
                    path,
                    branch,
                    self.clones.base_branch(service),
                    self._title(ctx),
                    self._body(ctx),
                )
            )
        return urls

    def _answer_reviews(self, ctx: base_stage.TicketContext) -> None:
        """Tells each pull request whose review was reworked what changed."""
        path = ctx.scratch_dir / REVIEWS
        if not path.exists():
            return
        reviews = json.loads(path.read_text(encoding="utf-8"))
        summary = self._summary(ctx)
        for service, number in reviews["reply_to"].items():
            github.comment(
                self.clones.path(service),
                number,
                f"Anton: addressed in {self.clones.head(service)}\n\n{summary}",
            )
        reviews["reply_to"] = {}
        path.write_text(json.dumps(reviews, indent=2), encoding="utf-8")

    def _title(self, ctx: base_stage.TicketContext) -> str:
        return f"{ctx.ticket.identifier}: {ctx.ticket.title}"

    def _summary(self, ctx: base_stage.TicketContext) -> str:
        code = self._read(ctx, "code.md")
        return code.split("## Summary\n", 1)[-1].split("\n## ", 1)[0].strip()

    def _body(self, ctx: base_stage.TicketContext) -> str:
        documents = json.loads(self._read(ctx, "documents.json") or "{}")
        links = "\n".join(
            f"- {stage}: {entry['url']}" for stage, entry in documents.items()
        )
        return (
            f"## Summary\n{self._summary(ctx)}\n\n"
            f"## Review\n{self._read(ctx, 'review.md').strip()}\n\n"
            f"## Design documents\n{links or 'None'}\n\n{_FOOTER}\n"
        )

    def _read(self, ctx: base_stage.TicketContext, name: str) -> str:
        path = ctx.scratch_dir / name
        return path.read_text(encoding="utf-8") if path.exists() else ""
