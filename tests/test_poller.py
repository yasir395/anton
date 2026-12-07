from unittest import mock

import pytest

from src import poller
from src.pipeline import routing
from src.ticket_tracking import schema


def make_ticket(issue_id, state=schema.TicketStatus.TODO):
    return schema.Ticket(issue_id, "Title", None, state)


def make_client(*tickets):
    client = mock.Mock()
    client.get_assigned_tickets.return_value = list(tickets)
    return client


def test_pick_up_with_no_tickets_does_nothing():
    client = make_client()

    assert poller.Poller(client, mock.Mock()).pick_up_next_ticket() is None
    client.update_ticket_status.assert_not_called()


def test_pick_up_moves_only_the_top_ticket_to_in_progress():
    client = make_client(make_ticket("issue-1"), make_ticket("issue-2"))

    ticket = poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert ticket is not None
    assert ticket.id == "issue-1"
    assert ticket.state == schema.TicketStatus.IN_PROGRESS
    client.update_ticket_status.assert_called_once_with(
        "issue-1", schema.TicketStatus.IN_PROGRESS
    )


def test_pick_up_resumes_an_interrupted_run_before_todo():
    in_flight = make_ticket("issue-2", schema.TicketStatus.IN_REVIEW)
    in_flight.stage = schema.Stage.REVIEW
    client = make_client(make_ticket("issue-1"), in_flight)

    ticket = poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert ticket is in_flight
    client.update_ticket_status.assert_not_called()


def test_pick_up_ignores_in_flight_tickets_without_a_stage():
    human = make_ticket("issue-1", schema.TicketStatus.IN_PROGRESS)
    client = make_client(human, make_ticket("issue-2"))

    ticket = poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert ticket is not None
    assert ticket.id == "issue-2"


def test_pick_up_leaves_a_finished_ticket_to_its_tester():
    finished = make_ticket("issue-1", schema.TicketStatus.IN_TESTING)
    finished.stage = schema.Stage.KNOWLEDGE_UPDATE
    client = make_client(finished, make_ticket("issue-2"))

    ticket = poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert ticket is not None
    assert ticket.id == "issue-2"


def test_pick_up_clears_a_stale_stage_on_a_todo_ticket():
    reopened = make_ticket("issue-1")
    reopened.stage = schema.Stage.TEST
    client = make_client(reopened)

    ticket = poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert ticket is not None
    assert ticket.stage is None


def test_pick_up_sets_the_first_stage_before_moving_the_status():
    client = make_client(make_ticket("issue-1"))

    poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert [call[0] for call in client.mock_calls[1:]] == [
        "set_stage",
        "update_ticket_status",
    ]
    client.set_stage.assert_called_once_with("issue-1", routing.PIPELINE[0])


def waiting_ticket(issue_id):
    ticket = make_ticket(issue_id, schema.TicketStatus.IN_PROGRESS)
    ticket.stage = schema.Stage.SPEC
    ticket.awaiting_reply = True
    return ticket


def test_waiting_ticket_without_a_reply_is_skipped():
    client = make_client(waiting_ticket("issue-1"), make_ticket("issue-2"))
    client.get_comments.return_value = [
        schema.Comment("1. Which endpoint?", by_pipeline=True)
    ]

    ticket = poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert ticket is not None
    assert ticket.id == "issue-2"
    client.clear_awaiting_reply.assert_not_called()


def test_waiting_ticket_with_a_reply_resumes_at_its_stage():
    client = make_client(waiting_ticket("issue-1"), make_ticket("issue-2"))
    client.get_comments.return_value = [
        schema.Comment("1. Which endpoint?", by_pipeline=True),
        schema.Comment("/v2/orders", by_pipeline=False),
    ]

    ticket = poller.Poller(client, mock.Mock()).pick_up_next_ticket()

    assert ticket is not None
    assert ticket.id == "issue-1"
    assert ticket.stage == schema.Stage.SPEC
    assert ticket.awaiting_reply is False
    client.clear_awaiting_reply.assert_called_once_with("issue-1")
    client.update_ticket_status.assert_not_called()


class Stop(BaseException):
    """Ends a forever loop in a test."""


def test_poll_answers_reviews_in_their_own_thread(monkeypatch):
    started = []

    class FakeThread:
        def __init__(self, target, args, name, daemon):
            started.append((target, args, name, daemon))

        def start(self):
            pass

    monkeypatch.setattr(poller.threading, "Thread", FakeThread)
    monkeypatch.setattr(poller.time, "sleep", mock.Mock(side_effect=Stop))
    reviewer = mock.Mock()
    polling = poller.Poller(make_client(), mock.Mock(), 30, reviewer)

    with pytest.raises(Stop):
        polling.run()

    assert started == [
        (polling._review_forever, (reviewer,), "pr-reviews", True)
    ]
    reviewer.review_requested.assert_not_called()


def test_a_failed_review_round_does_not_stop_reviews(monkeypatch):
    sleeps = mock.Mock(side_effect=[None, Stop])
    monkeypatch.setattr(poller.time, "sleep", sleeps)
    reviewer = mock.Mock()
    reviewer.review_requested.side_effect = [RuntimeError("gh down"), None]

    with pytest.raises(Stop):
        poller.Poller(mock.Mock(), mock.Mock(), 30)._review_forever(reviewer)

    assert reviewer.review_requested.call_count == 2
    sleeps.assert_called_with(30)


def test_a_crashing_ticket_is_put_on_hold(monkeypatch):
    ticket = make_ticket("issue-1")
    pipeline = mock.Mock()
    pipeline.implement.side_effect = RuntimeError("clone failed")
    monkeypatch.setattr(poller.time, "sleep", mock.Mock(side_effect=Stop))

    with pytest.raises(Stop):
        poller.Poller(make_client(ticket), pipeline).run()

    [(held, reason)] = [call.args for call in pipeline.halt.call_args_list]
    assert held is ticket
    assert "clone failed" in reason


def at_merge(issue_id, state):
    ticket = make_ticket(issue_id, state)
    ticket.stage = schema.Stage.MERGE
    return ticket


def test_waiting_merge_does_not_block_todo():
    waiting = at_merge("issue-1", schema.TicketStatus.IN_REVIEW)
    todo = make_ticket("issue-2")
    pipeline = mock.Mock()
    pipeline.finished.return_value = False

    poller.Poller(make_client(waiting, todo), pipeline).poll_once()

    implemented = [call.args[0] for call in pipeline.implement.call_args_list]
    assert implemented == [waiting, todo]


def test_finished_in_testing_ticket_is_not_resumed():
    done = at_merge("issue-1", schema.TicketStatus.IN_TESTING)
    pipeline = mock.Mock()
    pipeline.finished.return_value = True

    poller.Poller(make_client(done), pipeline).poll_once()

    pipeline.implement.assert_not_called()


def test_unverified_in_testing_merge_is_checked():
    early = at_merge("issue-1", schema.TicketStatus.IN_TESTING)
    pipeline = mock.Mock()
    pipeline.finished.return_value = False

    poller.Poller(make_client(early), pipeline).poll_once()

    pipeline.implement.assert_called_once_with(early)


def test_merge_waiting_for_a_reply_resumes_once_answered():
    asked = at_merge("issue-1", schema.TicketStatus.IN_REVIEW)
    asked.awaiting_reply = True
    client = make_client(asked)
    client.get_comments.return_value = [
        schema.Comment("Merge these", by_pipeline=True),
        schema.Comment("merged", by_pipeline=False),
    ]
    pipeline = mock.Mock()
    pipeline.finished.return_value = False

    poller.Poller(client, pipeline).poll_once()

    pipeline.implement.assert_called_once_with(asked)


@pytest.mark.parametrize("waiting", [False, True])
def test_rework_in_testing_resumes(waiting):
    rework = make_ticket("issue-1", schema.TicketStatus.IN_TESTING)
    rework.stage = schema.Stage.KNOWLEDGE_UPDATE
    rework.awaiting_reply = waiting
    client = make_client(rework)
    client.get_comments.return_value = [
        schema.Comment("Human review of the knowledge-update stage", True),
        schema.Comment("approved", False),
    ]
    pipeline = mock.Mock()
    pipeline.finished.return_value = False

    poller.Poller(client, pipeline).poll_once()

    pipeline.implement.assert_called_once_with(rework)


def test_finished_ticket_in_testing_is_not_resumed_at_any_stage():
    done = make_ticket("issue-1", schema.TicketStatus.IN_TESTING)
    done.stage = schema.Stage.CODE
    pipeline = mock.Mock()
    pipeline.finished.return_value = True

    poller.Poller(make_client(done), pipeline).poll_once()

    pipeline.implement.assert_not_called()
