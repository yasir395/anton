import logging
import threading

from src import findings
from src import logs
from src.agents import base_runner

CANDIDATE = {
    "title": "Count ignores paging",
    "severity": "High",
    "file": "app.py",
    "line": 12,
    "problem": "Shows 50 on page 2.",
    "fix": "Use total.",
}


class PanelRunner(base_runner.AgentRunner):
    """Every reviewer reports `found`; a check confirms what `valid` names."""

    def __init__(
        self, found=(), valid=("Count ignores paging",), error=None, groups=None
    ):
        self.found = list(found)
        self.valid = valid
        self.error = error
        self.groups = groups
        self.calls = []
        self.lock = threading.Lock()

    def run(self, prompt, cwd, schema=None, edit=False):
        with self.lock:
            self.calls.append({"prompt": prompt, "schema": schema})
        if "groups" in schema["properties"]:
            return base_runner.AgentResult({"groups": self.groups}, tokens_in=1)
        if "valid" in schema["properties"]:
            valid = any(title in prompt for title in self.valid)
            return base_runner.AgentResult(
                {"valid": valid, "reason": "read it"}, tokens_in=1
            )
        if self.error:
            return base_runner.AgentResult(None, error=self.error, tokens_in=1)
        return base_runner.AgentResult({"findings": self.found}, tokens_in=1)

    def checks(self):
        return [c for c in self.calls if "valid" in c["schema"]["properties"]]


def review(runner, tmp_path, files=(), roles=None, reviewers=None):
    panel = findings.Panel(runner, roles)
    return panel.review(
        "## Diff\n+count = len(page)\n",
        list(files),
        tmp_path,
        *([reviewers] if reviewers else []),
    )


def test_each_reviewer_runs_once_with_its_focus(tmp_path):
    runner = PanelRunner()

    review(runner, tmp_path)

    prompts = [call["prompt"] for call in runner.calls]
    assert len(prompts) == len(findings.REVIEWERS)
    for reviewer in findings.REVIEWERS:
        assert any(reviewer.focus in prompt for prompt in prompts)
    assert all("+count = len(page)" in prompt for prompt in prompts)


def test_convention_reviewers_and_their_checks_run_on_their_role(tmp_path):
    main = PanelRunner()
    conventions = PanelRunner([CANDIDATE])

    review(main, tmp_path, roles={"conventions": conventions})

    assert len(conventions.calls) == 2 + 1  # two reviewers, one check
    assert len(conventions.checks()) == 1
    assert main.checks() == []


def test_confirmed_finding_is_kept_verified(tmp_path):
    result = review(PanelRunner([CANDIDATE]), tmp_path)

    assert result.output == {
        "findings": [{**CANDIDATE, "verified": True}],
        "recommendation": "Fix the Critical and High findings before merging.",
    }


def test_unconfirmed_finding_is_dropped(tmp_path):
    result = review(PanelRunner([CANDIDATE], valid=()), tmp_path)

    assert result.output == {
        "findings": [],
        "recommendation": "Nothing blocks merging.",
    }


def test_findings_on_one_line_are_checked_once_keeping_the_most_severe(
    tmp_path,
):
    nit = {**CANDIDATE, "title": "Rename count", "severity": "Low"}
    runner = PanelRunner([nit, CANDIDATE])

    result = review(runner, tmp_path)

    assert len(runner.checks()) == 1
    assert [f["title"] for f in result.output["findings"]] == [
        "Count ignores paging"
    ]


def test_usage_is_summed_over_every_agent(tmp_path):
    runner = PanelRunner([CANDIDATE])

    result = review(runner, tmp_path)

    assert result.tokens_in == len(findings.REVIEWERS) + 1


def test_a_failed_reviewer_fails_the_review_before_any_check(tmp_path):
    runner = PanelRunner([CANDIDATE], error="max turns")

    result = review(runner, tmp_path)

    assert result.error == "max turns"
    assert result.output is None
    assert runner.checks() == []


def test_findings_breaking_the_contract_fail_the_review(tmp_path):
    result = review(PanelRunner([{"title": "x"}]), tmp_path)

    assert "findings break the contract" in (result.error or "")


def test_reviewers_get_the_docs_over_each_changed_file_only(tmp_path):
    for folder in ("orders/api", "web"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "orders" / "CLAUDE.md").write_text("rules")
    (tmp_path / "orders" / "api" / "AGENTS.md").write_text("rules")
    (tmp_path / "web" / "CLAUDE.md").write_text("rules")
    runner = PanelRunner()

    review(
        runner,
        tmp_path,
        files=["orders/api/app.py"],
        reviewers=(findings.CONVENTIONS,),
    )

    prompt = runner.calls[0]["prompt"]
    assert (
        "## CLAUDE.md and AGENTS.md files\n"
        "- orders/api/AGENTS.md\n- orders/CLAUDE.md\n"
    ) in prompt
    assert "web/CLAUDE.md" not in prompt


def test_agents_log_with_the_bound_ticket(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(logs.ContextFilter())

    class Logging(PanelRunner):
        def run(self, prompt, cwd, schema=None, edit=False):
            logging.getLogger("agent").info("agent_started")
            return super().run(prompt, cwd, schema, edit)

    logs.bind(ticket_id="PUR-1")
    try:
        review(Logging(), tmp_path, reviewers=(findings.DIFF_BUGS,))
    finally:
        logs.clear()

    [record] = [r for r in caplog.records if r.name == "agent"]
    assert record.ticket_id == "PUR-1"


def test_each_checked_finding_logs_the_reviewer_who_found_it(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    review(PanelRunner([CANDIDATE]), tmp_path, reviewers=(findings.INTRODUCED,))

    [record] = [
        r for r in caplog.records if r.message == "review_finding_checked"
    ]
    assert record.reviewer == "introduced"


SAME_ELSEWHERE = {
    **CANDIDATE,
    "title": "Count is the page's length",
    "severity": "Medium",
    "line": 40,
}
OTHER = {**CANDIDATE, "title": "No test for zero orders", "line": 50}


def test_one_problem_named_on_two_lines_is_checked_once_as_the_most_severe(
    tmp_path,
):
    runner = PanelRunner(
        [SAME_ELSEWHERE, CANDIDATE],
        valid=("Count ignores paging", "Count is the page's length"),
        groups=[[0, 1]],
    )

    result = review(runner, tmp_path, reviewers=(findings.DIFF_BUGS,))

    assert len(runner.checks()) == 1
    assert [f["title"] for f in result.output["findings"]] == [
        "Count ignores paging"
    ]


def test_different_problems_are_each_checked(tmp_path):
    runner = PanelRunner(
        [CANDIDATE, OTHER],
        valid=("Count ignores paging", "No test for zero orders"),
        groups=[[0], [1]],
    )

    result = review(runner, tmp_path, reviewers=(findings.DIFF_BUGS,))

    assert len(result.output["findings"]) == 2  # noqa: PLR2004


def test_groups_that_leave_out_a_finding_fail_the_review(tmp_path):
    runner = PanelRunner([CANDIDATE, OTHER], groups=[[0]])

    result = review(runner, tmp_path, reviewers=(findings.DIFF_BUGS,))

    assert "do not hold each finding once" in result.error
    assert runner.checks() == []


def test_duplicates_are_grouped_on_their_own_role(tmp_path):
    main = PanelRunner([CANDIDATE, OTHER])
    dedupe = PanelRunner(groups=[[0], [1]])

    review(
        main,
        tmp_path,
        roles={"dedupe": dedupe},
        reviewers=(findings.DIFF_BUGS,),
    )

    assert len(dedupe.calls) == 1
    assert "1. {" in dedupe.calls[0]["prompt"]
