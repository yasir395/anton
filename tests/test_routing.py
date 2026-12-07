import itertools

import pytest

from src.pipeline import routing
from src.ticket_tracking import fsm
from src.ticket_tracking import schema

Stage = schema.Stage


def walk(ticket_type=None):
    path = []
    stage = routing.next_stage(None, ticket_type)
    while stage is not None:
        path.append(stage)
        stage = routing.next_stage(stage, ticket_type)
    return path


def test_a_bug_runs_every_stage_in_order():
    assert walk(schema.TicketType.BUG) == routing.PIPELINE


def test_a_bug_runs_rca_right_after_design():
    assert walk(schema.TicketType.BUG)[:3] == [
        Stage.DESIGN,
        Stage.RCA,
        Stage.ORIENTATION,
    ]


@pytest.mark.parametrize(
    "ticket_type",
    [schema.TicketType.FEATURE, schema.TicketType.IMPROVEMENT, None],
)
def test_other_types_never_run_rca(ticket_type):
    assert walk(ticket_type) == [
        stage for stage in routing.PIPELINE if stage != Stage.RCA
    ]


def test_every_stage_has_a_status():
    assert set(routing.STAGE_STATUS) == set(routing.PIPELINE)


def test_failures_loop_back_to_code_or_earlier():
    for failed, target in routing.ON_FAILURE.items():
        assert routing.PIPELINE.index(target) <= routing.PIPELINE.index(failed)


def test_bugs_skip_only_human_gates_that_exist():
    for stages in routing.NO_HUMAN.values():
        assert all("human" in routing.GATED[stage] for stage in stages)


def test_every_routed_status_change_is_a_legal_transition():
    statuses = [
        schema.TicketStatus.TODO,
        *(routing.STAGE_STATUS[stage] for stage in walk(schema.TicketType.BUG)),
        routing.FINAL_STATUS,
    ]
    hops = list(itertools.pairwise(statuses))
    hops += [
        (routing.STAGE_STATUS[failed], routing.STAGE_STATUS[target])
        for failed, target in routing.ON_FAILURE.items()
    ]

    for from_status, to_status in hops:
        assert from_status == to_status or fsm.TicketFSM().can_transition(
            from_status, to_status
        ), (from_status, to_status)


def test_only_the_merge_stage_runs_in_review():
    in_review = [
        stage
        for stage, status in routing.STAGE_STATUS.items()
        if status == schema.TicketStatus.IN_REVIEW
    ]

    assert in_review == [Stage.MERGE]


def test_pull_requests_open_after_the_knowledge_update():
    assert routing.PIPELINE[-4:] == [
        Stage.KNOWLEDGE_UPDATE,
        Stage.INTEGRATION_TEST,
        Stage.PULL_REQUEST,
        Stage.MERGE,
    ]
