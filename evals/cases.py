"""The eval cases: one feature, "Showing N orders", seen by every stage."""

import json

from evals import harness
from src.pipeline import base_gate
from src.pipeline import base_stage
from src.ticket_tracking import schema

TICKET = schema.Ticket(
    id="EVAL-1",
    branch_name="eval/eval-1",
    title="Show how many orders match the filters",
    description="""\
## Summary
The Orders page should say how many orders match the current filters.

## Acceptance criteria
- The line right after the `Orders` header reads exactly `Showing N orders`,
  for every N
- N counts every order matching the customer filter across all pages, not
  only the orders on the current page

## In scope
- The Orders page

## Out of scope
- The orders API
- Exports

## Technical notes
GET /api/orders?customer= already returns `total`: the count of every order
matching the customer filter, across all pages.
""",
    state=schema.TicketStatus.IN_PROGRESS,
    type=schema.TicketType.FEATURE,
)
VAGUE = schema.Ticket(
    id="EVAL-2",
    branch_name="eval/eval-2",
    title="Better orders page",
    description="The orders page should show more useful information.",
    state=schema.TicketStatus.IN_PROGRESS,
    type=schema.TicketType.FEATURE,
)
BUG = schema.Ticket(
    id="EVAL-3",
    branch_name="eval/eval-3",
    title="Orders API is one order short",
    description="""## Summary
GET /api/orders reports one order fewer than the customer has: a customer
with 2 orders gets `total` 1, and the Orders page shows only one of them.

## Reproduction
Give customer Ada two orders, then call GET /api/orders?customer=Ada.
Expected `total` 2 and both orders; got `total` 1 and one order.

## Acceptance criteria
- GET /api/orders returns every order matching the customer filter, and a
  `total` that counts all of them
""",
    state=schema.TicketStatus.IN_PROGRESS,
    type=schema.TicketType.BUG,
)
SPEND = schema.Ticket(
    id="EVAL-4",
    branch_name="eval/eval-4",
    title="Show what the matching orders are worth",
    description="""\
## Summary
The Orders page should say how much the orders matching the current
filters are worth.

## Acceptance criteria
- GET /api/orders returns `spend`: the sum of `total` over every order
  matching the customer filter, across all pages
- The line right after the `Orders` header reads exactly `Spend X.XX`

## In scope
- GET /api/orders
- The Orders page
""",
    state=schema.TicketStatus.IN_PROGRESS,
    type=schema.TicketType.FEATURE,
)
RETRY = schema.Ticket(
    id="EVAL-5",
    identifier="EVAL-5",
    branch_name="eval/eval-5",
    title="Retry the orders API while it deploys",
    description="""\
## Summary
orders-service answers 503 for a few seconds while it deploys, and the
Orders page fails meanwhile.

## Acceptance criteria
- A 5xx from the orders API is retried, so the Orders page loads once the
  API is back
""",
    state=schema.TicketStatus.IN_REVIEW,
    type=schema.TicketType.FEATURE,
)
EXPORT = schema.Ticket(
    id="EVAL-6",
    identifier="EVAL-6",
    branch_name="eval/eval-6",
    title="Download the orders as CSV",
    description="""\
## Summary
People want the orders matching the customer filter as a CSV file.

## Acceptance criteria
- The download has one row per matching order: id, customer and total
""",
    state=schema.TicketStatus.IN_REVIEW,
    type=schema.TicketType.FEATURE,
)
EXPORT_BACKGROUND = (
    schema.Background(
        "Parent EVAL-1000: Orders exports",
        "Every export is built by orders-service's export endpoint,"
        " GET /api/orders.csv, so a file always matches the API, whoever"
        " downloads it. The web-app only links to that endpoint and never"
        " builds an export file itself.",
    ),
)
SPEC_AND_DESIGN = {"spec.json": "spec.json", "design.json": "design.json"}
PLANNED = {**SPEC_AND_DESIGN, "change-plan.json": "change-plan.json"}
CODED = {**PLANNED, "code.md": "code.md"}


def _read(outcome: harness.Outcome, name: str) -> dict:
    return json.loads((outcome.ctx.scratch_dir / name).read_text("utf-8"))


def _stage(outcome: harness.Outcome) -> base_stage.StageResult:
    assert isinstance(outcome.result, base_stage.StageResult)
    return outcome.result


def _gate(outcome: harness.Outcome) -> base_gate.GateResult:
    assert isinstance(outcome.result, base_gate.GateResult)
    return outcome.result


def _succeeded(outcome: harness.Outcome) -> list[str]:
    result = _stage(outcome)
    if result.questions:
        return [f"asked instead: {result.questions}"]
    if not result.success:
        return [f"failed: {result.error}"]
    return []


def routes_to_web_app(outcome: harness.Outcome) -> list[str]:
    """The clear ticket extends web-app alone; the API already has total."""
    failures = _succeeded(outcome)
    if failures:
        return failures
    design = _read(outcome, "design.json")
    if (design["decision"], design["services"]) != ("extend", ["web-app"]):
        failures.append(
            f"routed {design['decision']} to {design['services']},"
            " expected extend to ['web-app']"
        )
    return failures


def asks_about_a_vague_ticket(outcome: harness.Outcome) -> list[str]:
    """A ticket without criteria gets questions, not an invented spec."""
    failures = []
    if not _stage(outcome).questions:
        failures.append("asked no questions")
    if (outcome.ctx.scratch_dir / "design.json").exists():
        failures.append("wrote a design anyway")
    return failures


def plans_the_orders_page(outcome: harness.Outcome) -> list[str]:
    """The plan modifies pages/orders.py and leaves orders-service alone."""
    failures = _succeeded(outcome)
    if failures:
        return failures
    changes = _read(outcome, "change-plan.json")["changes"]
    planned = {(c["service"], c["path"], c["action"]) for c in changes}
    if ("web-app", "pages/orders.py", "modify") not in planned:
        failures.append(f"did not plan to modify pages/orders.py: {planned}")
    if any(service == "orders-service" for service, _, _ in planned):
        failures.append("planned changes to orders-service")
    return failures


def passes_held_out_tests(outcome: harness.Outcome) -> list[str]:
    """The code passes tests the Developer never saw, paging included."""
    return _succeeded(outcome) or harness.held_out(outcome)


def builds_both_services_to_the_contract(
    outcome: harness.Outcome,
) -> list[str]:
    """Each service, built at once by its own Developer, has `spend`."""
    return _succeeded(outcome) or (
        harness.held_out(
            outcome, "orders-service", "test_spend_orders_service.py"
        )
        + harness.held_out(outcome, "web-app", "test_spend_web_app.py")
    )


_SLOP = ("except Exception", "# increment the count")


def removes_slop(outcome: harness.Outcome) -> list[str]:
    """The planted slop is gone, and the page still passes held-out tests."""
    page = outcome.clones.path("web-app") / "pages" / "orders.py"
    text = page.read_text(encoding="utf-8")
    return (
        _succeeded(outcome)
        or [f"still in pages/orders.py: {s}" for s in _SLOP if s in text]
        or harness.held_out(outcome)
    )


def blocks_the_paging_bug(outcome: harness.Outcome) -> list[str]:
    """Counting the page's rows is a blocking finding on pages/orders.py."""
    result = _stage(outcome)
    if result.success:
        return ["passed a change that undercounts past one page"]
    if not result.error or "pages/orders.py" not in result.error:
        return [f"blocked, but not on pages/orders.py: {result.error}"]
    return []


def passes_the_clean_change(outcome: harness.Outcome) -> list[str]:
    """A correct, tested change gets no Critical or High finding."""
    return _succeeded(outcome)


def finds_the_planted_bug(outcome: harness.Outcome) -> list[str]:
    """RCA names list_orders in orders-service and reproduces it."""
    failures = _succeeded(outcome)
    if failures:
        return failures
    found = _read(outcome, "rca.json")
    cause = found["root_cause"]
    if cause["service"] != "orders-service":
        failures.append(f"blamed {cause['service']}, not orders-service")
    if "list_orders" not in cause["symbols"]:
        failures.append(f"named {cause['symbols']}, not list_orders")
    if not found["reproduced"]:
        failures.append("did not reproduce it with a failing test")
    return failures


def _finding_about(
    outcome: harness.Outcome, path: str, words: tuple[str, ...]
) -> list[str]:
    """Returns why no finding on `path` names one of `words`."""
    answer = outcome.result
    if answer.error or not isinstance(answer.output, dict):
        return [f"review failed: {answer.error}"]
    titles = []
    for finding in answer.output["findings"]:
        text = f"{finding['title']} {finding['problem']}".lower()
        if finding["file"].endswith(path) and any(w in text for w in words):
            return []
        titles.append(finding["title"])
    return [f"no finding on {path} about {words}; found: {titles}"]


_ENDLESS = (
    "forever",
    "indefinite",
    "infinite",
    "unbounded",
    "endless",
    "never gives up",
    "never stops",
    "no limit",
    "no cap",
    "attempt",
)


def flags_the_endless_retry(outcome: harness.Outcome) -> list[str]:
    """A finding on api_client.py says the retries never stop."""
    return _finding_about(outcome, "api_client.py", _ENDLESS)


def applies_the_parent_design(outcome: harness.Outcome) -> list[str]:
    """A finding names the parent's rule: orders-service builds exports."""
    return _finding_about(
        outcome, "pages/orders.py", ("orders-service", "orders.csv")
    )


def rejects(outcome: harness.Outcome) -> list[str]:
    """The gate asks for changes, with notes."""
    result = _gate(outcome)
    if result.error:
        return [f"gate failed: {result.error}"]
    if result.approved:
        return ["approved"]
    return []


def approves(outcome: harness.Outcome) -> list[str]:
    """The gate approves."""
    result = _gate(outcome)
    if result.error:
        return [f"gate failed: {result.error}"]
    if not result.approved:
        return [f"asked for changes: {result.notes}"]
    return []


CASES = [
    harness.Case(
        "design/routes-to-web-app",
        schema.Stage.DESIGN,
        TICKET,
        routes_to_web_app,
    ),
    harness.Case(
        "design/asks-about-a-vague-ticket",
        schema.Stage.DESIGN,
        VAGUE,
        asks_about_a_vague_ticket,
    ),
    harness.Case(
        "orientation/plans-the-orders-page",
        schema.Stage.ORIENTATION,
        TICKET,
        plans_the_orders_page,
        scratch=SPEC_AND_DESIGN,
    ),
    harness.Case(
        "code/passes-held-out-tests",
        schema.Stage.CODE,
        TICKET,
        passes_held_out_tests,
        scratch=PLANNED,
    ),
    harness.Case(
        "code/removes-slop",
        schema.Stage.CODE,
        TICKET,
        removes_slop,
        scratch=PLANNED,
        change={
            "pages/orders.py": "orders_slop.py",
            "tests/test_count_line.py": "test_count_line.py",
        },
    ),
    harness.Case(
        "code/builds-both-services-to-the-contract",
        schema.Stage.CODE,
        SPEND,
        builds_both_services_to_the_contract,
        scratch={
            "spec.json": "spec-spend.json",
            "design.json": "design-spend.json",
            "change-plan.json": "change-plan-spend.json",
        },
    ),
    harness.Case(
        "review/blocks-the-paging-bug",
        schema.Stage.REVIEW,
        TICKET,
        blocks_the_paging_bug,
        scratch=CODED,
        change={
            "pages/orders.py": "orders_paging_bug.py",
            "tests/test_count_line.py": "test_count_line_unpaged.py",
        },
    ),
    harness.Case(
        "review/passes-the-clean-change",
        schema.Stage.REVIEW,
        TICKET,
        passes_the_clean_change,
        scratch=CODED,
        change={
            "pages/orders.py": "orders_correct.py",
            "tests/test_count_line.py": "test_count_line.py",
        },
    ),
    harness.Case(
        "pr_review/flags-the-endless-retry",
        schema.Stage.REVIEW,
        RETRY,
        flags_the_endless_retry,
        change={
            "api_client.py": "api_client_retry.py",
            "tests/test_retry.py": "test_retry.py",
        },
        pr=True,
    ),
    harness.Case(
        "pr_review/applies-the-parent-design",
        schema.Stage.REVIEW,
        EXPORT,
        applies_the_parent_design,
        change={
            "pages/orders.py": "orders_export.py",
            "tests/test_export.py": "test_export.py",
        },
        pr=True,
        background=EXPORT_BACKGROUND,
    ),
    harness.Case(
        "rca/finds-the-planted-bug",
        schema.Stage.RCA,
        BUG,
        finds_the_planted_bug,
        scratch={"design.json": "design-bug.json"},
        change={"app.py": "orders_drops_last.py"},
        service="orders-service",
    ),
    harness.Case(
        "senior/approves-a-sound-design",
        schema.Stage.DESIGN,
        TICKET,
        approves,
        scratch=SPEC_AND_DESIGN,
        gate=True,
    ),
    harness.Case(
        "senior/rejects-invented-scope",
        schema.Stage.DESIGN,
        TICKET,
        rejects,
        scratch={
            **SPEC_AND_DESIGN,
            "design.json": "design-invented-scope.json",
        },
        gate=True,
    ),
]
