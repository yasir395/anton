"""Contract every oversight gate implements."""

import dataclasses
import pathlib

from src.pipeline import base_stage
from src.ticket_tracking import schema


@dataclasses.dataclass
class GateResult:
    """A gate's verdict on one stage's artifacts.

    `approved=False` with `notes` asks for changes: the stage reruns with
    the notes in its thread. `request` means the gate needs a human: it is
    posted as a comment and the ticket waits for a reply, then the stage and
    its gates run again. `artifacts` record an approval so a resumed run
    does not review again; they are deleted when a later gate asks for
    changes. An `error` means the gate could not review, which halts.
    `redo` names an earlier stage to rerun from instead, when the change
    asked for belongs there (e.g. new acceptance criteria in the spec).
    """

    approved: bool
    notes: str = ""
    error: str | None = None
    request: str | None = None
    redo: schema.Stage | None = None
    artifacts: list[pathlib.Path] = dataclasses.field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    agent_duration_ms: int = 0


class Gate:
    """One oversight check, named as in config.toml's `gates`.

    A disabled gate auto-passes, except a human gate on artifacts whose
    stage `needs_human`.
    """

    name: str
    enabled: bool = True
    human: bool = False

    def check(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        artifacts: list[pathlib.Path],
    ) -> GateResult:
        """Reviews `stage`'s `artifacts` for `ctx.ticket`."""
        raise NotImplementedError
