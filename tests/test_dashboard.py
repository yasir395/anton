import datetime
import http.server
import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from src import dashboard
from src import logs


def log(handler, msg, **extra):
    handler.emit(
        logging.makeLogRecord(
            {"name": "x", "levelname": "INFO", "msg": msg, **extra}
        )
    )


def test_empty_log_has_no_tickets(tmp_path):
    assert dashboard.summary(tmp_path / "missing.db")["tickets"] == []


def test_summary_rolls_up_each_ticket(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    ticket = {"ticket_id": "t1", "ticket_title": "Order count"}
    log(handler, "stage_started", stage="spec", **ticket)
    log(
        handler,
        "agent_finished",
        tokens_in=100,
        tokens_out=5,
        cost_usd=0.25,
        stage="spec",
        **ticket,
    )
    log(handler, "stage_started", stage="design", **ticket)
    log(
        handler,
        "agent_finished",
        tokens_in=50,
        tokens_out=5,
        cost_usd=0.5,
        stage="design",
        **ticket,
    )
    log(handler, "gate_verdict", waiting=True, stage="design", **ticket)
    log(handler, "stage_started", ticket_id="t2", stage="code")
    log(handler, "stage_loop_back", ticket_id="t2", stage="review")
    log(handler, "pipeline_halted", ticket_id="t2", stage="review")

    data = dashboard.summary(db)

    first, second = data["tickets"]
    assert (first["title"], first["stage"], first["status"]) == (
        "Order count",
        "design",
        "waiting for a human",
    )
    assert (first["tokens_in"], first["cost_usd"]) == (150, 0.75)
    assert (second["status"], second["loop_backs"]) == ("halted", 1)
    assert data["totals"]["tokens_in"] == 150
    assert [t["id"] for t in data["queue"]] == ["t1"]
    assert data["recent"][0]["event"] == "pipeline_halted"


def test_ticket_started_at_its_first_event(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    log(handler, "stage_started", ticket_id="t1", created=0)
    log(handler, "pipeline_halted", ticket_id="t1", created=86400 * 2)
    now = datetime.datetime(2026, 12, 22, 9)

    data = dashboard.summary(db, now)

    first = datetime.datetime.fromtimestamp(0).isoformat(" ", "milliseconds")
    assert data["tickets"][0]["started"] == first
    assert data["today"] == "2026-12-22"


def test_totals_count_only_what_was_used_today(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    now = datetime.datetime(2026, 12, 22, 9)
    for days_ago, cost in ((1, 2.0), (0, 0.5)):
        created = (now - datetime.timedelta(days=days_ago)).timestamp()
        log(
            handler,
            "agent_finished",
            ticket_id="t1",
            cost_usd=cost,
            created=created,
        )

    data = dashboard.summary(db, now)

    assert data["totals"]["cost_usd"] == 0.5
    assert data["tickets"][0]["cost_usd"] == 2.5


def test_finished_ticket_is_ready_for_testing(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    log(handler, "stage_started", ticket_id="t1", stage="knowledge-update")
    log(handler, "ticket_transition", ticket_id="t1", to_state="In Testing")

    status = dashboard.summary(db)["tickets"][0]["status"]
    assert status == "ready for testing"


def test_merged_ticket_is_ready_for_testing_without_a_transition(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    log(handler, "stage_started", ticket_id="t1", stage="merge")
    log(handler, "stage_finished", ticket_id="t1", stage="merge", success=True)

    status = dashboard.summary(db)["tickets"][0]["status"]
    assert status == "ready for testing"


def test_merge_still_waiting_is_not_ready_for_testing(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    log(handler, "stage_started", ticket_id="t1", stage="merge")
    log(handler, "stage_finished", ticket_id="t1", stage="merge", success=False)

    status = dashboard.summary(db)["tickets"][0]["status"]
    assert status == "running"


def test_long_human_wait_is_overdue_and_long_silence_is_flagged(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    log(handler, "stage_started", ticket_id="t1", stage="design")
    log(handler, "gate_verdict", ticket_id="t1", waiting=True)
    since = dashboard.summary(db)["queue"][0]["since"]
    waited = datetime.datetime.fromisoformat(since)

    soon = dashboard.summary(db, waited + datetime.timedelta(hours=1))
    late = dashboard.summary(db, waited + datetime.timedelta(hours=25))

    assert (soon["queue"][0]["overdue"], soon["silent"]) == (False, False)
    assert (late["queue"][0]["overdue"], late["silent"]) == (True, True)


def test_pull_request_review_gets_a_row_and_counts_in_totals(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    pr = {"ticket_id": "https://github.com/o/r/pull/7", "ticket_title": "PR: x"}
    log(handler, "agent_finished", tokens_in=40, cost_usd=0.1, **pr)
    log(handler, "pr_review_posted", **pr)

    data = dashboard.summary(db)

    (row,) = data["tickets"]
    assert (row["title"], row["status"]) == ("PR: x", "reviewed")
    assert data["totals"]["cost_usd"] == 0.1


def logged_ticket(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    ticket = {"ticket_id": "t1", "ticket_title": "Order count"}
    log(handler, "stage_started", stage="design", **ticket)
    log(
        handler,
        "agent_finished",
        stage="design",
        tokens_in=100,
        tokens_out=5,
        cost_usd=0.25,
        duration_ms=4000,
        model="opus",
        prompt_sha256="a" * 64,
        **ticket,
    )
    log(handler, "agent_finished", stage="design", cost_usd=0.5, **ticket)
    log(handler, "gate_verdict", stage="design", approved=False, **ticket)
    log(handler, "stage_started", ticket_id="t2", stage="code")
    return db


def test_ticket_rolls_up_cost_per_stage_and_lists_its_events(tmp_path):
    db = logged_ticket(tmp_path)

    data = dashboard.ticket(db, tmp_path / "tickets", "t1")

    assert (data["title"], data["cost_usd"]) == ("Order count", 0.75)
    assert data["stages"] == [
        {
            "stage": "design",
            "runs": 2,
            "tokens_in": 100,
            "tokens_out": 5,
            "cost_usd": 0.75,
            "seconds": 4,
            "tool_calls": 0,
            "tool_failures": 0,
        }
    ]
    assert [e["event"] for e in data["events"]] == [
        "gate_verdict",
        "agent_finished",
        "agent_finished",
        "stage_started",
    ]
    assert data["events"][0]["details"] == "approved=False"
    assert "model=opus" in data["events"][2]["details"]
    assert "cost_usd=0.25," in data["events"][2]["details"]
    assert f"prompt_sha256={'a' * 12}" in data["events"][2]["details"]
    assert "a" * 13 not in data["events"][2]["details"]


def test_ticket_counts_tool_calls_per_stage_without_listing_them(tmp_path):
    db = logged_ticket(tmp_path)
    handler = logs.SqliteHandler(db)
    for ok in (True, True, False):
        log(
            handler,
            "tool_call",
            stage="design",
            tool="Read",
            ok=ok,
            ticket_id="t1",
        )

    data = dashboard.ticket(db, tmp_path / "tickets", "t1")

    [stage] = data["stages"]
    assert (stage["tool_calls"], stage["tool_failures"]) == (3, 1)
    assert "tool_call" not in [e["event"] for e in data["events"]]


def test_ticket_shows_its_documents_in_the_order_written(tmp_path):
    db = logged_ticket(tmp_path)
    folder = tmp_path / "tickets" / "t1"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("## Summary\nCount")
    (folder / "design.md").write_text("## Decision\nExtend")
    (folder / "design.json").write_text("{}")
    os.utime(folder / "spec.md", (1, 1))

    data = dashboard.ticket(db, tmp_path / "tickets", "t1")

    assert data["artifacts"] == [
        {"name": "spec.md", "text": "## Summary\nCount"},
        {"name": "design.md", "text": "## Decision\nExtend"},
    ]


def test_unknown_ticket_is_none(tmp_path):
    assert dashboard.ticket(logged_ticket(tmp_path), tmp_path, "t9") is None


def test_ticket_id_cannot_reach_outside_the_scratch_root(tmp_path):
    db = tmp_path / "events.db"
    log(logs.SqliteHandler(db), "stage_started", ticket_id="../secret")
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "notes.md").write_text("private")
    (tmp_path / "tickets").mkdir()

    data = dashboard.ticket(db, tmp_path / "tickets", "../secret")

    assert data["artifacts"] == []


def test_server_routes_the_ticket_page_and_its_data(tmp_path, monkeypatch):
    pr = "https://github.com/o/r/pull/7"
    db = tmp_path / "events.db"
    log(logs.SqliteHandler(db), "pr_review_posted", ticket_id=pr)
    monkeypatch.setattr(logs, "EVENTS_DB", db)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), dashboard._Handler
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    quoted = urllib.parse.quote(pr, safe="")
    try:
        with urllib.request.urlopen(f"{base}/api/ticket/{quoted}") as reply:
            assert json.load(reply)["status"] == "reviewed"
        with urllib.request.urlopen(f"{base}/ticket/{quoted}") as reply:
            assert "Cost per stage" in reply.read().decode()
        with pytest.raises(urllib.error.HTTPError, match="404"):
            urllib.request.urlopen(f"{base}/api/ticket/nope")
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    ("path", "page"),
    [
        ("/", dashboard._PAGE),
        ("/pipeline", dashboard._PIPELINE_PAGE),
        ("/agents", dashboard._AGENTS_PAGE),
        ("/ticket/PUR-1", dashboard._TICKET_PAGE),
    ],
)
def test_brand_link_leads_home_from_every_page(path, page):
    href = page.split('class="brand" href="')[1].split('"')[0]
    assert urllib.parse.urljoin(f"http://host{path}", href) == "http://host/"


def test_pipeline_board_places_tickets_and_measures_each_stage(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    first = {"ticket_id": "t1", "ticket_title": "Count"}
    log(handler, "stage_started", stage="design", **first)
    log(handler, "stage_finished", stage="design", duration_ms=60000, **first)
    log(handler, "gate_verdict", stage="design", approved=False, **first)
    log(handler, "gate_verdict", stage="design", waiting=True, **first)
    log(handler, "stage_finished", stage="review", duration_ms=30000, **first)
    log(handler, "stage_loop_back", stage="review", retry="code", **first)
    log(handler, "stage_started", stage="code", **first)
    log(handler, "stage_started", ticket_id="t2", stage="knowledge-update")
    log(handler, "ticket_transition", ticket_id="t2", to_state="In Testing")
    log(handler, "stage_started", ticket_id="t3", stage="test")
    log(handler, "pr_review_posted", ticket_id="https://github.com/o/r/pull/1")

    columns = {c["stage"]: c for c in dashboard.pipeline(db)}

    assert list(columns) == [
        "design",
        "rca",
        "orientation",
        "code",
        "review",
        "knowledge-update",
        "integration-test",
        "pull-request",
        "merge",
        "In Testing",
        "other",
    ]
    assert [t["id"] for t in columns["code"]["tickets"]] == ["t1"]
    assert [t["id"] for t in columns["In Testing"]["tickets"]] == ["t2"]
    assert [t["id"] for t in columns["other"]["tickets"]] == ["t3"]
    design = columns["design"]
    assert (design["runs"], design["run_seconds"]) == (1, 60)
    assert (design["reviews"], design["rejections"]) == (1, 1)
    assert columns["review"]["loop_backs"] == 1


def test_board_has_no_other_column_without_old_stages(tmp_path):
    db = tmp_path / "events.db"
    log(logs.SqliteHandler(db), "stage_started", ticket_id="t1", stage="code")

    assert "other" not in [c["stage"] for c in dashboard.pipeline(db)]


def test_agents_shows_who_runs_now_and_totals_per_role(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    t1 = {"ticket_id": "t1", "ticket_title": "Count", "model": "opus"}
    log(handler, "agent_started", stage="design", **t1)
    log(handler, "agent_finished", stage="design", cost_usd=0.5, **t1)
    log(handler, "agent_started", stage="design", gate="senior_agent", **t1)
    log(handler, "agent_finished", stage="design", gate="senior_agent", **t1)
    log(handler, "agent_started", stage="code", **t1)
    pr = {"ticket_id": "https://github.com/o/r/pull/1", "model": "opus"}
    log(handler, "agent_started", **pr)
    log(handler, "agent_finished", error="timed_out", **pr)

    data = dashboard.agents(db)

    assert [(r["id"], r["role"]) for r in data["running"]] == [
        ("t1", "Developer")
    ]
    assert {r["role"]: (r["runs"], r["errors"]) for r in data["roles"]} == {
        "Architect": (1, 0),
        "Reviewer (senior_agent gate)": (1, 0),
        "Reviewer (PR review)": (1, 1),
    }
    assert data["recent"][0]["error"] == "timed_out"


def test_rca_runs_count_as_the_architects(tmp_path):
    db = tmp_path / "events.db"
    handler = logs.SqliteHandler(db)
    log(handler, "agent_started", ticket_id="t1", stage="rca")
    log(handler, "agent_finished", ticket_id="t1", stage="rca")

    assert [r["role"] for r in dashboard.agents(db)["roles"]] == ["Architect"]


def test_agent_silent_too_long_is_not_running(tmp_path):
    db = tmp_path / "events.db"
    log(logs.SqliteHandler(db), "agent_started", ticket_id="t1", stage="code")
    later = datetime.datetime.now() + dashboard.SILENT * 2

    assert dashboard.agents(db, now=later)["running"] == []
