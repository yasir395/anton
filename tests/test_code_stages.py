"""Orientation, Code, Review and Knowledge Update on real git repos."""

import json
import pathlib
import re
import subprocess
import sys
import threading

import pytest
import yaml

from src import config
from src import findings
from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import checkouts
from src.pipeline.stages import code
from src.pipeline.stages import drafting
from src.pipeline.stages import knowledge_update
from src.pipeline.stages import orientation
from src.pipeline.stages import review
from src.ticket_tracking import schema

PASS = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
FAIL = f'"{sys.executable}" -c "print(\'2 failed\'); import sys; sys.exit(1)"'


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

    def run(self, prompt, cwd, schema=None, edit=False):
        self.calls.append(
            {"prompt": prompt, "cwd": cwd, "edit": edit, "schema": schema}
        )
        for path, text in self.edits.items():
            (cwd / path).parent.mkdir(parents=True, exist_ok=True)
            (cwd / path).write_text(text)
        output = self.outputs.pop(0)
        if isinstance(output, base_runner.AgentResult):
            return output
        return base_runner.AgentResult(output, tokens_in=10)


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
                "test_command": PASS,
            }
        }
    }
    return repos.Repos(tmp_path / "repos", repo_map)


def on_branch(clones):
    """A stage working in `clones`, to prepare a ticket's checkouts."""
    return checkouts.CheckoutStage(FakeRunner(), clones)


@pytest.fixture
def ctx(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    design = {
        "decision": "extend",
        "services": ["orders"],
        "rationale": "r",
        "approach": "a",
    }
    (scratch / "design.json").write_text(json.dumps(design))
    (scratch / "spec.md").write_text("## Summary\nSet x to 2.")
    (scratch / "design.md").write_text("## Decision\nExtend")
    (scratch / "change-plan.json").write_text(json.dumps(PLAN))
    ticket = schema.Ticket(
        "issue-1",
        "Set x",
        None,
        schema.TicketStatus.IN_PROGRESS,
        branch_name="yasir/pur-1-a",
    )
    return base_stage.TicketContext(ticket, scratch)


def answer(field, value):
    return {"questions": [], field: value}


# checkouts


def test_prepare_needs_a_design(ctx, clones):
    (ctx.scratch_dir / "design.json").unlink()

    with pytest.raises(ValueError, match="no design.json"):
        on_branch(clones).prepare(ctx)


def test_prepare_refuses_a_service_without_a_repo(ctx, clones):
    design = {"decision": "new_service", "services": ["reports"]}
    (ctx.scratch_dir / "design.json").write_text(json.dumps(design))

    with pytest.raises(ValueError, match="reports has no repo yet"):
        on_branch(clones).prepare(ctx)


def test_prepare_keeps_the_first_base(ctx, clones):
    first = on_branch(clones).prepare(ctx)
    (clones.path("orders") / "app.py").write_text("x = 2\n")
    clones.commit("orders", "change")

    assert on_branch(clones).prepare(ctx) == first


# Orientation

PLAN = {
    "changes": [
        {
            "service": "orders",
            "path": "app.py",
            "action": "modify",
            "symbols": ["x"],
            "current": "x is 1",
            "change": "x becomes 2",
        }
    ],
    "risks": [],
    "complexity": "low",
}


CONTRACT = {
    "provider": "orders",
    "consumers": ["billing"],
    "kind": "function",
    "name": "x",
    "definition": "x: int, the order count",
}
TWO_SERVICES = {
    **PLAN,
    "changes": [
        PLAN["changes"][0],
        {**PLAN["changes"][0], "service": "billing", "change": "use x"},
    ],
    "contracts": [CONTRACT],
}


def with_billing(ctx, clones):
    """Adds a second service, billing, to the repo map and the design."""
    clones.services["billing"] = dict(clones.services["orders"])
    design = json.loads((ctx.scratch_dir / "design.json").read_text())
    design["services"] = ["orders", "billing"]
    (ctx.scratch_dir / "design.json").write_text(json.dumps(design))


def plan_errors(ctx, clones, plan):
    """Returns the repair prompt Orientation sends for `plan`, if any."""
    with_billing(ctx, clones)
    runner = FakeRunner(answer("plan", plan), answer("plan", TWO_SERVICES))
    orientation.OrientationStage(runner, clones).run(ctx)
    return runner.calls[1]["prompt"] if len(runner.calls) > 1 else ""


def test_plan_across_services_needs_contracts(ctx, clones):
    plan = {k: v for k, v in TWO_SERVICES.items() if k != "contracts"}

    assert (
        "contracts: a plan across services must state the interfaces"
        " between them, or [] when its changes do not interact"
        in plan_errors(ctx, clones, plan)
    )


def test_services_whose_changes_do_not_interact_need_no_contract(ctx, clones):
    assert plan_errors(ctx, clones, {**TWO_SERVICES, "contracts": []}) == ""


def test_contract_must_name_planned_services(ctx, clones):
    plan = {**TWO_SERVICES, "contracts": [{**CONTRACT, "provider": "web"}]}

    assert "contracts: web is not a service this plan changes" in (
        plan_errors(ctx, clones, plan)
    )


def test_every_planned_service_needs_a_contract(ctx, clones):
    alone = {**CONTRACT, "consumers": ["orders"]}
    plan = {**TWO_SERVICES, "contracts": [alone]}

    assert "contracts: billing is in no contract" in (
        plan_errors(ctx, clones, plan)
    )


def test_plan_with_its_contracts_is_accepted(ctx, clones):
    assert plan_errors(ctx, clones, TWO_SERVICES) == ""


def test_plan_renders_its_contracts():
    text = orientation.render(TWO_SERVICES)

    assert (
        "## Contracts\n- function x: orders -> billing\n"
        "  x: int, the order count\n" in text
    )


def test_single_service_plan_renders_no_contracts():
    assert "## Contracts" not in orientation.render(PLAN)


def test_orientation_writes_the_plan_reading_only(ctx, clones):
    runner = FakeRunner(answer("plan", PLAN))

    result = orientation.OrientationStage(runner, clones).run(ctx)

    assert result.success
    assert result.artifacts == [ctx.scratch_dir / "change-plan.md"]
    assert "### modify orders/app.py" in result.artifacts[0].read_text()
    assert runner.calls[0]["cwd"] == clones.root
    assert not runner.calls[0]["edit"]


def test_orientation_drafts_against_the_change_plan_contract(ctx, clones):
    runner = FakeRunner(answer("plan", PLAN))

    orientation.OrientationStage(runner, clones).run(ctx)

    properties = runner.calls[0]["schema"]["properties"]
    assert properties["plan"] == orientation.CONTRACT.schema


def test_single_service_plan_does_not_need_a_human(ctx, clones):
    runner = FakeRunner(answer("plan", PLAN))

    result = orientation.OrientationStage(runner, clones).run(ctx)

    assert not result.needs_human


def test_plan_across_services_needs_a_human_even_when_reused(ctx, clones):
    other = {**PLAN["changes"][0], "service": "web", "action": "create"}
    plan = {**PLAN, "changes": [*PLAN["changes"], other]}
    (ctx.scratch_dir / "change-plan.json").write_text(json.dumps(plan))
    (ctx.scratch_dir / "change-plan.md").write_text(orientation.render(plan))

    result = orientation.OrientationStage(FakeRunner(), clones).run(ctx)

    assert result.needs_human


def test_orientation_plan_must_match_the_files(ctx, clones):
    missing = {**PLAN, "changes": [{**PLAN["changes"][0], "path": "gone.py"}]}
    runner = FakeRunner(answer("plan", missing), answer("plan", PLAN))

    result = orientation.OrientationStage(runner, clones).run(ctx)

    assert result.success
    assert "orders/gone.py does not exist" in runner.calls[1]["prompt"]


def test_orientation_failing_checkout_is_fatal(ctx, clones):
    clones.services["orders"]["repo"] = "missing-repo"

    result = orientation.OrientationStage(FakeRunner(), clones).run(ctx)

    assert result.fatal
    assert "git clone" in (result.error or "")


# Code


def test_code_commits_the_agents_edits(ctx, clones):
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.success
    assert runner.calls[0]["edit"]
    commits = json.loads((ctx.scratch_dir / "code.json").read_text())
    assert commits["orders"] == clones.head("orders")
    assert git(clones.path("orders"), "log", "-1", "--format=%s") == (
        "x is 2\n"
    )
    assert "x is 2" in (ctx.scratch_dir / "code.md").read_text()


def test_commit_message_cuts_a_long_subject_at_a_word():
    summary = "word " * 30 + "\nMore detail."

    message = checkouts.commit_message(summary)

    subject, blank, *body = message.splitlines()
    assert len(subject) <= 72
    assert subject.endswith("word")
    assert blank == ""
    assert body[0].startswith("word word")
    assert body[-1] == "More detail."


def test_commit_message_keeps_a_short_summary_whole():
    assert checkouts.commit_message("Set x to 2.") == "Set x to 2."


def change(service="orders", path="app.py"):
    return {**PLAN["changes"][0], "service": service, "path": path}


@pytest.mark.parametrize(
    ("rating", "changes", "expected"),
    [
        ("low", [change()], "low"),
        ("high", [change()], "high"),
        ("low", [change(path=f"f{n}.py") for n in range(4)], "medium"),
        ("low", [change(), change(service="web")], "medium"),
        ("high", [change(), change(service="web")], "high"),
    ],
)
def test_complexity_raises_a_low_rating_on_a_broad_change(
    rating, changes, expected, clones
):
    plan = {"changes": changes, "complexity": rating}

    assert code.CodeStage(FakeRunner(), clones).complexity(plan) == expected


def coded(ctx, clones):
    """Runs Code once; returns the edit scope its agent got."""
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )
    code.CodeStage(runner, clones).run(ctx)
    return runner.calls[0]["edit"]


def test_code_may_edit_only_the_planned_services(ctx, clones):
    assert coded(ctx, clones).folders == (clones.path("orders"),)


def test_code_answer_check_reports_a_regression(ctx, clones):
    edits = coded(ctx, clones)
    clones.services["orders"]["test_command"] = FAIL

    failures = edits.check({"questions": [], "result": {"summary": "s"}})

    assert failures.startswith("test suites failed")


def test_code_answer_with_questions_is_not_checked(ctx, clones):
    edits = coded(ctx, clones)
    clones.services["orders"]["test_command"] = FAIL

    assert edits.check({"questions": ["Which page?"]}) is None


def test_code_drafts_against_its_result_contract(ctx, clones):
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    code.CodeStage(runner, clones).run(ctx)

    properties = runner.calls[0]["schema"]["properties"]
    assert properties["result"] == code.CONTRACT.schema


def test_code_blank_summary_gets_a_repair_run(ctx, clones):
    runner = FakeRunner(
        answer("result", {"summary": "  "}),
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.success
    assert "summary:" in runner.calls[1]["prompt"]


def test_code_runs_on_the_model_for_the_plans_complexity(ctx, clones):
    strong = FakeRunner()
    cheap = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(strong, clones, {"low": cheap}).run(ctx)

    assert result.success
    assert (len(strong.calls), len(cheap.calls)) == (0, 1)


def test_code_sent_back_after_a_cheap_run_uses_its_strong_model(ctx, clones):
    implemented(ctx, clones)  # an earlier attempt's commit is on the branch
    strong = FakeRunner(
        answer("result", {"summary": "x is 3"}),
        edits={"orders/app.py": "x = 3\n"},
    )
    cheap = FakeRunner()

    result = code.CodeStage(strong, clones, {"low": cheap}).run(ctx)

    assert result.success
    assert (len(strong.calls), len(cheap.calls)) == (1, 0)


def test_code_without_a_tier_for_the_rating_uses_its_model(ctx, clones):
    strong = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )
    medium = FakeRunner()

    result = code.CodeStage(strong, clones, {"medium": medium}).run(ctx)

    assert result.success
    assert medium.calls == []


def test_code_that_changes_nothing_fails(ctx, clones):
    runner = FakeRunner(answer("result", {"summary": "nothing"}))

    result = code.CodeStage(runner, clones).run(ctx)

    assert not result.success
    assert result.error == "the Code agent changed nothing"


def test_retry_that_changes_nothing_tests_the_earlier_commits(ctx, clones):
    implemented(ctx, clones)  # e.g. committed, then crashed before the tests
    runner = FakeRunner(answer("result", {"summary": "already done"}))

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.success
    assert "unchanged" in (ctx.scratch_dir / "code.md").read_text()


# Review


# A Developer per service

# Fails once billing's change is in: passes at the baseline, before it.
BREAKS_ON_Y = (
    f'"{sys.executable}" -c "import sys;'
    " sys.exit('y = 2' in open('app.py').read())\""
)


class ServiceRunner(base_runner.AgentRunner):
    """Answers each Developer by the service its prompt is for."""

    def __init__(self, answers, edits=None, together=False):
        self.answers = answers
        self.edits = edits or {}
        self.calls = []
        self.lock = threading.Lock()
        self.barrier = (
            threading.Barrier(len(answers), timeout=5) if together else None
        )

    def run(self, prompt, cwd, schema=None, edit=None, resume=None):
        service = re.search(r"You change only (\S+)\.", prompt)[1]
        with self.lock:
            self.calls.append(
                {"service": service, "edit": edit, "prompt": prompt}
            )
        if self.barrier:
            self.barrier.wait()
        for path, text in self.edits.get(service, {}).items():
            (cwd / service / path).write_text(text)
        output = self.answers[service]
        if isinstance(output, base_runner.AgentResult):
            return output
        return base_runner.AgentResult(output, tokens_in=10)


GOOD = {
    "orders": answer("result", {"summary": "x is 2"}),
    "billing": answer("result", {"summary": "use x"}),
}
EDITS = {"orders": {"app.py": "x = 2\n"}, "billing": {"app.py": "y = 2\n"}}


def two_services(ctx, clones):
    with_billing(ctx, clones)
    (ctx.scratch_dir / "change-plan.json").write_text(json.dumps(TWO_SERVICES))


def developed(ctx):
    path = ctx.scratch_dir / "developed.json"
    return sorted(json.loads(path.read_text())) if path.exists() else []


def test_each_planned_service_gets_its_own_developer(ctx, clones):
    two_services(ctx, clones)
    runner = ServiceRunner(GOOD, EDITS)

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.success, result.error
    assert sorted(
        (call["service"], call["edit"].folders) for call in runner.calls
    ) == [
        ("billing", (clones.path("billing"),)),
        ("orders", (clones.path("orders"),)),
    ]


def test_one_developer_answers_a_persons_comment(ctx, clones):
    two_services(ctx, clones)
    ctx.comments.append(schema.Comment("Why x?", False, "c1"))
    replying = {s: {**a, "reply": f"{s} answers"} for s, a in GOOD.items()}
    runner = ServiceRunner(replying, EDITS)

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.reply == "orders answers"
    asked = [
        call["service"]
        for call in runner.calls
        if drafting.REPLY_RULE in call["prompt"]
    ]
    assert asked == ["orders"]
    assert ctx.answered() == {"c1"}


def test_developers_run_at_the_same_time(ctx, clones):
    two_services(ctx, clones)

    result = code.CodeStage(
        ServiceRunner(GOOD, EDITS, together=True), clones
    ).run(ctx)

    assert result.success, result.error


def test_each_service_is_committed_with_its_own_summary(ctx, clones):
    two_services(ctx, clones)

    code.CodeStage(ServiceRunner(GOOD, EDITS), clones).run(ctx)

    log = [
        git(clones.path(service), "log", "-1", "--format=%s")
        for service in ("orders", "billing")
    ]
    assert log == ["x is 2\n", "use x\n"]


def test_finished_service_is_kept_when_another_fails(ctx, clones):
    two_services(ctx, clones)
    failing = {**GOOD, "billing": base_runner.AgentResult(None, "max_turns")}

    result = code.CodeStage(ServiceRunner(failing, EDITS), clones).run(ctx)

    assert "billing: " in result.error
    assert developed(ctx) == ["orders"]
    rerun = ServiceRunner(GOOD, EDITS)
    assert code.CodeStage(rerun, clones).run(ctx).success
    assert [call["service"] for call in rerun.calls] == ["billing"]


def test_service_regressing_after_all_finish_reruns_alone(ctx, clones):
    two_services(ctx, clones)
    clones.services["billing"]["test_command"] = BREAKS_ON_Y

    result = code.CodeStage(ServiceRunner(GOOD, EDITS), clones).run(ctx)

    assert result.error.startswith("test suites failed")
    assert developed(ctx) == ["orders"]


def test_questions_from_developers_are_asked_together(ctx, clones):
    two_services(ctx, clones)
    asking = {
        "orders": {"questions": ["Q1"]},
        "billing": {"questions": ["Q2"]},
    }

    result = code.CodeStage(ServiceRunner(asking), clones).run(ctx)

    assert result.questions == ["[billing] Q2", "[orders] Q1"]
    assert developed(ctx) == []


def test_first_attempt_that_changes_a_service_nothing_fails_it(ctx, clones):
    two_services(ctx, clones)
    edits = {"orders": EDITS["orders"]}

    result = code.CodeStage(ServiceRunner(GOOD, edits), clones).run(ctx)

    assert result.error == "billing: the Code agent changed nothing"
    assert developed(ctx) == ["orders"]


def test_answer_check_runs_only_its_own_services_suites(ctx, clones):
    two_services(ctx, clones)
    runner = ServiceRunner(GOOD, EDITS)
    code.CodeStage(runner, clones).run(ctx)
    checks = {call["service"]: call["edit"].check for call in runner.calls}
    clones.services["orders"]["test_command"] = FAIL
    done = {"questions": [], "result": {"summary": "s"}}

    assert checks["billing"](done) is None
    assert checks["orders"](done).startswith("test suites failed")


# The cleanup pass

# Fails once a cleanup wrote "tidy": passes at the baseline and after Code.
BREAKS_ON_TIDY = (
    f'"{sys.executable}" -c "import sys;'
    " sys.exit('tidy' in open('app.py').read())\""
)


def cleaned(ctx, clones, cleanup):
    """Runs Code, whose Developer leaves a comment, then `cleanup`."""
    developer = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n# x is now 2\n"},
    )
    return code.CodeStage(developer, clones, simplifier=cleanup).run(ctx)


def code_md(ctx):
    return (ctx.scratch_dir / "code.md").read_text()


def test_cleanup_is_committed_and_shown_in_code_md(ctx, clones):
    cleanup = FakeRunner(
        {"summary": "Dropped a comment."}, edits={"orders/app.py": "x = 2\n"}
    )

    result = cleaned(ctx, clones, cleanup)

    assert result.success, result.error
    assert git(clones.path("orders"), "log", "-1", "--format=%s") == (
        "Simplify: Dropped a comment.\n"
    )
    assert (clones.path("orders") / "app.py").read_text() == "x = 2\n"
    assert "## Cleanup\nDropped a comment.\n" in code_md(ctx)


def test_cleanup_that_breaks_a_test_is_reset(ctx, clones):
    clones.services["orders"]["test_command"] = BREAKS_ON_TIDY
    cleanup = FakeRunner(
        {"summary": "Tidied."}, edits={"orders/app.py": "x = 2  # tidy\n"}
    )

    result = cleaned(ctx, clones, cleanup)

    assert result.success, result.error
    assert git(clones.path("orders"), "log", "-1", "--format=%s") == (
        "x is 2\n"
    )
    assert (clones.path("orders") / "app.py").read_text() == (
        "x = 2\n# x is now 2\n"
    )
    assert "## Cleanup\nreverted: test suites failed" in code_md(ctx)


def test_cleanup_agent_error_is_skipped(ctx, clones):
    cleanup = FakeRunner(base_runner.AgentResult(None, "error_max_turns"))

    result = cleaned(ctx, clones, cleanup)

    assert result.success, result.error
    assert "## Cleanup\nskipped: error_max_turns" in code_md(ctx)


def test_cleanup_without_a_summary_is_skipped(ctx, clones):
    result = cleaned(ctx, clones, FakeRunner({"questions": []}))

    assert result.success, result.error
    assert "## Cleanup\nskipped: " in code_md(ctx)


def test_cleanup_that_changes_nothing_makes_no_commit(ctx, clones):
    result = cleaned(ctx, clones, FakeRunner({"summary": "Nothing to do."}))

    assert result.success, result.error
    assert git(clones.path("orders"), "log", "-1", "--format=%s") == (
        "x is 2\n"
    )
    assert "## Cleanup\nnothing to remove" in code_md(ctx)


def test_cleanup_may_edit_only_changed_services(ctx, clones):
    with_billing(ctx, clones)
    cleanup = FakeRunner({"summary": "Nothing to do."})

    cleaned(ctx, clones, cleanup)

    assert cleanup.calls[0]["edit"].folders == (clones.path("orders"),)
    assert "### orders\n```diff\n" in cleanup.calls[0]["prompt"]
    assert "### billing" not in cleanup.calls[0]["prompt"]


def test_cleanup_cost_counts_toward_code(ctx, clones):
    cleanup = FakeRunner(
        base_runner.AgentResult({"summary": "Nothing."}, cost_usd=0.5)
    )

    assert cleaned(ctx, clones, cleanup).cost_usd == 0.5


def test_code_without_a_simplifier_has_no_cleanup(ctx, clones):
    cleaned(ctx, clones, None)

    assert "## Cleanup" not in code_md(ctx)


def test_simplify_prompt_holds_the_slop_rules():
    slop = pathlib.Path(code.__file__).with_name("slop.md").read_text()

    assert slop in code._SIMPLIFY


def planned(ctx):
    (ctx.scratch_dir / "change-plan.md").write_text("## Changes\nx becomes 2")


def reviewed(ctx):
    (ctx.scratch_dir / "review.md").write_text("No issues found.\n")


def implemented(ctx, clones):
    planned(ctx)
    on_branch(clones).prepare(ctx)
    (clones.path("orders") / "app.py").write_text("x = 2\n")
    clones.commit("orders", "Set x")


def finding(severity, title="Missing test for x", line=1):
    return {
        "title": title,
        "severity": severity,
        "file": "orders/app.py",
        "line": line,
        "problem": "x is untested.",
        "fix": "Add a test.",
    }


class PanelRunner(base_runner.AgentRunner):
    """Every reviewer reports `found`; a check confirms titles in `valid`."""

    def __init__(self, found=(), valid=None, error=None):
        self.found = list(found)
        self.valid = [f["title"] for f in found] if valid is None else valid
        self.error = error
        self.calls = []

    def run(self, prompt, cwd, schema=None, edit=False):
        self.calls.append({"prompt": prompt, "cwd": cwd, "edit": edit})
        if "groups" in schema["properties"]:
            groups = [[number] for number in range(len(self.found))]
            return base_runner.AgentResult({"groups": groups})
        if "valid" in schema["properties"]:
            valid = any(title in prompt for title in self.valid)
            return base_runner.AgentResult({"valid": valid, "reason": "r"})
        if self.error:
            return base_runner.AgentResult(None, error=self.error)
        return base_runner.AgentResult({"findings": self.found}, tokens_in=10)


def test_review_without_blocking_findings_passes_and_keeps_them(ctx, clones):
    implemented(ctx, clones)
    runner = PanelRunner([finding("Low")])

    result = review.ReviewStage(runner, clones).run(ctx)

    assert result.success
    prompts = [call["prompt"] for call in runner.calls]
    assert all("-x = 1\n+x = 2" in prompt for prompt in prompts)
    assert any(review.SPEC.focus in prompt for prompt in prompts)
    assert not any(call["edit"] for call in runner.calls)
    assert {call["cwd"] for call in runner.calls} == {clones.root}
    review_md = result.artifacts[0].read_text(encoding="utf-8")
    assert "Missing test for x — Low · Verified" in review_md


def test_review_runs_every_reviewer_and_the_spec_reviewer(ctx, clones):
    implemented(ctx, clones)
    runner = PanelRunner()

    result = review.ReviewStage(runner, clones).run(ctx)

    assert len(runner.calls) == len(findings.REVIEWERS) + 1
    assert result.tokens_in == 10 * (len(findings.REVIEWERS) + 1)


def test_critical_or_high_finding_sends_only_those_back(ctx, clones):
    implemented(ctx, clones)
    runner = PanelRunner([finding("Low", "Rename x", line=2), finding("High")])

    result = review.ReviewStage(runner, clones).run(ctx)

    assert not result.success
    assert not result.fatal
    assert "### 1. Missing test for x — High · Verified" in (result.error or "")
    assert "Rename x" not in (result.error or "")


def test_unconfirmed_critical_finding_is_dropped(ctx, clones):
    implemented(ctx, clones)
    runner = PanelRunner([finding("Critical", "Maybe a race")], valid=[])

    result = review.ReviewStage(runner, clones).run(ctx)

    assert result.success
    review_md = result.artifacts[0].read_text(encoding="utf-8")
    assert "Maybe a race" not in review_md
    assert "No issues found." in review_md


def test_failed_reviewer_fails_the_stage_without_review_md(ctx, clones):
    implemented(ctx, clones)

    result = review.ReviewStage(PanelRunner(error="max turns"), clones).run(ctx)

    assert not result.success
    assert result.error == "Review agent failed: max turns"
    assert not (ctx.scratch_dir / "review.md").exists()


def test_rereview_sees_the_notes_that_sent_the_code_back(ctx, clones):
    implemented(ctx, clones)
    ctx.add_note("Review: x is untested.")
    runner = PanelRunner()

    review.ReviewStage(runner, clones).run(ctx)

    assert "Review: x is untested." in runner.calls[0]["prompt"]


# Knowledge Update


OWNS_X = {"service": "orders", "field": "owns", "value": ["orders", "x"]}


def knowledge(runner, clones, tmp_path):
    repo_map = tmp_path / "repo-map.yaml"
    repo_map.write_text("# How to fill this in\n\nservices: {}\n")
    return knowledge_update.KnowledgeUpdateStage(runner, clones, repo_map)


def test_knowledge_update_commits_and_shows_its_edits(ctx, clones, tmp_path):
    implemented(ctx, clones)
    reviewed(ctx)
    update = {"summary": "Documented x", "repo_map_changes": [OWNS_X]}
    runner = FakeRunner(
        answer("update", update),
        edits={"orders/docs/decisions/x.md": "Why x is 2\n"},
    )

    result = knowledge(runner, clones, tmp_path).run(ctx)

    assert result.success
    text = result.artifacts[0].read_text()
    assert "+Why x is 2" in text
    assert '- orders.owns: ["orders", "x"]' in text
    assert git(clones.path("orders"), "log", "-1", "--format=%s") == (
        "Knowledge update: Documented x\n"
    )


def test_repo_map_edit_breaking_the_schema_gets_a_repair_run(
    ctx, clones, tmp_path
):
    implemented(ctx, clones)
    reviewed(ctx)
    empty = {**OWNS_X, "value": []}
    runner = FakeRunner(
        answer("update", {"summary": "x", "repo_map_changes": [empty]}),
        answer("update", {"summary": "x", "repo_map_changes": [OWNS_X]}),
    )

    result = knowledge(runner, clones, tmp_path).run(ctx)

    assert result.success
    assert (
        "would break the repo map: services.orders.owns"
        in (runner.calls[1]["prompt"])
    )


def test_finish_applies_the_approved_edits_keeping_the_header(
    ctx, clones, tmp_path
):
    implemented(ctx, clones)
    reviewed(ctx)
    update = {"summary": "x", "repo_map_changes": [OWNS_X]}
    stage = knowledge(FakeRunner(answer("update", update)), clones, tmp_path)
    stage.run(ctx)

    stage.finish(ctx)

    text = (tmp_path / "repo-map.yaml").read_text()
    assert text.startswith("# How to fill this in\n\nservices:\n  orders:\n")
    assert clones.services["orders"]["owns"] == ["orders", "x"]
    assert config.REPO_MAP.validate(yaml.safe_load(text)) == []


def test_finish_without_edits_leaves_the_repo_map_alone(ctx, clones, tmp_path):
    implemented(ctx, clones)
    reviewed(ctx)
    update = {"summary": "x", "repo_map_changes": []}
    stage = knowledge(FakeRunner(answer("update", update)), clones, tmp_path)
    stage.run(ctx)

    stage.finish(ctx)

    assert (tmp_path / "repo-map.yaml").read_text().endswith("services: {}\n")


def test_knowledge_update_drafts_against_its_update_contract(
    ctx, clones, tmp_path
):
    implemented(ctx, clones)
    reviewed(ctx)
    update = {"summary": "Nothing to document", "repo_map_changes": []}
    runner = FakeRunner(answer("update", update))

    knowledge(runner, clones, tmp_path).run(ctx)

    properties = runner.calls[0]["schema"]["properties"]
    assert properties["update"] == knowledge_update.CONTRACT.schema


@pytest.mark.parametrize("value", [["orders", "x"], "Orders"])
def test_update_contract_accepts_any_value(value):
    change = {"service": "orders", "field": "owns", "value": value}

    assert (
        knowledge_update.CONTRACT.validate(
            {"summary": "s", "repo_map_changes": [change]}
        )
        == []
    )


def test_knowledge_update_commits_the_feature_document(ctx, clones, tmp_path):
    implemented(ctx, clones)
    reviewed(ctx)
    update = {"summary": "Nothing to document", "repo_map_changes": []}
    runner = FakeRunner(answer("update", update))

    result = knowledge(runner, clones, tmp_path).run(ctx)

    assert result.success
    document = clones.path("orders") / "docs" / "features" / "issue-1.md"
    assert document.read_text() == knowledge(
        FakeRunner(), clones, tmp_path
    ).feature(ctx)
    assert "+# Change plan" in result.artifacts[0].read_text()
    assert git(clones.path("orders"), "status", "--porcelain") == ""


def with_unchanged_billing(ctx, clones):
    clones.services["billing"] = clones.services["orders"]
    design = json.loads((ctx.scratch_dir / "design.json").read_text())
    design["services"] = ["orders", "billing"]
    (ctx.scratch_dir / "design.json").write_text(json.dumps(design))
    implemented(ctx, clones)
    reviewed(ctx)


def test_knowledge_update_may_edit_only_the_changed_services(
    ctx, clones, tmp_path
):
    with_unchanged_billing(ctx, clones)
    update = {"summary": "Documented x", "repo_map_changes": []}
    runner = FakeRunner(answer("update", update))

    knowledge(runner, clones, tmp_path).run(ctx)

    assert runner.calls[0]["edit"].folders == (clones.path("orders"),)


def test_knowledge_update_leaves_a_service_the_ticket_did_not_change(
    ctx, clones, tmp_path
):
    with_unchanged_billing(ctx, clones)
    base = clones.head("billing")
    update = {"summary": "Documented x", "repo_map_changes": []}

    knowledge(FakeRunner(answer("update", update)), clones, tmp_path).run(ctx)

    assert (clones.path("orders") / "docs" / "features" / "issue-1.md").exists()
    assert not (clones.path("billing") / "docs" / "features").exists()
    assert clones.head("billing") == base


def test_knowledge_update_rerun_does_not_count_its_own_commit_as_a_change(
    ctx, clones, tmp_path
):
    with_unchanged_billing(ctx, clones)
    update = {"summary": "Documented x", "repo_map_changes": []}
    stage = knowledge(
        FakeRunner(
            answer("update", update),
            edits={"billing/docs/decisions/x.md": "Why x is 2\n"},
        ),
        clones,
        tmp_path,
    )
    stage.run(ctx)
    (ctx.scratch_dir / "knowledge-update.md").unlink()  # the human rejected

    stage.runner = FakeRunner(answer("update", update))
    stage.run(ctx)

    assert not (clones.path("billing") / "docs" / "features").exists()


def test_knowledge_update_rerun_still_shows_the_earlier_edits(
    ctx, clones, tmp_path
):
    implemented(ctx, clones)
    reviewed(ctx)
    update = {"summary": "Documented x", "repo_map_changes": []}
    first = FakeRunner(
        answer("update", update),
        edits={"orders/docs/decisions/x.md": "Why x is 2\n"},
    )
    stage = knowledge(first, clones, tmp_path)
    stage.run(ctx)
    (ctx.scratch_dir / "knowledge-update.md").unlink()  # the human rejected

    stage.runner = FakeRunner(answer("update", update))
    result = stage.run(ctx)

    assert "+Why x is 2" in result.artifacts[0].read_text()


@pytest.mark.parametrize(
    ("field", "value"),
    [("test_command", "x"), ("dev_commands", ["sh"])],
)
def test_repo_map_edit_to_an_existing_services_command_is_refused(
    ctx, clones, tmp_path, field, value
):
    implemented(ctx, clones)
    reviewed(ctx)
    command = {"service": "orders", "field": field, "value": value}
    runner = FakeRunner(
        answer("update", {"summary": "x", "repo_map_changes": [command]}),
        answer("update", {"summary": "x", "repo_map_changes": []}),
    )

    result = knowledge(runner, clones, tmp_path).run(ctx)

    assert result.success
    assert f"orders.{field} is the maintainer's" in (runner.calls[1]["prompt"])


def test_feature_document_holds_spec_design_plan_and_review(
    ctx, clones, tmp_path
):
    planned(ctx)
    reviewed(ctx)

    assert knowledge(FakeRunner(), clones, tmp_path).feature(ctx) == (
        "Pipeline ticket issue-1: Set x\n\n"
        "# Spec\n\n## Summary\nSet x to 2.\n"
        "# Design\n\n## Decision\nExtend\n"
        "# Change plan\n\n## Changes\nx becomes 2\n"
        "# Review\n\nNo issues found.\n"
    )


# Developer: suites, baseline and the plan


def test_orientation_records_the_baseline_once(ctx, clones):
    runner = FakeRunner(answer("plan", PLAN))

    orientation.OrientationStage(runner, clones).run(ctx)
    clones.services["orders"]["test_command"] = FAIL
    on_branch(clones).baseline(ctx, ["orders"])

    baseline = json.loads((ctx.scratch_dir / "baseline.json").read_text())
    assert baseline["orders"]["passed"]
    assert "## Baseline tests\n### orders: passed" in runner.calls[0]["prompt"]


def counting(path, exit_code=0):
    """A check command that adds an x to `path` each time it runs."""
    script = f"open(r'{path}', 'a').write('x'); raise SystemExit({exit_code})"
    return f'"{sys.executable}" -c "{script}"'


def test_a_check_that_passed_runs_again_only_once_files_change(
    ctx, clones, tmp_path
):
    clones.services["orders"]["test_command"] = counting(tmp_path / "runs")
    stage = on_branch(clones)
    stage.prepare(ctx)

    stage._run_suites(["orders"])
    stage._run_suites(["orders"])
    assert (tmp_path / "runs").read_text() == "x"

    (clones.path("orders") / "app.py").write_text("x = 3\n")
    assert stage._run_suites(["orders"])["orders"]["passed"]
    assert (tmp_path / "runs").read_text() == "xx"


def test_a_failing_check_always_runs_again(ctx, clones, tmp_path):
    clones.services["orders"]["test_command"] = counting(tmp_path / "runs", 1)
    stage = on_branch(clones)
    stage.prepare(ctx)

    stage._run_suites(["orders"])
    stage._run_suites(["orders"])

    assert (tmp_path / "runs").read_text() == "xx"


def test_code_missing_test_command_is_fatal(ctx, clones):
    del clones.services["orders"]["test_command"]

    result = code.CodeStage(FakeRunner(), clones).run(ctx)

    assert result.fatal
    assert "no test_command" in (result.error or "")


def test_code_reports_suites_and_files_outside_the_plan(ctx, clones):
    runner = FakeRunner(
        answer("result", {"summary": "x is 2; AC1: test_x"}),
        edits={"orders/app.py": "x = 2\n", "orders/test_x.py": "pass\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.success
    report = (ctx.scratch_dir / "code.md").read_text()
    assert "## Files outside the plan\n- orders/test_x.py\n\n" in report
    assert "### orders: passed" in report


def test_code_that_breaks_a_passing_suite_fails_with_its_output(ctx, clones):
    clones.services["orders"]["test_command"] = FAILS_ONCE_CHANGED
    on_branch(clones).baseline(ctx, list(on_branch(clones).prepare(ctx)))
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert not result.success
    assert not result.fatal
    assert "orders: FAILED" in (result.error or "")
    assert "2 failed" in (result.error or "")
    assert not (ctx.scratch_dir / "code.md").exists()


FAILS_ONCE_CHANGED = (
    f'"{sys.executable}" -c "import sys;'
    " changed = '2' in open('app.py').read();"
    " print('2 failed' if changed else ''); sys.exit(changed)\""
)
SILENT_FAIL = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
# Fails naming nothing once app.py changes, as a broken import would.
BROKEN_BY_CHANGE = (
    f'"{sys.executable}" -c'
    " \"import sys; sys.exit('2' in open('app.py').read())\""
)


def test_code_halts_when_a_check_cannot_run_on_the_base_either(ctx, clones):
    on_branch(clones).baseline(ctx, list(on_branch(clones).prepare(ctx)))
    clones.services["orders"]["test_command"] = SILENT_FAIL  # Docker stopped
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.fatal
    assert "cannot run" in (result.error or "")
    assert git(clones.path("orders"), "branch", "--show-current") == (
        "yasir/pur-1-a\n"
    )


def test_code_that_stops_a_check_running_is_still_blamed(ctx, clones):
    clones.services["orders"]["test_command"] = BROKEN_BY_CHANGE
    on_branch(clones).baseline(ctx, list(on_branch(clones).prepare(ctx)))
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert not result.fatal
    assert "orders: FAILED" in (result.error or "")


def test_code_is_not_blamed_for_a_suite_already_failing(ctx, clones):
    clones.services["orders"]["test_command"] = failing("FAIL pkg/a")
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert result.success
    assert "### orders: FAILED" in (ctx.scratch_dir / "code.md").read_text()


def failing(*lines):
    """A test command that prints `lines` and fails."""
    prints = "; ".join(f"print('{line}')" for line in lines)
    return f'"{sys.executable}" -c "import sys; {prints}; sys.exit(1)"'


def test_failures_names_each_failure_without_timings():
    output = (
        "ok  \tpkg/ok\t1.2s\n--- FAIL: TestX (0.01s)\nFAIL\tpkg/a\t4.886s\n"
        "FAILED tests/t.py::test_y\n# pkg/b\nplain log line\n"
    )

    assert checkouts.failures(output) == [
        "# pkg/b",
        "--- FAIL: TestX",
        "FAIL pkg/a",
        "FAILED tests/t.py::test_y",
    ]


def test_code_fails_on_a_new_failure_in_a_suite_already_failing(ctx, clones):
    clones.services["orders"]["test_command"] = failing("FAIL pkg/a 0.1s")
    on_branch(clones).baseline(ctx, list(on_branch(clones).prepare(ctx)))
    clones.services["orders"]["test_command"] = failing(
        "FAIL pkg/a 0.3s", "FAIL pkg/b [build failed]"
    )
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert not result.success
    assert "FAIL pkg/b [build failed]" in (result.error or "")


def test_code_is_not_blamed_for_the_same_failures(ctx, clones):
    clones.services["orders"]["test_command"] = failing("FAIL pkg/a 0.1s")
    on_branch(clones).baseline(ctx, list(on_branch(clones).prepare(ctx)))
    clones.services["orders"]["test_command"] = failing("FAIL pkg/a 0.4s")
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    assert code.CodeStage(runner, clones).run(ctx).success


def test_failures_ignore_pytest_messages_and_log_lines():
    output = (
        "FAILED tests/t.py::test_y - AssertionError: /tmp/pytest-17/x\n"
        "ERROR:root:connection refused port=53211\n"
    )

    assert checkouts.failures(output) == ["FAILED tests/t.py::test_y"]


def test_lint_failures_ignore_line_numbers_but_count_each_violation():
    output = "app.py:1:5: E501 too long\napp.py:9: E501 too long\nFound 2\n"

    assert checkouts.failures(output, lint=True) == [
        "app.py: E501 too long",
        "app.py: E501 too long",
    ]


def test_a_new_lint_error_regresses_a_linter_already_failing():
    old = {"passed": False, "output": "", "failures": ["app.py: E501"]}
    new = {"passed": False, "output": "", "failures": ["app.py: E501"] * 2}

    assert checkouts.regressions({"orders lint": new}, {"orders lint": old})


def test_baseline_runs_a_service_added_after_the_first_run(ctx, clones):
    (ctx.scratch_dir / "baseline.json").write_text(
        json.dumps({"billing": {"passed": True, "output": "", "failures": []}})
    )

    runs = on_branch(clones).baseline(ctx, list(on_branch(clones).prepare(ctx)))

    assert set(runs) == {"billing", "orders"}
    saved = json.loads((ctx.scratch_dir / "baseline.json").read_text())
    assert set(saved) == {"billing", "orders"}


CANNOT_RUN = {"passed": False, "output": "exit 1\ndocker down", "failures": []}


def test_regressions_blames_a_failing_check_that_names_no_failure():
    runs = {"orders": CANNOT_RUN}

    assert checkouts.regressions(runs, {"orders": CANNOT_RUN}) == runs


def test_baseline_halts_when_a_check_cannot_run_and_records_nothing(
    ctx, clones
):
    clones.services["orders"]["test_command"] = FAIL
    stage = on_branch(clones)

    with pytest.raises(ValueError, match="orders failed naming no failure"):
        stage.baseline(ctx, list(stage.prepare(ctx)))
    assert not (ctx.scratch_dir / "baseline.json").exists()


def test_baseline_keeps_a_check_that_fails_with_named_failures(ctx, clones):
    clones.services["orders"]["test_command"] = failing("FAIL pkg/a")
    stage = on_branch(clones)

    runs = stage.baseline(ctx, list(stage.prepare(ctx)))

    assert runs["orders"]["failures"] == ["FAIL pkg/a"]
    assert (ctx.scratch_dir / "baseline.json").exists()


def test_code_halts_when_a_suite_cannot_run(ctx, clones):
    clones.services["orders"]["test_command"] = FAIL

    result = code.CodeStage(FakeRunner(), clones).run(ctx)

    assert result.fatal
    assert "orders failed naming no failure" in (result.error or "")


def test_code_that_breaks_the_linter_fails(ctx, clones):
    clones.services["orders"]["lint_command"] = PASS
    on_branch(clones).baseline(ctx, list(on_branch(clones).prepare(ctx)))
    clones.services["orders"]["lint_command"] = failing("app.py:1: E501")
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    result = code.CodeStage(runner, clones).run(ctx)

    assert not result.success
    assert "orders lint: FAILED" in (result.error or "")
    assert "E501" in (result.error or "")


def test_code_prompt_carries_service_docs_and_baseline(ctx, clones, tmp_path):
    origin = tmp_path / "origin"
    (origin / "CLAUDE.md").write_text("Orders conventions")
    (origin / "docs" / "features").mkdir(parents=True)
    (origin / "docs" / "features" / "t-0.md").write_text("Touched app.py")
    (origin / "docs" / "features" / "t-9.md").write_text("Unrelated")
    git(origin, "add", "--all")
    git(origin, "commit", "--message", "docs")
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )

    code.CodeStage(runner, clones).run(ctx)

    prompt = runner.calls[0]["prompt"]
    assert "#### CLAUDE.md\nOrders conventions" in prompt
    assert "docs/features/t-0.md\nTouched app.py" in prompt
    assert "t-9.md" not in prompt
    assert "## Baseline tests\n### orders: passed" in prompt


class FakeFinder:
    def find(self, clones, services, query):
        self.query = query
        return "HITS"


def test_orientation_prompt_carries_the_search_results(ctx, clones):
    runner = FakeRunner(answer("plan", PLAN))
    finder = FakeFinder()

    orientation.OrientationStage(runner, clones, finder).run(ctx)

    prompt = runner.calls[0]["prompt"]
    assert "## Code that may be relevant" in prompt
    assert "HITS" in prompt
    assert "Set x to 2." in finder.query


def test_orientation_without_a_finder_has_no_search_section(ctx, clones):
    runner = FakeRunner(answer("plan", PLAN))

    orientation.OrientationStage(runner, clones).run(ctx)

    assert "Code that may be relevant" not in runner.calls[0]["prompt"]


def test_code_prompt_carries_the_search_results(ctx, clones):
    (ctx.scratch_dir / "change-plan.md").write_text("Plan: x becomes 2")
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )
    finder = FakeFinder()

    code.CodeStage(runner, clones, None, finder).run(ctx)

    prompt = runner.calls[0]["prompt"]
    assert "## Code that may be relevant" in prompt
    assert "HITS" in prompt
    assert "Plan: x becomes 2" in finder.query


def test_feature_document_of_a_bug_holds_its_root_cause(ctx, clones, tmp_path):
    for name in ("change-plan.md", "review.md"):
        (ctx.scratch_dir / name).write_text(name)
    (ctx.scratch_dir / "rca.md").write_text("## Root cause\nx is 1")

    text = knowledge(FakeRunner(), clones, tmp_path).feature(ctx)

    assert "# Design\n\n## Decision\nExtend\n# Root cause\n\n## Root" in text


@pytest.mark.parametrize(
    ("output", "lint", "expected"),
    [
        (
            "src/a.ts(10,5): error TS2322: bad type\nFound 1 error.",
            False,
            ["src/a.ts: error TS2322: bad type"],
        ),
        (
            "npm ERR! code ELIFECYCLE\nbuild failed",
            False,
            ["npm ERR! code ELIFECYCLE"],
        ),
        (
            "Would reformat: app/x.py\n1 file would be reformatted",
            True,
            ["Would reformat: app/x.py"],
        ),
    ],
)
def test_failures_read_tsc_npm_and_ruff_format(output, lint, expected):
    assert checkouts.failures(output, lint=lint) == expected


def test_code_prompt_lists_the_exact_commands_it_may_run(ctx, clones):
    runner = FakeRunner(
        answer("result", {"summary": "x is 2"}),
        edits={"orders/app.py": "x = 2\n"},
    )
    runner.service_commands = {"orders": [PASS]}

    code.CodeStage(runner, clones).run(ctx)

    prompt = runner.calls[0]["prompt"]
    assert "## Commands you may run" in prompt
    assert f"- orders: {PASS}" in prompt
