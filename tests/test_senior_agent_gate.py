import json

from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.gates import senior_agent
from src.ticket_tracking import schema


class FakeRunner(base_runner.AgentRunner):
    def __init__(self, output, error=None):
        self.result = base_runner.AgentResult(
            output, error=error, tokens_in=10, cost_usd=0.5, duration_ms=100
        )
        self.prompts = []
        self.cwds = []

    def run(self, prompt, cwd, schema=None):
        self.prompts.append(prompt)
        self.cwds.append(cwd)
        return self.result


def check(tmp_path, output, error=None, stage=schema.Stage.DESIGN):
    (tmp_path / "spec.md").write_text("## Summary\nExport orders")
    proposal = tmp_path / "design.md"
    proposal.write_text("Add an export endpoint")
    ticket = schema.Ticket(
        "issue-1",
        "Title",
        "Export N orders as CSV",
        schema.TicketStatus.IN_PROGRESS,
    )
    thread = [schema.Comment("CSV only", by_pipeline=False)]
    ctx = base_stage.TicketContext(ticket, tmp_path, thread)
    runner = FakeRunner(output, error)
    gate = senior_agent.SeniorAgentGate(runner, tmp_path / "repos")
    return gate.check(ctx, stage, [proposal]), runner


def test_approval_is_saved_and_returned(tmp_path):
    verdict, _ = check(tmp_path, {"approved": True, "notes": ""})

    approval = tmp_path / "design-senior-approval.json"
    assert verdict.approved
    assert verdict.artifacts == [approval]
    assert json.loads(approval.read_text())["approved"] is True
    assert (verdict.tokens_in, verdict.cost_usd) == (10, 0.5)


def test_saved_approval_is_reused_without_running_the_agent(tmp_path):
    (tmp_path / "design-senior-approval.json").write_text("{}")

    verdict, runner = check(tmp_path, None)

    assert verdict.approved
    assert runner.prompts == []


def test_requested_changes_carry_the_notes(tmp_path):
    verdict, _ = check(tmp_path, {"approved": False, "notes": "Reuse the API"})

    assert not verdict.approved
    assert verdict.notes == "Reuse the API"
    assert verdict.error is None
    assert not (tmp_path / "design-senior-approval.json").exists()


def test_changes_without_notes_are_an_error(tmp_path):
    verdict, _ = check(tmp_path, {"approved": False, "notes": " "})

    assert verdict.error == "review agent asked for changes without notes"


def test_agent_failure_is_an_error(tmp_path):
    verdict, _ = check(tmp_path, None, error="error_max_turns: 10")

    assert verdict.error == "review agent failed: error_max_turns: 10"


def test_prompt_carries_the_spec_and_the_artifacts(tmp_path):
    _, runner = check(tmp_path, {"approved": True, "notes": ""})

    prompt = runner.prompts[0]
    assert "## Spec\n## Summary\nExport orders" in prompt
    assert "### design.md\nAdd an export endpoint" in prompt
    assert "design stage" in prompt


def test_design_gate_is_told_no_code_is_checked_out(tmp_path):
    _, runner = check(tmp_path, {"approved": True, "notes": ""})

    assert "No code is checked out for this stage" in runner.prompts[0]


def test_change_plan_gate_checks_claims_against_the_checkouts(tmp_path):
    _, runner = check(
        tmp_path,
        {"approved": True, "notes": ""},
        stage=schema.Stage.ORIENTATION,
    )

    assert "match the files checked out here" in runner.prompts[0]


def test_change_plan_gate_can_send_the_ticket_back_to_design(tmp_path):
    verdict, _ = check(
        tmp_path,
        {"approved": False, "notes": "Add the cap", "redo_design": True},
        stage=schema.Stage.ORIENTATION,
    )

    assert not verdict.approved
    assert verdict.redo == schema.Stage.DESIGN


def test_design_gate_cannot_redo_itself_from_design(tmp_path):
    verdict, _ = check(
        tmp_path, {"approved": False, "notes": "x", "redo_design": True}
    )

    assert verdict.redo is None


def test_prompt_carries_the_ticket_and_its_thread(tmp_path):
    _, runner = check(tmp_path, {"approved": True, "notes": ""})

    prompt = runner.prompts[0]
    assert "Export N orders as CSV" in prompt
    assert "[author] CSV only" in prompt
    assert "complexity is not under-rated" in prompt


def test_design_is_checked_from_the_scratch_folder(tmp_path):
    _, runner = check(tmp_path, {"approved": True, "notes": ""})

    assert runner.cwds == [tmp_path]


def test_change_plan_is_checked_in_the_checkouts(tmp_path):
    _, runner = check(
        tmp_path,
        {"approved": True, "notes": ""},
        stage=schema.Stage.ORIENTATION,
    )

    assert runner.cwds == [tmp_path / "repos"]
