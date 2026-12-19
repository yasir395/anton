"""Merge stage: the ticket waits In Review until a person merges its PRs."""

import json
import logging

from src import github
from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import pull_request
from src.ticket_tracking import schema

logger = logging.getLogger(__name__)

_REPLY = """\
You are the Reviewer. A person commented on a ticket whose pull requests
await their review and merge. Answer each briefly and factually from the
pull requests and the documents in this folder; change nothing. A request
for code changes belongs in a GitHub review with line comments: say so.

{asked}

Reply with "ticket_reply": one answer to the ticket comments, or "" if
there are none, and "pr_replies": an answer per review ID.
"""
_REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "ticket_reply": {"type": "string"},
        "pr_replies": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
    },
    "required": ["ticket_reply", "pr_replies"],
}


class MergeStage(base_stage.BaseStage):
    """Done once a person merged every pull request; until then it waits.

    A service counts as merged when a merged pull request's head holds its
    branch's current commit, so squash merges and a reviewer's commits on
    GitHub count, and commits added after a merge need a new pull request.
    While it waits, a GitHub review with line comments (or a teammate's
    "Request changes") sends the work to Code with the ticket still In
    Review; any other review, and a person's comment on the ticket, gets a
    short reply. The pipeline never merges.
    """

    name = schema.Stage.MERGE
    outputs = ("merge.md",)

    def __init__(
        self, clones: repos.Repos, runner: base_runner.AgentRunner
    ) -> None:
        self.clones = clones
        self.runner = runner

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Checks the pull requests and their reviews; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "merge.md"
        if markdown_path.exists():
            return base_stage.StageResult(
                success=True, artifacts=[markdown_path]
            )
        urls = json.loads(
            (ctx.scratch_dir / "pull-requests.json").read_text(encoding="utf-8")
        )
        try:
            heads = pull_request.changed_services(ctx, self.clones)
            waiting = [
                service
                for service in urls
                if not self._merged(ctx, service, heads.get(service))
            ]
            found = self._new_reviews(ctx, waiting)
        except (ValueError, RuntimeError) as error:
            return base_stage.StageResult(
                success=False, error=str(error), fatal=True
            )
        if not waiting:
            listed = "\n".join(f"- {s}: {url}" for s, url in urls.items())
            markdown_path.write_text(
                f"## Merged pull requests\n{listed or 'No service changed.'}\n",
                encoding="utf-8",
            )
            return base_stage.StageResult(
                success=True, artifacts=[markdown_path]
            )
        changes = [
            item
            for item in found
            if item[2].comments or item[2].state == "CHANGES_REQUESTED"
        ]
        if changes:
            return self._send_to_code(ctx, changes)
        # Only a comment with words asks something; an approval does not.
        asking = [
            item
            for item in found
            if item[2].state == "COMMENTED" and item[2].body.strip()
        ]
        self._handle(ctx, [item for item in found if item not in asking])
        return self._answer(ctx, asking)

    def _handle(
        self,
        ctx: base_stage.TicketContext,
        found: list[tuple[str, int, github.Review]],
    ) -> None:
        """Records reviews as handled, so no later poll acts on them."""
        if not found:
            return
        reviews = self._reviews(ctx)
        reviews["handled"] += [review.id for _, _, review in found]
        self._save(ctx, reviews)

    def _new_reviews(
        self, ctx: base_stage.TicketContext, services: list[str]
    ) -> list[tuple[str, int, github.Review]]:
        """Returns the people's reviews not handled yet on open PRs.

        Raises:
            ValueError: A service waits with no open pull request.
            RuntimeError: gh failed.
        """
        handled = set(self._reviews(ctx)["handled"])
        found = []
        for service in services:
            path = self.clones.path(service)
            still_open = github.pull_requests(
                path, ctx.ticket.branch_name, "open"
            )
            if not still_open:
                raise ValueError(
                    f"{service} has no open pull request with its latest"
                    " commit (closed unmerged, or merged before it): reopen"
                    f" it or open one from {ctx.ticket.branch_name}, then"
                    " take the ticket off hold"
                )
            for pr in still_open:
                found += [
                    (service, pr["number"], review)
                    for review in github.reviews(path, pr["number"])
                    if review.id not in handled
                    and review.trusted
                    and not review.body.startswith("Anton:")
                ]
        return found

    def _send_to_code(
        self,
        ctx: base_stage.TicketContext,
        changes: list[tuple[str, int, github.Review]],
    ) -> base_stage.StageResult:
        """Notes the requested changes for Code, which runs next."""
        ctx.add_note(
            "\n\n".join(
                f"GitHub review by {review.login} on {service} PR #{number}:"
                f"\n{review.body}\n"
                + "".join(f"- {line}\n" for line in review.comments)
                for service, number, review in changes
            )
        )
        reviews = self._reviews(ctx)
        reviews["handled"] += [review.id for _, _, review in changes]
        reviews["reply_to"].update(
            {service: number for service, number, _ in changes}
        )
        self._save(ctx, reviews)
        # Not fatal: ON_FAILURE sends it to Code, which reads the note.
        return base_stage.StageResult(
            success=False,
            error="changes requested in GitHub reviews; see the pipeline notes",
        )

    def _answer(
        self,
        ctx: base_stage.TicketContext,
        found: list[tuple[str, int, github.Review]],
    ) -> base_stage.StageResult:
        """Replies to summary-only reviews and new ticket comments; waits."""
        result = base_stage.StageResult(success=False, waiting=True)
        comments = [
            c
            for c in ctx.comments
            if not c.by_pipeline and c.id not in ctx.answered()
        ]
        if not found and not comments:
            return result
        answer = self.runner.run(
            _REPLY.format(asked=self._asked(found, comments)),
            ctx.scratch_dir,
            _REPLY_SCHEMA,
        )
        result.tokens_in = answer.tokens_in
        result.tokens_out = answer.tokens_out
        result.cost_usd = answer.cost_usd
        result.agent_duration_ms = answer.duration_ms
        # Handled even when the run failed, or each poll would pay again.
        ctx.mark_answered(c.id for c in comments)
        self._handle(ctx, found)
        if answer.error or not isinstance(answer.output, dict):
            logger.warning(
                "merge_reply_failed",
                extra={"ticket_id": ctx.ticket.id, "error": answer.error},
            )
            return result
        self._post(found, answer.output.get("pr_replies") or {})
        result.reply = answer.output.get("ticket_reply") or None
        return result

    def _asked(
        self,
        found: list[tuple[str, int, github.Review]],
        comments: list[schema.Comment],
    ) -> str:
        reviews = "".join(
            f"- Review {review.id} by {review.login} on {service} PR"
            f" #{number}: {review.body}\n"
            for service, number, review in found
        )
        ticket = "".join(f"- {c.body}\n" for c in comments)
        return (
            f"## GitHub reviews\n{reviews or '(none)'}\n"
            f"## Ticket comments\n{ticket or '(none)'}"
        )

    def _post(
        self,
        found: list[tuple[str, int, github.Review]],
        replies: dict[str, str],
    ) -> None:
        for service, number, review in found:
            reply = replies.get(str(review.id))
            if reply:
                github.comment(
                    self.clones.path(service),
                    number,
                    "Anton: " + reply.removeprefix("Anton: "),
                )

    def _reviews(self, ctx: base_stage.TicketContext) -> dict:
        path = ctx.scratch_dir / pull_request.REVIEWS
        if not path.exists():
            return {"handled": [], "reply_to": {}}
        return json.loads(path.read_text(encoding="utf-8"))

    def _save(self, ctx: base_stage.TicketContext, reviews: dict) -> None:
        (ctx.scratch_dir / pull_request.REVIEWS).write_text(
            json.dumps(reviews, indent=2), encoding="utf-8"
        )

    def _merged(
        self, ctx: base_stage.TicketContext, service: str, head: str | None
    ) -> bool:
        """Returns whether a merged pull request holds the branch's head.

        A reviewer's commits on GitHub (e.g. "Update branch") put the merged
        head past the local one, so it must contain it, not equal it.
        """
        if head is None:
            return False
        for pr in github.pull_requests(
            self.clones.path(service), ctx.ticket.branch_name, "merged"
        ):
            self.clones.fetch_pull(service, pr["number"])
            if self.clones.contains(service, head, pr["headRefOid"]):
                return True
        return False
