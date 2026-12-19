"""Review stage: a panel of Reviewers finds problems in the ticket's diff."""

from src import findings
from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import checkouts
from src.pipeline.stages import drafting
from src.ticket_tracking import schema

SPEC = findings.Reviewer(
    "spec",
    """\
The spec, design and change plan. Each acceptance criterion is
implemented and has a test; nothing outside the spec's scope is added; and
each file in "Files outside the plan" is one the change needs (tests
outside the plan are expected). A gap the spec or design defers or leaves
for someone else to decide is still a finding, rated by its impact.""",
)


class ReviewStage(checkouts.CheckoutStage):
    """Passes the diff, or sends its blocking findings back to Code."""

    name = schema.Stage.REVIEW
    outputs = ("review.md",)

    def __init__(
        self,
        runner: base_runner.AgentRunner,
        clones: repos.Repos,
        roles: dict[str, base_runner.AgentRunner] | None = None,
    ) -> None:
        super().__init__(runner, clones)
        self.panel = findings.Panel(runner, roles)

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Runs the review panel; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "review.md"
        if markdown_path.exists():
            return base_stage.StageResult(
                success=True, artifacts=[markdown_path]
            )
        try:
            bases = self.prepare(ctx)
        except (ValueError, RuntimeError) as error:
            return self._failed(error)
        # Reviewed locally before the pull request exists: the pull-request
        # stage opens it after Knowledge Update.
        diffs = "\n".join(
            f"### {service}\n```diff\n{self.clones.diff(service, base)}```\n"
            for service, base in bases.items()
        )
        files = [
            f"{service}/{path}"
            for service, base in bases.items()
            for path in self.clones.changed_files(service, base)
        ]
        documents = self._documents(
            ctx, "spec.md", "design.md", "rca.md", "change-plan.md", "code.md"
        )
        context = (
            f"{documents}\n{self._service_docs(ctx, list(bases))}\n\n"
            f"## Comments, oldest first\n{drafting.thread(ctx) or '(none)'}"
            f"\n\n## Diff\n{diffs}"
        )
        answer = self.panel.review(
            context, files, self.clones.root, (*findings.REVIEWERS, SPEC)
        )
        result = base_stage.StageResult(
            success=False,
            tokens_in=answer.tokens_in,
            tokens_out=answer.tokens_out,
            cost_usd=answer.cost_usd,
            agent_duration_ms=answer.duration_ms,
        )
        if answer.error or not isinstance(answer.output, dict):
            result.error = f"Review agent failed: {answer.error}"
            return result
        blocking = findings.blocking(answer.output)
        if blocking is not None:
            result.error = findings.render(blocking)
            return result
        markdown_path.write_text(
            findings.render(answer.output), encoding="utf-8"
        )
        result.success = True
        result.artifacts = [markdown_path]
        return result
