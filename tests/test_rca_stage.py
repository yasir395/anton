"""The RCA stage on a real git repo, with a fake agent."""

import copy
import json
import subprocess
import sys

import pytest

from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import code
from src.pipeline.stages import rca
from src.ticket_tracking import schema

PASS = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
# Fails, naming the failure, while the reproduction test exists and the
# bug (x = 1) is still in app.py.
REPRODUCES = (
    f'"{sys.executable}" -c "import os, sys;'
    " bad = os.path.exists('test_repro.py')"
    " and 'x = 1' in open('app.py').read();"
    " print('FAILED test_repro.py::test_bug' if bad else 'ok');"
    ' sys.exit(int(bad))"'
)
REPRO = {"orders/test_repro.py": "def test_bug():\n    assert x == 2\n"}

RCA = {
    "symptom": "x reads 1",
    "reproduced": True,
    "reproduction": "test_repro.py::test_bug fails: x is 1",
    "root_cause": {
        "service": "orders",
        "file": "app.py",
        "symbols": ["x"],
        "explanation": "x is set to 1",
    },
    "evidence": [{"kind": "test", "detail": "test_bug fails"}],
    "introduced_by": None,
    "blast_radius": "Only readers of x.",
    "fix_type": "code",
    "fix_direction": "Set x to 2.",
    "services": ["orders"],
    "confidence": "verified",
    "reproduction_command": {"service": "orders", "command": REPRODUCES},
}


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


class FakeRunner(base_runner.AgentRunner):
    """Answers in turn; `edits` maps a relative path to new file text."""

    def __init__(self, *outputs, edits=None):
        self.outputs = list(outputs)
        self.edits = edits or {}
        self.calls = []
        self.service_commands = {"orders": [REPRODUCES, PASS]}

    def run(self, prompt, cwd, schema=None, edit=False, resume=None):
        self.calls.append({"prompt": prompt, "edit": edit, "schema": schema})
        for path, text in self.edits.items():
            (cwd / path).write_text(text)
        return base_runner.AgentResult(self.outputs.pop(0))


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
            "orders": {
                "repo": str(origin),
                "responsibility": "Orders",
                "owns": ["orders"],
                "test_command": REPRODUCES,
            }
        }
    }
    return repos.Repos(tmp_path / "repos", repo_map)


@pytest.fixture
def ctx(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    design = {"decision": "extend", "services": ["orders"]}
    (scratch / "design.json").write_text(json.dumps(design))
    (scratch / "spec.md").write_text("## Summary\nx should be 2.")
    (scratch / "design.md").write_text("## Decision\nExtend")
    ticket = schema.Ticket(
        "issue-1",
        "Set x",
        None,
        schema.TicketStatus.IN_PROGRESS,
        schema.TicketType.BUG,
        branch_name="yasir/pur-1-a",
    )
    return base_stage.TicketContext(ticket, scratch)


def answer(value):
    return {"questions": [], "rca": value}


def with_changes(**changes):
    found = copy.deepcopy(RCA)
    found.update(changes)
    return found


def test_rca_commits_the_reproduction_test(ctx, clones):
    runner = FakeRunner(answer(RCA), edits=REPRO)

    result = rca.RCAStage(runner, clones).run(ctx)

    assert result.success, result.error
    assert runner.calls[0]["edit"]
    log = git(clones.path("orders"), "log", "--format=%s", "-1")
    assert log.startswith(rca.COMMIT_PREFIX)
    assert "## Root cause" in (ctx.scratch_dir / "rca.md").read_text()
    assert json.loads((ctx.scratch_dir / "rca.json").read_text()) == RCA


def test_rca_may_edit_only_the_designs_services(ctx, clones):
    runner = FakeRunner(answer(RCA), edits=REPRO)

    rca.RCAStage(runner, clones).run(ctx)

    assert runner.calls[0]["edit"].folders == (clones.path("orders"),)


def test_rca_drafts_against_its_contract(ctx, clones):
    runner = FakeRunner(answer(RCA), edits=REPRO)

    rca.RCAStage(runner, clones).run(ctx)

    properties = runner.calls[0]["schema"]["properties"]
    assert properties["rca"] == rca.CONTRACT.schema


def test_reproduced_without_a_new_failure_halts(ctx, clones):
    found = with_changes(
        reproduction_command={"service": "orders", "command": PASS}
    )
    runner = FakeRunner(answer(found), edits=REPRO)

    result = rca.RCAStage(runner, clones).run(ctx)

    assert result.fatal
    assert "not reproduced" in (result.error or "")


def test_plausible_cause_needs_a_human(ctx, clones):
    found = with_changes(reproduced=False, confidence="plausible")

    result = rca.RCAStage(FakeRunner(answer(found)), clones).run(ctx)

    assert result.success
    assert result.needs_human


def test_reused_plausible_cause_still_needs_a_human(ctx, clones):
    found = with_changes(reproduced=False, confidence="plausible")
    rca.RCAStage(FakeRunner(answer(found)), clones).run(ctx)

    result = rca.RCAStage(FakeRunner(), clones).run(ctx)

    assert result.needs_human


def test_data_or_ops_cause_halts_with_the_fix_direction(ctx, clones):
    found = with_changes(
        reproduced=False,
        fix_type="data_or_ops",
        fix_direction="Restart the stalled writer job.",
    )

    result = rca.RCAStage(FakeRunner(answer(found)), clones).run(ctx)

    assert result.fatal
    assert "Restart the stalled writer job." in (result.error or "")
    assert "## Root cause" in (result.error or "")
    assert not (ctx.scratch_dir / "rca.md").exists()


def test_cause_outside_the_designs_services_reruns_design(ctx, clones):
    found = with_changes(reproduced=False, services=["orders", "billing"])

    result = rca.RCAStage(FakeRunner(answer(found)), clones).run(ctx)

    assert not result.success
    assert not result.fatal
    assert "billing" in (result.error or "")


def test_rca_without_root_cause_breaks_the_contract(ctx, clones):
    broken = with_changes()
    del broken["root_cause"]
    runner = FakeRunner(answer(broken), answer(broken))

    result = rca.RCAStage(runner, clones).run(ctx)

    assert result.fatal
    assert "breaks the contract" in (result.error or "")


def test_rca_asks_when_it_has_no_evidence(ctx, clones):
    runner = FakeRunner({"questions": ["Paste the stack trace."]})

    result = rca.RCAStage(runner, clones).run(ctx)

    assert result.questions == ["Paste the stack trace."]


def test_rca_prompt_names_databases_but_never_their_urls(ctx, clones):
    runner = FakeRunner(answer(with_changes(reproduced=False)))

    rca.RCAStage(runner, clones, {"gold_dev": "dev gold layer"}).run(ctx)

    prompt = runner.calls[0]["prompt"]
    assert "gold_dev: dev gold layer" in prompt
    assert "postgresql" not in prompt


def test_code_after_rca_is_not_a_retry(ctx, clones):
    rca.RCAStage(FakeRunner(answer(RCA), edits=REPRO), clones).run(ctx)
    plan = {
        "complexity": "low",
        "changes": [
            {
                "service": "orders",
                "path": "app.py",
                "action": "modify",
                "symbols": ["x"],
                "current": "x = 1",
                "change": "x = 2",
            }
        ],
    }
    (ctx.scratch_dir / "change-plan.json").write_text(json.dumps(plan))
    strong = FakeRunner()
    cheap = FakeRunner(
        {"questions": [], "result": {"summary": "x is 2"}},
        edits={"orders/app.py": "x = 2\n", "orders/test_repro.py": "ok = 1\n"},
    )

    code.CodeStage(strong, clones, {"low": cheap}).run(ctx)

    assert cheap.calls
    assert not strong.calls


def test_an_rca_agent_failure_halts_instead_of_rerunning_design(ctx, clones):
    class Failing(FakeRunner):
        def run(self, prompt, cwd, schema=None, edit=False, resume=None):
            return base_runner.AgentResult(None, error="error_max_turns")

    result = rca.RCAStage(Failing(), clones).run(ctx)

    assert result.fatal
    assert "error_max_turns" in (result.error or "")


def test_rca_prompt_lists_the_exact_commands_it_may_run(ctx, clones):
    runner = FakeRunner(answer(with_changes(reproduced=False)))
    runner.service_commands = {"orders": [REPRODUCES, "git log"]}

    rca.RCAStage(runner, clones).run(ctx)

    prompt = runner.calls[0]["prompt"]
    assert "## Commands you may run" in prompt
    assert f"- orders: {REPRODUCES}" in prompt
    assert "- orders: git log" in prompt
    assert "never use cd" in prompt


def test_a_reproduction_outside_the_suite_still_counts(ctx, clones):
    # e.g. a Go integration test the -short suite never runs (PUR-695).
    clones.services["orders"]["test_command"] = PASS
    runner = FakeRunner(answer(RCA), edits=REPRO)

    result = rca.RCAStage(runner, clones).run(ctx)

    assert result.success, result.error


def test_a_claimed_reproduction_must_name_its_command(ctx, clones):
    runner = FakeRunner(
        answer(with_changes(reproduction_command=None)), edits=REPRO
    )

    result = rca.RCAStage(runner, clones).run(ctx)

    assert result.fatal
    assert "reproduction_command" in (result.error or "")


def test_code_must_make_the_reproduction_pass(ctx, clones):
    rca.RCAStage(FakeRunner(answer(RCA), edits=REPRO), clones).run(ctx)
    # The suite never runs the reproduction, e.g. an integration test.
    clones.services["orders"]["test_command"] = PASS
    (ctx.scratch_dir / "change-plan.json").write_text(
        json.dumps(
            {
                "complexity": "high",
                "changes": [
                    {
                        "service": "orders",
                        "path": "app.py",
                        "action": "modify",
                        "symbols": ["x"],
                        "current": "x = 1",
                        "change": "x = 2",
                    }
                ],
            }
        )
    )
    developer = FakeRunner(
        {"questions": [], "result": {"summary": "renamed nothing"}},
        edits={"orders/notes.txt": "no fix\n"},
    )

    result = code.CodeStage(developer, clones).run(ctx)

    assert not result.success
    assert not result.fatal
    assert "reproduction still fails" in (result.error or "")
