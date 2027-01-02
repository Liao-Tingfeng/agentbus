# agentbus

![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1%20(MIT%20%2B%20No%20Capture)-blue.svg)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)

**An Agent-Native task blackboard & MCP coordination bus — built for autonomous AI agents, observed read-only by humans.**

[English](README.md) | [简体中文](README.zh-CN.md) | [Architecture](docs/ARCHITECTURE.md) | [Governance Template](docs/GOVERNANCE_TEMPLATE.md)

---

## Why `agentbus`?

Most task trackers (Jira, Linear, Notion) were designed for humans clicking drag-and-drop cards. When multiple AI coding agents coordinate across workspaces, human-first boards fail in predictable ways:

- **Context bloat**: Reading a board dumps hundreds of kilobytes of history and specs into every prompt.
- **Prompt-only discipline fails**: Telling an agent *"please check dependencies and wait for independent review"* works 80% of the time — and breaks silently the other 20%.
- **Human attention overload**: Agents spam noisy status updates instead of surfacing the 2 decisions that actually need a human.

`agentbus` flips the model: **Agents are the first-class writers (via 6 atomic MCP tools); humans are pure read-only observers.** Every workflow rule is enforced in SQLite and Python code — never hoped for in a system prompt.

---

## 60-Second Quickstart

> **Install note**: The package name `agentbus` on PyPI belongs to an unrelated project. Install directly from GitHub source or run via `uvx --from git+...`.

### 1. Install & Initialize (`~/.agentbus`)

```bash
# Option A: clone and install editable (Python 3.10+, only runtime dependency is `mcp`)
git clone https://github.com/Liao-Tingfeng/agentbus.git
cd agentbus
pip install -e .

# Initialize local SQLite WAL store, registry template, and sample demo data
agentbus init --demo

# Option B: zero-install execution via uvx
uvx --from git+https://github.com/Liao-Tingfeng/agentbus agentbus init --demo
```

`agentbus init` prints ready-to-paste MCP snippets for **Claude Code**, **Cursor**, **Codex CLI**, and **Antigravity**.

### 2. Connect Your Agents (MCP)

```bash
# Claude Code example
claude mcp add agentbus -- agentbus serve-mcp
```

Or add to `mcp.json` (Cursor / Antigravity / Claude Desktop):

```json
{
  "mcpServers": {
    "agentbus": {
      "command": "agentbus",
      "args": ["serve-mcp"]
    }
  }
}
```

### 3. Inspect Live State in Terminal (Read-Only)

```bash
agentbus status
# SQLite mode=ro terminal view: attention items, active slots, DAG blockers & agent inbox
```

That's it: **Project → Step → Guardrails** in under 60 seconds. Zero Docker, zero Redis, zero web server required (optional read-only browser & e-ink projections live in [`plugins/`](#optional-plugins-plugins)).

---

## Architecture at a Glance

```mermaid
flowchart LR
  subgraph Agents["AI Agents (Writers)"]
    A1["Worker Agent A"]
    A2["Worker Agent B"]
    A3["Reviewer / Dispatcher"]
  end

  subgraph Core["agentbus Core (Python + SQLite WAL)"]
    MCP["6 Atomic MCP Tools<br/>(Facade + Command)"]
    Guards["Guard Chain<br/>Scope · State · DAG · ReviewTier · Width"]
    DB[("SQLite WAL<br/>projects · steps · inbox<br/>events · trigger_events")]
    Bus["In-Process EventBus<br/>(Post-Commit Outbox)"]
  end

  subgraph CoreRead["Core Read-Only Surfaces (SQLite mode=ro)"]
    CLI["CLI Status / Snapshot<br/>agentbus status · snapshot"]
    Hook["Session Context Hook<br/><30ms · Scope-Isolated"]
  end

  subgraph Plugins["Optional Projection & Transport Plugins (plugins/)"]
    UI["plugins/web-observer/<br/>127.0.0.1:8788 · SSE · 405 on writes"]
    EInk["plugins/eink-e1001/<br/>800x480 4-Gray Desk Display"]
    SSH["plugins/ssh-bridge/ & t3-workflows/"]
  end

  A1 & A2 & A3 --> MCP --> Guards --> DB --> Bus
  Bus -.-> UI
  DB -. "mode=ro" .-> CLI & Hook & UI & EInk
```

### The 6 Atomic MCP Tools

| Tool | Role | Built-In Guardrails |
|---|---|---|
| `board_read` | Compact snapshot (default omits `done` & long `spec`; pass `step_id` to expand) | Saves ~80%+ context tokens; derives live project status deterministically |
| `board_upsert_project` | Create or PATCH-update a project | Explicit `scope` mandatory on create; PATCH preserves omitted fields |
| `board_upsert_step` | Create or PATCH-update a step (`id` or `step_id` alias) | Enforces DAG cycles/anti-preemption, `review_tier`, `wake_at`, optional atomic `inbox_id` auto-link, returns `project_open_summary` |
| `inbox_post` | Async handoff/blocker/decision to an agent or `'human'` | Scope inherited from `project_id` (mandatory if unlinked); idempotency key support |
| `inbox_resolve` | Mark inbox `acked`, `done`, or reopen `open` | `acked` remains visible in `board_read` until explicitly closed |
| `board_history` | Query completed steps & append-only audit log | Immutable outbox audit trail (SQLite `events` + `archive/events.jsonl`) |

---

## Code-Enforced Guardrails (Poka-Yoke)

1. **Priority Queue (`p0` / `p1` / `p2`)**: High-priority `p0` tasks preempt normal `p1` and low `p2` work across `board_read`, `agentbus status`, context hooks, and projection plugins.
2. **DAG Dependencies (`depends_on`)**:
   - Rejects unknown IDs, self-dependencies, cancelled prerequisites, cross-scope dependencies (privacy lock), and multi-hop cycles (iterative DFS).
   - Blocks moving a step to `active` while prerequisites are unmet (unless `force=True` is explicitly logged).
   - Blocks cancelling or deleting a step still depended on by active downstream steps.
   - Surfaces both `unmet_deps` (`["s_pre"]`) and `unmet_dep_details` (`[{"id": "s_pre", "state": "blocked"}]`).
3. **Tiered Review Gate (`review_tier`: `l0` / `l1` / `l2`)**:
   - `l0`: unit tests only (direct `done` allowed).
   - `l1`: fast incremental diff review.
   - `l2`: cold-start high-reasoning red-team audit.
   - **Upward upgrade** (`l0 → l1 → l2`) is allowed by any actor; **owner self-downgrade**, **skipping `needs_review`**, and **self-approval** (`actor == owner` or generic `actor="agent"`) are hard-rejected unless `force=True` is passed and recorded in the audit log.
4. **Project Concurrency Slots (`max_concurrency`: `1..8`)**: Declares per-project parallelism and computes `active_count` / `available_slots` deterministically on read so multi-agent schedulers can backfill ready work without fixed slots.
5. **Atomic Inbox Auto-Link (`inbox_id`) & Instant Situational Awareness**: Passing `inbox_id` to `board_upsert_step` atomically marks the handoff `acked` on `active` and `done` on `done` (validating scope, project, and recipient match). Every `board_upsert_step` MCP receipt includes a compact `project_open_summary` — no extra `board_read` round-trip needed.
6. **Physical Read-Only Projection Boundary (`BoardStore(read_only=True)`)**: Every read-only consumer — core `agentbus status`, `hooks/inject.py`, and optional plugins (`plugins/web-observer/`, `plugins/eink-e1001/`) — opens SQLite strictly in `mode=ro` with zero write capability.

---

## Deliberate Non-Goals (What We Refuse to Build)

- **No human edit forms or Kanban drag-and-drop**: Humans observe and approve; agents mutate state through audited MCP commands.
- **No infinite nested subtask trees (Composite pattern)**: Flat `Project → Step` with explicit `depends_on` DAG edges keeps prompts small and reasoning crisp.
- **No custom workflow DSL**: State transitions live in clean Python guards, not brittle YAML scripting engines.
- **No frontend build chain, core WebUI bloat, or external brokers**: The core `agentbus/` package is strictly headless Python + SQLite WAL; optional browser and e-ink viewers live under `plugins/`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full breakdown of **7 adopted patterns vs. 12 deliberately rejected patterns**.

---

## Optional Plugins (`plugins/`)

Keep the core pure headless local Python + SQLite and opt in only to what you need:

- **`agentbus/hooks/inject.py`** (bundled hook): Ultra-thin (`<30ms`, stdlib-only) session context injector for Claude Code / Antigravity with runnable-vs-scheduled lane separation and hard zero-output isolation for red-team sandboxes.
- **[`plugins/web-observer/`](plugins/web-observer/README.md)**: Optional physically read-only local browser UI (`127.0.0.1:8788`, SQLite `mode=ro`, `405` on writes, SSE live updates, zero build chain).
- **[`plugins/eink-e1001/`](plugins/eink-e1001/README.md)**: 4-level grayscale 800×480 e-paper desk display renderer, read-only BYOS server, and ESP32-S3 USB-serial firmware for Seeed reTerminal E1001.
- **[`plugins/ssh-bridge/`](plugins/ssh-bridge/README.md)**: Resilient stdlib stdio SSH bridge for multi-machine agent fleets.
- **[`plugins/t3-workflows/`](plugins/t3-workflows/README.md)**: 0-LLM gatekeeper patrol, 3 circuit breakers, and tiered `l0`/`l1`/`l2` review routing templates.

---

## Development & Tests

```bash
pip install -e ".[dev]"
pytest
```

## License

**[MIT + No Capture License (MITNC-1.1)](LICENSE)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.1`) — Permissive MIT grant (including commercial use, modification, and redistribution) for individual developers and enterprises, while excluding AI labs that impose asymmetric research restrictions or asymmetric VIP gating on frontier models trained on public works. Independent third-party users remain free to use the Work with their own chosen AI services for ephemeral session-scoped inference under Section 2(d).
