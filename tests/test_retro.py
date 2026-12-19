import datetime
import json
import sqlite3

from src import retro

START = datetime.datetime(2026, 12, 1)


def log(tmp_path, *events):
    path = tmp_path / "events.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, event TEXT,"
            " ticket_id TEXT, stage TEXT, data TEXT)"
        )
        for minute, (name, fields) in enumerate(events):
            ts = str(START + datetime.timedelta(minutes=minute))
            data = {"ts": ts, "event": name, "ticket_id": "t1"} | fields
            db.execute(
                "INSERT INTO events (ts, event, ticket_id, stage, data)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    ts,
                    name,
                    data["ticket_id"],
                    fields.get("stage"),
                    json.dumps(data),
                ),
            )
    return path


def test_retro_sums_stage_runs_waits_and_anomalies(tmp_path):
    path = log(
        tmp_path,
        (
            "stage_finished",
            {
                "stage": "code",
                "duration_ms": 120_000,
                "agent_duration_ms": 60_000,
                "success": False,
                "error": "plan breaks the contract",
            },
        ),
        ("pipeline_halted", {"stage": "code", "reason": "docker is down"}),
        ("ticket_resumed", {"stage": "code"}),
        (
            "stage_finished",
            {
                "stage": "code",
                "duration_ms": 60_000,
                "agent_duration_ms": 60_000,
                "success": True,
            },
        ),
        # Read back from scratch: no agent ran, so not a run.
        (
            "stage_finished",
            {
                "stage": "code",
                "duration_ms": 2,
                "agent_duration_ms": 0,
                "success": True,
            },
        ),
        (
            "check_finished",
            {
                "stage": "code",
                "check": "orders",
                "duration_ms": 400_000,
                "passed": True,
            },
        ),
        (
            "gate_verdict",
            {
                "stage": "code",
                "gate": "senior_agent",
                "approved": False,
                "agent_duration_ms": 5,
            },
        ),
    )

    (ticket,) = retro.retros(path, START)

    assert ticket.stages()["code"] == {
        "runs": 2,
        "ok": 1,
        "ms": 180_000,
        "agent_ms": 120_000,
    }
    assert ticket.waits() == {"on hold": 60_000}
    assert ticket.checks() == {"orders": 400_000}
    assert ticket.anomalies() == {
        ("code", "halted: docker is down"): 1,
        ("code", "slow check: orders"): 1,
        ("code", "senior_agent gate rejected"): 1,
    }
    assert "| code | 2 | 1 | 3 | 2 |" in ticket.render()


def test_retro_leaves_out_pull_request_reviews_and_other_tickets(tmp_path):
    path = log(
        tmp_path,
        ("stage_waiting", {"ticket_title": "Export", "question_count": 2}),
        ("agent_finished", {"ticket_id": "https://github.com/o/r/pull/1"}),
    )

    assert [t.title for t in retro.retros(path, START)] == ["Export"]
    assert retro.retros(path, START, "other") == []


def review_events(tmp_path):
    pr = {"ticket_id": "https://github.com/org/a/pull/1"}
    other = {"ticket_id": "https://github.com/org/b/pull/2"}
    return log(
        tmp_path,
        ("pr_review_posted", pr | {"pr": "a1", "cost_usd": 4.0}),
        ("pr_review_posted", other | {"pr": "b2", "cost_usd": 3.0}),
        ("pr_review_posted", pr | {"pr": "a1", "cost_usd": 6.0}),
        ("review_findings_merged", pr | {"found": 3, "kept": 2}),
        (
            "review_finding_checked",
            pr | {"reviewer": "introduced", "valid": True},
        ),
        (
            "review_finding_checked",
            pr | {"reviewer": "introduced", "valid": False},
        ),
        ("pr_review_failed", pr | {"error": "success: You've hit your limit"}),
        ("pr_review_poll_failed", {"ticket_id": None, "exc": "Trace\nboom"}),
        ("stage_finished", {"stage": "code", "success": True}),
    )


def test_reviews_sum_up_reviews_findings_duplicates_and_failures(tmp_path):
    text = retro.reviews(review_events(tmp_path), START).render()

    assert (
        "3 reviews on 2 pull requests, $13: 2 first reviews $7, 1 re-reviews $6"
    ) in text
    assert (
        "confirmed of checked: 1 of 2; duplicates merged before the check: 1"
        in text
    )
    assert "- introduced: 1 of 2" in text
    assert "- 1 x success: You've hit your limit" in text
    assert "- 1 x boom" in text


def test_reviews_leave_out_ticket_events(tmp_path):
    found = retro.reviews(review_events(tmp_path), START)

    assert "stage_finished" not in {event["event"] for event in found.events}
