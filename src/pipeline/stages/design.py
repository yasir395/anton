"""Design stage: the Architect writes the spec and the design."""

import json

import yaml

from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import drafting
from src.pipeline.stages import spec
from src.ticket_tracking import schema
from validation import design_validator
from validation import ticket_validator

_INSTRUCTIONS = """\
You are the Architect. From the ticket below, write the spec (matching the
Spec JSON Schema) and the design (matching the Design JSON Schema).

The spec:
- Use only what the ticket and its comments say. Never invent or assume
  details. If anything the spec needs is missing, vague or contradictory,
  ask the ticket's author: put one clear question per gap in "questions"
  and leave out "proposal".
- Acceptance criteria must be observable and testable.

The design: which services the spec changes and how.
- Routing: match the spec's in-scope items and technical notes against each
  service's `owns` and responsibility in the repo map. Use only services
  from the repo map. Each service's own docs (CLAUDE.md, AGENTS.md) are in
  service-docs/<service>/ in your working folder: read them for every
  service the ticket could touch before deciding, and skip the rest.
- Decision, in this order of preference:
  - extend: change existing services. The default; bias hard towards it.
  - new_module: a new module inside an existing service.
  - new_service: only if ALL of these hold, each argued in
    new_service.justification: it needs an independent deployment
    lifecycle; it has a data store it fully owns; it shares no
    transactional boundary with existing services.
- Cover the interface and data changes, the alternatives you weighed, and
  the risks. Then, before replying, challenge your draft: what could go
  wrong (failure modes, edge cases, races), is there a simpler way, and
  what are the security, performance and operational costs. Revise the
  design to fix what you find, and say in "self_review" what you found and
  changed, or why the draft stood.
- If the spec or repo map leaves a design question open, ask it too.
- For a Bug the cause is not known yet: root cause analysis runs next and
  finds it. List every service that may hold the cause in `services`,
  write the approach as "Root cause analysis decides the fix", and choose
  no fix.
- Never defer a gap silently. If the design would leave part of the
  problem the ticket names unsolved, or takes a shortcut with a known risk
  (e.g. still trusting client-written text the server could build), ask
  instead: name the gap, the ideal fix and the cheaper one with what each
  costs, and recommend the ideal one unless its cost outweighs the risk.

Comments marked [pipeline] are your earlier questions. "Pipeline notes",
after the comments, are review notes asking for changes; address every
one. The other comments are the author's answers and change requests, and
take precedence over the description.

When both are complete, reply with "questions": [] and
"proposal": {"spec": {...}, "design": {...}}.
"""

# Scratch folder the services' docs are copied to for the Architect.
DOCS_DIR = "service-docs"

PROPOSAL = {
    "type": "object",
    "additionalProperties": False,
    "required": ["spec", "design"],
    "properties": {
        "spec": ticket_validator.SCHEMA,
        "design": design_validator.SCHEMA,
    },
}

_DECISIONS = {
    "extend": "Extend existing services",
    "new_module": "New module in an existing service",
    "new_service": "New service",
}


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) or "None"


def render(design: dict) -> str:
    """Returns `design` as Markdown for review."""
    alternatives = [
        f"{alternative['option']}: {alternative['rejected_because']}"
        for alternative in design["alternatives"]
    ]
    text = (
        f"## Decision\n{_DECISIONS[design['decision']]}\n\n"
        f"## Services\n{_bullets(design['services'])}\n\n"
        f"## Rationale\n{design['rationale']}\n\n"
        f"## Approach\n{design['approach']}\n\n"
        f"## Interfaces\n{_bullets(design['interfaces'])}\n\n"
        f"## Data changes\n{_bullets(design['data_changes'])}\n\n"
        f"## Alternatives considered\n{_bullets(alternatives)}\n\n"
        f"## Risks\n{_bullets(design['risks'])}\n\n"
        f"## Self-review\n{design['self_review']}\n"
    )
    if "new_service" in design:
        new = design["new_service"]
        text += f"\n## New service: {new['name']}\n{new['justification']}\n"
    return text


class DesignStage(base_stage.BaseStage):
    """Writes the spec and the design, or asks the ticket's author.

    spec.json and design.json are the contracts later stages read; their
    Markdown renderings are what gates review.
    """

    name = schema.Stage.DESIGN
    outputs = ("spec.json", "spec.md", "design.json", "design.md")

    def __init__(
        self, runner: base_runner.AgentRunner, clones: repos.Repos
    ) -> None:
        self.runner = runner
        self.clones = clones

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Runs the Architect; see `BaseStage.run`."""
        # design.md is written last, so it marks a finished stage; a gate
        # asking for changes deletes it to make this stage run again.
        paths = {name: ctx.scratch_dir / name for name in self.outputs}
        artifacts = [paths["spec.md"], paths["design.md"]]
        if paths["design.md"].exists():
            design = json.loads(
                paths["design.json"].read_text(encoding="utf-8")
            )
            return base_stage.StageResult(
                success=True,
                artifacts=artifacts,
                needs_human=design["decision"] == "new_service",
            )
        ticket = ctx.ticket
        if ticket.type is None:
            return base_stage.StageResult(
                success=False, questions=[spec.TYPE_QUESTION]
            )
        try:
            earlier = self._service_docs(ctx)
        except RuntimeError as error:
            return base_stage.StageResult(
                success=False, error=str(error), fatal=True
            )
        repo_map = {"services": self.clones.services}
        prompt = (
            f"{_INSTRUCTIONS}\n"
            f"## Ticket template\n"
            f"{spec.TEMPLATE_PATH.read_text(encoding='utf-8')}\n"
            f"## Spec JSON Schema\n{json.dumps(ticket_validator.SCHEMA)}\n\n"
            f"## Design JSON Schema\n{json.dumps(design_validator.SCHEMA)}\n\n"
            f"## Repo map\n{yaml.safe_dump(repo_map, sort_keys=False)}\n"
            f"## Earlier tickets per service\n{earlier}\n\n"
            f"## Ticket\nTitle: {ticket.title}\nType: {ticket.type}\n\n"
            f"{ticket.description or '(no description)'}\n\n"
            f"## Comments, oldest first\n{drafting.thread(ctx) or '(none)'}\n"
        )
        result, proposal = drafting.Drafter(self.runner, ctx).draft(
            prompt,
            "proposal",
            lambda proposal: self._validate(proposal, repo_map),
            PROPOSAL,
        )
        if proposal is None:
            return result
        spec_, design = proposal["spec"], proposal["design"]
        if ticket.type == schema.TicketType.BUG and "reproduction" not in spec_:
            result.questions = [spec.REPRODUCTION_QUESTION]
            return result
        for name, data in (("spec", spec_), ("design", design)):
            paths[f"{name}.json"].write_text(
                json.dumps(data, indent=2), encoding="utf-8"
            )
        paths["spec.md"].write_text(spec.render(spec_), encoding="utf-8")
        paths["design.md"].write_text(render(design), encoding="utf-8")
        result.success = True
        result.artifacts = artifacts
        # Design rule 2: a new service always gets a human's approval.
        result.needs_human = design["decision"] == "new_service"
        return result

    def _service_docs(self, ctx: base_stage.TicketContext) -> str:
        """Puts each service's CLAUDE.md / AGENTS.md in the scratch folder.

        They go to `DOCS_DIR`/<service>/, from the service's base branch,
        for the Architect to read for the services a ticket could touch: in
        the prompt, a dozen services' docs would cost tens of thousands of
        tokens.

        Returns:
            Each service's earlier tickets, for the prompt.

        Raises:
            RuntimeError: A service could not be cloned or read.
        """
        sections = []
        for service in self.clones.services:
            for name in ("CLAUDE.md", "AGENTS.md"):
                text = self.clones.base_file(service, name)
                if text is not None:
                    folder = ctx.scratch_dir / DOCS_DIR / service
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / name).write_text(text, encoding="utf-8")
            titles = self.clones.feature_titles(service)
            sections.append(f"### {service}\n{_bullets(titles)}")
        return "\n".join(sections)

    def _validate(self, proposal: dict, repo_map: dict) -> list[str]:
        spec_, design = proposal.get("spec"), proposal.get("design")
        if not isinstance(spec_, dict) or not isinstance(design, dict):
            return ['proposal: needs a "spec" and a "design" object']
        return [
            f"spec.{error}" for error in ticket_validator.validate(spec_)
        ] + [
            f"design.{error}"
            for error in design_validator.validate(design, repo_map)
        ]
