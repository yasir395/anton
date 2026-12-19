"""A retrospective of each ticket's run: `uv run python -m src.retro`.

Reads the event log and prints, per ticket, where the time went, how often
each stage ran and every anomaly, then what the PR reviewer did. Findings
worth fixing go in docs/improvements.md, the ledger of what was learned and
what is still open.

Usage: `python -m src.retro [days] [title or id part]`, default 7 days.
"""

import collections
from collections import abc
import datetime
import json
import pathlib
import sqlite3
import sys

from src import logs

# A check slower than this is worth a look, e.g. a suite without a cache.
SLOW_CHECK_MS = 5 * 60_000
DETAIL_CHARS = 90


def _halt(event: dict) -> str:
    return "halted: " + event.get("reason", "")


def _agent_error(event: dict) -> str | None:
    return f"agent error: {event['error']}" if event.get("error") else None


def _rejected(event: dict) -> str | None:
    # A verdict read back from scratch ran no agent; it is not a new one.
    if event.get("approved") or not event.get("agent_duration_ms"):
        return None
    return f"{event.get('gate')} gate rejected"


def _slow(event: dict) -> str | None:
    if event.get("duration_ms", 0) < SLOW_CHECK_MS:
        return None
    return f"slow check: {event.get('check')}"


def _answer(event: dict) -> str | None:
    return None if event.get("passed") else "answer check failed"


# What counts as an anomaly: the event, and what it is called (None: fine).
ANOMALIES: dict[str, abc.Callable[[dict], str | None]] = {
    "pipeline_halted": _halt,
    "ticket_failed": _halt,
    "agent_finished": _agent_error,
    "gate_verdict": _rejected,
    "check_finished": _slow,
    "answer_checked": _answer,
    "stage_waiting": lambda e: f"asked {e.get('question_count')} question(s)",
    "stage_loop_back": lambda e: f"sent back to {e.get('retry')}",
    "agent_crashed": lambda e: "agent crashed, run again",
    "git_fetch_retried": lambda e: "git fetch failed, tried again",
    "simplify_reverted": lambda e: "cleanup broke a check, undone",
}
# After these the ticket waits for a person until `ticket_resumed`.
WAITS = {
    "stage_waiting": "answers",
    "pipeline_halted": "on hold",
    "ticket_failed": "on hold",
}


def _minutes(ms: float) -> str:
    return f"{ms / 60_000:.0f}"


class Retro:
    """One ticket's events, summed up."""

    def __init__(self, events: list[dict]) -> None:
        self.events = events
        self.title = next(
            (e["ticket_title"] for e in events if e.get("ticket_title")),
            events[0]["ticket_id"],
        )

    def _time(self, event: dict) -> datetime.datetime:
        return datetime.datetime.fromisoformat(event["ts"])

    def waits(self) -> collections.Counter:
        """Returns the milliseconds spent waiting for a person, by reason."""
        waited: collections.Counter = collections.Counter()
        since = None
        for event in self.events:
            if event["event"] in WAITS:
                since = (WAITS[event["event"]], self._time(event))
            elif event["event"] == "ticket_resumed" and since:
                reason, start = since
                waited[reason] += int(
                    (self._time(event) - start).total_seconds() * 1000
                )
                since = None
        return waited

    def stages(self) -> dict[str, collections.Counter]:
        """Returns each stage's runs and milliseconds; reused runs excluded."""
        stages: dict[str, collections.Counter] = collections.defaultdict(
            collections.Counter
        )
        for event in self.events:
            if event["event"] != "stage_finished":
                continue
            if not event.get("agent_duration_ms") and event.get("success"):
                continue
            stage = stages[event.get("stage") or "?"]
            stage["runs"] += 1
            stage["ok"] += bool(event.get("success"))
            stage["ms"] += event.get("duration_ms") or 0
            stage["agent_ms"] += event.get("agent_duration_ms") or 0
        return stages

    def checks(self) -> collections.Counter:
        """Returns the milliseconds each check took in all, and its runs."""
        checks: collections.Counter = collections.Counter()
        for event in self.events:
            if event["event"] == "check_finished" and not event.get("cached"):
                checks[event["check"]] += event.get("duration_ms") or 0
        return checks

    def anomalies(self) -> collections.Counter:
        """Returns how often each (stage, anomaly) happened."""
        found: collections.Counter = collections.Counter()
        for event in self.events:
            name = ANOMALIES.get(event["event"], lambda _: None)(event)
            if name:
                detail = " ".join(name.split())[:DETAIL_CHARS]
                found[(event.get("stage") or "-", detail)] += 1
        return found

    def render(self) -> str:
        """Returns the retrospective as Markdown."""
        elapsed = (
            self._time(self.events[-1]) - self._time(self.events[0])
        ).total_seconds() * 1000
        stages = self.stages()
        worked = sum(stage["ms"] for stage in stages.values())
        lines = [
            f"## {self.title}",
            f"Elapsed {elapsed / 3_600_000:.1f} h; stages worked"
            f" {worked / 3_600_000:.1f} h; waited for a person: "
            + (
                ", ".join(
                    f"{reason} {ms / 3_600_000:.1f} h"
                    for reason, ms in self.waits().most_common()
                )
                or "never"
            ),
            "",
            "| Stage | Runs | Succeeded | Minutes | Agent minutes |",
            "|---|---|---|---|---|",
        ]
        lines += [
            f"| {name} | {stage['runs']} | {stage['ok']}"
            f" | {_minutes(stage['ms'])} | {_minutes(stage['agent_ms'])} |"
            for name, stage in sorted(
                stages.items(), key=lambda item: -item[1]["ms"]
            )
        ]
        checks = self.checks()
        if checks:
            lines += ["", "Checks, minutes in all: "] + [
                f"- {name}: {_minutes(ms)}" for name, ms in checks.most_common()
            ]
        lines += ["", "| Times | Stage | Anomaly |", "|---|---|---|"]
        lines += [
            f"| {count} | {stage} | {name} |"
            for (stage, name), count in self.anomalies().most_common()
        ]
        return "\n".join(lines) + "\n"


class Reviews:
    """The PR reviewer's events, summed up: reviews, findings, failures."""

    def __init__(self, events: list[dict]) -> None:
        self.events = events

    def _named(self, name: str) -> list[dict]:
        return [event for event in self.events if event["event"] == name]

    def _posted(self) -> list[str]:
        seen: set[str] = set()
        first = again = 0
        cost = collections.Counter()
        for event in self._named("pr_review_posted"):
            kind = "re-reviews" if event["pr"] in seen else "first reviews"
            seen.add(event["pr"])
            first += kind == "first reviews"
            again += kind == "re-reviews"
            cost[kind] += event.get("cost_usd") or 0
        return [
            f"{first + again} reviews on {len(seen)} pull requests,"
            f" ${sum(cost.values()):.0f}: {first} first reviews"
            f" ${cost['first reviews']:.0f}, {again} re-reviews"
            f" ${cost['re-reviews']:.0f}"
        ]

    def _findings(self) -> list[str]:
        checked: collections.Counter = collections.Counter()
        confirmed: collections.Counter = collections.Counter()
        for event in self._named("review_finding_checked"):
            reviewer = event.get("reviewer", "(not logged)")
            checked[reviewer] += 1
            confirmed[reviewer] += bool(event.get("valid"))
        merged = sum(
            event["found"] - event["kept"]
            for event in self._named("review_findings_merged")
        )
        return [
            f"Findings confirmed of checked: {confirmed.total()} of"
            f" {checked.total()}; duplicates merged before the check:"
            f" {merged}",
            *(
                f"- {reviewer}: {confirmed[reviewer]} of {count}"
                for reviewer, count in checked.most_common()
            ),
        ]

    def _failures(self) -> list[str]:
        failed: collections.Counter = collections.Counter()
        for event in self.events:
            if event["event"] not in {
                "pr_review_failed",
                "pr_review_poll_failed",
            }:
                continue
            reason = event.get("error") or event.get("exc") or "?"
            last = reason.strip().splitlines()[-1]
            failed[" ".join(last.split())[:DETAIL_CHARS]] += 1
        return [
            f"Failures: {failed.total()}",
            *(
                f"- {count} x {reason}"
                for reason, count in failed.most_common()
            ),
        ]

    def render(self) -> str:
        """Returns the summary as Markdown."""
        lines = ["## Pull request reviews", *self._posted(), ""]
        lines += [*self._findings(), "", *self._failures()]
        return "\n".join(lines) + "\n"


def reviews(db_path: pathlib.Path, since: datetime.datetime) -> Reviews:
    """Returns the PR reviewer's events after `since`, oldest first."""
    with sqlite3.connect(db_path) as db:
        rows = db.execute(
            "SELECT data FROM events WHERE ts >= ? AND (ticket_id LIKE"
            " 'https://%' OR event = 'pr_review_poll_failed') ORDER BY id",
            (since.isoformat(sep=" "),),
        ).fetchall()
    return Reviews([json.loads(data) for (data,) in rows])


def retros(
    db_path: pathlib.Path, since: datetime.datetime, match: str = ""
) -> list[Retro]:
    """Returns a retrospective per ticket with events after `since`.

    Pull request reviews are not tickets and are left out.
    """
    with sqlite3.connect(db_path) as db:
        rows = db.execute(
            "SELECT data FROM events WHERE ts >= ? AND ticket_id IS NOT NULL"
            " AND ticket_id NOT LIKE 'https://%' ORDER BY id",
            (since.isoformat(sep=" "),),
        ).fetchall()
    by_ticket: dict[str, list[dict]] = collections.defaultdict(list)
    for (data,) in rows:
        event = json.loads(data)
        by_ticket[event["ticket_id"]].append(event)
    found = [Retro(events) for events in by_ticket.values()]
    return [
        retro
        for retro in found
        if match.lower()
        in f"{retro.title} {retro.events[0]['ticket_id']}".lower()
    ]


def main() -> None:
    """Prints the retrospectives; see the module docstring."""
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    match = sys.argv[2] if len(sys.argv) > 2 else ""  # noqa: PLR2004
    since = datetime.datetime.now() - datetime.timedelta(days=days)
    for retro in retros(logs.EVENTS_DB, since, match):
        print(retro.render())
    found = reviews(logs.EVENTS_DB, since)
    if found.events and not match:
        print(found.render())


if __name__ == "__main__":
    main()
