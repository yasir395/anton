"""RCA stage: proves a bug's root cause before anyone plans the fix."""

import json

from src import repos
from src.agents import base_runner
from src.agents import tools
from src.pipeline import base_stage
from src.pipeline.stages import checkouts
from src.pipeline.stages import drafting
from src.ticket_tracking import schema
from validation import contract

CONTRACT = contract.Contract("rca-schema.json")
# Code tells the reproduction test's commit from an earlier attempt's by it.
COMMIT_PREFIX = "Reproduce: "

_INSTRUCTIONS = """\
You are the Architect, finding the root cause of the bug below before
anyone plans a fix. Each service the design names is checked out here in
its own folder, on the ticket's branch.

- Find the cause from evidence, never from a guess: read the code, run
  the commands listed below with the run tool (the services' tests and
  git history), and query the databases listed below (read-only) to
  check what the data really holds.
- Reproduce the bug: write a test, in the service and test layout where
  the fix belongs, that fails because of the bug and will pass once it is
  fixed. Run it and see it fail. Do not fix the bug.
- Put the exact command that runs your reproduction test in
  "reproduction_command" (service, and one of its listed commands with
  arguments, e.g. a -run filter or an integration tag). The pipeline runs
  it: it must fail now, and Code must make it pass.
- If no test can reproduce it (e.g. the cause is stale or bad data, or a
  stalled job), say so in "reproduction", set "reproduced" to false and
  "reproduction_command" to null, and prove the cause with queries or
  traces instead.
- Name the cause as precisely as the evidence allows: service, file,
  symbols. Record every piece of evidence: what you ran or read and what
  it showed. Find the commit that introduced it if you can.
- "verified" means the evidence proves the cause; otherwise "plausible".
- "data_or_ops" means no code change fixes it; say what must be done
  instead in "fix_direction".
- "services" lists the services the fix changes. If the cause lies in a
  service the design does not name, list it anyway.
- If the ticket gives too little to find the cause (no steps to reproduce,
  no trace, no data to check), ask: one clear question per gap in
  "questions", and leave out "rca". Never guess a cause.
- Comments marked [pipeline] are earlier questions. "Pipeline notes",
  after the comments, are review notes asking for changes; address every
  one.
- When done, reply with "questions": [] and the "rca".
"""


def reproduce(
    runner: base_runner.AgentRunner, clones: repos.Repos, found: dict
) -> str:
    """Runs a root cause's reproduction command; returns exit and output.

    It may be outside the service's suite, e.g. a Go integration test the
    -short suite skips, so it is run as named, not found in the suite.
    The command is checked against what the runner may run there.
    """
    command = found["reproduction_command"]
    try:
        return tools.ServiceShell(clones.root, runner.service_commands).run(
            command["service"], command["command"]
        )
    except tools.ToolError as error:
        return f"exit refused\n{error}"


def render(found: dict) -> str:
    """Returns the root cause analysis as Markdown for review."""
    cause = found["root_cause"]
    state = "Reproduced" if found["reproduced"] else "Not reproduced"
    evidence = "\n".join(
        f"- {item['kind']}: {item['detail']}" for item in found["evidence"]
    )
    return (
        f"## Symptom\n{found['symptom']}\n\n"
        f"## Root cause\n{cause['service']}/{cause['file']}"
        f" ({', '.join(cause['symbols']) or 'no symbol'}):"
        f" {cause['explanation']}\n\n"
        f"Confidence: {found['confidence']}\n\n"
        f"## Reproduction\n{state}: {found['reproduction']}\n\n"
        f"## Evidence\n{evidence}\n\n"
        f"## Introduced by\n{found['introduced_by'] or 'Not found'}\n\n"
        f"## Blast radius\n{found['blast_radius']}\n\n"
        f"## Fix ({found['fix_type']})\n{found['fix_direction']}\n\n"
        f"## Services to change\n{', '.join(found['services'])}\n"
    )


class RCAStage(checkouts.CheckoutStage):
    """Writes the proven root cause and commits a test reproducing the bug.

    Attributes:
        databases: Each database the agent may query, with what it holds;
            never the URL.
    """

    name = schema.Stage.RCA
    outputs = ("rca.json", "rca.md")

    def __init__(
        self,
        runner: base_runner.AgentRunner,
        clones: repos.Repos,
        databases: dict[str, str] | None = None,
    ) -> None:
        super().__init__(runner, clones)
        self.databases = databases or {}

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Runs the RCA agent; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "rca.md"
        json_path = ctx.scratch_dir / "rca.json"
        if markdown_path.exists():
            found = json.loads(json_path.read_text(encoding="utf-8"))
            return base_stage.StageResult(
                success=True,
                artifacts=[markdown_path],
                needs_human=found["confidence"] == "plausible",
            )
        try:
            bases = self.prepare(ctx)
            services = list(bases)
            baseline = self.baseline(ctx, services)
        except (ValueError, RuntimeError) as error:
            return self._failed(error)
        result, found = drafting.Drafter(
            self.runner, ctx, self.clones.root, edit=self._edits(services)
        ).draft(
            self._prompt(ctx, services, baseline),
            "rca",
            CONTRACT.validate,
            CONTRACT.schema,
        )
        if found is None:
            # Only a cause outside the design loops back (to Design); an
            # agent failure would otherwise rerun the approved design.
            result.fatal = result.error is not None
            return result
        outside = sorted(set(found["services"]) - set(services))
        if outside:
            result.error = (
                f"the cause needs changes in {outside}, which the design does"
                " not name; Design must add them"
            )
            return result
        failure = self._check(ctx, services, found)
        if failure is not None:
            # Halted, and the analysis goes with it: written, it would be
            # reused as a finished stage once a person releases the ticket.
            result.error = f"{failure}\n\n{render(found)}"
            result.fatal = True
            return result
        json_path.write_text(json.dumps(found, indent=2), encoding="utf-8")
        markdown_path.write_text(render(found), encoding="utf-8")
        result.success = True
        result.artifacts = [markdown_path]
        result.needs_human = found["confidence"] == "plausible"
        return result

    def _prompt(
        self,
        ctx: base_stage.TicketContext,
        services: list[str],
        baseline: dict[str, dict],
    ) -> str:
        listed = "\n".join(
            f"- {name}: {description}"
            for name, description in self.databases.items()
        )
        return (
            f"{_INSTRUCTIONS}\n"
            f"## RCA JSON Schema\n{json.dumps(CONTRACT.schema)}\n\n"
            f"## Ticket\n{ctx.ticket.title}\n\n"
            f"{ctx.ticket.description or '(no description)'}\n\n"
            f"{self._documents(ctx, 'spec.md', 'design.md')}\n"
            f"{self._service_docs(ctx, services)}\n\n"
            f"## Baseline tests\n{checkouts.report(baseline)}\n"
            f"{self._commands(services)}\n"
            f"## Databases you may query (read-only)\n{listed or '(none)'}\n\n"
            f"## Comments, oldest first\n{drafting.thread(ctx) or '(none)'}\n"
        )

    def _check(
        self,
        ctx: base_stage.TicketContext,
        services: list[str],
        found: dict,
    ) -> str | None:
        """Commits the reproduction; returns why the analysis cannot stand.

        Returns:
            The error that halts the ticket, or None when the analysis
            stands: no code fixes it, or a claimed reproduction's command
            passes.
        """
        if found["fix_type"] == "data_or_ops":
            return f"No code change fixes this: {found['fix_direction']}"
        for service in services:
            self.clones.commit(
                service,
                f"{COMMIT_PREFIX}{ctx.ticket.title}\n\n"
                f"Pipeline ticket {ctx.ticket.id}",
            )
        if not found["reproduced"]:
            return None
        if not found["reproduction_command"]:
            return "a reproduced bug needs its reproduction_command"
        output = reproduce(self.runner, self.clones, found)
        if output.startswith("exit 0"):
            return (
                "the reproduction command passes, so the bug is not"
                f" reproduced:\n{output}"
            )
        return None
