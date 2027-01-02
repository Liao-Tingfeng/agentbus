# agentbus Architecture

`agentbus` is designed around one guiding principle: **AI agents are the primary users; human interfaces are strictly read-only projections.**

Every architectural choice optimizes for **minimal token overhead**, **zero-dependency local reliability**, and **code-enforced invariants (Poka-yoke)** instead of fragile prompt instructions.

---

## 1. Lightweight CQRS + Transactional Outbox

`agentbus` separates write commands from read projections without introducing distributed brokers or separate databases:

```text
Write Side (ACID, BEGIN IMMEDIATE)                 Read Side (SQLite mode=ro)
───────────────────────────────────                ──────────────────────────
6 MCP Tools (Facade + Command)                     Core (Headless):
  └─> guards.py (Chain of Responsibility)            1. Compact board_read (omit done/spec)
        1. Scope & privacy isolation                 2. Terminal status (`agentbus status`)
        2. Declarative state transitions             3. Session Hook (`hooks/inject.py`, <30ms)
        3. DAG cycle + anti-preemption + lock      Optional Plugins (`plugins/`):
        4. review_tier (anti-bypass/self-approve)    4. Web Observer (`plugins/web-observer/`)
        5. Optional compact display width            5. E-Ink Display (`plugins/eink-e1001/`)
  └─> SQLite WAL tables + `events` Outbox row
  └─> COMMIT
  └─> archive/events.jsonl + in-process EventBus ──> instant SSE wakeup (plugins/web-observer)
```

### Key Properties
- **Single Source of Truth**: Project status (`waiting_human / active / review / blocked / planned`) is derived deterministically from non-terminal steps on read — eliminating dual-write drift between `projects.status` and `steps.state`.
- **Transactional Atomicity**: Optional `inbox_id` auto-linking (`active -> acked`, `done -> done`) executes inside the exact same `BEGIN IMMEDIATE` transaction as the step update.
- **Post-Commit Observer Isolation**: `EventBus.publish()` fires strictly *after* SQLite `COMMIT`, and catches subscriber exceptions so downstream renderers or SSE streams can never break core writes.
- **Cross-Process Consistency**: Because MCP tools, CLI scripts, and read-only projection plugins (`plugins/web-observer`, `plugins/eink-e1001`) run in separate OS processes, plugins combine optional in-process `EventBus` wakeups with O(1) SQLite `SELECT MAX(id) FROM events` fingerprint checks (`304 Not Modified` when unchanged).
- **Backward-Compatible Schema Evolution**: Canonical `projects.status` uses clean English enums (`blocked / active / review / planned / done / archived`), while read-only queries and writable migrations transparently map legacy localized databases with zero data loss.

---

## 2. Design Patterns: 7 Adopted vs. 12 Deliberately Rejected

A multi-agent infrastructure tool succeeds as much by **what it refuses to adopt** as by what it builds.

### 7 High-Leverage Patterns Adopted

| # | Pattern | Where Used | Why It Earns Its Keep |
|---|---|---|---|
| 1 | **Facade** | `mcp_server.py` (6 atomic tools) | Keeps the LLM tool surface tiny, stable, and cheap in every prompt. |
| 2 | **Command** | `BoardStore` write methods & CLI subcommands | Every state change is an explicit, auditable, idempotent verb with strict inputs. |
| 3 | **Chain of Responsibility** | `guards.py` | Composes independent write invariants (scope → state → DAG → review_tier → width) in a fixed, testable order. |
| 4 | **Declarative State Table** | `STATE_REQUIREMENTS` & `derive_project_status()` | Prevents illegal transitions (e.g., `waiting_time` without `wake_at`) and auto-cleans stale fields (`wake_at`, `completed_at`). |
| 5 | **Observer (`EventBus`)** | `events.py` → `plugins/` | Decouples core ledger commits from optional Web SSE, E-Ink redraws, and external triggers with zero core polling loops. |
| 6 | **Transactional Outbox** | `events` table + `archive/events.jsonl` | Guarantees every committed write produces an immutable audit trail and monotonic fingerprint. |
| 7 | **Lightweight CQRS** | Writable `BoardStore` vs. `read_only=True` projections | Enforces physical SQLite `mode=ro` on all human-facing surfaces (`agentbus status`, `hooks/inject`, `plugins/web-observer`, `plugins/eink-e1001`). |

### 12 Heavy Patterns Deliberately Rejected

| # | Rejected Pattern | Why We Refuse It |
|---|---|---|
| 1 | **Composite (Infinite Subtask Trees)** | Deep task trees explode context budgets, blur ownership, and break single-glance observability. Flat `Project → Step` + explicit `depends_on` DAG covers real dependencies cleanly. |
| 2 | **Interpreter / Custom Workflow DSL** | Homegrown YAML/JSON rule engines become an untestable second programming language. Keep rules in plain, unit-tested Python (`guards.py`). |
| 3 | **Heavy ORM (SQLAlchemy / Django ORM)** | Adds startup latency, migration ceremony, and obscures SQLite WAL locking semantics (`BEGIN IMMEDIATE` + `mode=ro`). Raw `sqlite3` is 100% stdlib and predictable. |
| 4 | **External Message Broker (Redis / RabbitMQ / Kafka)** | Forces daemon ops for a single-developer or small-fleet local tool. SQLite WAL + Outbox + `EventBus` handles thousands of agent events/sec with zero ops. |
| 5 | **Event Sourcing (Full Replay State)** | Reconstructing live state from event logs complicates reads and breaks simple SQL inspection. Current-state tables + append-only `events` outbox give 95% of the benefit at 10% of the complexity. |
| 6 | **Frontend SPA Build Chain (React / Vite / Node)** | Introduces `node_modules`, bundler rot, and XSS surface for a read-only viewer. Single-file SSR HTML + pure-DOM `textContent` JS works offline forever. |
| 7 | **Bidirectional Human Web Forms** | Turns a calm observation surface back into Jira and opens a browser write/CSRF attack surface. Humans direct agents via chat/CLI; agents write via MCP. |
| 8 | **Multi-Tenant Enterprise RBAC / OAuth** | Overkill for local/SSH agent fleets. Explicit `scope` isolation + `actor != owner` review checks solve the real failure modes cleanly. |
| 9 | **Abstract Factory / Dependency Injection Container** | Unnecessary indirection for an 8-module headless stdlib core. Plain constructor arguments (`base_dir`, `event_bus`, `read_only`) keep everything transparent. |
| 10 | **Distributed Consensus / Multi-Master Sync** | SQLite WAL on one authoritative host (optionally bridged via `plugins/ssh-bridge`) eliminates split-brain bugs completely. |
| 11 | **Implicit Storage-Layer Side Effects (Subprocess Popen in DB)** | Never spawn external commands inside DB write transactions. Emit a clean `DomainEvent` or explicit CLI trigger instead. |
| 12 | **Global Wildcard Prompt Rules** | Long system prompts degrade attention and drift. Enforce invariants in `guards.py` and keep session hook injection under ~180 tokens. |

---

## 3. Security & Privacy Boundaries

- **Scope Isolation**: Creating a project or unlinked inbox item without explicit `scope` is rejected (never defaults silently into `work`). Cross-scope `depends_on` and cross-scope `inbox_id` links are rejected.
- **Physical Read-Only UI Plugin**: `plugins/web-observer/server.py` lives outside core `agentbus/`, constructs `BoardStore(read_only=True)` (`file:...?mode=ro`), rejects `POST/PUT/PATCH/DELETE/OPTIONS` with `405`, binds loopback `127.0.0.1` unless `--allow-remote` is explicitly passed, sets `Content-Security-Policy: ... form-action 'none'`, escapes all SSR output via `html.escape`, and never uses `innerHTML`.
- **Linear-Time Secret Scrubbing**: External trigger event summaries and payloads pass through pre-capped (`32 KB`) JSON-AST / linear regex redaction (`sanitize.py`) before storage, while deterministic anomaly flags (`has_anomaly`, `is_critical`) are computed *before* redaction and `4 KB` truncation so critical signals are never lost.
- **Red-Team Cold-Start Isolation**: `hooks/inject.py` emits strictly zero bytes for denied paths (`redteam-sandbox`), delegated subagents, and cold-start audit prompts.
