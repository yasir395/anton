import json
import subprocess

import pytest

from src import repos
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import design
from src.pipeline.stages import spec
from src.ticket_tracking import schema
from validation import design_validator
from validation import ticket_validator

SPEC = {
    "summary": "Show how many orders there are.",
    "acceptance_criteria": ["The page shows 'Showing N orders'"],
    "in_scope": ["Orders page count"],
    "out_of_scope": [],
    "technical_notes": "",
}
REPRODUCTION = {
    "steps": ["Open orders"],
    "expected": "A count",
    "actual": "No count",
}
DESIGN = {
    "decision": "extend",
    "services": ["orders-service", "web-app"],
    "rationale": "Orders already owns order data.",
    "approach": "Return total from GET /api/orders; show it on the page.",
    "interfaces": ["GET /api/orders returns total"],
    "data_changes": [],
    "alternatives": [
        {"option": "Count on the page", "rejected_because": "Paged list."}
    ],
    "risks": ["Old clients ignore total"],
    "self_review": "Checked paging; the API total is right.",
}
NEW_SERVICE = {
    **DESIGN,
    "decision": "new_service",
    "services": ["reports-service"],
    "new_service": {"name": "reports-service", "justification": "Own store."},
}


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def origin(tmp_path, name, files):
    path = tmp_path / "origins" / name
    path.mkdir(parents=True)
    git(path, "init", "--initial-branch", "main")
    for file, text in files.items():
        (path / file).parent.mkdir(parents=True, exist_ok=True)
        (path / file).write_text(text)
    git(path, "add", "--all")
    git(path, "commit", "--message", "init")
    return path


@pytest.fixture
def clones(tmp_path):
    orders = origin(
        tmp_path,
        "orders",
        {
            "CLAUDE.md": "Orders conventions",
            "docs/features/t-1.md": "Pipeline ticket t-1: Order export\n",
        },
    )
    web = origin(tmp_path, "web", {"AGENTS.md": "Web conventions"})
    repo_map = {
        "services": {
            "orders-service": {
                "repo": str(orders),
                "responsibility": "Orders",
                "owns": ["orders"],
            },
            "web-app": {
                "repo": str(web),
                "responsibility": "UI",
                "owns": ["pages"],
            },
        }
    }
    return repos.Repos(tmp_path / "repos", repo_map)


class FakeRunner(base_runner.AgentRunner):
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.prompts = []
        self.schemas = []

    def run(self, prompt, cwd, schema=None, edit=False):
        self.prompts.append(prompt)
        self.schemas.append(schema)
        output = self.outputs.pop(0)
        if isinstance(output, base_runner.AgentResult):
            return output
        return base_runner.AgentResult(
            output, tokens_in=10, cost_usd=0.5, duration_ms=100
        )


def answer(spec_=SPEC, design_=DESIGN, questions=()):
    output = {"questions": list(questions)}
    if not questions:
        output["proposal"] = {"spec": spec_, "design": design_}
    return output


def run(
    tmp_path,
    clones,
    *outputs,
    ticket_type=schema.TicketType.FEATURE,
    comments=(),
):
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    ticket = schema.Ticket(
        "issue-1",
        "Order count",
        "Show N orders on the page.",
        schema.TicketStatus.IN_PROGRESS,
        ticket_type,
    )
    ctx = base_stage.TicketContext(ticket, scratch, list(comments))
    runner = FakeRunner(*outputs)
    return design.DesignStage(runner, clones).run(ctx), runner, scratch


def test_spec_and_design_are_written_as_json_and_markdown(tmp_path, clones):
    result, _, scratch = run(tmp_path, clones, answer())

    assert result.success
    assert result.artifacts == [scratch / "spec.md", scratch / "design.md"]
    assert json.loads((scratch / "spec.json").read_text()) == SPEC
    assert json.loads((scratch / "design.json").read_text()) == DESIGN
    assert (scratch / "spec.md").read_text() == spec.render(SPEC)
    assert (scratch / "design.md").read_text() == design.render(DESIGN)
    assert result.cost_usd == 0.5


def test_design_drafts_against_the_spec_and_design_contracts(tmp_path, clones):
    _, runner, _ = run(tmp_path, clones, answer())

    proposal = runner.schemas[0]["properties"]["proposal"]
    assert proposal["required"] == ["spec", "design"]
    assert proposal["properties"] == {
        "spec": ticket_validator.SCHEMA,
        "design": design_validator.SCHEMA,
    }


def test_existing_design_is_reused_without_running_the_agent(tmp_path, clones):
    run(tmp_path, clones, answer())

    result, runner, _ = run(tmp_path, clones)

    assert result.success
    assert runner.prompts == []


def test_missing_type_label_is_asked_without_running_the_agent(
    tmp_path, clones
):
    result, runner, _ = run(tmp_path, clones, ticket_type=None)

    assert result.questions == [spec.TYPE_QUESTION]
    assert runner.prompts == []


def test_agent_questions_are_returned_and_nothing_is_written(tmp_path, clones):
    result, _, scratch = run(
        tmp_path, clones, answer(questions=["Which page?"])
    )

    assert result.questions == ["Which page?"]
    assert not (scratch / "spec.json").exists()


def test_invalid_spec_or_design_gets_one_repair_run(tmp_path, clones):
    broken = {**SPEC, "in_scope": []}
    unknown = {**DESIGN, "services": ["billing"]}

    result, runner, _ = run(tmp_path, clones, answer(broken, unknown), answer())

    assert result.success
    assert "spec.in_scope: [] should be non-empty" in runner.prompts[1]
    assert (
        "design.services: 'billing' is not in repo-map.yaml"
        in (runner.prompts[1])
    )


def test_bug_without_reproduction_is_asked(tmp_path, clones):
    result, _, scratch = run(
        tmp_path, clones, answer(), ticket_type=schema.TicketType.BUG
    )

    assert result.questions == [spec.REPRODUCTION_QUESTION]
    assert not (scratch / "design.md").exists()


def test_bug_with_reproduction_is_designed(tmp_path, clones):
    bug_spec = {**SPEC, "reproduction": REPRODUCTION}

    result, _, _ = run(
        tmp_path,
        clones,
        answer(bug_spec),
        ticket_type=schema.TicketType.BUG,
    )

    assert result.success


def test_prompt_carries_ticket_thread_repo_map_and_earlier_tickets(
    tmp_path, clones
):
    notes = schema.Comment("Use the existing total field", by_pipeline=True)

    _, runner, _ = run(tmp_path, clones, answer(), comments=[notes])

    prompt = runner.prompts[0]
    assert "Show N orders on the page." in prompt
    assert "[pipeline] Use the existing total field" in prompt
    assert "orders-service:" in prompt
    assert "independent deployment" in prompt
    assert "challenge your draft" in prompt
    assert "- Pipeline ticket t-1: Order export" in prompt


def test_service_docs_are_files_to_read_not_prompt_text(tmp_path, clones):
    _, runner, _ = run(tmp_path, clones, answer())

    docs = tmp_path / "scratch" / design.DOCS_DIR
    assert (docs / "orders-service" / "CLAUDE.md").read_text() == (
        "Orders conventions"
    )
    assert (docs / "web-app" / "AGENTS.md").read_text() == "Web conventions"
    assert "Orders conventions" not in runner.prompts[0]
    assert "service-docs/<service>/" in runner.prompts[0]


def test_unreachable_service_repo_is_fatal(tmp_path, clones):
    clones.services["web-app"]["repo"] = str(tmp_path / "missing")

    result, runner, _ = run(tmp_path, clones)

    assert result.fatal
    assert "git clone" in (result.error or "")
    assert runner.prompts == []


def test_new_service_design_needs_a_human_even_when_reused(tmp_path, clones):
    result, _, _ = run(tmp_path, clones, answer(design_=NEW_SERVICE))
    reused, _, _ = run(tmp_path, clones)

    assert result.needs_human
    assert reused.needs_human


def test_extending_does_not_need_a_human(tmp_path, clones):
    result, _, _ = run(tmp_path, clones, answer())

    assert not result.needs_human


def test_render_lays_out_the_decision():
    assert design.render(DESIGN) == (
        "## Decision\nExtend existing services\n\n"
        "## Services\n- orders-service\n- web-app\n\n"
        "## Rationale\nOrders already owns order data.\n\n"
        "## Approach\n"
        "Return total from GET /api/orders; show it on the page.\n\n"
        "## Interfaces\n- GET /api/orders returns total\n\n"
        "## Data changes\nNone\n\n"
        "## Alternatives considered\n- Count on the page: Paged list.\n\n"
        "## Risks\n- Old clients ignore total\n\n"
        "## Self-review\nChecked paging; the API total is right.\n"
    )


def test_render_adds_the_new_service_justification():
    text = design.render(NEW_SERVICE)

    assert text.startswith("## Decision\nNew service\n")
    assert text.endswith("## New service: reports-service\nOwn store.\n")
