"""Contract every pipeline stage implements."""

from collections import abc
import dataclasses
import json
import pathlib

from src.ticket_tracking import schema

# Scratch files a loop-back keeps: no stage's outputs, no "<stage>-" prefix.
_NOTES = "pipeline-notes.json"
_ANSWERED = "answered.json"


@dataclasses.dataclass
class TicketContext:
    """What a stage needs to work on one ticket.

    Attributes:
        ticket: The ticket being processed.
        scratch_dir: The ticket's `.sdlc/tickets/<id>/` folder; stages read
            inputs from and write artifacts to it.
        comments: The ticket's comment thread, oldest first, including
            answers to questions a stage asked.
        documents: Each stage's work published on the ticket so far.
    """

    ticket: schema.Ticket
    scratch_dir: pathlib.Path
    comments: list[schema.Comment] = dataclasses.field(default_factory=list)
    documents: dict[schema.Stage, schema.Document] = dataclasses.field(
        default_factory=dict
    )

    def add_note(self, text: str) -> None:
        """Keeps a note for later runs, e.g. a gate's change notes.

        Notes stay in scratch, never in the ticket's thread, which shows
        only documents and questions.
        """
        self._write(_NOTES, [*self.notes(), text])

    def notes(self) -> list[str]:
        """Returns the pipeline's notes on the ticket, oldest first."""
        return self._read(_NOTES, [])

    def answered(self) -> set[str]:
        """Returns the IDs of people's comments a stage has answered."""
        return set(self._read(_ANSWERED, []))

    def mark_answered(self, ids: abc.Iterable[str]) -> None:
        """Records comments as answered, so no later run answers them."""
        self._write(_ANSWERED, sorted(self.answered() | set(ids)))

    def _read(self, name: str, empty: list) -> list:
        path = self.scratch_dir / name
        if not path.exists():
            return empty
        return json.loads(path.read_text(encoding="utf-8"))

    def _write(self, name: str, value: list) -> None:
        (self.scratch_dir / name).write_text(
            json.dumps(value, indent=2), encoding="utf-8"
        )


@dataclasses.dataclass
class StageResult:
    """Outcome of one stage run.

    `success=False` with an `error` is an expected failure, such as a
    review rejecting the code. Bugs and outages raise instead. `questions`
    means the stage needs a human's answers before it can finish: the
    ticket waits for a reply, then the stage runs again. `needs_human` runs
    the human gate on the artifacts even when it is disabled, e.g. for a
    new-service design. `fatal` marks an error no rerun can fix, such as
    missing configuration: it halts instead of looping back. `reply`
    answers a question a person asked in the thread; it is posted there,
    never put in the artifact. `waiting` means the stage waits on people
    outside the ticket (e.g. pull request reviews): the ticket stays at
    its stage, nothing is posted, and the next poll runs it again.
    """

    success: bool
    error: str | None = None
    fatal: bool = False
    questions: list[str] = dataclasses.field(default_factory=list)
    needs_human: bool = False
    reply: str | None = None
    waiting: bool = False
    artifacts: list[pathlib.Path] = dataclasses.field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    agent_duration_ms: int = 0


class BaseStage:
    """One pipeline step, identified by its `schema.Stage`.

    `run` must be safe to repeat: if its artifact already exists in
    `scratch_dir`, return it instead of redoing the work. `outputs` names
    those files; a loop-back deletes them so the stage runs again.
    `progress` names files that record finished parts of the work: they
    survive the stage retrying itself, but not a later stage sending the
    work back.
    """

    name: schema.Stage
    outputs: tuple[str, ...] = ()
    progress: tuple[str, ...] = ()

    def run(self, ctx: TicketContext) -> StageResult:
        """Runs the stage for `ctx.ticket` and returns its outcome."""
        raise NotImplementedError

    def finish(self, ctx: TicketContext) -> None:
        """Acts on the approved artifacts once every stage and gate passed.

        Must be safe to repeat, like `run`. Does nothing by default.
        """
