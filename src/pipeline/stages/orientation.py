"""Orientation stage: reads the code and plans the change before any edit."""

import json

from src import repos
from src import retrieval
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import checkouts
from src.pipeline.stages import drafting
from src.ticket_tracking import schema
from validation import contract

CONTRACT = contract.Contract("change-plan-schema.json")

_INSTRUCTIONS = """\
You are the Architect, planning the change. Before anyone writes code, find
out how the code works today and plan the change in the design below. Each
service is checked out in its own folder here, named as in the design.

- Start from a service's code-map.json, if it has one, then read the files
  themselves: the code is the truth, not your memory or the map.
- Plan every file to modify, create or delete, with the symbols touched,
  what the code does now (as read) and what will change. Paths are
  relative to the service's folder.
- List risks: other callers or behaviour the change could break.
- When the plan changes more than one service, a Developer codes each
  service at the same time, without talking to the others: state every
  interface between them in "contracts", exact enough to code against
  (names, fields, types, errors), or [] when their changes do not
  interact. Effects on anything outside the plan, e.g. a frontend, go in
  risks.
- The baseline below is each service's test suite before any change; note
  any failure the change could be blamed for, or should fix.
- Rate the complexity of writing the code; it picks the Code agent's
  model. Rate honestly: a plan you rate low must leave nothing to judge.
- Earlier tickets' spec, design and plan are in each service's
  docs/features/; read the ones touching the same code.
- For a bug, rca.md below is the proven root cause: plan the fix it
  names, and do not diagnose the bug again.
- Do not edit anything. If the code contradicts the spec or design, ask:
  one clear question per problem in "questions", and leave out "plan".
- Never defer a gap silently. If the code shows the design would leave
  part of the problem the ticket names unsolved, or the plan would take a
  shortcut with a known risk, ask instead: name the gap, the ideal fix and
  the cheaper one with what each costs, and recommend the ideal one unless
  its cost outweighs the risk.
- Comments marked [pipeline] are earlier questions. "Pipeline notes",
  after the comments, are review notes asking for changes; address every
  one.
- When the plan is complete, reply with "questions": [] and the "plan".
"""


def render(plan: dict) -> str:
    """Returns `plan` as Markdown for review."""
    sections = [
        f"### {change['action']} {change['service']}/{change['path']}\n"
        f"Symbols: {', '.join(change['symbols']) or 'none'}\n\n"
        f"Now: {change['current'] or '(new file)'}\n\n"
        f"Change: {change['change']}\n"
        for change in plan["changes"]
    ]
    risks = "\n".join(f"- {risk}" for risk in plan.get("risks", []))
    contracts = "".join(
        f"- {c['kind']} {c['name']}: {c['provider']} ->"
        f" {', '.join(c['consumers'])}\n  {c['definition']}\n"
        for c in plan.get("contracts", [])
    )
    return (
        f"## Complexity\n{plan['complexity']}\n\n"
        "## Changes\n\n"
        + "\n".join(sections)
        + f"\n## Risks\n{risks or 'None'}\n"
        + (f"\n## Contracts\n{contracts}" if contracts else "")
    )


class OrientationStage(checkouts.CheckoutStage):
    """Writes the change plan, or returns questions for the author."""

    name = schema.Stage.ORIENTATION
    outputs = ("change-plan.json", "change-plan.md")

    def __init__(
        self,
        runner: base_runner.AgentRunner,
        clones: repos.Repos,
        finder: retrieval.Finder | None = None,
    ) -> None:
        super().__init__(runner, clones)
        self.finder = finder

    def _validate(self, plan: dict, services: list[str]) -> list[str]:
        errors = CONTRACT.validate(plan)
        if errors:
            return errors
        for change in plan["changes"]:
            service, path = change["service"], change["path"]
            if service not in services:
                errors.append(f"changes: {service} is not in the design")
                continue
            exists = (self.clones.path(service) / path).exists()
            if exists == (change["action"] == "create"):
                state = "exists" if exists else "does not exist"
                errors.append(
                    f"changes: {service}/{path} {state}, so it cannot be"
                    f" {change['action']}d"
                )
        return errors + self._contract_errors(plan)

    def _contract_errors(self, plan: dict) -> list[str]:
        planned = list(dict.fromkeys(c["service"] for c in plan["changes"]))
        if len(planned) == 1:
            return []
        contracts = plan.get("contracts")
        if contracts is None:
            return [
                "contracts: a plan across services must state the interfaces"
                " between them, or [] when its changes do not interact"
            ]
        if not contracts:
            return []
        named = list(
            dict.fromkeys(
                name
                for c in contracts
                for name in [c["provider"], *c["consumers"]]
            )
        )
        return [
            f"contracts: {name} is not a service this plan changes; effects"
            " on anything else go in risks"
            for name in named
            if name not in planned
        ] + [
            f"contracts: {service} is in no contract"
            for service in planned
            if service not in named
        ]

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Runs the Orientation agent; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "change-plan.md"
        json_path = ctx.scratch_dir / "change-plan.json"
        if markdown_path.exists():
            plan = json.loads(json_path.read_text(encoding="utf-8"))
            return base_stage.StageResult(
                success=True,
                artifacts=[markdown_path],
                needs_human=self._spans_services(plan),
            )
        try:
            services = list(self.prepare(ctx))
            baseline = self.baseline(ctx, services)
            found = (
                self.finder.find(
                    self.clones,
                    services,
                    self._documents(ctx, "spec.md", "design.md", "rca.md"),
                )
                if self.finder
                else None
            )
        except (ValueError, RuntimeError) as error:
            return self._failed(error)
        prompt = (
            f"{_INSTRUCTIONS}\n"
            f"## Change plan JSON Schema\n{json.dumps(CONTRACT.schema)}\n\n"
            f"{self._documents(ctx, 'spec.md', 'design.md', 'rca.md')}\n"
            f"## Baseline tests\n{checkouts.report(baseline)}\n"
            + (
                f"## Code that may be relevant (found by search; confirm by"
                f" reading the files)\n{found}\n\n"
                if found is not None
                else ""
            )
            + f"## Comments, oldest first\n{drafting.thread(ctx) or '(none)'}\n"
        )
        result, plan = drafting.Drafter(
            self.runner, ctx, self.clones.root
        ).draft(
            prompt,
            "plan",
            lambda plan: self._validate(plan, services),
            CONTRACT.schema,
        )
        if plan is None:
            return result
        json_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        markdown_path.write_text(render(plan), encoding="utf-8")
        result.success = True
        result.artifacts = [markdown_path]
        result.needs_human = self._spans_services(plan)
        return result

    def _spans_services(self, plan: dict) -> bool:
        # A change across services is where a wrong plan costs the most.
        return len({change["service"] for change in plan["changes"]}) > 1
