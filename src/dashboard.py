"""Local dashboard over the event log: run `uv run python -m src.dashboard`."""

import datetime
import http.server
import json
import os
import pathlib
import sqlite3
import urllib.parse

from src import logs
from src.agents import base_runner
from src.pipeline import routing
from src.ticket_tracking import schema

# This machine only, unless a container publishes it (compose.yaml).
HOST, PORT = os.getenv("DASHBOARD_HOST", "127.0.0.1"), 8765
# Where the poller, run from the repo root, keeps each ticket's scratch.
SCRATCH_ROOT = logs.EVENTS_DB.parent / "tickets"
RECENT = 50
# A ticket waiting on a human longer than this is flagged overdue.
OVERDUE = datetime.timedelta(hours=24)
# The poller logs nothing while an agent runs; longer silence than the
# default agent timeout plus a test run means it stopped or hung.
# shortcut: ignores per-agent timeout_minutes, read config.toml if raised.
SILENT = datetime.timedelta(minutes=base_runner.TIMEOUT_MINUTES + 30)

# The agent role each stage runs; gates and pull request reviews are the
# Reviewer's too.
ROLES: dict[str, str] = {
    schema.Stage.DESIGN: "Architect",
    schema.Stage.RCA: "Architect",
    schema.Stage.ORIENTATION: "Architect",
    schema.Stage.KNOWLEDGE_UPDATE: "Architect",
    schema.Stage.CODE: "Developer",
    schema.Stage.REVIEW: "Reviewer",
}

# The latest of these events decides what a ticket is doing.
_STATUS = {
    "stage_started": "running",
    "stage_waiting": "waiting for a human",
    "pipeline_halted": "halted",
    "pr_review_posted": "reviewed",
    "pr_review_failed": "review failed",
}


def _status(event: dict) -> str | None:
    if event["event"] == "gate_verdict" and event.get("waiting"):
        return "waiting for a human"
    # The pipeline's last move: a person tests the ticket and closes it.
    # Linear's merge automation may move it to In Testing first, leaving no
    # transition to log, so the last stage's success also counts.
    if (
        event["event"] == "ticket_transition"
        and event["to_state"] == "In Testing"
    ) or (
        event["event"] == "stage_finished"
        and event.get("stage") == routing.PIPELINE[-1]
        and event.get("success")
    ):
        return "ready for testing"
    return _STATUS.get(event["event"])


def _events(db_path: pathlib.Path) -> list[dict]:
    if not db_path.exists():
        return []
    with sqlite3.connect(db_path) as db:
        # shortcut: reads every event per request; aggregate in SQL once
        # the log grows past what a page load can scan.
        rows = db.execute("SELECT data FROM events ORDER BY id").fetchall()
    return [json.loads(data) for (data,) in rows]


def summary(
    db_path: pathlib.Path, now: datetime.datetime | None = None
) -> dict:
    """Returns the tickets, today's totals, human queue and recent events.

    Args:
        db_path: The event log.
        now: The time today, overdue waits and a silent poller are measured
            against; defaults to the current time.
    """
    if not db_path.exists():
        return {
            "tickets": [],
            "totals": {},
            "queue": [],
            "recent": [],
            "silent": False,
        }
    now = now or datetime.datetime.now()
    events = _events(db_path)
    tickets: dict[str, dict] = {}
    for event in events:
        ticket_id = event.get("ticket_id")
        if not ticket_id:
            continue
        ticket = tickets.setdefault(
            ticket_id,
            {
                "id": ticket_id,
                "title": "",
                "stage": None,
                "status": "running",
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "loop_backs": 0,
                "last_event": "",
                "started": event["ts"],
                "since": event["ts"],
            },
        )
        ticket["title"] = event.get("ticket_title") or ticket["title"]
        ticket["stage"] = event.get("stage") or ticket["stage"]
        status = _status(event) or ticket["status"]
        if status != ticket["status"]:
            ticket["since"] = event["ts"]
        ticket["status"] = status
        ticket["last_event"] = f"{event['ts']} {event['event']}"
        if event["event"] == "agent_finished":
            ticket["tokens_in"] += event.get("tokens_in", 0)
            ticket["tokens_out"] += event.get("tokens_out", 0)
            ticket["cost_usd"] += event.get("cost_usd", 0.0)
        if event["event"] == "stage_loop_back":
            ticket["loop_backs"] += 1
    rows_ = list(tickets.values())
    parse = datetime.datetime.fromisoformat
    today = now.date().isoformat()
    used_today = [
        event
        for event in events
        if event["event"] == "agent_finished"
        and event.get("ticket_id")
        and event["ts"].startswith(today)
    ]
    return {
        "today": today,
        "tickets": rows_,
        "totals": {
            key: sum(event.get(key, 0) for event in used_today)
            for key in ("tokens_in", "tokens_out", "cost_usd")
        },
        "queue": [
            {**t, "overdue": now - parse(t["since"]) > OVERDUE}
            for t in rows_
            if t["status"] == "waiting for a human"
        ],
        "silent": bool(events) and now - parse(events[-1]["ts"]) > SILENT,
        "recent": [
            {
                "ts": event["ts"],
                "event": event["event"],
                "ticket": event.get("ticket_title") or event.get("ticket_id"),
                "stage": event.get("stage"),
            }
            for event in events[-RECENT:][::-1]
        ],
    }


# Shown in their own columns, or the same for every event of a ticket.
_COMMON = {
    "ts",
    "level",
    "logger",
    "event",
    "stage",
    "ticket_id",
    "ticket_title",
}


def _artifacts(scratch_root: pathlib.Path, ticket_id: str) -> list[dict]:
    folder = scratch_root / ticket_id
    # An id is a tracker's or a pull request's, never a path; this keeps a
    # crafted one from reading outside the scratch root.
    if folder.resolve().parent != scratch_root.resolve() or not folder.is_dir():
        return []
    files = sorted(folder.glob("*.md"), key=lambda path: path.stat().st_mtime)
    return [
        {"name": path.name, "text": path.read_text(encoding="utf-8")}
        for path in files
    ]


def pipeline(db_path: pathlib.Path) -> list[dict]:
    """Returns the board: one column per stage, then In Testing.

    Each column has the tickets now in it, its average run time (the stage
    itself, not gates or human waits), how often it sent work back, and
    how often its gates asked for changes. Stages no longer in the pipeline
    (old tickets) get one column at the end, only if any ticket is there.
    """
    events = _events(db_path)
    names = [str(stage) for stage in routing.PIPELINE]
    columns = {
        name: {
            "stage": name,
            "tickets": [],
            "runs": 0,
            "run_seconds": 0,
            "loop_backs": 0,
            "reviews": 0,
            "rejections": 0,
        }
        for name in [*names, "In Testing", "other"]
    }
    for row in summary(db_path)["tickets"]:
        if row["status"] == "ready for testing":
            column = "In Testing"
        elif row["stage"] in names:
            column = row["stage"]
        elif row["stage"]:
            column = "other"
        else:
            continue  # a pull request review, not a ticket
        columns[column]["tickets"].append(
            {key: row[key] for key in ("id", "title", "status", "loop_backs")}
        )
    for event in events:
        column = columns.get(event.get("stage") or "")
        if column is None:
            continue
        if event["event"] == "stage_finished":
            column["runs"] += 1
            column["run_seconds"] += round(event.get("duration_ms", 0) / 1000)
        elif event["event"] == "stage_loop_back":
            column["loop_backs"] += 1
        # A request to a human is not a verdict yet, and an error is not one.
        elif (
            event["event"] == "gate_verdict"
            and not event.get("waiting")
            and not event.get("error")
        ):
            column["reviews"] += 1
            column["rejections"] += not event.get("approved")
    return [
        column
        for name, column in columns.items()
        if name != "other" or column["tickets"]
    ]


def _role(event: dict) -> str:
    if event.get("gate"):
        return f"Reviewer ({event['gate']} gate)"
    if str(event.get("ticket_id", "")).startswith("http"):
        return "Reviewer (PR review)"
    return ROLES.get(event.get("stage") or "", event.get("stage") or "?")


def agents(db_path: pathlib.Path, now: datetime.datetime | None = None) -> dict:
    """Returns the agents running now, totals per role and model, and runs.

    A run is running from its agent_started until its agent_finished; one
    silent for longer than `SILENT` is taken to have died with its poller.

    Args:
        db_path: The event log.
        now: The time running agents are measured against; defaults to the
            current time.
    """
    now = now or datetime.datetime.now()
    parse = datetime.datetime.fromisoformat
    open_runs: dict[tuple, list[dict]] = {}
    roles: dict[tuple, dict] = {}
    finished = []
    for event in _events(db_path):
        key = (event.get("ticket_id"), event.get("stage"), event.get("gate"))
        if event["event"] == "agent_started":
            open_runs.setdefault(key, []).append(event)
        elif event["event"] == "agent_finished":
            if open_runs.get(key):
                open_runs[key].pop()
            role = roles.setdefault(
                (_role(event), event.get("model")),
                {
                    "role": _role(event),
                    "model": event.get("model"),
                    "runs": 0,
                    "errors": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "cost_usd": 0.0,
                    "seconds": 0,
                },
            )
            role["runs"] += 1
            role["errors"] += bool(event.get("error"))
            role["tokens_in"] += event.get("tokens_in", 0)
            role["tokens_out"] += event.get("tokens_out", 0)
            role["cost_usd"] += event.get("cost_usd", 0.0)
            role["seconds"] += round(event.get("duration_ms", 0) / 1000)
            finished.append(event)
    running = [
        {
            "id": event.get("ticket_id"),
            "title": event.get("ticket_title") or event.get("ticket_id"),
            "stage": event.get("stage"),
            "role": _role(event),
            "model": event.get("model"),
            "started": event["ts"],
            "seconds": round((now - parse(event["ts"])).total_seconds()),
        }
        for runs in open_runs.values()
        for event in runs
        if now - parse(event["ts"]) <= SILENT
    ]
    return {
        "running": running,
        "roles": list(roles.values()),
        "recent": [
            {
                "ts": event["ts"],
                "id": event.get("ticket_id"),
                "title": event.get("ticket_title") or event.get("ticket_id"),
                "stage": event.get("stage"),
                "role": _role(event),
                "model": event.get("model"),
                "seconds": round(event.get("duration_ms", 0) / 1000),
                "cost_usd": event.get("cost_usd", 0.0),
                "error": event.get("error") or "",
            }
            for event in finished[-RECENT:][::-1]
        ],
    }


def ticket(
    db_path: pathlib.Path, scratch_root: pathlib.Path, ticket_id: str
) -> dict | None:
    """Returns one ticket's row, cost per stage, events and documents.

    Returns:
        None if the event log has never seen `ticket_id`.
    """
    row = next(
        (t for t in summary(db_path)["tickets"] if t["id"] == ticket_id), None
    )
    if row is None:
        return None
    events = [e for e in _events(db_path) if e.get("ticket_id") == ticket_id]
    stages: dict[str, dict] = {}
    for event in events:
        if event["event"] not in ("agent_finished", "tool_call"):
            continue
        stage = stages.setdefault(
            event.get("stage") or "",
            {
                "stage": event.get("stage") or "",
                "runs": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "seconds": 0,
                "tool_calls": 0,
                "tool_failures": 0,
            },
        )
        if event["event"] == "tool_call":
            stage["tool_calls"] += 1
            stage["tool_failures"] += not event.get("ok")
            continue
        stage["runs"] += 1
        stage["tokens_in"] += event.get("tokens_in", 0)
        stage["tokens_out"] += event.get("tokens_out", 0)
        stage["cost_usd"] += event.get("cost_usd", 0.0)
        stage["seconds"] += round(event.get("duration_ms", 0) / 1000)
    return {
        **row,
        "stages": list(stages.values()),
        "events": [
            {
                "ts": event["ts"],
                "event": event["event"],
                "stage": event.get("stage"),
                "details": ", ".join(
                    # :g drops float noise such as 0.32270950000000004.
                    f"{key}={value:g}"
                    if isinstance(value, float)
                    # A prefix to tell runs apart; the log keeps the hash.
                    else f"{key}={value[:12]}"
                    if key.endswith("_sha256")
                    else f"{key}={value}"
                    for key, value in event.items()
                    if key not in _COMMON and value not in (None, "")
                ),
            }
            for event in events[::-1]
            # One per tool call: counted per stage above instead.
            if event["event"] != "tool_call"
        ],
        "artifacts": _artifacts(scratch_root, ticket_id),
    }


_HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TITLE</title>
<style>
:root { --bg: #f6f6f8; --panel: #fff; --fg: #1b1c22; --muted: #6b6d7a;
  --line: #e2e2e8; --accent: #5e6ad2;
  --run: #2f6fdb; --run-bg: #e8f0fe; --warn: #a96500; --warn-bg: #fdf3e1;
  --bad: #c93636; --bad-bg: #fde8e8; --ok: #1a8a4a; --ok-bg: #e4f5ea;
  --mono: ui-monospace, "Cascadia Code", Consolas, monospace; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #111216; --panel: #18191f; --fg: #e8e8ee; --muted: #8c8ea0;
    --line: #26272f; --accent: #8b93f0;
    --run: #6aa6ff; --run-bg: #1a2638; --warn: #f0b03c; --warn-bg: #2e2512;
    --bad: #f07373; --bad-bg: #321a1c; --ok: #4cc882; --ok-bg: #14291e;
    color-scheme: dark; } }
body { background: var(--bg); color: var(--fg); margin: 0;
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
a { color: inherit; text-decoration: none; }
a:hover { color: var(--accent); }
a:focus-visible, summary:focus-visible, button:focus-visible {
  outline: 2px solid var(--accent); outline-offset: 2px; }
nav { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 22px;
  padding: 12px 16px; background: var(--panel);
  border-bottom: 1px solid var(--line); }
nav .brand { font-weight: 700; display: flex; gap: 8px; align-items: center; }
nav .brand::before { content: ""; width: 16px; height: 16px;
  border-radius: 5px; background: var(--accent); }
nav .tab { color: var(--muted); font-weight: 500; }
nav .tab.on { color: var(--fg); }
#live { margin-left: auto; font-size: 12px; color: var(--ok); }
#live::before { content: "\\25CF  "; }
#live.off { color: var(--bad); }
main { padding: 20px 16px 40px; display: grid; gap: 20px; max-width: 1400px; }
h1 { font-size: 20px; margin: 0; }
h2 { font-size: 13px; color: var(--muted); font-weight: 600; margin: 0 0 8px; }
.muted { color: var(--muted); }
.mono { font: 12px var(--mono); color: var(--muted); }
.num { font-variant-numeric: tabular-nums; }
.card { background: var(--panel); border: 1px solid var(--line);
  border-radius: 10px; overflow-x: auto; }
.empty { color: var(--muted); }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; padding: 9px 14px; vertical-align: top;
  border-bottom: 1px solid var(--line); white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
th { color: var(--muted); font-size: 12px; font-weight: 500; }
tbody tr:hover { background: color-mix(in srgb, var(--accent) 5%,
  transparent); }
td.wrap { white-space: pre-wrap; min-width: 24em; }
.pill { display: inline-flex; align-items: center; gap: 6px;
  padding: 1px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
  white-space: nowrap; }
.pill::before { content: ""; width: 6px; height: 6px; border-radius: 50%;
  background: currentColor; }
.run { color: var(--run); background: var(--run-bg); }
.warn { color: var(--warn); background: var(--warn-bg); }
.bad { color: var(--bad); background: var(--bad-bg); }
.ok { color: var(--ok); background: var(--ok-bg); }
.overdue { color: var(--bad); font-size: 12px; font-weight: 700;
  text-transform: uppercase; }
.banner { border-radius: 10px; padding: 10px 14px; font-weight: 600;
  margin: 0; }
.kpis { display: grid; gap: 12px;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); }
.kpi { background: var(--panel); border: 1px solid var(--line);
  border-radius: 10px; padding: 14px 16px; }
.kpi small { color: var(--muted); font-size: 12px; text-transform: uppercase;
  letter-spacing: .05em; }
.kpi strong { display: block; font-size: 26px; font-weight: 650; }
.kpi.alert strong { color: var(--warn); }
.kpi span { color: var(--muted); font-size: 12px; }
.cols { display: grid; gap: 20px;
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); }
@media (max-width: 900px) { .cols { grid-template-columns: minmax(0, 1fr); } }
.feed div { display: grid; grid-template-columns: 64px 1fr; gap: 2px 10px;
  padding: 9px 14px; border-bottom: 1px solid var(--line); }
.feed div:last-child { border-bottom: 0; }
.feed small { grid-column: 2; color: var(--muted); }
details + details { border-top: 1px solid var(--line); }
summary { padding: 10px 14px; cursor: pointer; font-weight: 600; }
pre { white-space: pre-wrap; margin: 0; padding: 12px 14px;
  font: 12px/1.5 var(--mono); border-top: 1px solid var(--line); }
button { margin-top: 8px; padding: 6px 14px; font: inherit; color: inherit;
  background: var(--panel); border: 1px solid var(--line);
  border-radius: 8px; cursor: pointer; }
.board { display: flex; gap: 12px; overflow-x: auto; padding-bottom: 8px; }
.column { flex: 0 0 16em; display: flex; flex-direction: column; gap: 8px; }
.column header { padding-bottom: 6px; border-bottom: 2px solid var(--line); }
.column header b span { color: var(--muted); font-weight: 500;
  margin-left: 4px; }
.column header small { display: block; color: var(--muted); font-size: 11px; }
.tile { background: var(--panel); border: 1px solid var(--line);
  border-radius: 8px; padding: 10px; display: grid; gap: 6px; }
.tile-warn { border-color: var(--warn); }
.tile-bad { border-color: var(--bad); }
.tile .row { display: flex; justify-content: space-between; gap: 6px;
  font-size: 12px; color: var(--muted); }
</style></head><body>
<nav><a class="brand" href="BASE">Anton</a>
<a class="tab" href="BASE">Tickets</a>
<a class="tab" href="BASEpipeline">Board</a>
<a class="tab" href="BASEagents">Agents</a>
<span id="live">connecting</span></nav>
<script>
document.querySelectorAll("nav .tab").forEach(a =>
  a.classList.toggle("on", a.pathname === location.pathname));
const esc = v => String(v ?? "").replace(/[&<>"]/g,
  c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"})[c]);
const usd = n => "$" + n.toFixed(2);
const compact = n => Intl.NumberFormat("en", {notation: "compact"}).format(n);
const minutes = s => s < 90 ? `${s}s` : `${Math.round(s / 60)}m`;
const TONE = {"running": "run", "waiting for a human": "warn",
  "halted": "bad", "review failed": "bad", "ready for testing": "ok",
  "reviewed": "ok"};
const pill = s => `<span class="pill ${TONE[s] ?? ""}">${esc(s)}</span>`;
const MONO = ["ts", "since", "started", "stage", "model"];
// Fetches `url`, showing in the nav whether the dashboard can reach it.
async function load(url) {
  const live = document.getElementById("live");
  try {
    const response = await fetch(url);
    live.className = "";
    live.textContent = "live · " + new Date().toLocaleTimeString();
    return response;
  } catch (error) {
    live.className = "off";
    live.textContent = "dashboard server unreachable";
    throw error;
  }
}
// A row's title links to its ticket page; `wrap` columns may wrap.
function table(rows, columns, wrap = []) {
  if (!rows.length) return '<p class="empty">None.</p>';
  const head = columns.map(([, label]) => `<th>${label}</th>`).join("");
  const cell = (row, key) => key === "title" && row.id
    ? `<a href="BASEticket/${encodeURIComponent(row.id)}">`
      + `${esc(row[key])}</a>`
    : key === "status" ? pill(row[key])
    : row[key] === "overdue" ? '<span class="overdue">overdue</span>'
    : esc(row[key]);
  const body = rows.map(row => "<tr>" + columns.map(([key]) => {
    const cls = wrap.includes(key) ? "wrap" : MONO.includes(key) ? "mono"
      : typeof row[key] === "number" ? "num" : "";
    return `<td class="${cls}">${cell(row, key)}</td>`;
  }).join("") + "</tr>").join("");
  return `<div class="card"><table><thead><tr>${head}</tr></thead>`
    + `<tbody>${body}</tbody></table></div>`;
}
</script>
"""


def _page(title: str, base: str, body: str) -> str:
    """Returns a page: the shared head and nav, then `body`.

    Args:
        title: The browser tab's title.
        base: The path back to the dashboard's root from this page.
        body: The page's own markup and script.
    """
    return _HEAD.replace("TITLE", title).replace("BASE", base) + body


_PAGE = _page(
    "Anton",
    "./",
    """
<main>
<p id="silent" class="banner bad" hidden>No events for a long time: the
poller may have stopped or hung.</p>
<div class="kpis">
  <div class="kpi"><small>Tickets today</small>
    <strong id="k-tickets" class="num">0</strong>
    <span id="k-tickets-sub"></span></div>
  <div class="kpi" id="k-waiting-box"><small>Waiting on you</small>
    <strong id="k-waiting" class="num">0</strong>
    <span id="k-waiting-sub"></span></div>
  <div class="kpi"><small>Spend today</small><strong id="k-spend" class="num">
    $0.00</strong><span>at API prices</span></div>
  <div class="kpi"><small>Tokens today</small><strong id="k-tokens" class="num">
    0</strong><span id="k-tokens-sub"></span></div>
</div>
<section><h2>Waiting for a human</h2><div id="queue"></div></section>
<div class="cols">
  <section><h2>Tickets</h2><div id="tickets"></div>
    <button id="more" hidden></button></section>
  <section><h2>Recent events</h2><div id="recent"></div></section>
</div>
</main>
<script>
const set = (id, text) => document.getElementById(id).textContent = text;
const PAGE_SIZE = 20;
let data, olderShown = 0;
const activeToday = r => r.last_event.startsWith(data.today);
const count = (rows, status) => rows.filter(r => r.status === status).length;
// Tickets active today, then as many older ones as were asked for.
function showTickets() {
  const rows = data.tickets.toSorted((a, b) =>
    b.started.localeCompare(a.started));
  const today = rows.filter(activeToday);
  const older = rows.filter(r => !activeToday(r));
  const hidden = older.length - olderShown;
  document.getElementById("tickets").innerHTML = table(
    [...today, ...older.slice(0, olderShown)].map(r =>
      ({...r, started: r.started.slice(0, 16), cost: usd(r.cost_usd)})),
    [["title", "Ticket"], ["started", "Started"], ["stage", "Stage"],
     ["status", "Status"], ["loop_backs", "Loop-backs"], ["cost", "Cost"]],
    ["title"]);
  const more = document.getElementById("more");
  more.hidden = hidden <= 0;
  more.textContent = `Show more (${hidden} older)`;
}
document.getElementById("more").onclick = () => {
  olderShown += PAGE_SIZE;
  showTickets();
};
async function refresh() {
  data = await (await load("api/summary")).json();
  const t = data.totals, rows = data.tickets.filter(activeToday);
  document.getElementById("silent").hidden = !data.silent;
  set("k-tickets", rows.length);
  set("k-tickets-sub", rows.length
    ? `${count(rows, "running")} running · ${count(rows, "halted")} halted`
    : "none active");
  const overdue = data.queue.filter(r => r.overdue).length;
  set("k-waiting", data.queue.length);
  set("k-waiting-sub", overdue ? `${overdue} overdue` : "none overdue");
  document.getElementById("k-waiting-box").classList.toggle("alert",
    data.queue.length > 0);
  set("k-spend", usd(t.cost_usd ?? 0));
  set("k-tokens", compact((t.tokens_in ?? 0) + (t.tokens_out ?? 0)));
  set("k-tokens-sub",
    `${compact(t.tokens_in ?? 0)} in · ${compact(t.tokens_out ?? 0)} out`);
  document.getElementById("queue").innerHTML = table(
    data.queue.map(r => ({...r, late: r.overdue ? "overdue" : ""})),
    [["title", "Ticket"], ["stage", "Stage"], ["since", "Waiting since"],
     ["late", ""]]);
  showTickets();
  document.getElementById("recent").innerHTML = data.recent.length
    ? '<div class="card feed">' + data.recent.map(e =>
      `<div><span class="mono" title="${esc(e.ts)}">`
      + `${esc(e.ts.slice(11, 19))}</span>`
      + `<span>${esc(e.event.replaceAll("_", " "))}</span>`
      + `<small>${esc(e.ticket)}${e.stage ? " · " + esc(e.stage) : ""}`
      + `</small></div>`).join("") + "</div>"
    : '<p class="empty">None.</p>';
}
refresh();
setInterval(refresh, 5000);
</script></body></html>
""",
)

_TICKET_PAGE = _page(
    "Ticket",
    "../",
    """
<main>
<div><h1 id="title">Ticket</h1>
<p id="summary" class="muted" style="margin: 6px 0 0"></p></div>
<section><h2>Cost per stage</h2><div id="stages"></div></section>
<section><h2>Stage documents</h2><div id="artifacts"></div></section>
<section><h2>Events, newest first</h2><div id="events"></div></section>
</main>
<script>
const id = location.pathname.split("/ticket/")[1];
const opened = new Set();
async function refresh() {
  const response = await load(`../api/ticket/${id}`);
  if (!response.ok) {
    document.getElementById("title").textContent = "No such ticket";
    return;
  }
  const t = await response.json();
  document.title = t.title || "Ticket";
  document.getElementById("title").textContent = t.title || t.id;
  document.getElementById("summary").innerHTML = `${pill(t.status)}`
    + ` · stage ${esc(t.stage ?? "none")} · `
    + `${compact(t.tokens_in)} tokens in · ${compact(t.tokens_out)} out`
    + ` · ${usd(t.cost_usd)} · ${t.loop_backs} loop-backs`;
  document.getElementById("stages").innerHTML = table(
    t.stages.map(s => ({...s, cost: usd(s.cost_usd)})),
    [["stage", "Stage"], ["runs", "Agent runs"], ["tokens_in", "Tokens in"],
     ["tokens_out", "Out"], ["cost", "Cost"], ["seconds", "Agent seconds"],
     ["tool_calls", "Tool calls"], ["tool_failures", "Failed"]]);
  // Keep the documents a reader opened open across refreshes.
  document.querySelectorAll("#artifacts details").forEach(d =>
    d.open ? opened.add(d.dataset.name) : opened.delete(d.dataset.name));
  document.getElementById("artifacts").innerHTML = t.artifacts.length
    ? '<div class="card">' + t.artifacts.map(a =>
      `<details data-name="${esc(a.name)}"`
      + `${opened.has(a.name) ? " open" : ""}><summary>${esc(a.name)}`
      + `</summary><pre>${esc(a.text)}</pre></details>`).join("") + "</div>"
    : '<p class="empty">None.</p>';
  document.getElementById("events").innerHTML = table(t.events,
    [["ts", "Time"], ["event", "Event"], ["stage", "Stage"],
     ["details", "Details"]], ["details"]);
}
refresh();
setInterval(refresh, 5000);
</script></body></html>
""",
)


_PIPELINE_PAGE = _page(
    "Board",
    "./",
    """
<main>
<p class="muted" style="margin: 0">Avg run is the stage itself, not gates or
human waits. Sent back counts loop-backs from the stage; rejected is how often
its gates asked for changes.</p>
<div class="board" id="board"></div>
</main>
<script>
async function refresh() {
  const columns = await (await load("api/pipeline")).json();
  document.getElementById("board").innerHTML = columns.map(c => {
    const stats = [
      c.runs ? `avg run ${minutes(Math.round(c.run_seconds / c.runs))}` : "",
      c.loop_backs ? `sent back ${c.loop_backs}×` : "",
      c.reviews ? `rejected ${c.rejections}/${c.reviews}` : "",
    ].filter(Boolean).join(" · ");
    const cards = c.tickets.map(t => `<div class="tile tile-${TONE[t.status]
      ?? ""}"><a href="ticket/${encodeURIComponent(t.id)}"><b>`
      + `${esc(t.title || t.id)}</b></a><div class="row">${pill(t.status)}`
      + `${t.loop_backs ? `<span>↺ ${t.loop_backs}</span>` : ""}`
      + `</div></div>`).join("");
    return `<section class="column"><header><b>${esc(c.stage)}`
      + `<span>${c.tickets.length}</span></b>`
      + `<small>${stats || "&nbsp;"}</small></header>`
      + `${cards || '<p class="empty">Nothing here.</p>'}</section>`;
  }).join("");
}
refresh();
setInterval(refresh, 5000);
</script></body></html>
""",
)


_AGENTS_PAGE = _page(
    "Agents",
    "./",
    """
<main>
<section><h2>Running now</h2><div id="running"></div></section>
<section><h2>By role and model</h2><div id="roles"></div></section>
<section><h2>Recent runs</h2><div id="recent"></div></section>
</main>
<script>
async function refresh() {
  const data = await (await load("api/agents")).json();
  document.getElementById("running").innerHTML = table(
    data.running.map(r => ({...r, for: minutes(r.seconds)})),
    [["title", "Ticket"], ["stage", "Stage"], ["role", "Role"],
     ["model", "Model"], ["started", "Started"], ["for", "Running for"]]);
  document.getElementById("roles").innerHTML = table(
    data.roles.map(r => ({...r, cost: usd(r.cost_usd),
      avg: minutes(Math.round(r.seconds / r.runs))})),
    [["role", "Role"], ["model", "Model"], ["runs", "Runs"],
     ["errors", "Errors"], ["avg", "Avg run"], ["tokens_in", "Tokens in"],
     ["tokens_out", "Out"], ["cost", "Cost"]]);
  document.getElementById("recent").innerHTML = table(
    data.recent.map(r => ({...r, cost: usd(r.cost_usd),
      took: minutes(r.seconds)})),
    [["ts", "Finished"], ["title", "Ticket"], ["stage", "Stage"],
     ["role", "Role"], ["model", "Model"], ["took", "Took"], ["cost", "Cost"],
     ["error", "Error"]], ["error"]);
}
refresh();
setInterval(refresh, 5000);
</script></body></html>
""",
)


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        html = "text/html; charset=utf-8"
        if self.path == "/api/summary":
            body = json.dumps(summary(logs.EVENTS_DB)).encode()
            kind = "application/json"
        elif self.path.startswith("/api/ticket/"):
            ticket_id = urllib.parse.unquote(
                self.path.removeprefix("/api/ticket/")
            )
            data = ticket(logs.EVENTS_DB, SCRATCH_ROOT, ticket_id)
            if data is None:
                self.send_error(404)
                return
            body, kind = json.dumps(data).encode(), "application/json"
        elif self.path == "/api/pipeline":
            body = json.dumps(pipeline(logs.EVENTS_DB)).encode()
            kind = "application/json"
        elif self.path == "/api/agents":
            body = json.dumps(agents(logs.EVENTS_DB)).encode()
            kind = "application/json"
        elif self.path == "/agents":
            body, kind = _AGENTS_PAGE.encode(), html
        elif self.path == "/pipeline":
            body, kind = _PIPELINE_PAGE.encode(), html
        elif self.path.startswith("/ticket/"):
            body, kind = _TICKET_PAGE.encode(), html
        elif self.path == "/":
            body, kind = _PAGE.encode(), html
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    """Serves the dashboard on this machine only."""
    server = http.server.ThreadingHTTPServer((HOST, PORT), _Handler)
    print(f"Dashboard: http://{HOST}:{PORT}/")
    server.serve_forever()


if __name__ == "__main__":
    main()
