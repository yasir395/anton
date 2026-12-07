"""Senior-agent gate: a stronger model reviews a stage's artifacts."""

import json
import pathlib

from src.agents import base_runner
from src.pipeline import base_gate
from src.pipeline import base_stage
from src.pipeline.stages import drafting
from src.ticket_tracking import schema

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "approved": {"type": "boolean"},
        "notes": {"type": "string"},
        "redo_design": {"type": "boolean"},
    },
    "required": ["approved", "notes"],
}

# Stages whose artifacts make claims about the code, so the gate runs in
# the ticket's checkouts and can read it.
READS_CODE = {
    schema.Stage.RCA,
    schema.Stage.ORIENTATION,
    schema.Stage.KNOWLEDGE_UPDATE,
}

_RUBRIC = """\
You are the Reviewer, checking the {stage} stage's artifacts below. The
ticket's description and comments are the requirements; the spec must
reflect them faithfully. Approve only if all of these hold:

- Every acceptance criterion is met or clearly planned for.
- Nothing outside the spec's scope is added, and nothing out of scope is
  touched.
- No detail is invented that the ticket does not state or imply.
- Nothing the change clearly implies is missing or vague, such as an
  interface or data change, or a risk.
- It is the simplest approach that works and follows the codebase's
  existing patterns.
- A change plan's complexity is not under-rated: low only if the plan
  leaves nothing to judge; high for subtle logic, concurrency or security.
  The rating picks the model that writes the code.
- {code} Do not edit anything.

Comments marked [pipeline] are the pipeline's questions; the others are
the author's answers and change requests. "Pipeline notes", after the
comments, are earlier review notes and failures.

If you approve, "notes" may be empty. If not, list in "notes" each change
needed, specific enough to act on without asking. If a change belongs in
the spec or design rather than in this stage's artifacts (e.g. new
acceptance criteria from the author's answers), also set "redo_design":
true, so Design runs again with your notes before this stage.
"""


class SeniorAgentGate(base_gate.Gate):
    """Approves a stage's artifacts or lists the changes they need."""

    name = "senior_agent"

    def __init__(
        self, runner: base_runner.AgentRunner, checkouts: pathlib.Path
    ) -> None:
        self.runner = runner
        self.checkouts = checkouts

    def check(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        artifacts: list[pathlib.Path],
    ) -> base_gate.GateResult:
        """Runs the review agent; see `Gate.check`."""
        approval = ctx.scratch_dir / f"{stage}-senior-approval.json"
        if approval.exists():
            return base_gate.GateResult(approved=True, artifacts=[approval])
        cwd = self.checkouts if stage in READS_CODE else ctx.scratch_dir
        answer = self.runner.run(
            self._prompt(ctx, stage, artifacts), cwd, VERDICT_SCHEMA
        )
        verdict = base_gate.GateResult(
            approved=False,
            tokens_in=answer.tokens_in,
            tokens_out=answer.tokens_out,
            cost_usd=answer.cost_usd,
            agent_duration_ms=answer.duration_ms,
        )
        output = answer.output
        if answer.error:
            verdict.error = f"review agent failed: {answer.error}"
        elif not isinstance(output, dict):
            verdict.error = f"review agent returned no JSON: {output!r}"
        elif not output["approved"] and not output["notes"].strip():
            verdict.error = "review agent asked for changes without notes"
        elif output["approved"]:
            approval.write_text(json.dumps(output, indent=2), encoding="utf-8")
            verdict.approved = True
            verdict.artifacts = [approval]
        else:
            verdict.notes = output["notes"]
            if output.get("redo_design") and stage != schema.Stage.DESIGN:
                verdict.redo = schema.Stage.DESIGN
        return verdict

    def _prompt(
        self,
        ctx: base_stage.TicketContext,
        stage: schema.Stage,
        artifacts: list[pathlib.Path],
    ) -> str:
        ticket = ctx.ticket
        spec_path = ctx.scratch_dir / "spec.md"
        spec = (
            spec_path.read_text(encoding="utf-8")
            if spec_path.exists() and spec_path not in artifacts
            else ""
        )
        files = "\n\n".join(
            f"### {path.name}\n{path.read_text(encoding='utf-8')}"
            for path in artifacts
        )
        code = (
            "Claims about the current code match the files checked out here."
            if stage in READS_CODE
            # With no checkout, an agent told to verify code goes looking for
            # other copies on disk.
            else "No code is checked out for this stage, so do not look for"
            " any: judge against the ticket, its comments and the service docs"
            " in the artifacts. Orientation checks claims about the code."
        )
        return (
            f"{_RUBRIC.format(stage=stage, code=code)}\n"
            f"## Ticket\nTitle: {ticket.title}\n\n"
            f"{ticket.description or '(no description)'}\n\n"
            f"## Comments, oldest first\n{drafting.thread(ctx) or '(none)'}\n\n"
            + (f"## Spec\n{spec}\n\n" if spec else "")
            + f"## Artifacts\n{files or '(none)'}\n"
        )
