"""Legal ticket status transitions."""

import logging

from src.pipeline import routing
from src.ticket_tracking import base_client
from src.ticket_tracking import schema

logger = logging.getLogger(__name__)

STATE_TRANSITIONS: dict[schema.TicketStatus, set[schema.TicketStatus]] = {
    schema.TicketStatus.TRIAGE: {
        schema.TicketStatus.BACKLOG,
        schema.TicketStatus.TODO,
        schema.TicketStatus.DUPLICATE,
        schema.TicketStatus.CANCELLED,
    },
    schema.TicketStatus.BACKLOG: {
        schema.TicketStatus.TODO,
        schema.TicketStatus.DUPLICATE,
        schema.TicketStatus.CANCELLED,
    },
    schema.TicketStatus.TODO: {
        schema.TicketStatus.IN_PROGRESS,
        schema.TicketStatus.DUPLICATE,
        schema.TicketStatus.CANCELLED,
    },
    schema.TicketStatus.IN_PROGRESS: {
        schema.TicketStatus.IN_REVIEW,
        schema.TicketStatus.TODO,
        schema.TicketStatus.CANCELLED,
    },
    schema.TicketStatus.IN_REVIEW: {
        schema.TicketStatus.IN_TESTING,
        schema.TicketStatus.IN_PROGRESS,
        schema.TicketStatus.CANCELLED,
    },
    schema.TicketStatus.IN_TESTING: {
        schema.TicketStatus.DONE,
        schema.TicketStatus.IN_PROGRESS,
    },
    schema.TicketStatus.DONE: {schema.TicketStatus.TODO},
    schema.TicketStatus.CANCELLED: set(),
    schema.TicketStatus.DUPLICATE: set(),
}


class InvalidStateError(Exception):
    """Raised when a transition is not in STATE_TRANSITIONS."""


class TicketFSM:
    """Validates ticket transitions and persists them to the tracker."""

    def can_transition(
        self,
        from_state: schema.TicketStatus,
        to_state: schema.TicketStatus,
    ) -> bool:
        """Returns whether moving from `from_state` to `to_state` is legal."""
        return to_state in STATE_TRANSITIONS[from_state]

    def change_status(
        self,
        client: base_client.IssueTrackerClient,
        ticket: schema.Ticket,
        to_state: schema.TicketStatus,
        reason: str | None = None,
    ) -> None:
        """Moves `ticket` to `to_state` in the tracker.

        Raises:
            InvalidStateError: The transition is not legal.
        """
        if ticket.state == to_state:
            return  # e.g. Linear's automation moved it already
        if not self.can_transition(ticket.state, to_state):
            raise InvalidStateError(
                f"Invalid transition from {ticket.state} to {to_state}"
            )
        client.update_ticket_status(ticket.id, to_state)
        logger.info(
            "ticket_transition",
            extra={
                "ticket_id": ticket.id,
                "from_state": ticket.state,
                "to_state": to_state,
                "reason": reason,
            },
        )
        ticket.state = to_state

    def start_stage(
        self,
        client: base_client.IssueTrackerClient,
        ticket: schema.Ticket,
        to_stage: schema.Stage,
    ) -> None:
        """Moves `ticket` to `to_stage`, changing status if the stage needs it.

        Raises:
            InvalidStateError: The stage's status is not reachable from the
                ticket's current status.
            RuntimeError: The ticket no longer exists in the tracker.
        """
        current = client.get_ticket_by_id(ticket.id)
        if current is None:
            raise RuntimeError(f"ticket {ticket.id} no longer exists")
        # A person may have moved it, e.g. cancelled it, while a stage ran.
        ticket.state = current.state
        status = routing.STAGE_STATUS[to_stage]
        kept = routing.ALSO_RUNS_IN.get(to_stage, set())
        if ticket.state != status and ticket.state not in kept:
            self.change_status(
                client, ticket, status, reason=f"stage {to_stage}"
            )
        # A label already set, e.g. a merge rechecked every poll, costs
        # three tracker calls to set again.
        if ticket.stage != to_stage:
            client.set_stage(ticket.id, to_stage)
            ticket.stage = to_stage
        logger.info(
            "stage_started", extra={"ticket_id": ticket.id, "stage": to_stage}
        )
