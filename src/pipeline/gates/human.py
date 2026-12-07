"""Human gate: a person approves a stage's artifacts in a ticket comment."""

import hashlib
import json
import pathlib
import re

from src.pipeline import base_gate
from src.pipeline import base_stage
from src.pipeline import routing
from src.ticket_tracking import schema

_APPROVED = re.compile(r"approved\b", re.IGNORECASE)
# Each stage's open request: a digest of the artifacts it showed and the
# comment count when it asked. A loop-back keeps it.
_ASKS = "human-gate.json"


class HumanGate(base_gate.Gate):
    """Asks a person to approve a stage's artifacts on the ticket."""

    name = "human"
    human = True

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled

    def check(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        artifacts: list[pathlib.Path],
    ) -> base_gate.GateResult:
        """Decides from the replies to this gate's request; see `Gate.check`.

        The verdict is the people's comments after its request, as long as
        the artifacts are still the ones it asked about. Changed artifacts,
        e.g. after a rerun, or a request already decided, are asked about
        anew, so no older or unrelated comment decides them.
        """
        digest = hashlib.sha256(
            b"".join(path.read_bytes() for path in artifacts)
        ).hexdigest()
        asks = self._asks(ctx)
        asked = asks.get(stage)
        replies = (
            [c for c in ctx.comments[asked["at"] :] if not c.by_pipeline]
            if asked and asked["digest"] == digest
            else []
        )
        if not replies:
            # The request is the next comment; replies follow it.
            asks[stage] = {"digest": digest, "at": len(ctx.comments)}
            self._save(ctx, asks)
            return base_gate.GateResult(
                approved=False, request=self._request(ctx, stage, artifacts)
            )
        del asks[stage]
        self._save(ctx, asks)
        # The newest reply wins, e.g. "Looks good" then "approved".
        if _APPROVED.match(replies[-1].body.strip()):
            # Change notes stay unanswered: the rerun answers their questions.
            ctx.mark_answered(reply.id for reply in replies)
            return base_gate.GateResult(approved=True)
        notes = "\n\n".join(reply.body for reply in replies)
        return base_gate.GateResult(approved=False, notes=notes)

    def _asks(self, ctx: base_stage.TicketContext) -> dict[str, dict]:
        """Returns each stage's open request: what it showed, and when."""
        path = ctx.scratch_dir / _ASKS
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def _save(self, ctx: base_stage.TicketContext, asks: dict) -> None:
        (ctx.scratch_dir / _ASKS).write_text(
            json.dumps(asks, indent=2), encoding="utf-8"
        )

    def _header(self, stage: schema.Stage) -> str:
        return f"Human review of the {stage} stage"

    def _show(self, path: pathlib.Path) -> str:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".md":
            return text
        # Fenced, or Linear renders e.g. JSON as one jumbled paragraph.
        return f"```{path.suffix.lstrip('.')}\n{text}\n```"

    def _request(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        artifacts: list[pathlib.Path],
    ) -> str:
        document = ctx.documents.get(stage)
        if document is not None:
            # The work lives in a document on the ticket, not in the thread.
            what = f": [{routing.PUBLISHED[stage]}]({document.url})"
        else:
            files = "\n\n".join(
                f"### {path.name}\n{self._show(path)}" for path in artifacts
            )
            what = f"\n\n{files or '(no artifacts)'}"
        return (
            f"{self._header(stage)}{what}\n\n"
            "Reply with a comment starting with `approved` to continue, or "
            "describe the changes you need."
        )
