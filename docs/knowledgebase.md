# Agentic SDLC — Knowledge Base

How agents know the current state of the system, decide which repo to change,
decide when to create a new service, and keep that knowledge fresh.

Companion to `build_steps.md`.

---

## Core principle

Agents never rely on training memory or guess about the codebase. Knowledge is:

- **Authoritative** — derived from the actual code / source of truth.
- **Machine-readable** — structured, fits in context.
- **Fresh** — regenerated deterministically, never drifts.
- **Curated where human judgment matters** — conventions, decisions.

The rule of thumb: **structured data → index and navigate; unstructured sprawl → RAG.**
Code is structured, so we index it. Accumulated wisdom (postmortems, decisions)
eventually isn't, so that is where RAG earns its place — later.

---

## The four artifacts

| Artifact | Scope | Produced by | Freshness | Purpose |
|---|---|---|---|---|
| `repo-map.yaml` | Across all repos | Curated + agent-updated | On responsibility change | Which repo/service owns what |
| `code-map.json` | Per repo | **Static analysis (no LLM)** | Regenerated in CI every merge | Structural index: files, symbols, deps |
| `AGENTS.md` / `CLAUDE.md` | Per repo | Curated + agent-updated | On architecture/convention change | Orientation, conventions, gotchas |
| RAG store (Phase 2) | Unstructured history | Embeddings | Periodic | Search past decisions/postmortems |

`code-map` is your always-fresh **table of contents**; live file reads are
**turning to the exact page**. RAG (later) is for the library's unstructured archives.

---

## Tier 1 — The code map (precomputed, always fresh)

A **structural** index built by parsing, not by an LLM. Per repo, committed as `code-map.json`.

### Schema (sketch)

```json
{
  "repo": "auth-service",
  "generated_at": "2026-08-05T00:00:00Z",
  "commit": "<sha>",
  "modules": [
    {
      "path": "auth/reset.py",
      "purpose": "Password reset flow",
      "symbols": [
        {
          "name": "request_reset",
          "kind": "function",
          "signature": "request_reset(email: str) -> ResetToken",
          "line": 42
        },
        {
          "name": "TokenService",
          "kind": "class",
          "methods": ["issue", "verify", "revoke"]
        }
      ],
      "imports": ["auth.tokens", "db.users"],
      "domain_concepts": ["password-reset", "tokens"]
    }
  ],
  "dependency_graph": {
    "auth/reset.py": ["auth/tokens.py", "db/users.py"]
  }
}
```

### How it's generated (deterministic, cheap, no tokens)

- **Python:** stdlib `ast`, or `tree-sitter`, or an LSP/symbol indexer (ctags).
- Extract: modules, exported symbols + signatures, import/dependency graph,
  domain-concept tags (from module names / docstrings / conventions).
- Output `code-map.json`, commit it.

### Why structural, not embeddings

- Structure is **small even when code is huge** — a large codebase's map fits in context.
- Parse-based regeneration is **trivial** (seconds in CI); re-embedding a whole codebase is not.
- It **can't drift** — derived from current code every merge.
- Code truth must be **exact**; vector "semantically similar" is a hallucination generator
  for "which signature do I call."

### Freshness

Regenerate in CI on every merge (a script) and commit. Never more stale than the last merge.

---

## Tier 2 — Targeted reading (live, exact)

Having used the map to identify the relevant slice, the agent reads **those specific
files** — current source, ground truth. This is surgical (a few files), not a full scan.

### Per-ticket flow

```
1. Read code-map.json         → shape of the repo (cheap, fresh)
2. Route: which files matter?  → map narrows e.g. 500k lines to ~5 files
3. Read those files live       → exact current state
4. Reason + make the change
```

The agent never scans the whole codebase. The map narrows; live reads give precision.
This is cheaper than naive RAG (no top-k chunks stuffed into every prompt) and exact.

---

## Tier 3 — RAG (Phase 2, unstructured history only)

Reserved for corpora that are large, unstructured, and non-code:

- design decisions, incident postmortems, RFCs
- "have we solved this before" across hundreds of closed tickets/PRs
- large external API docs referenced repeatedly

Architecture: a vector store (free-tier friendly, e.g. local Chroma/SQLite-backed)
over `docs/decisions/`, postmortems, and closed tickets, **exposed as a `search_knowledge`
tool** the routing/design agents can optionally call — not the backbone.

Trigger to build Phase 2: when structured navigation demonstrably isn't enough
(agents repeatedly lack historical context that isn't in code). Not before.

---

## repo-map.yaml — the cross-repo index

```yaml
services:
  auth-service:
    repo: git@github.com:you/auth-service.git
    language: python
    responsibility: "Authentication, sessions, password reset"
    owns: [users, sessions, tokens]      # domain concepts owned
    depends_on: [postgres, redis]
    api: "REST, /v1/auth/*"
  billing-service:
    repo: git@github.com:you/billing-service.git
    language: python
    responsibility: "Subscriptions, invoices, Stripe integration"
    owns: [subscriptions, invoices]
    depends_on: [postgres, stripe]
    api: "REST, /v1/billing/*"
```

The **routing agent** matches a ticket's `in_scope` + `technical_notes` against `owns`
to decide which repo(s) the change touches, and records the decision in the ticket
artifact. Wrong routing is exactly what the senior-agent gate catches.

---

## AGENTS.md / CLAUDE.md — per-repo orientation

Checked into each repo. Claude Code reads `CLAUDE.md` natively. Contents:

- architecture + key modules (the human-readable "why")
- conventions (structure, naming, testing patterns)
- how to run / test / build
- domain glossary
- invariants and gotchas not obvious from code

This orients the agent fast; **live code reading is still ground truth.** Index file +
live reads together is what prevents hallucination — never let an agent describe a
codebase from memory when it can read it.

---

## When to create a new service/repo

An architecture decision — **not fully autonomous.** Handled as a **decomposition
decision** in the design stage. The design agent proposes one of:

- **extend** an existing service — the **default**; bias hard toward this
- **new module** within an existing repo
- **new service/repo** — only when justified

### Criteria for a new service (all should hold)

- independent deployment lifecycle
- a distinct data store it fully owns
- no shared transactional boundary with existing services
- (often) different ownership / scaling profile

Put these in the design agent's prompt explicitly, so "new repo" isn't the lazy default
(agents love greenfield).

### Gating

**New-service proposals always hit both gates.** Wire the router so
`decision == new_service` forces `human.enabled = true` regardless of the global toggle.
Extending a service can be approved more cheaply; standing up a new repo is exactly the
high-stakes decision the human gate exists for.

---

## The Orientation step (check current state before changing)

A step at the **front of the code stage**:

1. Load `code-map.json` for the target repo.
2. Targeted reads of the relevant files (Tier 2).
3. Produce a **change plan** artifact: which files/symbols will be touched, current
   behavior there, intended change — **before writing any code**.
4. The change plan is reviewable — a natural checkpoint for the senior-agent gate to
   catch "wrong module" before a line changes.

This establishes current state and scopes the change first, cheaply, then edits surgically.

---

## Keeping the knowledge base fresh — the Knowledge Update stage

Most setups rot here. Fix: make the update a **mandatory pipeline stage with its own gate.**

After review/merge:

1. Agent diffs what actually changed (the merged PR).
2. Updates the affected artifacts:
   - `code-map.json` — **auto-regenerated in CI** (deterministic; not the agent's job).
   - `AGENTS.md`/`CLAUDE.md` — if architecture/conventions/modules changed.
   - `repo-map.yaml` — if responsibilities/ownership/deps shifted, or a new service was created.
   - `docs/decisions/` — a lightweight decision log capturing **why**, not just what.
3. The curated updates ship as a **small, reviewable PR** — a bad KB edit is worse than
   none, because every future agent trusts it.

**Hard gate:** a ticket cannot move from `In Review` to `In Testing` until the
knowledge-update PR is merged. That is what stops it being skipped.

### Derived-but-curated

- `code-map.json`: fully auto (parse-based). No curation needed.
- `repo-map.yaml`, `AGENTS.md`, `docs/decisions/`: agent proposes from the real diff,
  a gate keeps it honest. Fully-auto docs drift into noise; fully-manual docs go stale.

---

## Per-ticket artifacts vs. the knowledge base — keep them separate

- `.sdlc/tickets/<id>/` (spec.json, spec.md, design.md, change-plan.md) = **per-ticket working
  memory**, ephemeral.
- The knowledge base (repo-map, code-map, AGENTS.md, decisions) = **persistent, cross-ticket
  truth** about the system.

Feed the KB **into** each stage's context; write updates **back** to it only at the end.
Don't let per-ticket scratch leak into the permanent KB.

---

## Phasing summary

| Phase | What | When |
|---|---|---|
| **1 (now)** | repo-map.yaml + code-map.json (CI-generated) + AGENTS.md + live reads | Backbone from day one |
| **2 (later)** | RAG `search_knowledge` tool over unstructured history | Only when structured nav isn't enough |