import logging
from unittest import mock

import pytest

from src.ticket_tracking import fsm
from src.ticket_tracking import schema

Status = schema.TicketStatus


def make_ticket(state):
    return schema.Ticket("issue-1", "Title", None, state)


def tracker_with(ticket):
    client = mock.Mock()
    client.get_ticket_by_id.return_value = ticket
    return client


def test_every_status_has_transition_rules():
    assert set(fsm.STATE_TRANSITIONS) == set(Status)


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        (Status.TODO, Status.IN_PROGRESS),
        (Status.IN_PROGRESS, Status.IN_REVIEW),
        (Status.IN_REVIEW, Status.IN_TESTING),
        (Status.IN_TESTING, Status.DONE),
        (Status.IN_REVIEW, Status.IN_PROGRESS),
        (Status.IN_TESTING, Status.IN_PROGRESS),
        (Status.DONE, Status.TODO),
        (Status.IN_PROGRESS, Status.TODO),
    ],
)
def test_legal_transitions(from_state, to_state):
    assert fsm.TicketFSM().can_transition(from_state, to_state)


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        (Status.IN_PROGRESS, Status.DONE),
        (Status.IN_PROGRESS, Status.IN_TESTING),
        (Status.IN_TESTING, Status.IN_REVIEW),
        (Status.TRIAGE, Status.IN_PROGRESS),
        (Status.DONE, Status.DONE),
        (Status.CANCELLED, Status.TODO),
        (Status.DUPLICATE, Status.TODO),
    ],
)
def test_illegal_transitions(from_state, to_state):
    assert not fsm.TicketFSM().can_transition(from_state, to_state)


def test_change_status_persists_and_updates_ticket():
    client = mock.Mock()
    ticket = make_ticket(Status.TODO)

    fsm.TicketFSM().change_status(client, ticket, Status.IN_PROGRESS)

    client.update_ticket_status.assert_called_once_with(
        "issue-1", Status.IN_PROGRESS
    )
    assert ticket.state == Status.IN_PROGRESS


def test_illegal_transition_raises_without_touching_tracker():
    ticket = make_ticket(Status.IN_PROGRESS)
    client = tracker_with(ticket)

    with pytest.raises(fsm.InvalidStateError):
        fsm.TicketFSM().change_status(client, ticket, Status.DONE)

    client.update_ticket_status.assert_not_called()
    assert ticket.state == Status.IN_PROGRESS


def test_failed_tracker_update_keeps_ticket_state():
    client = mock.Mock()
    client.update_ticket_status.side_effect = RuntimeError("down")
    ticket = make_ticket(Status.TODO)

    with pytest.raises(RuntimeError):
        fsm.TicketFSM().change_status(client, ticket, Status.IN_PROGRESS)

    assert ticket.state == Status.TODO


def test_change_status_logs_structured_event(caplog):
    caplog.set_level(logging.INFO)

    fsm.TicketFSM().change_status(
        mock.Mock(), make_ticket(Status.TODO), Status.IN_PROGRESS, "picked up"
    )

    (record,) = caplog.records
    assert record.getMessage() == "ticket_transition"
    assert (
        record.ticket_id,
        record.from_state,
        record.to_state,
        record.reason,
    ) == ("issue-1", Status.TODO, Status.IN_PROGRESS, "picked up")


def test_start_stage_within_a_status_only_sets_the_stage():
    ticket = make_ticket(Status.IN_PROGRESS)
    client = tracker_with(ticket)

    fsm.TicketFSM().start_stage(client, ticket, schema.Stage.DESIGN)

    client.update_ticket_status.assert_not_called()
    client.set_stage.assert_called_once_with("issue-1", schema.Stage.DESIGN)
    assert ticket.stage == schema.Stage.DESIGN


def test_start_stage_across_statuses_changes_status_first():
    ticket = make_ticket(Status.IN_PROGRESS)
    client = tracker_with(ticket)

    fsm.TicketFSM().start_stage(client, ticket, schema.Stage.MERGE)

    client.update_ticket_status.assert_called_once_with(
        "issue-1", Status.IN_REVIEW
    )
    assert ticket.state == Status.IN_REVIEW
    assert ticket.stage == schema.Stage.MERGE


@pytest.mark.parametrize("state", [Status.IN_REVIEW, Status.IN_TESTING])
def test_start_rework_stage_keeps_where_linear_put_it(state):
    ticket = make_ticket(state)
    client = tracker_with(make_ticket(state))

    fsm.TicketFSM().start_stage(client, ticket, schema.Stage.CODE)

    client.update_ticket_status.assert_not_called()
    assert ticket.stage == schema.Stage.CODE


def test_start_design_from_in_review_moves_to_in_progress():
    ticket = make_ticket(Status.IN_REVIEW)
    client = tracker_with(make_ticket(Status.IN_REVIEW))

    fsm.TicketFSM().start_stage(client, ticket, schema.Stage.DESIGN)

    client.update_ticket_status.assert_called_once_with(
        "issue-1", Status.IN_PROGRESS
    )


def test_start_merge_in_testing_keeps_it():
    ticket = make_ticket(Status.IN_TESTING)
    client = tracker_with(make_ticket(Status.IN_TESTING))

    fsm.TicketFSM().start_stage(client, ticket, schema.Stage.MERGE)

    client.update_ticket_status.assert_not_called()


def test_change_status_to_the_current_status_is_a_no_op():
    ticket = make_ticket(Status.IN_TESTING)
    client = mock.Mock()

    fsm.TicketFSM().change_status(client, ticket, Status.IN_TESTING)

    client.update_ticket_status.assert_not_called()


def test_start_stage_to_an_unreachable_status_raises_before_setting_stage():
    ticket = make_ticket(Status.TODO)
    client = tracker_with(ticket)

    with pytest.raises(fsm.InvalidStateError):
        fsm.TicketFSM().start_stage(client, ticket, schema.Stage.MERGE)

    client.set_stage.assert_not_called()
    assert ticket.stage is None


def test_start_stage_on_a_ticket_cancelled_meanwhile_raises():
    ticket = make_ticket(Status.IN_PROGRESS)
    client = tracker_with(make_ticket(Status.CANCELLED))

    with pytest.raises(fsm.InvalidStateError):
        fsm.TicketFSM().start_stage(client, ticket, schema.Stage.REVIEW)

    client.update_ticket_status.assert_not_called()


def test_start_stage_on_a_deleted_ticket_raises():
    client = tracker_with(None)

    with pytest.raises(RuntimeError, match="no longer exists"):
        fsm.TicketFSM().start_stage(
            client, make_ticket(Status.IN_PROGRESS), schema.Stage.CODE
        )


def test_start_stage_already_set_makes_no_label_call():
    ticket = make_ticket(Status.IN_REVIEW)
    ticket.stage = schema.Stage.MERGE
    client = tracker_with(make_ticket(Status.IN_REVIEW))

    fsm.TicketFSM().start_stage(client, ticket, schema.Stage.MERGE)

    client.set_stage.assert_not_called()
    client.update_ticket_status.assert_not_called()
