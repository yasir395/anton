"""Shared by the stages that work in the services' checkouts."""

import collections
from collections import abc
from concurrent import futures
import contextvars
import json
import logging
import pathlib
import re
import subprocess
import time

from src import repos
from src.agents import base_runner
from src.pipeline import base_stage

logger = logging.getLogger(__name__)

# silver-data-pipeline's suite alone takes ~11 minutes; a timeout reads as a
# failure and sends Code back, so leave room and still catch a hung suite.
TEST_TIMEOUT_SECONDS = 1800
_OUTPUT_TAIL = 4000
# A line naming one failure: Go's "--- FAIL: TestX" and "FAIL pkg", pytest's
# "FAILED test" and "ERROR test" (not a log line's "ERROR:root:"), Go's
# "# pkg" build errors, tsc's "file(line,col): error", npm's "npm ERR!" and
# ruff format's "Would reformat: file".
_FAILURE = re.compile(
    r"^(--- FAIL|FAIL|FAILED|ERROR\s|# \S|\S+\(\d+,\d+\): error|npm ERR!"
    r"|Would reformat: )"
)
# What differs between runs of the same failure: a duration, e.g. "(0.01s)"
# or "4.886s", pytest's " - message" with its paths and values, and tsc's
# "(line,col)".
_NOISE = re.compile(r"\s*\(?\d+(\.\d+)?m?s\)?$| - .*$|\(\d+,\d+\)")
# A linter's "path:line[:col]: message"; the line moves when code above it
# changes, so only the path and message identify a violation.
_LINT = re.compile(r"^(\S+?):\d+(?::\d+)?:?\s*(.*)$")


def failures(output: str, lint: bool = False) -> list[str]:
    """Returns what names each failure in `output`, without what varies.

    Args:
        output: A check's combined output.
        lint: The check is a linter: every "path:line: message" counts,
            once per violation, as does any failure line a test run names
            (e.g. a formatter's "Would reformat: file").
    """
    lines = [" ".join(line.split()) for line in output.splitlines()]
    if lint:
        return sorted(
            f"{match[1]}: {match[2]}"
            if (match := _LINT.match(line))
            else _NOISE.sub("", line)
            for line in lines
            if _LINT.match(line) or _FAILURE.match(line)
        )
    return sorted(
        {_NOISE.sub("", line) for line in lines if _FAILURE.match(line)}
    )


def regressions(
    runs: dict[str, dict], baseline: dict[str, dict]
) -> dict[str, dict]:
    """Returns the failing checks that fail with something new.

    A check that passed before, or has no baseline, regresses when it fails.
    One already failing regresses when it names a failure the baseline did
    not. A failing check that names no failure could not run, so nothing
    about the change is known: it regresses too.
    """
    regressed = {}
    for name, run in runs.items():
        before = baseline.get(name)
        if run["passed"]:
            continue
        if before is None or before["passed"] or not run["failures"]:
            regressed[name] = run
            continue
        # Baselines recorded before failures were kept have only the tail.
        old = before.get("failures") or failures(
            before["output"], lint=name.endswith(" lint")
        )
        if collections.Counter(run["failures"]) - collections.Counter(old):
            regressed[name] = run
    return regressed


def report(runs: dict[str, dict]) -> str:
    """Returns suite runs as Markdown, one section per service."""
    return "\n".join(
        f"### {service}: {'passed' if run['passed'] else 'FAILED'}\n"
        f"```\n{run['output']}\n```\n"
        for service, run in runs.items()
    )


def run_check(command: str, cwd: pathlib.Path, lint: bool = False) -> dict:
    """Runs a repo map `command` from `cwd`.

    Returns:
        `{"passed": bool, "output": str, "failures": [...]}`. The output is
        cut to its tail; `failures` comes from all of it.
    """
    try:
        # The command is the maintainer's: an agent may only propose
        # one for a new service, which a human must approve.
        completed = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TEST_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "output": f"timed out after {TEST_TIMEOUT_SECONDS}s",
            "failures": ["timed out"],
        }
    output = completed.stdout + completed.stderr
    tail = (
        output
        if len(output) <= _OUTPUT_TAIL
        else "..." + output[-_OUTPUT_TAIL:]
    )
    return {
        "passed": completed.returncode == 0,
        "output": f"exit {completed.returncode}\n{tail}",
        "failures": failures(output, lint=lint),
    }


SUBJECT_CHARS = 72


def commit_message(summary: str) -> str:
    """Returns a commit message for a run, from the agent's summary.

    The subject is the summary's first line, cut at a word to
    `SUBJECT_CHARS`; a longer summary follows it as the body.
    """
    text = summary.strip()
    first = text.splitlines()[0].strip()
    subject = first
    if len(first) > SUBJECT_CHARS:
        subject = first[: SUBJECT_CHARS + 1].rsplit(" ", 1)[0].rstrip()
    if subject == text:
        return subject
    return f"{subject}\n\n{text}"


class CheckoutStage(base_stage.BaseStage):
    """A stage that works in the services' checkouts, on the ticket's branch.

    Attributes:
        runner: Runs the stage's agent.
        clones: The services' checkouts.
    """

    def __init__(
        self, runner: base_runner.AgentRunner, clones: repos.Repos
    ) -> None:
        self.runner = runner
        self.clones = clones
        # Each check's last passing run, and the tree and command it ran.
        self._passed: dict[str, tuple[tuple[str, str], dict]] = {}

    def prepare(self, ctx: base_stage.TicketContext) -> dict[str, str]:
        """Puts every service the design routes to on the ticket's branch.

        Returns:
            Each service and the commit its branch started from, recorded on
            first use in base.json so diffs cover all of the ticket's changes.

        Raises:
            ValueError: There is no design, or it names a new service that has
                no repo in the map yet.
            RuntimeError: A git command failed.
        """
        design_path = ctx.scratch_dir / "design.json"
        if not design_path.exists():
            raise ValueError("no design.json; the Design stage runs first")
        design = json.loads(design_path.read_text(encoding="utf-8"))
        for service in design["services"]:
            if service not in self.clones.services:
                raise ValueError(
                    f"{service} has no repo yet: create it, add it to"
                    " repo-map.yaml, restart the pipeline and take the ticket"
                    " off hold"
                )
        base_path = ctx.scratch_dir / "base.json"
        bases = (
            json.loads(base_path.read_text(encoding="utf-8"))
            if base_path.exists()
            else {}
        )
        started = time.monotonic()
        for service in design["services"]:
            self.clones.checkout(service, ctx.ticket.branch_name)
            bases.setdefault(service, self.clones.head(service))
        logger.info(
            "checkouts_prepared",
            extra={"duration_ms": int((time.monotonic() - started) * 1000)},
        )
        base_path.write_text(json.dumps(bases, indent=2), encoding="utf-8")
        return {service: bases[service] for service in design["services"]}

    def _documents(self, ctx: base_stage.TicketContext, *names: str) -> str:
        """Returns the ticket's scratch documents `names` under their names."""
        return "\n".join(
            f"## {name}\n{(ctx.scratch_dir / name).read_text(encoding='utf-8')}"
            for name in names
            if (ctx.scratch_dir / name).exists()
        )

    def _service_docs(
        self, ctx: base_stage.TicketContext, services: list[str]
    ) -> str:
        """Returns each service's own context from its checkout.

        That is its CLAUDE.md / AGENTS.md, and the earlier tickets' documents
        in docs/features/ that name a file this ticket's change plan touches.
        """
        plan_path = ctx.scratch_dir / "change-plan.json"
        # RCA runs before there is a plan; it gets no earlier tickets' docs.
        plan = (
            json.loads(plan_path.read_text(encoding="utf-8"))
            if plan_path.exists()
            else {"changes": []}
        )
        sections = []
        for service in services:
            root = self.clones.path(service)
            paths = {
                change["path"]
                for change in plan["changes"]
                if change["service"] == service
            }
            docs = [
                f"#### {name}\n{(root / name).read_text(encoding='utf-8')}"
                for name in ("CLAUDE.md", "AGENTS.md")
                if (root / name).exists()
            ]
            for feature in sorted((root / "docs" / "features").glob("*.md")):
                text = feature.read_text(encoding="utf-8")
                if feature.stem != ctx.ticket.id and any(
                    p in text for p in paths
                ):
                    docs.append(f"#### docs/features/{feature.name}\n{text}")
            sections.append(f"### {service}\n" + ("\n".join(docs) or "(none)"))
        return "## Service docs\n" + "\n".join(sections)

    def _commands(self, services: list[str]) -> str:
        """Returns the exact commands the agent may run, as a prompt section.

        Claude Code denies `cd <service> && ...`, so the agent runs them
        through the pipeline's run tool, which runs them from the service's
        folder (PUR-695: an agent not told this gave up on running tests).
        """
        lines = [
            f"- {service}: {command}"
            for service in services
            for command in self.runner.service_commands.get(service, [])
        ]
        return (
            "## Commands you may run\n"
            'Run them with the run tool (mcp__repo__run: "service" and'
            ' "command"), one per call,'
            " exactly as listed with arguments added if needed. The tool runs"
            " them from the service's folder. Your shell cannot: never use"
            " cd, and nothing else is allowed.\n"
            + ("\n".join(lines) or "(none)")
            + "\n"
        )

    def _edits(
        self,
        services: abc.Iterable[str],
        check: abc.Callable[[dict], str | None] | None = None,
    ) -> base_runner.EditScope:
        """Returns the scope that lets the agent edit only `services`."""
        return base_runner.EditScope(
            tuple(self.clones.path(service) for service in services), check
        )

    def _failed(self, error: Exception) -> base_stage.StageResult:
        """Returns the fatal result for a checkout that cannot be prepared."""
        return base_stage.StageResult(
            success=False, error=str(error), fatal=True
        )

    def _run_suites(self, services: list[str]) -> dict[str, dict]:
        """Runs each service's test_command, and lint_command if it has one.

        Services run at once; a check that passed on the same files is not
        run again.

        Returns:
            Each check's `{"passed": bool, "output": str, "failures": [...]}`,
            keyed by service (tests) or "<service> lint". The output is cut to
            its tail; `failures` comes from all of it.

        Raises:
            ValueError: A service has no test_command in the repo map.
        """
        untestable = [
            service
            for service in services
            if "test_command" not in self.clones.services[service]
        ]
        if untestable:
            raise ValueError(
                f"no test_command in repo-map.yaml for {untestable}"
            )
        with futures.ThreadPoolExecutor() as pool:
            # Each run keeps the ticket's log fields (logs.bind).
            jobs = [
                pool.submit(
                    contextvars.copy_context().run, self._service_checks, s
                )
                for s in services
            ]
            return {
                name: run for job in jobs for name, run in job.result().items()
            }

    def _service_checks(self, service: str) -> dict[str, dict]:
        """Runs `service`'s checks, one after the other.

        One that passed on the same files is not run again.
        """
        tree = self.clones.tree(service)
        runs = {}
        for name, key in (
            (service, "test_command"),
            (f"{service} lint", "lint_command"),
        ):
            if key not in self.clones.services[service]:
                continue
            command = self.clones.services[service][key]
            done = (tree, command)
            cached = self._passed.get(name, (None, {}))[0] == done
            started = time.monotonic()
            runs[name] = (
                self._passed[name][1]
                if cached
                else run_check(
                    command, self.clones.path(service), lint=name != service
                )
            )
            if runs[name]["passed"]:
                self._passed[name] = (done, runs[name])
            logger.info(
                "check_finished",
                extra={
                    "check": name,
                    "passed": runs[name]["passed"],
                    "cached": cached,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
        return runs

    def baseline(
        self, ctx: base_stage.TicketContext, services: list[str]
    ) -> dict[str, dict]:
        """Returns the suites' results before the ticket changed anything.

        Run before planning, and kept in baseline.json, so a suite that was
        already failing is not blamed on the change. A service first asked for
        later, e.g. added by a changed design, is run then.

        Raises:
            ValueError: A service has no test_command in the repo map, or a
                check cannot run (it fails naming no failure, e.g. Docker
                is down); nothing is recorded, so a retry runs it again.
        """
        path = ctx.scratch_dir / "baseline.json"
        runs = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.exists()
            else {}
        )
        # A design changed by a loop-back may add a service after the first run.
        missing = [service for service in services if service not in runs]
        if missing:
            new = self._run_suites(missing)
            for name, run in new.items():
                if not run["passed"] and not run["failures"]:
                    raise ValueError(
                        f"{name} failed naming no failure before any change:"
                        " either it cannot run (e.g. Docker is down) or its"
                        " failures are in a format the pipeline does not"
                        " read (checkouts.failures). Fix that, then take the"
                        f" ticket off hold:\n{run['output']}"
                    )
            runs |= new
            path.write_text(json.dumps(runs, indent=2), encoding="utf-8")
        return runs
