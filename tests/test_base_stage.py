import pytest

from src.pipeline import base_stage
from src.ticket_tracking import schema


def make_context(tmp_path):
    ticket = schema.Ticket(
        "issue-1", "Title", None, schema.TicketStatus.IN_PROGRESS
    )
    return base_stage.TicketContext(ticket=ticket, scratch_dir=tmp_path)


class FakeSpecStage(base_stage.BaseStage):
    name = schema.Stage.SPEC

    def run(self, ctx):
        spec = ctx.scratch_dir / "spec.json"
        spec.write_text("{}")
        return base_stage.StageResult(success=True, artifacts=[spec])


def test_base_stage_must_be_implemented(tmp_path):
    with pytest.raises(NotImplementedError):
        base_stage.BaseStage().run(make_context(tmp_path))


def test_stage_returns_its_artifacts(tmp_path):
    result = FakeSpecStage().run(make_context(tmp_path))

    assert result.success
    assert result.artifacts == [tmp_path / "spec.json"]
    assert FakeSpecStage.name == schema.Stage.SPEC


def test_result_defaults_are_independent():
    first = base_stage.StageResult(success=False, error="malformed")
    second = base_stage.StageResult(success=False)

    assert first.artifacts == []
    assert first.artifacts is not second.artifacts
    assert (first.tokens_in, first.tokens_out) == (0, 0)
