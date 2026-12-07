from concurrent import futures
import json
import threading

import jsonschema
import pytest

from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import drafting
from src.ticket_tracking import schema

PROMPT = "## Task\nWrite the plan."
# What the agent is sent when no person's comment awaits an answer.
SENT = PROMPT
PLAN = {"questions": [], "plan": {"steps": 1}}
PLAN_SCHEMA = {
    "type": "object",
    "required": ["steps"],
    "properties": {"steps": {"type": "integer"}},
}


class ResumingRunner(base_runner.AgentRunner):
    """Answers in turn, each run in a new session unless resumed."""

    def __init__(self, *outputs, missing=()):
        self.outputs = list(outputs)
        self.missing = set(missing)
        self.calls = []
        self.schemas = []

    def run(self, prompt, cwd, schema=None, edit=False, resume=None):
        self.calls.append((prompt, resume))
        self.schemas.append(schema)
        if resume in self.missing:
            raise base_runner.SessionNotFoundError(resume)
        return base_runner.AgentResult(
            self.outputs.pop(0), session_id=resume or f"s{len(self.calls)}"
        )


class OneShotRunner(base_runner.AgentRunner):
    """Answers in turn and reports no session, so nothing is resumed."""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def run(self, prompt, cwd, schema=None, edit=False, resume=None):
        self.calls.append((prompt, resume))
        return base_runner.AgentResult(self.outputs.pop(0))


def make_ctx(tmp_path, *comments, description="Plan it."):
    ticket = schema.Ticket(
        "t1", "Count", description, schema.TicketStatus.IN_PROGRESS
    )
    return base_stage.TicketContext(ticket, tmp_path, list(comments))


def draft(runner, ctx, validate=lambda plan: [], update=""):
    return drafting.Drafter(runner, ctx).draft(
        PROMPT, "plan", validate, PLAN_SCHEMA, update=update
    )


def sessions(ctx):
    return json.loads((ctx.scratch_dir / drafting.SESSIONS).read_text())


class TogetherRunner(base_runner.AgentRunner):
    """Answers once two drafts are both running, so they finish together."""

    def __init__(self):
        self.barrier = threading.Barrier(2, timeout=5)

    def run(self, prompt, cwd, schema=None, edit=None, resume=None):
        self.barrier.wait()
        return base_runner.AgentResult(
            PLAN, session_id=f"s{threading.get_ident()}"
        )


def keyed_draft(runner, ctx, key):
    return drafting.Drafter(runner, ctx, session_key=key).draft(
        PROMPT, "plan", lambda plan: [], PLAN_SCHEMA
    )


def test_session_key_keeps_drafts_of_one_field_apart(tmp_path):
    ctx = make_ctx(tmp_path)

    keyed_draft(ResumingRunner(PLAN), ctx, "plan:a")
    keyed_draft(ResumingRunner(PLAN), ctx, "plan:b")

    assert set(sessions(ctx)) == {"plan:a", "plan:b"}


def test_parallel_drafts_keep_both_sessions(tmp_path):
    ctx = make_ctx(tmp_path)
    runner = TogetherRunner()

    with futures.ThreadPoolExecutor() as pool:
        jobs = [
            pool.submit(keyed_draft, runner, ctx, key)
            for key in ("plan:a", "plan:b")
        ]
        for job in jobs:
            job.result()

    assert set(sessions(ctx)) == {"plan:a", "plan:b"}


def test_first_draft_starts_a_session_and_records_it(tmp_path):
    ctx = make_ctx(tmp_path, schema.Comment("hi", False, "c1"))
    runner = ResumingRunner(PLAN)

    _, plan = draft(runner, ctx)

    assert plan == {"steps": 1}
    [(prompt, resume)] = runner.calls
    assert prompt.startswith(PROMPT + drafting.REPLY_RULE)
    assert resume is None
    assert sessions(ctx) == {
        "plan": {
            "session": "s1",
            "seen": 1,
            "notes_seen": 0,
            "description": "Plan it.",
        }
    }


def test_runner_gets_the_fields_contract_inside_the_answer_schema(tmp_path):
    runner = ResumingRunner(PLAN)

    draft(runner, make_ctx(tmp_path))

    [answer_schema] = runner.schemas
    assert answer_schema["properties"]["plan"] == PLAN_SCHEMA
    assert answer_schema["required"] == ["questions"]
    assert answer_schema["additionalProperties"] is False


def test_questions_without_the_field_fit_the_answer_schema(tmp_path):
    runner = ResumingRunner(PLAN)

    draft(runner, make_ctx(tmp_path))

    jsonschema.validate({"questions": ["Which page?"]}, runner.schemas[0])


@pytest.mark.parametrize(
    "questions", [["Q?"] * 6, ["x" * 401]], ids=["six", "overlong"]
)
def test_answer_schema_shows_the_agent_the_question_limits(tmp_path, questions):
    runner = ResumingRunner(PLAN)

    draft(runner, make_ctx(tmp_path))

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"questions": questions}, runner.schemas[0])


def test_resumed_and_repair_runs_get_the_same_schema(tmp_path):
    ctx = make_ctx(tmp_path)
    draft(ResumingRunner(PLAN), ctx)
    runner = ResumingRunner({"questions": [], "plan": {}}, PLAN)
    errors = iter([["steps: required"], []])

    draft(runner, ctx, validate=lambda plan: next(errors))

    first, repair = runner.schemas
    assert first == repair
    assert first["properties"]["plan"] == PLAN_SCHEMA


def test_rerun_resumes_with_only_the_new_comments(tmp_path):
    ctx = make_ctx(
        tmp_path, schema.Comment("Earlier answer.", by_pipeline=False)
    )
    draft(ResumingRunner(PLAN), ctx)
    ctx.comments.append(schema.Comment("Use total.", by_pipeline=True))
    runner = ResumingRunner(PLAN)

    draft(runner, ctx, update="## Diff\n+x")

    [(message, resume)] = runner.calls
    assert resume == "s1"
    assert "[pipeline] Use total." in message
    assert "## Diff\n+x" in message
    assert "Earlier answer." not in message
    assert PROMPT not in message
    assert sessions(ctx)["plan"]["seen"] == 2


def test_changed_description_is_sent_to_the_resumed_session(tmp_path):
    ctx = make_ctx(tmp_path)
    draft(ResumingRunner(PLAN), ctx)
    ctx.ticket.description = "Plan it, paging too."
    runner = ResumingRunner(PLAN)

    draft(runner, ctx)

    assert "now reads:\nPlan it, paging too." in runner.calls[0][0]


def test_missing_session_starts_a_new_one_from_the_full_prompt(tmp_path):
    ctx = make_ctx(tmp_path)
    draft(ResumingRunner(PLAN), ctx)
    runner = ResumingRunner(PLAN, missing={"s1"})

    _, plan = draft(runner, ctx)

    assert plan == {"steps": 1}
    assert runner.calls[1] == (SENT, None)
    assert sessions(ctx)["plan"]["session"] == "s2"


def test_repair_run_resumes_with_only_the_errors(tmp_path):
    ctx = make_ctx(tmp_path)
    runner = ResumingRunner({"questions": [], "plan": {}}, PLAN)
    errors = iter([["steps: required"], []])

    _, plan = draft(runner, ctx, validate=lambda plan: next(errors))

    assert plan == {"steps": 1}
    message, resume = runner.calls[1]
    assert resume == "s1"
    assert message.endswith("- steps: required")
    assert PROMPT not in message


def test_draft_returns_the_agents_reply_to_a_question(tmp_path):
    ctx = make_ctx(tmp_path)
    runner = OneShotRunner(PLAN | {"reply": "Not only staleness."})

    result, plan = draft(runner, ctx)

    assert result.reply == "Not only staleness."
    assert plan == {"steps": 1}


def test_draft_asks_for_answers_in_the_reply_not_the_artifact(tmp_path):
    runner = OneShotRunner(PLAN)

    draft(runner, make_ctx(tmp_path, schema.Comment("Why?", False, "c1")))

    assert 'answer it in "reply"' in runner.calls[0][0]


def test_reply_rule_only_with_unanswered_comments(tmp_path):
    runner = OneShotRunner(PLAN)

    draft(runner, make_ctx(tmp_path))

    assert runner.calls == [(PROMPT, None)]


def test_unanswered_comments_are_named(tmp_path):
    runner = OneShotRunner(PLAN)
    ctx = make_ctx(
        tmp_path,
        schema.Comment("Question?", True, "c1"),
        schema.Comment("Why v2?", False, "c2"),
    )

    draft(runner, ctx)

    prompt = runner.calls[0][0]
    assert prompt.endswith("## Comments to answer\n- Why v2?\n")


def test_comment_is_answered_once(tmp_path):
    ctx = make_ctx(tmp_path, schema.Comment("Why v2?", False, "c1"))
    draft(OneShotRunner(PLAN), ctx)
    runner = OneShotRunner(PLAN)

    draft(runner, ctx)

    assert runner.calls == [(PROMPT, None)]


def test_failed_agent_leaves_the_comment_unanswered(tmp_path):
    ctx = make_ctx(tmp_path, schema.Comment("Why v2?", False, "c1"))

    class Failing(OneShotRunner):
        def run(self, prompt, cwd, schema=None, edit=False):
            self.calls.append((prompt, None))
            return base_runner.AgentResult(None, error="crashed")

    draft(Failing(), ctx)

    assert ctx.answered() == set()


def test_draft_that_does_not_answer_leaves_comments_to_another(tmp_path):
    ctx = make_ctx(tmp_path, schema.Comment("Why v2?", False, "c1"))
    runner = OneShotRunner(PLAN | {"reply": "v1 is gone."})

    result, _ = drafting.Drafter(runner, ctx, answers=False).draft(
        PROMPT, "plan", lambda plan: [], PLAN_SCHEMA
    )

    assert runner.calls == [(PROMPT, None)]
    assert result.reply is None
    assert ctx.answered() == set()


def test_thread_ends_with_the_pipeline_notes(tmp_path):
    ctx = make_ctx(tmp_path, schema.Comment("hi", False, "c1"))
    ctx.add_note("Review: fix X")

    assert drafting.thread(ctx) == (
        "[author] hi\n\n## Pipeline notes\nReview: fix X"
    )


def test_resumed_session_gets_the_new_notes(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.add_note("old note")
    draft(ResumingRunner(PLAN), ctx)
    ctx.add_note("Review: fix X")
    runner = ResumingRunner(PLAN)

    draft(runner, ctx)

    message = runner.calls[0][0]
    assert "[pipeline] Review: fix X" in message
    assert "old note" not in message


def test_too_many_questions_are_sent_back(tmp_path):
    ctx = make_ctx(tmp_path)
    six = {"questions": [f"Q{n}?" for n in range(6)]}
    runner = OneShotRunner(six, PLAN)

    result, plan = draft(runner, ctx)

    assert plan == {"steps": 1}
    assert result.questions == []
    assert "at most 5 questions" in runner.calls[1][0]


def test_overlong_question_is_sent_back(tmp_path):
    ctx = make_ctx(tmp_path)
    runner = OneShotRunner({"questions": ["x" * 401]}, {"questions": ["Q?"]})

    result, _ = draft(runner, ctx)

    assert result.questions == ["Q?"]
    assert "at most 400 characters each" in runner.calls[1][0]


def test_reply_survives_a_repair_run(tmp_path):
    ctx = make_ctx(tmp_path, schema.Comment("Why v2?", False, "c1"))
    six = {"questions": [f"Q{n}?" for n in range(6)], "reply": "v1 is gone."}
    runner = OneShotRunner(six, PLAN)

    result, _ = draft(runner, ctx)

    assert result.reply == "v1 is gone."


def test_rejected_answer_drops_its_reply_and_leaves_the_comment(tmp_path):
    ctx = make_ctx(tmp_path, schema.Comment("Why v2?", False, "c1"))
    overlong = {"questions": ["x" * 401], "reply": "I asked two questions."}
    runner = OneShotRunner(overlong, overlong)

    result, plan = draft(runner, ctx)

    assert plan is None
    assert "plan breaks the contract" in str(result.error)
    assert result.reply == ""
    assert ctx.answered() == set()
