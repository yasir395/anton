"""Structured logging: JSON lines to stderr, and every event into SQLite."""

from collections import abc
import contextvars
import datetime
import json
import logging
import pathlib
import sqlite3
import types

EVENTS_DB = pathlib.Path(__file__).parent.parent / ".sdlc" / "events.db"

_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
}

# Fields stamped on every event logged while a ticket is being worked on.
_CONTEXT: contextvars.ContextVar[abc.Mapping] = contextvars.ContextVar(
    "log_context", default=types.MappingProxyType({})
)


def bind(**fields: str | None) -> None:
    """Adds `fields` to every later event in this context, e.g. ticket_id."""
    _CONTEXT.set({**_CONTEXT.get(), **fields})


def unbind(*keys: str) -> None:
    """Stops stamping the bound fields `keys`."""
    _CONTEXT.set({k: v for k, v in _CONTEXT.get().items() if k not in keys})


def clear() -> None:
    """Stops stamping the fields `bind` added."""
    _CONTEXT.set({})


def fields(record: logging.LogRecord) -> dict:
    """Returns the record as an event: its message and `extra` fields."""
    event = {
        "ts": datetime.datetime.fromtimestamp(record.created).isoformat(
            sep=" ", timespec="milliseconds"
        ),
        "level": record.levelname,
        "logger": record.name,
        "event": record.getMessage(),
    }
    event.update(
        (key, value)
        for key, value in vars(record).items()
        if key not in _RECORD_ATTRS
    )
    return event


class ContextFilter(logging.Filter):
    """Stamps the bound fields onto records that do not set them."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Adds the bound fields; never drops a record."""
        for key, value in _CONTEXT.get().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


class JsonFormatter(logging.Formatter):
    """Formats a record as one JSON object, including its `extra` fields."""

    def format(self, record: logging.LogRecord) -> str:
        """Returns the record as a JSON line."""
        event = fields(record)
        if record.exc_info:
            event["exc"] = self.formatException(record.exc_info)
        return json.dumps(event, default=str)


class SqliteHandler(logging.Handler):
    """Appends each event to the `events` table of a SQLite file."""

    def __init__(self, path: pathlib.Path) -> None:
        super().__init__()
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY,"
                " ts TEXT, event TEXT, ticket_id TEXT, stage TEXT, data TEXT)"
            )

    def emit(self, record: logging.LogRecord) -> None:
        """Writes the record; a failure is reported, not raised."""
        try:
            event = fields(record)
            # One connection per event: simple, and safe across threads.
            with sqlite3.connect(self.path) as db:
                db.execute(
                    "INSERT INTO events (ts, event, ticket_id, stage, data)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        event["ts"],
                        event["event"],
                        event.get("ticket_id"),
                        event.get("stage"),
                        json.dumps(event, default=str),
                    ),
                )
        except Exception:
            self.handleError(record)


def _own_events(record: logging.LogRecord) -> bool:
    # `python -m src.main` logs as __main__, e.g. the poll events that tell
    # the dashboard the poller is alive.
    return record.name == "__main__" or record.name.split(".")[0] == "src"


def configure(
    level: int = logging.INFO, events_db: pathlib.Path | None = EVENTS_DB
) -> None:
    """Sends all logs to stderr as JSON lines, and to `events_db` if set.

    `events_db` keeps only this project's events (loggers under `src`, and
    the entry point's `__main__`):
    libraries such as the Agent SDK log at INFO too, and would show up as
    ticket events on the dashboard.
    """
    stderr = logging.StreamHandler()
    stderr.setFormatter(JsonFormatter())
    handlers: list[logging.Handler] = [stderr]
    if events_db is not None:
        store = SqliteHandler(events_db)
        store.addFilter(_own_events)
        handlers.append(store)
    for handler in handlers:
        handler.addFilter(ContextFilter())
    logging.basicConfig(level=level, handlers=handlers, force=True)
