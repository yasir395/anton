"""The integration-test stage, on real git repos."""

import json
import subprocess
import sys

import pytest

from src import repos
from src.pipeline import base_stage
from src.pipeline import routing
from src.pipeline.stages import integration_test
from src.ticket_tracking import schema

BRANCH = "yasir/pur-1-a"
PASS = f'"{sys.executable}" -c "raise SystemExit(0)"'
# Fails once the ticket's change (x = 2) is checked out.
FAILS_ONCE_CHANGED = (
    f'"{sys.executable}" -c "import sys; changed = \'x = 2\' in'
    " open('app.py').read(); print('FAILED test_x' if changed else '');"
    ' sys.exit(changed)"'
)
FAILS_ALWAYS = (
    f'"{sys.executable}" -c "print(\'FAILED test_old\'); raise SystemExit(1)"'
)
CANNOT_RUN = f'"{sys.executable}" -c "raise SystemExit(125)"'


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def clones(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "--initial-branch", "main")
    (origin / "app.py").write_text("x = 1\n")
    git(origin, "add", "--all")
    git(origin, "commit", "--message", "init")
    repo_map = {
        "services": {
            "orders": {"repo": str(origin), "responsibility": "x", "owns": []}
        }
    }
    return repos.Repos(tmp_path / "repos", repo_map)


@pytest.fixture
def ctx(tmp_path, clones):
    """A ticket whose branch changed orders: x is 2."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    path = clones.checkout("orders", BRANCH)
    (scratch / "base.json").write_text(
        json.dumps({"orders": clones.head("orders")})
    )
    (path / "app.py").write_text("x = 2\n")
    clones.commit("orders", "x is 2")
    ticket = schema.Ticket(
        "issue-1",
        "Set x",
        None,
        schema.TicketStatus.IN_PROGRESS,
        identifier="PUR-1",
        branch_name=BRANCH,
    )
    return base_stage.TicketContext(ticket, scratch)


def run(ctx, clones, command=None):
    if command:
        clones.services["orders"]["integration_command"] = command
    return integration_test.IntegrationTestStage(clones).run(ctx)


def test_passing_integration_tests_are_recorded(ctx, clones):
    result = run(ctx, clones, PASS)

    assert result.success
    assert "- orders: passed" in result.artifacts[0].read_text()


def test_a_service_without_the_command_passes_without_touching_git(
    ctx, clones, monkeypatch
):
    monkeypatch.setattr(clones, "checkout", None)

    result = run(ctx, clones)

    assert result.success
    assert "No changed service" in result.artifacts[0].read_text()


def test_tests_that_passed_are_not_run_again(ctx, clones):
    run(ctx, clones, PASS)

    assert run(ctx, clones, FAILS_ALWAYS).success


def test_a_failure_the_change_caused_goes_back_to_code(ctx, clones):
    result = run(ctx, clones, FAILS_ONCE_CHANGED)

    assert not result.success
    assert not result.fatal
    assert "FAILED test_x" in result.error
    assert routing.ON_FAILURE[schema.Stage.INTEGRATION_TEST] == (
        schema.Stage.CODE
    )
    assert git(clones.path("orders"), "branch", "--show-current").strip() == (
        BRANCH
    )


@pytest.mark.parametrize("command", [FAILS_ALWAYS, CANNOT_RUN])
def test_a_failure_the_base_commit_has_too_halts(ctx, clones, command):
    result = run(ctx, clones, command)

    assert result.fatal
    assert "base commit too" in result.error
    assert not (ctx.scratch_dir / "integration-test.md").exists()
