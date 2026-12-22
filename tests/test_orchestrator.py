import json
import logging
import sqlite3
from unittest import mock

import pytest

from src import logs
from src.pipeline import base_gate
from src.pipeline import base_stage
from src.pipeline import orchestrator
from src.pipeline import routing
from src.ticket_tracking import schema

Stage = schema.Stage
Status = schema.TicketStatus


# The real tables, before only_design_is_gated swaps them per test.
GATED = routing.GATED
ALWAYS_HUMAN = routing.ALWAYS_HUMAN


@pytest.fixture(autouse=True)
def only_design_is_gated(monkeypatch):
    """Gate tests use a small table; the real one has its own tests."""
    monkeypatch.setattr(
        routing, "GATED", {Stage.DESIGN: {"senior_agent", "human"}}
    )
    monkeypatch.setattr(routing, "ALWAYS_HUMAN", set())


class FakeStage(base_stage.BaseStage):
    def __init__(self, name, *results):
        self.name = name
        self.results = list(results)
        self.runs = 0

    def run(self, ctx):
        self.runs += 1
        if self.results:
            return self.results.pop(0)
        return base_stage.StageResult(success=True)


def fail(error):
    return base_stage.StageResult(success=False, error=error)


def make_ticket(ticket_type=schema.TicketType.FEATURE):
    return schema.Ticket(
        "issue-1",
        "Title",
        None,
        Status.IN_PROGRESS,
        ticket_type,
        branch_name="yasir/pur-1-a",
    )


def make_stages(*overrides):
    stages = {stage: FakeStage(stage) for stage in routing.PIPELINE}
    stages.update({stage.name: stage for stage in overrides})
    return stages


class FakeGate(base_gate.Gate):
    def __init__(self, name, *verdicts, log=None):
        self.name = name
        self.verdicts = list(verdicts)
        self.checks = []
        self.log = [] if log is None else log

    def check(self, ctx, stage, artifacts):
        self.checks.append((stage, artifacts))
        self.log.append(self.name)
        if self.verdicts:
            return self.verdicts.pop(0)
        return base_gate.GateResult(approved=True)


def changes(notes):
    return base_gate.GateResult(approved=False, notes=notes)


class DesignStage(FakeStage):
    """Writes design.md, noting whether it was there already."""

    def __init__(self, scratch):
        super().__init__(Stage.DESIGN)
        self.proposal = scratch / "issue-1" / "design.md"
        self.found_proposal = []
        self.threads = []
        self.needs_human = False
        self.reply = None

    def run(self, ctx):
        super().run(ctx)
        self.found_proposal.append(self.proposal.exists())
        self.threads.append(list(ctx.comments))
        self.proposal.write_text("proposal")
        return base_stage.StageResult(
            success=True,
            artifacts=[self.proposal],
            needs_human=self.needs_human,
            reply=self.reply,
        )


def make_client():
    client = mock.Mock()
    client.publish_document.return_value = schema.Document(
        "doc-1", "https://doc/1"
    )
    return client


def run(ticket, stages, tmp_path, gates=None, comments=()):
    client = make_client()
    client.get_comments.return_value = list(comments)
    client.get_ticket_by_id.return_value = ticket
    if ticket.stage:
        (tmp_path / ticket.id).mkdir(exist_ok=True)
    orchestrator.Orchestrator(client, stages, gates, tmp_path).implement(ticket)
    return client


def pipeline_notes(tmp_path):
    ctx = base_stage.TicketContext(make_ticket(), tmp_path / "issue-1")
    return ctx.notes()


def stages_set(client):
    return [call.args[1] for call in client.set_stage.call_args_list]


def statuses_set(client):
    return [call.args[1] for call in client.update_ticket_status.call_args_list]


def test_ticket_runs_every_stage_and_stops_in_testing(tmp_path):
    ticket = make_ticket()

    client = run(ticket, make_stages(), tmp_path)

    assert stages_set(client) == [
        stage for stage in routing.PIPELINE if stage != Stage.RCA
    ]
    assert statuses_set(client) == [Status.IN_REVIEW, Status.IN_TESTING]
    assert ticket.state == Status.IN_TESTING
    assert (tmp_path / "issue-1").is_dir()


def test_branch_from_linear_is_saved_and_reused(tmp_path):
    seen = []

    class Recording(FakeStage):
        def run(self, ctx):
            seen.append(ctx.ticket.branch_name)
            return super().run(ctx)

    run(make_ticket(), make_stages(Recording(Stage.DESIGN)), tmp_path)
    renamed = make_ticket()
    renamed.stage = Stage.DESIGN
    renamed.branch_name = "yasir/pur-1-renamed"
    run(renamed, make_stages(Recording(Stage.DESIGN)), tmp_path)

    assert seen == ["yasir/pur-1-a", "yasir/pur-1-a"]
    assert (tmp_path / "issue-1" / "branch.txt").read_text() == "yasir/pur-1-a"


def test_ticket_without_a_branch_name_halts(tmp_path):
    ticket = make_ticket()
    ticket.branch_name = ""

    client = run(ticket, make_stages(), tmp_path)

    client.set_stage.assert_not_called()
    client.put_on_hold.assert_called_once_with("issue-1")


def test_finished_ticket_is_marked_finished(tmp_path):
    ticket = make_ticket()
    client = make_client()
    client.get_comments.return_value = []
    client.get_ticket_by_id.return_value = ticket
    pipeline = orchestrator.Orchestrator(client, make_stages(), None, tmp_path)

    pipeline.implement(ticket)

    assert pipeline.finished(ticket)


def test_unfinished_ticket_is_not_marked_finished(tmp_path):
    pipeline = orchestrator.Orchestrator(mock.Mock(), {}, None, tmp_path)

    assert not pipeline.finished(make_ticket())


def test_bug_design_skips_the_human_gate(tmp_path):
    senior, human = FakeGate("senior_agent"), FakeGate("human")
    stages = make_stages(DesignStage(tmp_path))

    run(make_ticket(schema.TicketType.BUG), stages, tmp_path, [senior, human])

    assert [stage for stage, _ in senior.checks] == [Stage.DESIGN]
    assert human.checks == []


def test_bug_design_needing_a_human_still_gets_one(tmp_path):
    design = DesignStage(tmp_path)
    design.needs_human = True
    human = FakeGate("human")

    run(
        make_ticket(schema.TicketType.BUG),
        make_stages(design),
        tmp_path,
        [human],
    )

    assert len(human.checks) == 1


def test_every_stage_finishes_once_the_ticket_passes(tmp_path):
    finished = []

    class Finishing(FakeStage):
        def finish(self, ctx):
            finished.append(self.name)

    stages = make_stages(Finishing(Stage.KNOWLEDGE_UPDATE))

    run(make_ticket(), stages, tmp_path)

    assert finished == [Stage.KNOWLEDGE_UPDATE]


def test_halted_ticket_finishes_nothing(tmp_path):
    finished = []

    class Finishing(FakeStage):
        def finish(self, ctx):
            finished.append(self.name)

    stages = make_stages(
        Finishing(Stage.KNOWLEDGE_UPDATE),
        FakeStage(Stage.REVIEW, *[fail("no")] * 10),
    )

    run(make_ticket(), stages, tmp_path)

    assert finished == []


def test_failing_code_reruns_with_its_failure_noted_not_posted(tmp_path):
    code = FakeStage(Stage.CODE, fail("2 failed"))

    client = run(make_ticket(), make_stages(code), tmp_path)

    client.comment_on_ticket.assert_not_called()
    [notes] = pipeline_notes(tmp_path)
    assert notes.startswith("code failed, so code runs again")
    assert "2 failed" in notes
    assert code.runs == 2


def test_ticket_at_a_retired_stage_halts(tmp_path):
    ticket = make_ticket()
    ticket.stage = Stage.SPEC

    client = run(ticket, make_stages(), tmp_path)

    assert (
        "no implementation for stage spec"
        in (client.comment_on_ticket.call_args.args[1])
    )


def test_review_failure_loops_back_to_code(tmp_path):
    ticket = make_ticket()

    client = run(
        ticket,
        make_stages(FakeStage(Stage.REVIEW, fail("changes requested"))),
        tmp_path,
    )

    assert stages_set(client)[2:] == [
        Stage.CODE,
        Stage.REVIEW,
        Stage.CODE,
        Stage.REVIEW,
        Stage.KNOWLEDGE_UPDATE,
        Stage.INTEGRATION_TEST,
        Stage.PULL_REQUEST,
        Stage.MERGE,
    ]
    assert ticket.state == Status.IN_TESTING


def test_endless_review_failures_halt_after_max_loop_backs(tmp_path):
    ticket = make_ticket()
    review = FakeStage(Stage.REVIEW, *[fail("still wrong")] * 10)

    client = run(ticket, make_stages(review), tmp_path)

    assert review.runs == routing.MAX_LOOP_BACKS + 1
    assert "still wrong" in client.comment_on_ticket.call_args.args[1]
    client.put_on_hold.assert_called_once_with("issue-1")
    assert ticket.state == Status.IN_PROGRESS


def test_questions_are_posted_once_and_the_ticket_waits(tmp_path):
    ticket = make_ticket()
    asking = base_stage.StageResult(
        success=False, questions=["Which endpoint?", "What should it return?"]
    )
    stages = make_stages(FakeStage(Stage.DESIGN, asking))

    client = run(ticket, stages, tmp_path)

    client.ask.assert_called_once()
    issue_id, body = client.ask.call_args.args
    assert issue_id == "issue-1"
    assert "1. Which endpoint?\n2. What should it return?" in body
    client.put_on_hold.assert_not_called()
    assert stages[Stage.ORIENTATION].runs == 0
    assert (ticket.state, ticket.stage) == (Status.IN_PROGRESS, Stage.DESIGN)


def test_ticket_without_a_type_still_starts_at_design(tmp_path):
    ticket = make_ticket(ticket_type=None)
    stages = make_stages(FakeStage(Stage.DESIGN, fail("ask for a type")))

    client = run(ticket, stages, tmp_path)

    assert stages_set(client) == [Stage.DESIGN]


def test_stages_see_the_comment_thread(tmp_path):
    thread = [schema.Comment("Use /v2/orders", by_pipeline=False)]
    seen = []

    class ReadingStage(FakeStage):
        def run(self, ctx):
            seen.append(ctx.comments)
            return super().run(ctx)

    ticket = make_ticket()
    client = make_client()
    client.get_comments.return_value = thread
    client.get_ticket_by_id.return_value = ticket
    orchestrator.Orchestrator(
        client, make_stages(ReadingStage(Stage.DESIGN)), scratch_root=tmp_path
    ).implement(ticket)

    assert seen == [thread]
    client.get_comments.assert_called_once_with("issue-1")


def test_failure_without_a_loop_back_halts(tmp_path):
    ticket = make_ticket()
    stages = make_stages(FakeStage(Stage.DESIGN, fail("no viable design")))

    client = run(ticket, stages, tmp_path)

    assert "no viable design" in client.comment_on_ticket.call_args.args[1]
    client.put_on_hold.assert_called_once_with("issue-1")
    assert stages[Stage.ORIENTATION].runs == 0
    assert ticket.state == Status.IN_PROGRESS


def test_missing_stage_implementation_halts(tmp_path):
    ticket = make_ticket()
    stages = make_stages()
    del stages[Stage.CODE]

    client = run(ticket, stages, tmp_path)

    assert "code" in client.comment_on_ticket.call_args.args[1]
    client.put_on_hold.assert_called_once_with("issue-1")
    assert stages[Stage.REVIEW].runs == 0
    assert ticket.state == Status.IN_PROGRESS


def test_resumed_ticket_reruns_its_stage_and_skips_earlier_ones(tmp_path):
    ticket = make_ticket()
    ticket.state = Status.IN_REVIEW
    ticket.stage = Stage.MERGE
    stages = make_stages()

    client = run(ticket, stages, tmp_path)

    assert stages_set(client) == []  # its label is already merge
    assert stages[Stage.MERGE].runs == 1
    assert stages[Stage.CODE].runs == 0
    assert ticket.state == Status.IN_TESTING


def test_resumed_ticket_without_its_scratch_folder_halts(tmp_path):
    ticket = make_ticket()
    ticket.state = Status.IN_REVIEW
    ticket.stage = Stage.MERGE
    stages = make_stages()
    client = make_client()

    orchestrator.Orchestrator(client, stages, None, tmp_path).implement(ticket)

    assert stages[Stage.MERGE].runs == 0
    client.put_on_hold.assert_called_once_with("issue-1")
    assert "no scratch folder" in client.comment_on_ticket.call_args.args[1]
    assert not (tmp_path / "issue-1").exists()


def test_pickup_that_fails_reading_comments_can_resume(tmp_path):
    ticket = make_ticket()
    stages = make_stages()
    scratch = tmp_path / "issue-1"
    scratch.mkdir()
    (scratch / "design.md").write_text("an earlier run")
    client = make_client()
    client.get_comments.side_effect = RuntimeError("Linear is down")
    with pytest.raises(RuntimeError, match="Linear is down"):
        orchestrator.Orchestrator(client, stages, None, tmp_path).implement(
            ticket
        )

    assert list(scratch.iterdir()) == []


def test_ticket_a_tester_moves_back_to_in_progress_reruns_code(tmp_path):
    ticket = make_ticket()  # In Progress, as a tester moved it from testing
    ticket.stage = Stage.MERGE
    stages = make_stages()
    stages[Stage.CODE].outputs = ("code.md",)
    scratch = tmp_path / "issue-1"
    scratch.mkdir()
    (scratch / "code.md").write_text("the earlier attempt")
    (scratch / "knowledge-update-senior-approval.json").write_text("{}")
    (scratch / "finished").write_text("")
    seen_finished = []

    class Checking(FakeStage):
        def run(self, ctx):
            seen_finished.append((ctx.scratch_dir / "finished").exists())
            return super().run(ctx)

    stages[Stage.REVIEW] = Checking(Stage.REVIEW)

    client = run(ticket, stages, tmp_path)

    assert stages_set(client) == [
        Stage.CODE,
        Stage.REVIEW,
        Stage.KNOWLEDGE_UPDATE,
        Stage.INTEGRATION_TEST,
        Stage.PULL_REQUEST,
        Stage.MERGE,
    ]
    assert not (scratch / "code.md").exists()
    assert not (scratch / "knowledge-update-senior-approval.json").exists()
    client.comment_on_ticket.assert_not_called()
    [notes] = pipeline_notes(tmp_path)
    assert notes.startswith("merge was sent back by a person")
    assert ticket.state == Status.IN_TESTING
    assert seen_finished == [False]


def test_linear_moving_a_merge_to_in_progress_is_no_rework(tmp_path):
    ticket = make_ticket()  # Linear's automation as a pull request opened
    ticket.stage = Stage.MERGE
    answered = schema.Comment("approved", False, "c1")
    (tmp_path / "issue-1").mkdir()
    base_stage.TicketContext(ticket, tmp_path / "issue-1").mark_answered(["c1"])

    stages = make_stages()

    client = run(ticket, stages, tmp_path, comments=[answered])

    assert (stages[Stage.CODE].runs, stages[Stage.MERGE].runs) == (0, 1)
    assert statuses_set(client)[0] == Status.IN_REVIEW
    assert pipeline_notes(tmp_path) == []


def test_a_persons_new_comment_on_a_merge_in_progress_reruns_code(tmp_path):
    ticket = make_ticket()
    ticket.stage = Stage.MERGE
    asked = schema.Comment("Rename the endpoint", False, "c1")

    client = run(ticket, make_stages(), tmp_path, comments=[asked])

    assert stages_set(client)[0] == Stage.CODE
    [notes] = pipeline_notes(tmp_path)
    assert notes.startswith("merge was sent back by a person")


def test_gates_review_only_the_gated_stage_in_order(tmp_path):
    design = DesignStage(tmp_path)
    log = []
    senior = FakeGate("senior_agent", log=log)
    human = FakeGate("human", log=log)
    ticket = make_ticket()

    run(ticket, make_stages(design), tmp_path, [senior, human])

    assert log == ["senior_agent", "human"]
    assert senior.checks == [(Stage.DESIGN, [design.proposal])]
    assert ticket.state == Status.IN_TESTING


def test_requested_changes_rerun_the_stage_with_the_notes(tmp_path):
    design = DesignStage(tmp_path)
    senior = FakeGate("senior_agent", changes("Use the existing service"))
    human = FakeGate("human")
    ticket = make_ticket()

    client = run(ticket, make_stages(design), tmp_path, [senior, human])

    client.comment_on_ticket.assert_not_called()
    [notes] = pipeline_notes(tmp_path)
    assert "senior_agent" in notes and "Use the existing service" in notes
    assert design.found_proposal == [False, False]
    assert len(human.checks) == 1
    assert ticket.state == Status.IN_TESTING


def test_gate_can_send_a_later_stage_back_to_design(tmp_path, monkeypatch):
    monkeypatch.setattr(routing, "GATED", {Stage.ORIENTATION: {"senior_agent"}})
    design = DesignStage(tmp_path)
    design.outputs = ("design.md",)
    orientation = FakeStage(Stage.ORIENTATION)
    senior = FakeGate(
        "senior_agent",
        base_gate.GateResult(
            approved=False, notes="Add the cap", redo=Stage.DESIGN
        ),
    )
    ticket = make_ticket()

    client = run(ticket, make_stages(design, orientation), tmp_path, [senior])

    assert (design.runs, orientation.runs) == (2, 2)
    assert design.found_proposal == [False, False]
    client.comment_on_ticket.assert_not_called()
    noted = pipeline_notes(tmp_path)
    assert any("Add the cap" in body for body in noted)
    assert any("needs a change to an earlier stage" in body for body in noted)
    assert ticket.state == Status.IN_TESTING


def test_requested_changes_drop_earlier_approvals(tmp_path):
    design = DesignStage(tmp_path)
    approval = tmp_path / "approval.json"
    approval.write_text("{}")
    senior = FakeGate(
        "senior_agent",
        base_gate.GateResult(approved=True, artifacts=[approval]),
    )
    human = FakeGate("human", changes("Too big"))

    run(make_ticket(), make_stages(design), tmp_path, [senior, human])

    assert not approval.exists()


def test_gate_request_is_posted_and_the_ticket_waits(tmp_path):
    stages = make_stages(DesignStage(tmp_path))
    human = FakeGate(
        "human",
        base_gate.GateResult(approved=False, request="Please review"),
    )
    ticket = make_ticket()

    client = run(ticket, stages, tmp_path, [human])

    client.ask.assert_called_once_with("issue-1", "Please review")
    client.put_on_hold.assert_not_called()
    assert stages[Stage.ORIENTATION].runs == 0
    assert ticket.stage == Stage.DESIGN


def test_endless_requested_changes_halt_after_max_loop_backs(tmp_path):
    design = DesignStage(tmp_path)
    senior = FakeGate("senior_agent", *[changes("no")] * 10)

    client = run(make_ticket(), make_stages(design), tmp_path, [senior])

    assert design.runs == routing.MAX_LOOP_BACKS + 1
    halt_comment = client.comment_on_ticket.call_args.args[1]
    assert "kept asking for changes" in halt_comment
    client.put_on_hold.assert_called_once_with("issue-1")


def test_halt_posts_one_short_line(tmp_path):
    reason = "x" * 5000 + "\nsecond line"
    stages = make_stages(FakeStage(Stage.DESIGN, fail(reason)))

    client = run(make_ticket(), stages, tmp_path)

    posted = client.comment_on_ticket.call_args.args[1]
    assert len(posted) <= 330
    assert "\n" not in posted
    assert posted.startswith("The pipeline stopped: design failed: xxx")


def test_gate_error_halts(tmp_path):
    stages = make_stages(DesignStage(tmp_path))
    senior = FakeGate(
        "senior_agent",
        base_gate.GateResult(approved=False, error="error_max_turns"),
    )

    client = run(make_ticket(), stages, tmp_path, [senior])

    halt_comment = client.comment_on_ticket.call_args.args[1]
    assert "senior_agent gate failed: error_max_turns" in halt_comment
    client.put_on_hold.assert_called_once_with("issue-1")
    assert stages[Stage.ORIENTATION].runs == 0


def disabled(gate):
    gate.enabled = False
    return gate


def test_disabled_gate_is_skipped(tmp_path):
    human = disabled(FakeGate("human"))
    ticket = make_ticket()

    run(ticket, make_stages(DesignStage(tmp_path)), tmp_path, [human])

    assert human.checks == []
    assert ticket.state == Status.IN_TESTING


def test_stage_needing_a_human_runs_a_disabled_human_gate(tmp_path):
    design = DesignStage(tmp_path)
    design.needs_human = True
    senior = disabled(FakeGate("senior_agent"))
    human = disabled(FakeGate("human"))
    human.human = True
    stages = make_stages(design)

    run(make_ticket(), stages, tmp_path, [senior, human])

    assert senior.checks == []
    assert len(human.checks) == 1


def test_each_stage_is_reviewed_only_by_its_gates(tmp_path, monkeypatch):
    monkeypatch.setattr(
        routing,
        "GATED",
        {Stage.DESIGN: {"human"}, Stage.ORIENTATION: {"senior_agent"}},
    )
    senior, human = FakeGate("senior_agent"), FakeGate("human")

    run(make_ticket(), make_stages(), tmp_path, [senior, human])

    assert [stage for stage, _ in senior.checks] == [Stage.ORIENTATION]
    assert [stage for stage, _ in human.checks] == [Stage.DESIGN]


def test_always_human_stage_runs_a_disabled_human_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(routing, "GATED", {Stage.KNOWLEDGE_UPDATE: {"human"}})
    monkeypatch.setattr(routing, "ALWAYS_HUMAN", {Stage.KNOWLEDGE_UPDATE})
    human = disabled(FakeGate("human"))
    human.human = True

    run(make_ticket(), make_stages(), tmp_path, [human])

    assert [stage for stage, _ in human.checks] == [Stage.KNOWLEDGE_UPDATE]


def test_real_gate_table_follows_the_design_rules():
    assert {Stage.KNOWLEDGE_UPDATE} == ALWAYS_HUMAN
    assert "human" in GATED[Stage.KNOWLEDGE_UPDATE]
    assert GATED[Stage.ORIENTATION] == {"senior_agent", "human"}


def test_loop_back_posts_the_failure_and_resets_the_redone_stages(tmp_path):
    scratch = tmp_path / "issue-1"
    scratch.mkdir()
    code = FakeStage(Stage.CODE)
    code.outputs = ("code.md",)
    review = FakeStage(Stage.REVIEW, fail("missing tests"))
    review.outputs = ("review.md",)
    kept = [scratch / "design.md", scratch / "design-senior-approval.json"]
    reset = [scratch / "code.md", scratch / "review.md"]
    reset.append(scratch / "code-senior-approval.json")
    seen = []
    for path in kept + reset:
        path.write_text("x")
    code_run = code.run

    def record(ctx):
        seen.append([path.exists() for path in reset])
        return code_run(ctx)

    code.run = record
    stages = make_stages(code, review)
    ticket = make_ticket()
    ticket.stage = Stage.DESIGN

    client = run(ticket, stages, tmp_path)

    client.comment_on_ticket.assert_not_called()
    [notes] = pipeline_notes(tmp_path)
    assert notes.startswith("review failed, so code runs again")
    assert "missing tests" in notes
    assert seen[1] == [False, False, False]
    assert all(path.exists() for path in kept)


def progress_seen_by_code(tmp_path, code, review):
    """Runs from Code; returns whether each Code run found its progress."""
    scratch = tmp_path / "issue-1"
    scratch.mkdir()
    (scratch / "developed.json").write_text("{}")
    code.outputs = ("code.md",)
    code.progress = ("developed.json",)
    seen = []
    code_run = code.run

    def record(ctx):
        seen.append((ctx.scratch_dir / "developed.json").exists())
        return code_run(ctx)

    code.run = record
    ticket = make_ticket()
    ticket.stage = Stage.DESIGN
    run(ticket, make_stages(code, review), tmp_path)
    return seen


def test_stage_retrying_itself_keeps_its_progress(tmp_path):
    code = FakeStage(Stage.CODE, fail("billing: tests failed"))

    seen = progress_seen_by_code(tmp_path, code, FakeStage(Stage.REVIEW))

    assert seen == [True, True]


def test_loop_back_from_a_later_stage_clears_progress(tmp_path):
    review = FakeStage(Stage.REVIEW, fail("missing tests"))

    seen = progress_seen_by_code(tmp_path, FakeStage(Stage.CODE), review)

    assert seen == [True, False]


def test_fatal_failure_halts_instead_of_looping_back(tmp_path):
    review = FakeStage(
        Stage.REVIEW,
        base_stage.StageResult(success=False, error="no repo", fatal=True),
    )
    stages = make_stages(review)

    client = run(make_ticket(), stages, tmp_path)

    assert review.runs == 1
    assert stages[Stage.CODE].runs == 1
    assert "no repo" in client.comment_on_ticket.call_args.args[1]
    client.put_on_hold.assert_called_once_with("issue-1")


def test_events_during_a_run_carry_the_ticket(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(logs.ContextFilter())

    class Logging(FakeStage):
        def run(self, ctx):
            logging.getLogger("agents").info("agent_finished")
            return super().run(ctx)

    stages = make_stages(Logging(Stage.DESIGN))
    run(make_ticket(), stages, tmp_path)
    logging.getLogger("agents").info("after_the_run")

    agent = next(r for r in caplog.records if r.msg == "agent_finished")
    after = next(r for r in caplog.records if r.msg == "after_the_run")
    assert (agent.ticket_id, agent.ticket_title, agent.stage) == (
        "issue-1",
        "Title",
        Stage.DESIGN,
    )
    assert not hasattr(after, "ticket_id")


def test_events_during_a_gate_carry_the_gate(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(logs.ContextFilter())

    class Logging(FakeGate):
        def check(self, ctx, stage, artifacts):
            logging.getLogger("agents").info("agent_finished")
            return super().check(ctx, stage, artifacts)

    stages = make_stages(DesignStage(tmp_path))
    run(make_ticket(), stages, tmp_path, [Logging("senior_agent")])

    agent = next(r for r in caplog.records if r.msg == "agent_finished")
    later = [r for r in caplog.records if r.msg == "stage_started"][-1]
    assert agent.gate == "senior_agent"
    assert not hasattr(later, "gate")


def published(tmp_path, client, stage=Stage.DESIGN, design="Add it"):
    (tmp_path / "spec.md").write_text("## Summary\nCount orders")
    (tmp_path / "design.md").write_text(design)
    ctx = base_stage.TicketContext(make_ticket(), tmp_path)
    artifacts = [tmp_path / "spec.md", tmp_path / "design.md"]
    orchestrator.Orchestrator(client, {}).publish(ctx, stage, artifacts)
    return ctx


def test_architect_work_is_published_as_one_document(tmp_path):
    client = make_client()

    ctx = published(tmp_path, client)

    client.publish_document.assert_called_once_with(
        "issue-1",
        "Title: Design",
        "# Spec\n\n## Summary\nCount orders\n\n# Design\n\nAdd it",
        None,
    )
    assert ctx.documents[Stage.DESIGN] == schema.Document(
        "doc-1", "https://doc/1"
    )


def test_unchanged_work_is_not_published_again(tmp_path):
    client = make_client()
    published(tmp_path, client)

    ctx = published(tmp_path, client)

    assert client.publish_document.call_count == 1
    assert ctx.documents[Stage.DESIGN].url == "https://doc/1"


def test_changed_work_updates_the_same_document(tmp_path):
    client = make_client()
    published(tmp_path, client)

    published(tmp_path, client, design="Add it, paged")

    assert client.publish_document.call_args.args[3] == "doc-1"


def test_developer_work_is_not_published(tmp_path):
    client = make_client()

    ctx = published(tmp_path, client, stage=Stage.CODE)

    client.publish_document.assert_not_called()
    assert ctx.documents == {}


def test_design_is_published_before_its_gates_run(tmp_path):
    seen = []

    class Human(FakeGate):
        def check(self, ctx, stage, artifacts):
            seen.append(dict(ctx.documents))
            return super().check(ctx, stage, artifacts)

    run(
        make_ticket(),
        make_stages(DesignStage(tmp_path)),
        tmp_path,
        [Human("human")],
    )

    assert Stage.DESIGN in seen[0]


def test_fresh_ticket_drops_an_earlier_runs_scratch_but_keeps_documents(
    tmp_path,
):
    scratch = tmp_path / "issue-1"
    (scratch / "service-docs").mkdir(parents=True)
    stale = [scratch / "design.md", scratch / "design-senior-approval.json"]
    for path in [*stale, scratch / "documents.json"]:
        path.write_text("{}")
    seen = []

    class ReadingStage(FakeStage):
        def run(self, ctx):
            seen.append(sorted(p.name for p in ctx.scratch_dir.iterdir()))
            return super().run(ctx)

    run(make_ticket(), make_stages(ReadingStage(Stage.DESIGN)), tmp_path)

    assert seen[0] == ["branch.txt", "documents.json"]


def test_a_stage_reply_is_posted_before_its_gates_ask(tmp_path):
    design = DesignStage(tmp_path)
    design.reply = "Answer"
    human = FakeGate(
        "human", base_gate.GateResult(approved=False, request="Review")
    )

    client = run(make_ticket(), make_stages(design), tmp_path, [human])

    posted = [
        call
        for call in client.method_calls
        if call[0] in ("comment_on_ticket", "ask")
    ]
    assert [call.args for call in posted] == [
        ("issue-1", "Answer"),
        ("issue-1", "Review"),
    ]


def test_a_bug_runs_rca_after_design(tmp_path):
    client = run(make_ticket(schema.TicketType.BUG), make_stages(), tmp_path)

    assert stages_set(client) == routing.PIPELINE


def in_review_at_merge():
    ticket = make_ticket()
    ticket.state = Status.IN_REVIEW
    ticket.stage = Stage.MERGE
    return ticket


def test_waiting_stage_posts_nothing(tmp_path):
    waiting = base_stage.StageResult(success=False, waiting=True)
    ticket = in_review_at_merge()

    client = run(ticket, make_stages(FakeStage(Stage.MERGE, waiting)), tmp_path)

    client.comment_on_ticket.assert_not_called()
    client.ask.assert_not_called()
    client.put_on_hold.assert_not_called()
    assert statuses_set(client) == []
    assert ticket.state == Status.IN_REVIEW


def test_github_change_request_reworks_while_in_review(tmp_path):
    ticket = in_review_at_merge()
    merge = FakeStage(Stage.MERGE, fail("changes requested in GitHub reviews"))

    client = run(ticket, make_stages(merge), tmp_path)

    assert stages_set(client) == [
        Stage.CODE,
        Stage.REVIEW,
        Stage.KNOWLEDGE_UPDATE,
        Stage.INTEGRATION_TEST,
        Stage.PULL_REQUEST,
        Stage.MERGE,
    ]
    assert merge.runs == 2
    assert statuses_set(client) == [Status.IN_TESTING]
    client.comment_on_ticket.assert_not_called()


def test_gate_notes_are_logged_for_the_dashboard(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    senior = FakeGate("senior_agent", changes("Use the existing service"))

    run(make_ticket(), make_stages(DesignStage(tmp_path)), tmp_path, [senior])

    [record] = [r for r in caplog.records if r.msg == "gate_notes"]
    assert record.gate == "senior_agent"
    assert record.stage == Stage.DESIGN
    assert record.notes == "Use the existing service"


def test_a_finished_ticket_gets_its_retrospective_as_a_document(tmp_path):
    events = tmp_path / "events.db"
    waited = {"ts": "2026-12-01 10:00:00", "event": "stage_waiting"} | {
        "ticket_id": "issue-1",
        "stage": "design",
        "question_count": 2,
    }
    with sqlite3.connect(events) as db:
        db.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, event TEXT,"
            " ticket_id TEXT, stage TEXT, data TEXT)"
        )
        db.execute(
            "INSERT INTO events (ts, ticket_id, data) VALUES (?, ?, ?)",
            (waited["ts"], "issue-1", json.dumps(waited)),
        )
    client = make_client()
    ticket = make_ticket()
    client.get_ticket_by_id.return_value = ticket

    orchestrator.Orchestrator(
        client, make_stages(), None, tmp_path, events_db=events
    ).implement(ticket)

    title, content = client.publish_document.call_args.args[1:3]
    assert title == "Title: Retrospective"
    assert "| 1 | design | asked 2 question(s) |" in content


def test_no_retrospective_without_an_event_log(tmp_path):
    client = run(make_ticket(), make_stages(), tmp_path)

    assert not any(
        "Retrospective" in call.args[1]
        for call in client.publish_document.call_args_list
    )
