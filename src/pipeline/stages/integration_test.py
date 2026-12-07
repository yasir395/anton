"""Integration-test stage: each changed service's long tests, once."""

import json
import logging
import time

from src import repos
from src.pipeline import base_stage
from src.pipeline.stages import checkouts
from src.pipeline.stages import pull_request
from src.ticket_tracking import schema

logger = logging.getLogger(__name__)

COMMAND = "integration_command"


class IntegrationTestStage(base_stage.BaseStage):
    """Runs the changed services' integration tests before the pull requests.

    They take too long for Code's checks, so they run once the code has
    passed Review and Knowledge Update. A failure the change caused sends
    the ticket back to Code; one the base commit has too halts it.
    """

    name = schema.Stage.INTEGRATION_TEST
    outputs = ("integration-test.md",)

    def __init__(self, clones: repos.Repos) -> None:
        self.clones = clones

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Runs the integration tests; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "integration-test.md"
        if markdown_path.exists():
            return base_stage.StageResult(
                success=True, artifacts=[markdown_path]
            )
        try:
            # No git and no run when no service has the command.
            tested = [
                service
                for service in self._commanded(ctx)
                and pull_request.changed_services(ctx, self.clones)
                if COMMAND in self.clones.services[service]
            ]
            failed = {
                service: run
                for service, run in self._run(tested).items()
                if not run["passed"]
            }
            blamed = self._blamed(ctx, failed)
        except (ValueError, RuntimeError) as error:
            return base_stage.StageResult(
                success=False, error=str(error), fatal=True
            )
        if blamed:
            return base_stage.StageResult(
                success=False,
                error="integration tests failed:\n\n"
                + checkouts.report(blamed),
            )
        if failed:
            return base_stage.StageResult(
                success=False,
                fatal=True,
                error="integration tests fail on the ticket's base commit"
                " too, so the change is not to blame (e.g. Docker stopped)."
                " Fix that, then take the ticket off hold:\n\n"
                + checkouts.report(failed),
            )
        markdown_path.write_text(
            "## Integration tests\n"
            + (
                "\n".join(f"- {service}: passed" for service in tested)
                or "No changed service has an integration_command."
            )
            + "\n",
            encoding="utf-8",
        )
        return base_stage.StageResult(success=True, artifacts=[markdown_path])

    def _commanded(self, ctx: base_stage.TicketContext) -> list[str]:
        """Returns the ticket's services that have integration tests."""
        base_path = ctx.scratch_dir / "base.json"
        if not base_path.exists():
            raise ValueError("no base.json; Code runs before the tests")
        return [
            service
            for service in json.loads(base_path.read_text(encoding="utf-8"))
            if COMMAND in self.clones.services.get(service, {})
        ]

    def _run(self, services: list[str]) -> dict[str, dict]:
        """Runs each of `services`' integration tests, one after the other."""
        runs = {}
        for service in services:
            started = time.monotonic()
            runs[service] = checkouts.run_check(
                self.clones.services[service][COMMAND],
                self.clones.path(service),
            )
            logger.info(
                "check_finished",
                extra={
                    "check": f"{service} integration",
                    "passed": runs[service]["passed"],
                    "cached": False,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
        return runs

    def _blamed(
        self, ctx: base_stage.TicketContext, failed: dict[str, dict]
    ) -> dict[str, dict]:
        """Returns the `failed` runs whose failures the base commit lacks.

        Runs the failed services' tests on the commit the ticket started
        from. A run naming no failure could not run; it is the change's
        only if the base commit passes.

        Raises:
            RuntimeError: A git command failed.
        """
        if not failed:
            return {}
        bases = json.loads(
            (ctx.scratch_dir / "base.json").read_text(encoding="utf-8")
        )
        try:
            for service in failed:
                self.clones.switch(service, bases[service])
            before = self._run(list(failed))
        finally:
            for service in failed:
                self.clones.switch(service, ctx.ticket.branch_name)
        return {
            service: run
            for service, run in checkouts.regressions(failed, before).items()
            if run["failures"] or before[service]["passed"]
        }
