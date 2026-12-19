"""Runs an eval case: one stage or gate, on real agents, against toy repos.

Each case gets fresh git origins copied from `toy/`, a scratch folder seeded
from `fixtures/` and, optionally, a change committed on the ticket branch.
No tracker is involved: stages and gates only read the TicketContext.
"""

from collections import abc
import dataclasses
import json
import pathlib
import shutil
import subprocess
import sys
from unittest import mock

from src import config
from src import github
from src import repos
from src import wiring
from src.agents import base_runner
from src.pipeline import base_gate
from src.pipeline import base_stage
from src.pipeline.gates import senior_agent
from src.pipeline.stages import checkouts
from src.pipeline.stages import design
from src.pipeline.stages import orientation
from src.pipeline.stages import spec
from src.ticket_tracking import base_client
from src.ticket_tracking import schema

TOY = pathlib.Path(__file__).parent / "toy"
FIXTURES = pathlib.Path(__file__).parent / "fixtures"
# The toy test suites run on this interpreter, which has pytest.
TEST_COMMAND = f'"{sys.executable}" -m pytest -q'
TOY_MAP = {
    "web-app": {
        "responsibility": "The browser UI: every page, including the Orders"
        " page, and the client for the orders API",
        "owns": ["pages", "orders-page", "orders-api-client"],
    },
    "orders-service": {
        "responsibility": "Orders and the orders API",
        "owns": ["orders", "orders-api"],
    },
}
# Each JSON contract in scratch is reviewed as its Markdown rendering.
_RENDERED = {
    "spec.json": ("spec.md", spec.render),
    "design.json": ("design.md", design.render),
    "change-plan.json": ("change-plan.md", orientation.render),
}


@dataclasses.dataclass
class Outcome:
    """What a case's check grades."""

    result: (
        base_stage.StageResult | base_gate.GateResult | base_runner.AgentResult
    )
    ctx: base_stage.TicketContext
    clones: repos.Repos


@dataclasses.dataclass
class Case:
    """One eval: a stage (or the senior gate on it) and how to grade it.

    Attributes:
        name: `<stage>/<what it checks>`.
        stage: The stage that runs, or whose artifacts the gate reviews.
        ticket: The ticket the stage works on.
        scratch: Scratch file name -> fixture file, as earlier stages
            would have left them.
        change: path in `service` -> fixture file, committed on the
            ticket branch before the stage runs, as Code would have (or as
            the bug a ticket reports).
        service: The toy service `change` applies to.
        gate: Runs the senior-agent gate on the stage's artifacts instead.
        pr: Runs the PR reviewer on `change` instead, as a pull request
            for `ticket`.
        background: The ticket's parent and documents, for the PR reviewer.
        check: Returns why the case failed; empty when it passed.
    """

    name: str
    stage: schema.Stage
    ticket: schema.Ticket
    check: abc.Callable[[Outcome], list[str]]
    scratch: dict[str, str] = dataclasses.field(default_factory=dict)
    change: dict[str, str] = dataclasses.field(default_factory=dict)
    service: str = "web-app"
    gate: bool = False
    pr: bool = False
    background: tuple[schema.Background, ...] = ()


def _git(cwd: pathlib.Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=eval", "-c", "user.email=eval@localhost"]
        + list(args),
        cwd=cwd,
        capture_output=True,
        check=True,
    )


def _origins(root: pathlib.Path) -> dict:
    services = {}
    for name, entry in TOY_MAP.items():
        origin = root / "origin" / name
        shutil.copytree(TOY / name, origin)
        _git(origin, "init", "--initial-branch", "main")
        _git(origin, "add", "--all")
        _git(origin, "commit", "--message", f"Initial {name}")
        services[name] = {
            **entry,
            "repo": str(origin),
            "test_command": TEST_COMMAND,
        }
    return {"services": services}


def _seed(scratch: pathlib.Path, files: dict[str, str]) -> None:
    scratch.mkdir(parents=True)
    for name, fixture in files.items():
        text = (FIXTURES / fixture).read_text(encoding="utf-8")
        (scratch / name).write_text(text, encoding="utf-8")
        if name in _RENDERED:
            markdown, render = _RENDERED[name]
            (scratch / markdown).write_text(
                render(json.loads(text)), encoding="utf-8"
            )


class _Tracker(base_client.IssueTrackerClient):
    """Gives the PR reviewer the case's ticket and its background."""

    def __init__(self, case: Case) -> None:
        self.case = case

    def get_ticket_by_id(self, issue_id: str) -> schema.Ticket | None:
        return self.case.ticket

    def get_background(self, issue_id: str) -> list[schema.Background]:
        return list(self.case.background)


def _review_pull_request(
    case: Case, settings: config.Settings, root: pathlib.Path
) -> base_runner.AgentResult:
    """Runs the PR reviewer on `case.change`, opened as a pull request."""
    clone = root / "pull-request"
    shutil.copytree(TOY / case.service, clone)
    _git(clone, "init", "--initial-branch", "main")
    _git(clone, "add", "--all")
    _git(clone, "commit", "--message", "Initial")
    for path, fixture in case.change.items():
        shutil.copy(FIXTURES / fixture, clone / path)
    _git(clone, "add", "--all")
    _git(clone, "commit", "--message", "The ticket's change")
    diff = subprocess.run(
        ["git", "diff", "HEAD~1"],
        cwd=clone,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    identifier = case.ticket.identifier
    pr = github.PullRequest(
        repo=f"eval/{case.service}",
        number=1,
        title=f"{identifier}: {case.ticket.title}",
        url=f"https://github.com/eval/{case.service}/pull/1",
        body=f"Implements {identifier}.",
        branch=case.ticket.branch_name,
        head="eval",
    )
    reviewer = wiring.make_reviewer(settings, _Tracker(case))
    if reviewer is None:
        raise ValueError("config.toml has no [agents.pr_review]")
    with (
        mock.patch.object(github, "checkout", return_value=clone),
        mock.patch.object(github, "diff", return_value=diff),
        mock.patch.object(github, "conversation", return_value=""),
        mock.patch.object(github, "post_review"),
    ):
        answer = reviewer.review(pr)
    return answer or base_runner.AgentResult(
        output=None, error="triage found no review needed"
    )


def held_out(
    outcome: Outcome,
    service: str = "web-app",
    test: str = "test_held_out.py",
) -> list[str]:
    """Returns why `service` fails the held-out `test`; empty if it passes."""
    root = outcome.clones.path(service)
    shutil.copy(FIXTURES / test, root / "tests")
    completed = subprocess.run(
        TEST_COMMAND,
        shell=True,
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=checkouts.TEST_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode == 0:
        return []
    return [f"{service} held-out tests failed:\n{completed.stdout[-2000:]}"]


def run_case(case: Case, settings: config.Settings, root: pathlib.Path) -> dict:
    """Runs `case` in the empty folder `root` and grades it.

    Returns:
        The case's record: name, passed, failures, error and cost.
    """
    try:
        settings = dataclasses.replace(
            settings, repo_map=_origins(root), repos_dir=root / "repos"
        )
        ctx = base_stage.TicketContext(case.ticket, root / "scratch")
        _seed(ctx.scratch_dir, case.scratch)
        clones = repos.Repos(settings.repos_dir, settings.repo_map)
        stages = wiring.make_stages(settings)
        if case.change and not case.pr:
            stage = stages[case.stage]
            if not isinstance(stage, checkouts.CheckoutStage):
                raise ValueError(f"{case.name}: a change needs a checkout")
            stage.prepare(ctx)
            for path, fixture in case.change.items():
                shutil.copy(
                    FIXTURES / fixture, clones.path(case.service) / path
                )
            clones.commit(case.service, "The ticket's change")
        if case.pr:
            result = _review_pull_request(case, settings, root)
        elif case.gate:
            gate = senior_agent.SeniorAgentGate(
                wiring.make_runner(settings.agents["senior_agent"]),
                settings.repos_dir,
            )
            artifacts = sorted(ctx.scratch_dir.glob("*.md"))
            result = gate.check(ctx, case.stage, artifacts)
        else:
            result = stages[case.stage].run(ctx)
        failures = case.check(Outcome(result, ctx, clones))
    except Exception as error:
        # One broken case must not stop the others.
        return {
            "case": case.name,
            "passed": False,
            "failures": [f"crashed: {error!r}"],
            "error": None,
            "cost_usd": 0.0,
        }
    return {
        "case": case.name,
        "passed": not failures,
        "failures": failures,
        "error": result.error,
        "cost_usd": result.cost_usd,
    }
