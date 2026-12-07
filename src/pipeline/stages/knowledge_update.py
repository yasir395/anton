"""Knowledge Update stage: the Architect updates the knowledge base."""

import copy
import datetime
import itertools
import json
import logging
import pathlib

import yaml

from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import checkouts
from src.pipeline.stages import drafting
from src.ticket_tracking import schema
from validation import contract

logger = logging.getLogger(__name__)

REPO_MAP = contract.Contract("repo-map-schema.json")
CONTRACT = contract.Contract("knowledge-update-schema.json")

_INSTRUCTIONS = """\
You are the Architect, updating the knowledge base. The diff below is the
ticket's reviewed change; update each changed service's knowledge base so
the next agent understands the code as it is now. Each service is checked
out here.

- CLAUDE.md / AGENTS.md: update only if architecture, key modules,
  conventions, commands or gotchas changed. Keep edits small and factual.
- docs/decisions/{date}-{slug}.md: add one decision-log entry per changed
  service recording WHY: the decision, the alternatives and the reason.
  Create the folder if needed. Skip it for trivial changes.
- Never touch code, tests, code-map.json (CI regenerates it) or
  docs/features/ (the pipeline writes it).
- The repo map lives outside these folders. If a service's responsibility,
  owned concepts, dependencies, API or commands changed, or a service was
  created, list each edit in "repo_map_changes" as {"service": ...,
  "field": ..., "value": ...}; the pipeline applies them once a human
  approves. A new service needs repo, responsibility and owns. An existing
  service's repo, base_branch, test_command, lint_command,
  integration_command and dev_commands are the maintainer's: say in the
  summary how they should change instead.
  Leave the list empty if nothing changed.
- "Pipeline notes", after the comments, include review notes asking for
  changes; address every one.
- Reply with "questions": [] and "update": {"summary": "...",
  "repo_map_changes": [...]}.
"""

_KNOWLEDGE_PATHS = ("CLAUDE.md", "AGENTS.md", "docs/decisions", "docs/features")
_COMMIT_PREFIX = "Knowledge update: "

_FEATURE_PARTS = {
    "Spec": "spec.md",
    "Design": "design.md",
    "Root cause": "rca.md",
    "Change plan": "change-plan.md",
    "Review": "review.md",
}


# The pipeline runs the test and lint commands with a shell, and dev_commands
# widen what agents may run.
_MAINTAINER_FIELDS = {
    "repo",
    "base_branch",
    "test_command",
    "lint_command",
    "integration_command",
    "dev_commands",
}


class KnowledgeUpdateStage(checkouts.CheckoutStage):
    """Commits knowledge-base edits for review; a human must approve them.

    Once approved, `finish` applies the repo-map edits to `repo_map_path`.
    """

    name = schema.Stage.KNOWLEDGE_UPDATE
    outputs = ("knowledge-update.json", "knowledge-update.md")

    def __init__(
        self,
        runner: base_runner.AgentRunner,
        clones: repos.Repos,
        repo_map_path: pathlib.Path,
    ) -> None:
        super().__init__(runner, clones)
        self.repo_map_path = repo_map_path

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Runs the Architect's knowledge update; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "knowledge-update.md"
        if markdown_path.exists():
            return base_stage.StageResult(
                success=True, artifacts=[markdown_path]
            )
        try:
            bases = self.prepare(ctx)
        except (ValueError, RuntimeError) as error:
            return self._failed(error)
        diffs = "\n".join(
            f"### {service}\n```diff\n{self.clones.diff(service, base)}```\n"
            for service, base in bases.items()
        )
        instructions = _INSTRUCTIONS.replace(
            "{date}", datetime.date.today().isoformat()
        )
        prompt = (
            f"{instructions}\n"
            + self._documents(
                ctx, "spec.md", "design.md", "rca.md", "review.md"
            )
            + f"\n## Repo map\n{yaml.safe_dump(self.clones.services)}\n"
            f"## Diff\n{diffs}\n"
            f"## Comments, oldest first\n{drafting.thread(ctx) or '(none)'}\n"
        )
        result, update = drafting.Drafter(
            self.runner,
            ctx,
            self.clones.root,
            edit=self._edits(self._changed(bases)),
        ).draft(
            prompt,
            "update",
            lambda update: self._validate(update, self.clones.services),
            CONTRACT.schema,
        )
        if update is None:
            return result
        # Future agents in each service find why the code is the way it is.
        document = self.feature(ctx)
        for service in self._changed(bases):
            path = self.clones.path(service) / "docs" / "features"
            path.mkdir(parents=True, exist_ok=True)
            (path / f"{ctx.ticket.id}.md").write_text(
                document, encoding="utf-8"
            )
        commits = {
            service: self.clones.commit(
                service,
                checkouts.commit_message(
                    f"{_COMMIT_PREFIX}{update['summary']}"
                ),
            )
            for service in bases
        }
        (ctx.scratch_dir / "knowledge-update.json").write_text(
            json.dumps({**update, "commits": commits}, indent=2),
            encoding="utf-8",
        )
        # Since the base, not this run's start: a rerun after a rejection
        # must still show the human the earlier attempt's edits.
        knowledge = {
            service: self.clones.diff(service, base, *_KNOWLEDGE_PATHS)
            for service, base in bases.items()
        }
        edits = "\n".join(
            f"### {service}\n```diff\n{diff}```\n"
            for service, diff in knowledge.items()
            if diff
        )
        markdown_path.write_text(
            f"## Summary\n{update['summary']}\n\n"
            f"## Knowledge-base edits\n{edits or 'None.'}\n\n"
            "## repo-map.yaml edits, applied once approved\n"
            f"{self._render_changes(update['repo_map_changes'])}\n",
            encoding="utf-8",
        )
        result.success = True
        result.artifacts = [markdown_path]
        return result

    def finish(self, ctx: base_stage.TicketContext) -> None:
        """Applies the approved repo-map edits, keeping the file's header."""
        update = json.loads(
            (ctx.scratch_dir / "knowledge-update.json").read_text(
                encoding="utf-8"
            )
        )
        changes = update["repo_map_changes"]
        if not changes:
            return
        self._apply(self.clones.services, changes)
        lines = self.repo_map_path.read_text(encoding="utf-8").splitlines(
            keepends=True
        )
        header = "".join(
            itertools.takewhile(
                lambda line: line.startswith("#") or not line.strip(), lines
            )
        )
        body = yaml.safe_dump(
            {"services": self.clones.services},
            sort_keys=False,
            allow_unicode=True,
        )
        self.repo_map_path.write_text(header + body, encoding="utf-8")
        logger.info(
            "repo_map_updated",
            extra={"ticket_id": ctx.ticket.id, "change_count": len(changes)},
        )

    def feature(self, ctx: base_stage.TicketContext) -> str:
        """Returns the ticket's spec, design, plan and review as one text.

        A bug's root cause comes after the design; other tickets have none.
        """
        sections = [
            f"# {title}\n\n"
            f"{(ctx.scratch_dir / name).read_text(encoding='utf-8')}"
            for title, name in _FEATURE_PARTS.items()
            if (ctx.scratch_dir / name).exists()
        ]
        return (
            f"Pipeline ticket {ctx.ticket.id}: {ctx.ticket.title}\n\n"
            + "\n".join(sections)
        )

    def _changed(self, bases: dict[str, str]) -> list[str]:
        """Returns the services the ticket changed, not counting this stage.

        A rerun after a rejection finds its own earlier commit, which alone
        does not make a service changed.
        """
        return [
            service
            for service, base in bases.items()
            if any(
                not subject.startswith(_COMMIT_PREFIX)
                for subject in self.clones.subjects(service, base)
            )
        ]

    def _apply(self, services: dict, changes: list[dict]) -> None:
        """Applies repo-map `changes` to `services` in place."""
        for change in changes:
            services.setdefault(change["service"], {})[change["field"]] = (
                change["value"]
            )

    def _validate(self, update: dict, services: dict) -> list[str]:
        errors = CONTRACT.validate(update)
        if errors:
            return errors
        changes = update["repo_map_changes"]
        locked = [
            f"repo_map_changes: {change['service']}.{change['field']} is the"
            " maintainer's; say how it should change in the summary"
            for change in changes
            if change["service"] in services
            and change["field"] in _MAINTAINER_FIELDS
        ]
        if locked:
            return locked
        edited = copy.deepcopy(services)
        self._apply(edited, changes)
        return [
            f"repo_map_changes would break the repo map: {error}"
            for error in REPO_MAP.validate({"services": edited})
        ]

    def _render_changes(self, changes: list[dict]) -> str:
        return (
            "\n".join(
                f"- {change['service']}.{change['field']}: "
                f"{json.dumps(change['value'])}"
                for change in changes
            )
            or "None."
        )
