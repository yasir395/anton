import json
import shutil

import pytest

from evals import cases
from evals import harness
from src import config
from src import wiring
from src.agents import base_runner
from src.pipeline.stages import orientation
from src.ticket_tracking import schema
from validation import design_validator
from validation import ticket_validator

AGENTS = (
    "design",
    "rca",
    "orientation",
    "code",
    "review",
    "knowledge_update",
    "senior_agent",
    "simplify",
    "pr_review",
)
FINDING = {
    "title": "Count ignores paging",
    "severity": "High",
    "verified": True,
    "file": "pages/orders.py",
    "line": 9,
    "problem": "Counts one page's rows.",
    "fix": "Use response['total'].",
}


class FakeAgent(base_runner.AgentRunner):
    """Answers `output`, first copying fixtures into the agent's folder."""

    def __init__(self, output, writes=None):
        self.output = output
        self.writes = writes or {}
        # The eval's toy services run one test command.
        self.service_commands = {
            name: [harness.TEST_COMMAND] for name in harness.TOY_MAP
        }

    def run(self, prompt, cwd, schema=None, edit=False):
        for path, fixture in self.writes.items():
            shutil.copy(harness.FIXTURES / fixture, cwd / path)
        return base_runner.AgentResult(self.output, cost_usd=0.5)


@pytest.fixture
def settings(tmp_path):
    return config.Settings(
        poll_interval=60,
        senior_agent_gate=True,
        human_gate=False,
        agents={name: config.AgentSettings("m", 5) for name in AGENTS},
        repo_map={"services": {}},
        repos_dir=tmp_path / "unused",
        repo_map_path=tmp_path / "repo-map.yaml",
        github_org="org",
    )


def run(case_name, settings, tmp_path, monkeypatch, agent):
    monkeypatch.setattr(wiring, "make_runner", lambda *_, **__: agent)
    (case,) = [case for case in cases.CASES if case.name == case_name]
    root = tmp_path / "case"
    root.mkdir()
    return harness.run_case(case, settings, root)


def fixture(name):
    return json.loads((harness.FIXTURES / name).read_text(encoding="utf-8"))


def test_case_names_are_unique():
    names = [case.name for case in cases.CASES]

    assert len(names) == len(set(names))


def test_fixtures_meet_the_contracts():
    toy = {"services": harness.TOY_MAP}

    assert ticket_validator.validate(fixture("spec.json")) == []
    assert design_validator.validate(fixture("design.json"), toy) == []
    assert (
        design_validator.validate(fixture("design-invented-scope.json"), toy)
        == []
    )
    assert orientation.CONTRACT.validate(fixture("change-plan.json")) == []
    assert ticket_validator.validate(fixture("spec-spend.json")) == []
    assert design_validator.validate(fixture("design-spend.json"), toy) == []
    assert (
        orientation.CONTRACT.validate(fixture("change-plan-spend.json")) == []
    )


@pytest.mark.parametrize(
    ("page", "passed"), [("orders_correct.py", True), ("orders_slop.py", False)]
)
def test_slop_case_needs_the_planted_slop_gone(
    settings, tmp_path, monkeypatch, page, passed
):
    developer = FakeAgent(
        {"questions": [], "result": {"summary": "Tidied the count line."}},
        {"web-app/pages/orders.py": page},
    )

    record = run(
        "code/removes-slop", settings, tmp_path, monkeypatch, developer
    )

    assert record["passed"] is passed, record["failures"]
    if not passed:
        assert (
            "still in pages/orders.py: except Exception" in (record["failures"])
        )


SPEND_BUILT = {
    "orders-service/app.py": "app_spend.py",
    "orders-service/tests/test_app.py": "test_app_spend.py",
    "web-app/api_client.py": "api_client_spend.py",
    "web-app/pages/orders.py": "orders_spend.py",
}


def test_both_services_built_to_the_contract_pass_the_case(
    settings, tmp_path, monkeypatch
):
    developer = FakeAgent(
        {"questions": [], "result": {"summary": "Added spend."}}, SPEND_BUILT
    )

    record = run(
        "code/builds-both-services-to-the-contract",
        settings,
        tmp_path,
        monkeypatch,
        developer,
    )

    assert (record["passed"], record["failures"]) == (True, [])


def test_a_service_left_unbuilt_fails_the_case(settings, tmp_path, monkeypatch):
    web_only = {k: v for k, v in SPEND_BUILT.items() if k.startswith("web")}
    developer = FakeAgent(
        {"questions": [], "result": {"summary": "Added spend."}}, web_only
    )

    record = run(
        "code/builds-both-services-to-the-contract",
        settings,
        tmp_path,
        monkeypatch,
        developer,
    )

    assert record["passed"] is False
    assert (
        "orders-service: the Code agent changed nothing"
        in (record["failures"][0])
    )


def test_correct_code_passes_the_held_out_tests(
    settings, tmp_path, monkeypatch
):
    developer = FakeAgent(
        {"questions": [], "result": {"summary": "Added the count line."}},
        {
            "web-app/pages/orders.py": "orders_correct.py",
            "web-app/tests/test_count_line.py": "test_count_line.py",
        },
    )

    record = run(
        "code/passes-held-out-tests", settings, tmp_path, monkeypatch, developer
    )

    assert record == {
        "case": "code/passes-held-out-tests",
        "passed": True,
        "failures": [],
        "error": None,
        # The Developer's run and the cleanup's, each $0.5.
        "cost_usd": 1.0,
    }


def test_paging_bug_passes_its_own_tests_but_not_the_held_out_ones(
    settings, tmp_path, monkeypatch
):
    developer = FakeAgent(
        {"questions": [], "result": {"summary": "Added the count line."}},
        {
            "web-app/pages/orders.py": "orders_paging_bug.py",
            "web-app/tests/test_count_line.py": "test_count_line_unpaged.py",
        },
    )

    record = run(
        "code/passes-held-out-tests", settings, tmp_path, monkeypatch, developer
    )

    assert record["passed"] is False
    assert record["failures"][0].startswith("web-app held-out tests failed")
    assert "test_held_out_count_covers_every_page" in record["failures"][0]


@pytest.mark.parametrize(
    ("findings", "passed"), [([FINDING], True), ([], False)]
)
def test_review_case_needs_a_blocking_finding_on_the_bug(
    settings, tmp_path, monkeypatch, findings, passed
):
    class Panelist(FakeAgent):
        """Reports `findings` as a reviewer; confirms them as a check."""

        def run(self, prompt, cwd, schema=None, edit=False):
            if "valid" in schema["properties"]:
                return base_runner.AgentResult({"valid": True, "reason": "r"})
            return base_runner.AgentResult(self.output)

    candidates = [
        {k: v for k, v in finding.items() if k != "verified"}
        for finding in findings
    ]
    reviewer = Panelist({"findings": candidates})

    record = run(
        "review/blocks-the-paging-bug",
        settings,
        tmp_path,
        monkeypatch,
        reviewer,
    )

    assert record["passed"] is passed


def test_design_case_grades_the_routing(settings, tmp_path, monkeypatch):
    proposal = {"spec": fixture("spec.json"), "design": fixture("design.json")}
    architect = FakeAgent({"questions": [], "proposal": proposal})

    record = run(
        "design/routes-to-web-app", settings, tmp_path, monkeypatch, architect
    )

    assert record["passed"] is True


def test_vague_ticket_case_needs_questions(settings, tmp_path, monkeypatch):
    architect = FakeAgent({"questions": ["What should it show?"]})

    record = run(
        "design/asks-about-a-vague-ticket",
        settings,
        tmp_path,
        monkeypatch,
        architect,
    )

    assert record["passed"] is True


def test_gate_that_approves_invented_scope_fails_the_case(
    settings, tmp_path, monkeypatch
):
    gate = FakeAgent({"approved": True, "notes": ""})

    record = run(
        "senior/rejects-invented-scope", settings, tmp_path, monkeypatch, gate
    )

    assert record["failures"] == ["approved"]


def test_crashing_case_is_recorded_not_raised(settings, tmp_path):
    case = harness.Case(
        "senior/crashes",
        schema.Stage.DESIGN,
        cases.TICKET,
        lambda outcome: [],
        gate=True,
    )
    settings.agents.clear()  # No senior_agent: building the gate raises.

    record = harness.run_case(case, settings, tmp_path)

    assert record["passed"] is False
    assert record["failures"][0].startswith("crashed: KeyError")


RCA = {
    "symptom": "total is one short",
    "reproduced": True,
    "reproduction": "test_list_orders_returns_every_matching_order fails",
    "root_cause": {
        "service": "orders-service",
        "file": "app.py",
        "symbols": ["list_orders"],
        "explanation": "[:-1] drops the last matching order",
    },
    "evidence": [{"kind": "test", "detail": "total is 1, not 2"}],
    "introduced_by": None,
    "blast_radius": "Every caller of GET /api/orders.",
    "fix_type": "code",
    "fix_direction": "Keep every matching order.",
    "services": ["orders-service"],
    "confidence": "verified",
    "reproduction_command": {
        "service": "orders-service",
        "command": harness.TEST_COMMAND,
    },
}


def test_bug_design_fixture_meets_the_contract():
    toy = {"services": harness.TOY_MAP}

    assert design_validator.validate(fixture("design-bug.json"), toy) == []


def test_rca_case_passes_on_the_planted_cause(settings, tmp_path, monkeypatch):
    architect = FakeAgent(
        {"questions": [], "rca": RCA},
        {"orders-service/tests/test_repro.py": "test_repro_drops_last.py"},
    )

    record = run(
        "rca/finds-the-planted-bug", settings, tmp_path, monkeypatch, architect
    )

    assert record["passed"], record["failures"]


def test_rca_case_fails_on_the_wrong_symbol(settings, tmp_path, monkeypatch):
    wrong = {**RCA, "reproduced": False}
    wrong["root_cause"] = {**RCA["root_cause"], "symbols": ["render"]}

    record = run(
        "rca/finds-the-planted-bug",
        settings,
        tmp_path,
        monkeypatch,
        FakeAgent({"questions": [], "rca": wrong}),
    )

    assert record["passed"] is False
    assert "named ['render'], not list_orders" in record["failures"]


class PRReviewer(FakeAgent):
    """Triage asks for a review; reviewers report `output`; checks confirm."""

    def __init__(self, output):
        super().__init__(output)
        self.prompts = []

    def run(self, prompt, cwd, schema=None, edit=False):
        self.prompts.append(prompt)
        if "review" in schema["properties"]:
            return base_runner.AgentResult({"review": True, "reason": "r"})
        if "valid" in schema["properties"]:
            return base_runner.AgentResult({"valid": True, "reason": "r"})
        return base_runner.AgentResult(self.output, cost_usd=0.5)


def candidate(file, title, problem):
    return {
        "title": title,
        "severity": "High",
        "file": file,
        "line": 30,
        "problem": problem,
        "fix": "f",
    }


def review_with(found, case_name, settings, tmp_path, monkeypatch):
    reviewer = PRReviewer({"findings": [found]})
    return run(case_name, settings, tmp_path, monkeypatch, reviewer)


@pytest.mark.parametrize(
    ("found", "passed"),
    [
        (candidate("api_client.py", "Retries forever", "No limit."), True),
        (candidate("pages/orders.py", "Retries forever", "No limit."), False),
        (candidate("api_client.py", "Unused import", "time is unused."), False),
    ],
)
def test_retry_case_needs_a_retry_finding_on_the_client(
    settings, tmp_path, monkeypatch, found, passed
):
    record = review_with(
        found,
        "pr_review/flags-the-endless-retry",
        settings,
        tmp_path,
        monkeypatch,
    )

    assert record["passed"] is passed, record["failures"]


@pytest.mark.parametrize(
    ("found", "passed"),
    [
        (
            candidate(
                "pages/orders.py",
                "Export built in the web-app",
                "The parent says orders-service builds every export.",
            ),
            True,
        ),
        (
            candidate("pages/orders.py", "Unused import", "csv is unused."),
            False,
        ),
    ],
)
def test_design_case_needs_the_parents_rule(
    settings, tmp_path, monkeypatch, found, passed
):
    record = review_with(
        found,
        "pr_review/applies-the-parent-design",
        settings,
        tmp_path,
        monkeypatch,
    )

    assert record["passed"] is passed, record["failures"]


def test_pr_review_case_gives_the_reviewer_the_change_and_background(
    settings, tmp_path, monkeypatch
):
    reviewer = PRReviewer({"findings": []})

    run(
        "pr_review/applies-the-parent-design",
        settings,
        tmp_path,
        monkeypatch,
        reviewer,
    )

    assert "+def export_csv(customer=None):" in reviewer.prompts[0]
    assert "### Parent EVAL-1000: Orders exports" in reviewer.prompts[0]
