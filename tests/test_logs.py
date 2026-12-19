import json
import logging
import sqlite3
import sys

from src import logs


def test_formatter_emits_json_with_extra_fields():
    record = logging.makeLogRecord(
        {
            "name": "fsm",
            "levelname": "INFO",
            "msg": "ticket_transition",
            "ticket_id": "issue-1",
        }
    )

    event = json.loads(logs.JsonFormatter().format(record))

    assert event["event"] == "ticket_transition"
    assert event["ticket_id"] == "issue-1"
    assert event["level"] == "INFO"
    assert "ts" in event


def record(msg="agent_finished", **extra):
    return logging.makeLogRecord(
        {"name": "agents", "levelname": "INFO", "msg": msg, **extra}
    )


def test_sqlite_handler_stores_each_event(tmp_path):
    handler = logs.SqliteHandler(tmp_path / "events.db")

    handler.emit(record(ticket_id="issue-1", stage="spec", tokens_in=10))

    with sqlite3.connect(tmp_path / "events.db") as db:
        rows = db.execute("SELECT event, ticket_id, stage, data FROM events")
        [(event, ticket_id, stage, data)] = rows.fetchall()
    assert (event, ticket_id, stage) == ("agent_finished", "issue-1", "spec")
    assert json.loads(data)["tokens_in"] == 10


def test_sqlite_handler_stores_the_traceback(tmp_path):
    handler = logs.SqliteHandler(tmp_path / "events.db")
    try:
        raise RuntimeError("gh pr diff failed")
    except RuntimeError:
        handler.emit(record("pr_review_failed", exc_info=sys.exc_info()))

    with sqlite3.connect(tmp_path / "events.db") as db:
        [(data,)] = db.execute("SELECT data FROM events").fetchall()
    assert "RuntimeError: gh pr diff failed" in json.loads(data)["exc"]


def test_event_log_keeps_only_this_projects_events(tmp_path):
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        logs.configure(events_db=tmp_path / "events.db")
        logging.getLogger("src.pipeline.orchestrator").info("stage_started")
        logging.getLogger("__main__").info("poll")
        logging.getLogger("claude_agent_sdk._internal").info("Using CLI")
        logging.getLogger("srcery").info("not ours either")
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)

    with sqlite3.connect(tmp_path / "events.db") as db:
        events = db.execute("SELECT event FROM events").fetchall()
    assert events == [("stage_started",), ("poll",)]


def test_bound_fields_are_stamped_until_cleared():
    stamp = logs.ContextFilter()
    logs.bind(ticket_id="issue-1", stage="code")
    try:
        stamped = record()
        stamp.filter(stamped)
        own = record(ticket_id="issue-2")
        stamp.filter(own)
    finally:
        logs.clear()
    after = record()
    stamp.filter(after)

    assert (stamped.ticket_id, stamped.stage) == ("issue-1", "code")
    assert own.ticket_id == "issue-2"
    assert not hasattr(after, "ticket_id")


def test_unbound_field_is_no_longer_stamped():
    stamp = logs.ContextFilter()
    logs.bind(ticket_id="issue-1", gate="senior_agent")
    try:
        logs.unbind("gate")
        stamped = record()
        stamp.filter(stamped)
    finally:
        logs.clear()

    assert stamped.ticket_id == "issue-1"
    assert not hasattr(stamped, "gate")
