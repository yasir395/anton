"""Runs a picked-up ticket through the pipeline stages."""

import datetime
import hashlib
import json
import logging
import pathlib
import shutil
import time

from src import logs
from src import retro
from src.pipeline import base_gate
from src.pipeline import base_stage
from src.pipeline import routing
from src.ticket_tracking import base_client
from src.ticket_tracking import fsm
from src.ticket_tracking import schema

logger = logging.getLogger(__name__)

SCRATCH_ROOT = pathlib.Path(".sdlc/tickets")
# A halt's comment is one line of at most this many characters of its
# reason; the whole reason is logged.
HALT_CHARS = 300
# Marks a ticket the pipeline finished, in its scratch folder.
FINISHED = "finished"


class Orchestrator:
    """Runs tickets through the stages, each reviewed by its gates.

    Attributes:
        client: The issue tracker.
        stages: The implementation of each stage.
        gates: Every gate, in the order they review; disabled ones are
            skipped unless a stage needs a human.
        scratch_root: Parent of every ticket's scratch folder.
        events_db: The event log a finished ticket's retrospective is
            written from; None publishes none.
    """

    def __init__(
        self,
        client: base_client.IssueTrackerClient,
        stages: dict[schema.Stage, base_stage.BaseStage],
        gates: list[base_gate.Gate] | None = None,
        scratch_root: pathlib.Path = SCRATCH_ROOT,
        events_db: pathlib.Path | None = None,
    ) -> None:
        self.client = client
        self.stages = stages
        self.gates = gates or []
        self.scratch_root = scratch_root
        self.events_db = events_db
        self.fsm = fsm.TicketFSM()

    def implement(self, ticket: schema.Ticket) -> None:
        """Runs `ticket` from its stage, or the first, until done or stopped.

        A ticket with a stage resumes there; one without starts fresh.
        """
        # Every event while working on the ticket, e.g. each agent run, is
        # stamped with it, so the dashboard can roll usage up per ticket.
        logs.bind(ticket_id=ticket.id, ticket_title=ticket.title)
        try:
            self._implement(ticket)
        finally:
            logs.clear()

    def halt(self, ticket: schema.Ticket, reason: str) -> None:
        """Stops the pipeline and holds the ticket where it is for a human."""
        first = reason.strip().splitlines()[0] if reason.strip() else reason
        self.client.comment_on_ticket(
            ticket.id, f"The pipeline stopped: {first[:HALT_CHARS]}"
        )
        self.client.put_on_hold(ticket.id)
        logger.warning(
            "pipeline_halted",
            extra={
                "ticket_id": ticket.id,
                "stage": ticket.stage,
                "reason": reason,
            },
        )

    def publish(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        artifacts: list[pathlib.Path],
    ) -> None:
        """Publishes a `routing.PUBLISHED` stage's artifacts on the ticket.

        One document per stage, updated in place when the stage reruns; its
        ID is kept in the scratch folder's documents.json. Unchanged content
        is not published again, so a resumed ticket adds no versions.
        """
        title = routing.PUBLISHED.get(stage)
        if title is None:
            return
        content = "\n\n".join(
            f"# {path.stem.replace('-', ' ').capitalize()}\n\n"
            f"{path.read_text(encoding='utf-8')}"
            for path in artifacts
        )
        entry = self._document(ctx, stage, title, content)
        ctx.documents[stage] = schema.Document(entry["id"], entry["url"])

    def _document(
        self, ctx: base_stage.TicketContext, key: str, title: str, content: str
    ) -> dict:
        """Publishes `content` as the ticket's `key` document, if it changed.

        Returns:
            The document's entry in documents.json: its id, url and digest.
        """
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        path = ctx.scratch_dir / "documents.json"
        published = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.exists()
            else {}
        )
        entry = published.get(key)
        if entry is None or entry["digest"] != digest:
            document = self.client.publish_document(
                ctx.ticket.id,
                f"{ctx.ticket.title}: {title}",
                content,
                entry["id"] if entry else None,
            )
            entry = {"id": document.id, "url": document.url, "digest": digest}
            published[key] = entry
            path.write_text(json.dumps(published, indent=2), encoding="utf-8")
            logger.info(
                "document_published",
                extra={"ticket_id": ctx.ticket.id, "stage": key},
            )
        return entry

    def _context(self, ticket: schema.Ticket) -> base_stage.TicketContext:
        """Returns the ticket's context, its scratch folder ready."""
        scratch_dir = self.scratch_root / ticket.id
        # Before calling Linear: if that fails, the ticket resumes from here.
        scratch_dir.mkdir(parents=True, exist_ok=True)
        if ticket.stage is None:
            self._start_fresh(scratch_dir)
        return base_stage.TicketContext(
            ticket, scratch_dir, self.client.get_comments(ticket.id)
        )

    def _implement(self, ticket: schema.Ticket) -> None:
        if ticket.stage and not (self.scratch_root / ticket.id).is_dir():
            self.halt(
                ticket,
                f"no scratch folder on this machine, so {ticket.stage} cannot"
                f" resume: copy {self.scratch_root / ticket.id} from the"
                " machine that ran it, or move the ticket to Todo to start"
                " over; then take it off hold",
            )
            return
        ctx = self._context(ticket)
        if not self._branch(ctx):
            self.halt(ticket, "Linear gave the ticket no branch name")
            return
        self._run_stages(ctx)

    def _run_stages(self, ctx: base_stage.TicketContext) -> None:
        ticket = ctx.ticket
        loop_backs = 0
        stage = self._first_stage(ctx)
        while stage is not None:
            if stage not in self.stages:
                self.halt(ticket, f"no implementation for stage {stage}")
                return
            result = self._run_stage(ctx, stage)
            if self._waits(ctx, stage, result):
                return
            approved = (
                self._gate(ctx, stage, result) if result.success else None
            )
            if result.success and approved is None:
                return
            if approved is True:
                stage = routing.next_stage(stage, ticket.type)
                continue
            if loop_backs >= routing.MAX_LOOP_BACKS:
                self.halt(ticket, f"{stage} failed: {self._error(result)}")
                return
            loop_backs += 1
            retry = self._send_back(ctx, stage, result, approved)
            if retry is None:
                return  # halted
            stage = retry
        self._finish(ctx)

    def _waits(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        result: base_stage.StageResult,
    ) -> bool:
        """Posts a stage's reply; returns whether the ticket now waits.

        It waits on people: for answers to the stage's questions, posted
        here, or quietly, e.g. for pull request reviews.
        """
        if result.reply:
            self._reply(ctx, stage, result.reply)
        if result.questions:
            self._ask(ctx.ticket, result.questions)
            return True
        if result.waiting:
            logger.info(
                "stage_waiting_quietly",
                extra={"ticket_id": ctx.ticket.id, "stage": stage},
            )
        return result.waiting

    def _finish(self, ctx: base_stage.TicketContext) -> None:
        """Lets each stage act on its approved work, then hands the ticket on.

        Every stage and gate has passed; a person tests it next.
        """
        for finished in routing.PIPELINE:
            if finished in self.stages:
                self.stages[finished].finish(ctx)
        self.fsm.change_status(
            self.client,
            ctx.ticket,
            routing.FINAL_STATUS,
            reason="pipeline complete",
        )
        (ctx.scratch_dir / FINISHED).write_text("", encoding="utf-8")
        self._retrospect(ctx)

    def _retrospect(self, ctx: base_stage.TicketContext) -> None:
        """Publishes where the finished ticket's time went, and its anomalies.

        Findings worth fixing go in docs/improvements.md (Step 17).
        """
        if self.events_db is None or not self.events_db.exists():
            return
        found = retro.retros(
            self.events_db, datetime.datetime.min, ctx.ticket.id
        )
        if found:
            self._document(ctx, "retro", "Retrospective", found[0].render())

    def finished(self, ticket: schema.Ticket) -> bool:
        """Returns whether the pipeline handed `ticket` on to its tester."""
        return (self.scratch_root / ticket.id / FINISHED).exists()

    def _branch(self, ctx: base_stage.TicketContext) -> str:
        """Sets the ticket's branch, fixed on first use; returns it.

        Linear renames its branch with the title; the work stays put.
        """
        path = ctx.scratch_dir / "branch.txt"
        if path.exists():
            ctx.ticket.branch_name = path.read_text(encoding="utf-8")
        elif ctx.ticket.branch_name:
            path.write_text(ctx.ticket.branch_name, encoding="utf-8")
        return ctx.ticket.branch_name

    def _start_fresh(self, scratch_dir: pathlib.Path) -> None:
        # A reopened ticket must not reuse its last run's outputs or
        # approvals; documents.json stays so its Linear documents are updated
        # in place.
        for path in scratch_dir.iterdir():
            if path.name == "documents.json":
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()

    def _first_stage(
        self, ctx: base_stage.TicketContext
    ) -> schema.Stage | None:
        # Rerunning the interrupted stage is safe because stages are
        # idempotent.
        stage = ctx.ticket.stage or routing.next_stage(None, ctx.ticket.type)
        if (
            stage is not None
            and ctx.ticket.state == schema.TicketStatus.IN_PROGRESS
            and routing.STAGE_STATUS.get(stage) == schema.TicketStatus.IN_REVIEW
            and self._sent_back(ctx)
        ):
            (ctx.scratch_dir / FINISHED).unlink(missing_ok=True)
            self._loop_back(
                ctx,
                stage,
                routing.REWORK,
                "Their comments say what to change.",
                reason="was sent back by a person",
            )
            return routing.REWORK
        return stage

    def _sent_back(self, ctx: base_stage.TicketContext) -> bool:
        """Returns whether a person, not Linear, moved it to In Progress.

        Linear's automation moves it there too, e.g. when a second pull
        request opens; only a person says what to change, or tests it.
        """
        return (ctx.scratch_dir / FINISHED).exists() or any(
            not comment.by_pipeline and comment.id not in ctx.answered()
            for comment in ctx.comments
        )

    def _run_stage(
        self, ctx: base_stage.TicketContext, stage: schema.Stage
    ) -> base_stage.StageResult:
        logs.bind(stage=stage)
        self.fsm.start_stage(self.client, ctx.ticket, stage)
        started = time.monotonic()
        result = self.stages[stage].run(ctx)
        logger.info(
            "stage_finished",
            extra={
                "ticket_id": ctx.ticket.id,
                "stage": stage,
                "success": result.success,
                "error": result.error,
                "tokens_in": result.tokens_in,
                "tokens_out": result.tokens_out,
                "cost_usd": result.cost_usd,
                "agent_duration_ms": result.agent_duration_ms,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return result

    def _gate(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        result: base_stage.StageResult,
    ) -> bool | schema.Stage | None:
        """Publishes a successful stage's work and has its gates review it.

        Returns:
            What `_review` returns; True when no gate reviews the stage.
        """
        self.publish(ctx, stage, result.artifacts)
        names = routing.GATED.get(stage, set())
        skipped = (
            routing.NO_HUMAN.get(ctx.ticket.type, set())
            if ctx.ticket.type
            else set()
        )
        if stage in skipped and not result.needs_human:
            names = names - {"human"}
        reviewers = [gate for gate in self.gates if gate.name in names]
        if not reviewers:
            return True
        return self._review(
            ctx,
            stage,
            reviewers,
            result.artifacts,
            result.needs_human or stage in routing.ALWAYS_HUMAN,
        )

    def _send_back(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        result: base_stage.StageResult,
        approved: bool | schema.Stage | None,
    ) -> schema.Stage | None:
        """Returns the stage to rerun after a failure or rejection.

        Returns:
            The stage to rerun, or None after halting the ticket because no
            stage can fix it.
        """
        if result.success:
            retry = stage if approved is False else approved
        else:
            retry = None if result.fatal else routing.ON_FAILURE.get(stage)
        if not isinstance(retry, schema.Stage):
            self.halt(ctx.ticket, f"{stage} failed: {self._error(result)}")
            return None
        # A gate's rejection already noted its notes and reset the stage.
        if not result.success:
            self._loop_back(ctx, stage, retry, result.error)
        elif retry != stage:
            self._loop_back(
                ctx,
                stage,
                retry,
                "The gate's notes above say what to change.",
                reason="needs a change to an earlier stage",
            )
        return retry

    def _error(self, result: base_stage.StageResult) -> str | None:
        # A successful stage only fails when its gates keep rejecting it.
        if result.success:
            return "the gates kept asking for changes"
        return result.error

    def _reply(
        self, ctx: base_stage.TicketContext, stage: schema.Stage, reply: str
    ) -> None:
        """Posts a stage's answer to a person's question in the thread."""
        self.client.comment_on_ticket(ctx.ticket.id, reply)
        ctx.comments.append(schema.Comment(reply, by_pipeline=True))
        logger.info(
            "stage_replied", extra={"ticket_id": ctx.ticket.id, "stage": stage}
        )

    def _ask(self, ticket: schema.Ticket, questions: list[str]) -> None:
        """Posts a stage's questions; the ticket waits at its stage."""
        numbered = "\n".join(
            f"{number}. {question}"
            for number, question in enumerate(questions, start=1)
        )
        self.client.ask(
            ticket.id,
            f"Before this ticket can continue, please answer:\n\n{numbered}"
            "\n\nReply in a comment; the pipeline picks it up on its next"
            " poll.",
        )
        logger.info(
            "stage_waiting",
            extra={
                "ticket_id": ticket.id,
                "stage": ticket.stage,
                "question_count": len(questions),
            },
        )

    def _review(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        gates: list[base_gate.Gate],
        artifacts: list[pathlib.Path],
        needs_human: bool = False,
    ) -> bool | schema.Stage | None:
        """Runs the enabled `gates` in order on `stage`'s artifacts.

        Args:
            ctx: The ticket being reviewed.
            stage: The stage that produced `artifacts`.
            gates: The gates that review `stage`, in review order.
            artifacts: What to review.
            needs_human: Run human gates even if disabled (design rule 2).

        Returns:
            True if all approve; False if one asked for changes, after
            posting its notes and deleting the artifacts so the stage redoes
            them; the earlier stage to rerun from instead if the gate said
            the change belongs there; None if the run stops here, waiting
            for a human or halted.
        """
        approvals: list[pathlib.Path] = []
        for gate in gates:
            if not gate.enabled and not (needs_human and gate.human):
                logger.info(
                    "gate_skipped",
                    extra={
                        "ticket_id": ctx.ticket.id,
                        "stage": stage,
                        "gate": gate.name,
                    },
                )
                continue
            verdict = self._check(ctx, stage, gate, artifacts)
            if verdict.error is not None:
                self.halt(
                    ctx.ticket, f"{gate.name} gate failed: {verdict.error}"
                )
                return None
            if verdict.request is not None:
                self.client.ask(ctx.ticket.id, verdict.request)
                return None
            if not verdict.approved:
                ctx.add_note(
                    f"The {gate.name} gate asked for changes to {stage}:"
                    f"\n\n{verdict.notes}"
                )
                logger.info(
                    "gate_notes",
                    extra={
                        "ticket_id": ctx.ticket.id,
                        "stage": stage,
                        "gate": gate.name,
                        "notes": verdict.notes,
                    },
                )
                for path in artifacts + approvals:
                    path.unlink(missing_ok=True)
                return verdict.redo or False
            approvals += verdict.artifacts
        return True

    def _check(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        gate: base_gate.Gate,
        artifacts: list[pathlib.Path],
    ) -> base_gate.GateResult:
        # Tells the gate's agent run apart from the stage's own.
        logs.bind(gate=gate.name)
        try:
            verdict = gate.check(ctx, stage, artifacts)
        finally:
            logs.unbind("gate")
        logger.info(
            "gate_verdict",
            extra={
                "ticket_id": ctx.ticket.id,
                "stage": stage,
                "gate": gate.name,
                "approved": verdict.approved,
                "error": verdict.error,
                "waiting": verdict.request is not None,
                "tokens_in": verdict.tokens_in,
                "tokens_out": verdict.tokens_out,
                "cost_usd": verdict.cost_usd,
                "agent_duration_ms": verdict.agent_duration_ms,
            },
        )
        return verdict

    def _loop_back(
        self,
        ctx: base_stage.TicketContext,
        failed: schema.Stage,
        retry: schema.Stage,
        error: str | None,
        reason: str = "failed",
    ) -> None:
        """Sends the run back from `failed` to `retry`.

        Notes why (`failed` and `reason`, then `error`) in scratch, which
        the rerun reads after the comments, and deletes the outputs and gate
        approvals of `retry` through `failed`, so each of those stages runs
        again instead of reusing its earlier result.
        """
        ctx.add_note(f"{failed} {reason}, so {retry} runs again:\n\n{error}")
        pipeline = routing.PIPELINE
        redone = pipeline[pipeline.index(retry) : pipeline.index(failed) + 1]
        for stage in redone:
            names = ()
            if stage in self.stages:
                names = self.stages[stage].outputs
                if stage != failed:
                    names += self.stages[stage].progress
            paths = [ctx.scratch_dir / name for name in names]
            paths += ctx.scratch_dir.glob(f"{stage}-*")
            for path in paths:
                path.unlink(missing_ok=True)
        logger.info(
            "stage_loop_back",
            extra={"ticket_id": ctx.ticket.id, "stage": failed, "retry": retry},
        )
