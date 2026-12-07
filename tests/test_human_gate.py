import pytest

from src.pipeline import base_stage
from src.pipeline.gates import human
from src.ticket_tracking import schema

REQUEST = "Human review of the design stage\n\n### design.md\nAdd an endpoint"


def pipeline(body):
    return schema.Comment(body, by_pipeline=True)


def author(body):
    return schema.Comment(body, by_pipeline=False)


def check(tmp_path, *comments, asked=True, design="Add an endpoint"):
    """The gate's verdict on `comments`, after it asked first if `asked`."""
    proposal = tmp_path / "design.md"
    if not proposal.exists():
        proposal.write_text(design)
    ticket = schema.Ticket(
        "issue-1", "Title", None, schema.TicketStatus.IN_PROGRESS
    )
    gate = human.HumanGate()
    if asked and not (tmp_path / "human-gate.json").exists():
        empty = base_stage.TicketContext(ticket, tmp_path)
        assert gate.check(empty, schema.Stage.DESIGN, [proposal]).request
    ctx = base_stage.TicketContext(ticket, tmp_path, list(comments))
    return gate.check(ctx, schema.Stage.DESIGN, [proposal])


def test_published_work_is_linked_not_pasted(tmp_path):
    proposal = tmp_path / "design.md"
    proposal.write_text("Add an endpoint")
    ticket = schema.Ticket(
        "issue-1", "Title", None, schema.TicketStatus.IN_PROGRESS
    )
    ctx = base_stage.TicketContext(ticket, tmp_path)
    ctx.documents[schema.Stage.DESIGN] = schema.Document("d-1", "https://doc")

    verdict = human.HumanGate().check(ctx, schema.Stage.DESIGN, [proposal])

    assert verdict.request is not None
    assert verdict.request.startswith(
        "Human review of the design stage: [Design](https://doc)\n\n"
    )
    assert "Add an endpoint" not in verdict.request


def test_first_check_requests_a_review_with_the_artifacts(tmp_path):
    verdict = check(tmp_path, author("Ticket answers"), asked=False)

    assert verdict.request is not None
    assert verdict.request.startswith(REQUEST)
    assert "`approved`" in verdict.request


@pytest.mark.parametrize(
    "reply", ["approved", "Approved, ship it", "APPROVED."]
)
def test_reply_starting_with_approved_passes(tmp_path, reply):
    verdict = check(tmp_path, pipeline(REQUEST), author(reply))

    assert verdict.approved
    assert verdict.request is None


def test_approval_is_answered_so_no_stage_replies_to_it(tmp_path):
    approval = schema.Comment("approved", False, "c1")

    check(tmp_path, pipeline(REQUEST), approval)

    ticket = schema.Ticket("issue-1", "Title", None, schema.TicketStatus.TODO)
    assert base_stage.TicketContext(ticket, tmp_path).answered() == {"c1"}


def test_change_notes_stay_unanswered_for_the_rerun(tmp_path):
    notes = schema.Comment("Why v2? Use v1.", False, "c1")

    check(tmp_path, pipeline(REQUEST), notes)

    ticket = schema.Ticket("issue-1", "Title", None, schema.TicketStatus.TODO)
    assert base_stage.TicketContext(ticket, tmp_path).answered() == set()


@pytest.mark.parametrize("reply", ["Not approved: too big", "approvedish"])
def test_any_other_reply_is_change_notes(tmp_path, reply):
    verdict = check(tmp_path, pipeline(REQUEST), author(reply))

    assert not verdict.approved
    assert verdict.request is None
    assert verdict.notes == reply


def test_all_replies_become_the_notes(tmp_path):
    verdict = check(
        tmp_path, pipeline(REQUEST), author("Drop PDF"), author("And email")
    )

    assert verdict.notes == "Drop PDF\n\nAnd email"


def test_request_without_a_reply_is_asked_again(tmp_path):
    verdict = check(tmp_path, pipeline(REQUEST))

    assert verdict.request is not None


def test_rejection_then_rerun_asks_again(tmp_path):
    comments = (pipeline(REQUEST), author("Change X"))
    assert check(tmp_path, *comments).notes == "Change X"

    verdict = check(tmp_path, *comments)

    assert verdict.request is not None


def test_approval_is_not_reused_after_a_rerun(tmp_path):
    comments = (pipeline(REQUEST), author("approved"))
    assert check(tmp_path, *comments).approved

    verdict = check(tmp_path, *comments)

    assert verdict.request is not None


def test_new_reply_after_a_rejection_decides(tmp_path):
    check(tmp_path, pipeline(REQUEST), author("Change X"))
    assert check(tmp_path, pipeline(REQUEST), author("Change X")).request

    verdict = check(
        tmp_path,
        pipeline(REQUEST),
        author("Change X"),
        pipeline(REQUEST),
        author("approved"),
    )

    assert verdict.approved


def test_stage_reply_after_request_does_not_reset_the_gate(tmp_path):
    verdict = check(
        tmp_path,
        pipeline(REQUEST),
        pipeline("We use the v2 endpoint because..."),
        author("approved"),
    )

    assert verdict.approved


def test_a_later_comment_does_not_decide_a_rerun(tmp_path):
    thread = [pipeline(REQUEST), author("approved")]
    assert check(tmp_path, *thread).approved
    thread.append(author("Approved on GitHub too, ship it"))

    verdict = check(tmp_path, *thread)

    assert verdict.request is not None


def test_changed_artifacts_are_asked_about_again(tmp_path):
    check(tmp_path)  # asked about the first draft
    (tmp_path / "design.md").write_text("Add two endpoints")

    verdict = check(tmp_path, pipeline(REQUEST), author("approved"))

    assert verdict.request is not None


def test_non_markdown_artifacts_are_fenced(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text('{"summary": "x"}')
    ticket = schema.Ticket(
        "issue-1", "Title", None, schema.TicketStatus.IN_PROGRESS
    )
    ctx = base_stage.TicketContext(ticket, tmp_path)

    verdict = human.HumanGate().check(ctx, schema.Stage.SPEC, [spec])

    assert verdict.request is not None
    assert '### spec.json\n```json\n{"summary": "x"}\n```' in verdict.request


def test_the_newest_reply_decides(tmp_path):
    verdict = check(
        tmp_path, pipeline(REQUEST), author("Looks good"), author("approved")
    )

    assert verdict.approved
