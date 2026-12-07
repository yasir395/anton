"""Shared by stages whose agent drafts one JSON artifact or asks questions."""

from collections import abc
import json
import logging
import pathlib
import threading

from src.agents import base_runner
from src.pipeline import base_stage
from src.ticket_tracking import schema

logger = logging.getLogger(__name__)

# Each artifact's latest agent session, so a rerun continues it.
SESSIONS = "sessions.json"
# Drafts running at once (one per service) share these scratch files.
_SCRATCH_LOCK = threading.Lock()

_FOLLOW_UP = """\
Your last answer was sent back, or its run did not finish. What is new
since then, oldest first ([pipeline] marks the pipeline's questions and
notes: review findings and failures; the rest are the author's answers and
change requests):

{news}

Redo the work to address all of it, re-reading any file that may have
changed since, and reply in the same format as before.
"""

# A person's question must be answered where they asked it; an answer kept
# in the artifact goes unseen and then leaks into the knowledge base.
REPLY_RULE = """
If an author's comment asks you a question, answer it in "reply", plain
text for the ticket thread. Keep the answer out of the artifact itself.
"""


# A question list longer than this is sent back: people answer few.
MAX_QUESTIONS = 5
MAX_QUESTION_CHARS = 400


def _tagged(comments: list[schema.Comment]) -> str:
    return "\n\n".join(
        f"[{'pipeline' if comment.by_pipeline else 'author'}] {comment.body}"
        for comment in comments
    )


def thread(ctx: base_stage.TicketContext) -> str:
    """Returns the ticket's comments, then the pipeline's notes.

    Comments are oldest first, tagged by who wrote them; notes (review
    findings, gate notes, failures) live in scratch, not the thread.
    """
    notes = ctx.notes()
    if not notes:
        return _tagged(ctx.comments)
    return f"{_tagged(ctx.comments)}\n\n## Pipeline notes\n" + "\n\n".join(
        notes
    )


def _answering(comments: list[schema.Comment]) -> str:
    """Returns what asks the agent to answer `comments`, if any."""
    if not comments:
        return ""
    listed = "".join(f"- {comment.body}\n" for comment in comments)
    return f"{REPLY_RULE}\n## Comments to answer\n{listed}"


def _question_errors(questions: list) -> list[str]:
    """Returns why a question list is too long to ask, if it is."""
    if len(questions) > MAX_QUESTIONS or any(
        len(str(question)) > MAX_QUESTION_CHARS for question in questions
    ):
        return [
            f"questions: ask at most {MAX_QUESTIONS} questions of at most"
            f" {MAX_QUESTION_CHARS} characters each; keep only those the work"
            " cannot go on without"
        ]
    return []


class Drafter:
    """Has a stage's agent draft one JSON artifact for a ticket, or ask.

    Attributes:
        runner: Runs the stage's agent.
        ctx: The ticket.
        cwd: Where the agent works; the ticket's scratch folder by default.
        edit: What the agent may edit, and its answer's check; None to
            only read.
        session_key: Where its session is kept, the drafted field by
            default; drafts of one field running at once each need their own.
        answers: Whether it answers people's comments; of drafts running at
            once only one does, so each comment gets one reply.
    """

    def __init__(  # noqa: PLR0913 - only parallel drafts need the last two
        self,
        runner: base_runner.AgentRunner,
        ctx: base_stage.TicketContext,
        cwd: pathlib.Path | None = None,
        edit: base_runner.EditScope | None = None,
        session_key: str = "",
        *,
        answers: bool = True,
    ) -> None:
        self.runner = runner
        self.ctx = ctx
        self.cwd = cwd or ctx.scratch_dir
        self.edit = edit
        self.session_key = session_key
        self.answers = answers

    def draft(
        self,
        prompt: str,
        field: str,
        validate: abc.Callable[[dict], list[str]],
        field_schema: dict,
        update: str = "",
    ) -> tuple[base_stage.StageResult, dict | None]:
        """Asks the agent for `field` or questions; one repair run if invalid.

        It continues the session its last draft of `field` left, sent only
        what is new: later comments, a changed description and `update`. If
        the session is gone, it starts a new one from `prompt`.

        Args:
            prompt: The task. The agent answers `{"questions": [...]}` or
                `{"questions": [], field: {...}}`.
            field: Names the artifact, e.g. "spec".
            validate: Returns the artifact's contract errors, including
                those its JSON Schema cannot express.
            field_schema: The artifact's JSON Schema; the agent's answer
                must fit it.
            update: What else a resumed session must see, e.g. a new diff.

        Returns:
            The stage result with usage summed over runs, and the valid
            artifact; or the result with questions or an error, and None.
        """
        key = self.session_key or field
        earlier = self._sessions().get(key)
        session, message = None, ""
        if earlier:
            session, message = (
                earlier["session"],
                self._follow_up(earlier, update),
            )
        # Each person's comment is answered by one run only.
        unanswered = [
            c
            for c in self.ctx.comments
            if self.answers
            and not c.by_pipeline
            and c.id not in self.ctx.answered()
        ]
        prompt += _answering(unanswered)
        message += _answering(unanswered) if message else ""
        result = base_stage.StageResult(success=False)
        errors: list[str] = []
        next_prompt = prompt
        # Questions come without the artifact, so only they are required.
        answer_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["questions"],
            "properties": {
                "questions": {
                    "type": "array",
                    "maxItems": MAX_QUESTIONS,
                    "items": {
                        "type": "string",
                        "maxLength": MAX_QUESTION_CHARS,
                    },
                },
                "reply": {"type": "string"},
                field: field_schema,
            },
        }
        for _ in range(2):
            answer = self._run(
                field, answer_schema, next_prompt, session, message
            )
            session = self._remember(key, answer)
            artifact = self._artifact(result, field, answer)
            errors = _question_errors(result.questions)
            if errors:
                result.questions = []
            elif artifact is not None:
                errors = validate(artifact)
            if not errors:
                if not answer.error:
                    with _SCRATCH_LOCK:
                        self.ctx.mark_answered(c.id for c in unanswered)
                return result, artifact
            message = "It breaks the schema; fix these and reply again:\n- " + (
                "\n- ".join(errors)
            )
            next_prompt = (
                f"{prompt}\n## Your previous {field}\n{json.dumps(artifact)}"
                f"\n\n{message}"
            )
        result.error = f"{field} breaks the contract: " + "; ".join(errors)
        # Its reply was written for the rejected answer, e.g. its questions.
        result.reply = ""
        return result, None

    def _sessions(self) -> dict:
        path = self.ctx.scratch_dir / SESSIONS
        return (
            json.loads(path.read_text(encoding="utf-8"))
            if path.exists()
            else {}
        )

    def _follow_up(self, earlier: dict, update: str) -> str:
        notes = self.ctx.notes()[earlier.get("notes_seen", 0) :]
        news = [
            _tagged(self.ctx.comments[earlier["seen"] :]),
            "\n\n".join(f"[pipeline] {note}" for note in notes),
        ]
        if self.ctx.ticket.description != earlier["description"]:
            news.append(
                "The ticket's description now reads:\n"
                f"{self.ctx.ticket.description}"
            )
        news.append(update)
        return _FOLLOW_UP.format(
            news="\n\n".join(n for n in news if n) or "(none)"
        )

    def _run(
        self,
        field: str,
        answer_schema: dict,
        prompt: str,
        session: str | None,
        message: str,
    ) -> base_runner.AgentResult:
        """Continues `session` with `message`, or else runs `prompt` anew."""
        if session:
            try:
                return self.runner.run(
                    message,
                    self.cwd,
                    answer_schema,
                    edit=self.edit,
                    resume=session,
                )
            except base_runner.SessionNotFoundError:
                logger.warning(
                    "session_missing",
                    extra={"field": field, "session": session},
                )
        return self.runner.run(prompt, self.cwd, answer_schema, edit=self.edit)

    def _remember(
        self, key: str, answer: base_runner.AgentResult
    ) -> str | None:
        """Saves `answer`'s session for a later rerun, and returns it."""
        if answer.session_id:
            # Re-read: a draft running alongside may have saved its own.
            with _SCRATCH_LOCK:
                sessions = self._sessions()
                sessions[key] = {
                    "session": answer.session_id,
                    "seen": len(self.ctx.comments),
                    "notes_seen": len(self.ctx.notes()),
                    "description": self.ctx.ticket.description,
                }
                (self.ctx.scratch_dir / SESSIONS).write_text(
                    json.dumps(sessions, indent=2), encoding="utf-8"
                )
        return answer.session_id

    def _artifact(
        self,
        result: base_stage.StageResult,
        field: str,
        answer: base_runner.AgentResult,
    ) -> dict | None:
        """Adds `answer`'s usage to `result`, and returns its artifact.

        Returns:
            The drafted `field`, or None after setting the error or the
            questions on `result`.
        """
        result.tokens_in += answer.tokens_in
        result.tokens_out += answer.tokens_out
        result.cost_usd += answer.cost_usd
        result.agent_duration_ms += answer.duration_ms
        if answer.error:
            result.error = f"{field.capitalize()} agent failed: {answer.error}"
            return None
        output = answer.output
        if not isinstance(output, dict):
            result.error = (
                f"{field.capitalize()} agent returned no JSON: {output!r}"
            )
            return None
        # A repair run rarely repeats the first run's answer.
        if self.answers:
            result.reply = output.get("reply") or result.reply
        if output["questions"]:
            result.questions = output["questions"]
            return None
        return output.get(field) or {}
