"""Polls the tracker and runs the next assigned ticket through the pipeline."""

import logging
import threading
import time

from src import pr_review
from src.pipeline import orchestrator
from src.pipeline import routing
from src.ticket_tracking import base_client
from src.ticket_tracking import fsm
from src.ticket_tracking import schema

logger = logging.getLogger(__name__)


class Poller:
    """Runs one ticket at a time; pull request reviews have their own thread.

    Attributes:
        client: The issue tracker.
        pipeline: Runs a picked-up ticket through the stages.
        interval: Seconds between polls.
        reviewer: Answers requested pull request reviews, if set.
    """

    def __init__(
        self,
        client: base_client.IssueTrackerClient,
        pipeline: orchestrator.Orchestrator,
        interval: int = 60,
        reviewer: pr_review.PRReviewer | None = None,
    ) -> None:
        self.client = client
        self.pipeline = pipeline
        self.interval = interval
        self.reviewer = reviewer

    def run(self) -> None:
        """Runs the next ticket every `interval`s, forever.

        Pull requests awaiting review are answered in a second thread, so a
        ticket's long stage never holds them up.
        """
        if self.reviewer is not None:
            threading.Thread(
                target=self._review_forever,
                args=(self.reviewer,),
                name="pr-reviews",
                daemon=True,
            ).start()
        while True:
            try:
                self.poll_once()
            except Exception:
                # A failed poll must not kill the poller; the next one
                # retries.
                logger.exception("poll_failed")
            time.sleep(self.interval)

    def poll_once(self) -> None:
        """Checks every ticket waiting for its merge, then runs the next one.

        A ticket can wait In Review for days; checking it first, every
        poll, keeps it from blocking the tickets behind it.
        """
        tickets = self.client.get_assigned_tickets()
        for ticket in self.waiting_merges(tickets):
            self._implement_or_hold(ticket)
        ticket = self.pick_up_next_ticket(tickets)
        if ticket is not None:
            self._implement_or_hold(ticket)

    def waiting_merges(
        self, tickets: list[schema.Ticket]
    ) -> list[schema.Ticket]:
        """Returns the tickets at merge the pipeline has not finished.

        Linear's automation may move one to In Testing before the merge
        stage verified it.
        """
        return [
            ticket
            for ticket in tickets
            if self._at_merge(ticket)
            and not ticket.awaiting_reply
            and not self.pipeline.finished(ticket)
        ]

    def _in_flight(self, ticket: schema.Ticket) -> bool:
        """Returns whether the ticket's status is one its stage runs in.

        In Testing is the tester's, except for a rework the pipeline has
        not finished: Linear moved it there when a pull request merged.
        """
        if ticket.state in routing.STAGE_STATUS.values():
            return True
        return (
            ticket.state == schema.TicketStatus.IN_TESTING
            and ticket.stage is not None
            and ticket.state in routing.ALSO_RUNS_IN.get(ticket.stage, set())
            and not self.pipeline.finished(ticket)
        )

    def _at_merge(self, ticket: schema.Ticket) -> bool:
        return ticket.stage == schema.Stage.MERGE and ticket.state in (
            schema.TicketStatus.IN_REVIEW,
            schema.TicketStatus.IN_TESTING,
        )

    def pick_up_next_ticket(
        self, tickets: list[schema.Ticket] | None = None
    ) -> schema.Ticket | None:
        """Picks an interrupted run first, else the top Todo ticket.

        An interrupted run is an in-flight ticket with a stage; in-flight
        tickets without one belong to humans. One awaiting a reply is
        skipped until a human has answered. A Todo ticket starts fresh and
        moves to In Progress.

        Returns:
            The picked-up ticket, or None when nothing is actionable.
        """
        if tickets is None:
            tickets = self.client.get_assigned_tickets()
        # Only a status a stage runs in: a finished ticket keeps its last
        # stage label, and In Testing belongs to the person testing it.
        resumable = [
            ticket
            for ticket in tickets
            if ticket.stage
            and self._in_flight(ticket)
            # Checked by poll_once; one asking a question waits as usual.
            and (ticket.awaiting_reply or not self._at_merge(ticket))
        ]
        todo = [
            ticket
            for ticket in tickets
            if ticket.state == schema.TicketStatus.TODO
        ]
        logger.info(
            "poll",
            extra={"resumable_count": len(resumable), "todo_count": len(todo)},
        )
        # One ticket at a time until the orchestrator can run several.
        for ticket in resumable:
            if ticket.awaiting_reply:
                if not self._has_reply(ticket):
                    continue
                self.client.clear_awaiting_reply(ticket.id)
                ticket.awaiting_reply = False
            logger.info(
                "ticket_resumed",
                extra={"ticket_id": ticket.id, "stage": ticket.stage},
            )
            return ticket
        if not todo:
            return None
        ticket = todo[0]
        # A stage label left by an earlier run (e.g. a reopened ticket) is
        # stale. It is replaced before the status moves, so a crash in
        # between leaves the ticket in Todo or resumable at the first stage,
        # never stageless.
        ticket.stage = None
        self.client.set_stage(ticket.id, routing.PIPELINE[0])
        fsm.TicketFSM().change_status(
            self.client,
            ticket,
            schema.TicketStatus.IN_PROGRESS,
            reason="picked up by poller",
        )
        return ticket

    def _has_reply(self, ticket: schema.Ticket) -> bool:
        # While a ticket waits the pipeline posts nothing, so its question
        # is the newest comment until a human answers.
        comments = self.client.get_comments(ticket.id)
        return bool(comments) and not comments[-1].by_pipeline

    def _implement_or_hold(self, ticket: schema.Ticket) -> None:
        try:
            self.pipeline.implement(ticket)
        except Exception as error:
            # Retried on every poll, a crashing ticket would block all others.
            logger.exception("ticket_failed", extra={"ticket_id": ticket.id})
            self.pipeline.halt(ticket, f"it crashed: {error!r}")

    def _review_forever(self, reviewer: pr_review.PRReviewer) -> None:
        while True:
            try:
                reviewer.review_requested()
            except Exception:
                # A failed round must not stop reviews; the next one retries.
                logger.exception("pr_review_poll_failed")
            time.sleep(self.interval)
