"""SQLite WAL task blackboard store with transactional Outbox events and in-process EventBus.

- Write path runs the `agentbus.guards` Chain of Responsibility inside `BEGIN IMMEDIATE`.
- Every committed mutation appends an immutable audit row to `events` (and `archive/events.jsonl`)
  and publishes a `DomainEvent` to `self.event_bus` strictly post-commit.
- Read path supports `read_only=True` (SQLite `mode=ro`) and transparently handles both canonical
  English statuses (`blocked/active/review/planned/done/archived`) and legacy Chinese statuses.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentbus.events import DomainEvent, EventBus
from agentbus.guards import (
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_REVIEW_TIER,
    DEFAULT_STEP_PRIORITY,
    LEGACY_STATUS_TO_CANONICAL,
    STATE_REQUIREMENTS,
    TERMINAL_PROJECT_STATUSES,
    VALID_INBOX_KINDS,
    VALID_INBOX_PRIORITIES,
    VALID_INBOX_STATUSES,
    VALID_SCOPES,
    guard_inbox_human_work_text,
    guard_project_fields,
    guard_review_tier,
    guard_step_dates_and_display,
    guard_step_dependencies,
    guard_step_enums,
    normalize_actor,
    normalize_project_status,
    step_priority_rank,
    validate_max_concurrency,
)
from agentbus.sanitize import (
    WORK_HUMAN_ACTION_MAX_WIDTH,
    normalize_depends_on_input,
    parse_depends_on_json,
    truncate_visual_width,
    validate_iso_date,
    visual_width,
)
from agentbus.trigger_events import (
    ack_trigger_events as _ack_trigger_events,
    emit_trigger_event as _emit_trigger_event,
    list_pending_events as _list_pending_events,
)

DEFAULT_BASE_DIR = Path(os.environ.get("AGENTBUS_DIR", os.path.expanduser("~/.agentbus")))

_SUMMARY_STATE_ORDER = {
    "waiting_human": 0,
    "active": 1,
    "needs_review": 2,
    "blocked": 3,
    "waiting_time": 4,
    "planned": 5,
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _gen_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


def project_sort_key(proj: dict[str, Any]) -> tuple[int, int, str]:
    """Stable spatial sort key: all active projects strictly by (priority, id); terminal projects sink."""
    st = str(proj.get("derived_status") or proj.get("status") or "")
    norm = LEGACY_STATUS_TO_CANONICAL.get(st, st.lower())
    tier = 1 if norm in TERMINAL_PROJECT_STATUSES else 0
    return (tier, int(proj.get("priority", 50)), str(proj.get("id", "")))


def derive_project_status(stored_status: str, steps: list[dict[str, Any]]) -> str:
    """Deterministically derive live canonical English project status from non-terminal steps."""
    norm_stored = LEGACY_STATUS_TO_CANONICAL.get(str(stored_status or "").strip(), str(stored_status or "planned").strip().lower())
    if norm_stored in TERMINAL_PROJECT_STATUSES:
        return norm_stored
    open_states = {s.get("state") for s in steps if s.get("state") not in ("done", "cancelled")}
    if "waiting_human" in open_states and "active" not in open_states:
        return "waiting_human"
    if "active" in open_states:
        return "active"
    if "needs_review" in open_states:
        return "review"
    if "blocked" in open_states or "waiting_time" in open_states:
        return "blocked"
    if "planned" in open_states:
        return "planned"
    return norm_stored


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    track TEXT NOT NULL,
    scope TEXT NOT NULL CHECK(scope IN ('work', 'research', 'personal', 'quant')),
    status TEXT NOT NULL CHECK(status IN ('blocked', 'active', 'review', 'planned', 'done', 'archived')),
    goal TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 50,
    max_concurrency INTEGER NOT NULL DEFAULT 1 CHECK(max_concurrency >= 1 AND max_concurrency <= 8),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS steps (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK(state IN ('done', 'active', 'blocked', 'waiting_human', 'waiting_time', 'needs_review', 'planned', 'cancelled')),
    text TEXT NOT NULL,
    human_action TEXT NOT NULL DEFAULT '',
    due_date TEXT,
    wake_at TEXT,
    spec TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    artifact_ref TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'p1' CHECK(priority IN ('p0', 'p1', 'p2')),
    review_tier TEXT NOT NULL DEFAULT 'l0' CHECK(review_tier IN ('l0', 'l1', 'l2')),
    depends_on TEXT NOT NULL DEFAULT '[]',
    sort_order INTEGER NOT NULL DEFAULT 50,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS inbox (
    id TEXT PRIMARY KEY,
    from_agent TEXT NOT NULL,
    to_agent TEXT NOT NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    scope TEXT NOT NULL CHECK(scope IN ('work', 'research', 'personal', 'quant')),
    kind TEXT NOT NULL CHECK(kind IN ('handoff', 'blocker', 'review', 'decision', 'action')),
    priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('p0', 'normal')),
    text TEXT NOT NULL,
    artifact_ref TEXT NOT NULL DEFAULT '',
    due_date TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'acked', 'done')),
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    op TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trigger_events (
    id TEXT PRIMARY KEY,
    event_key TEXT UNIQUE NOT NULL,
    event_type TEXT NOT NULL CHECK(event_type IN ('thread.run_settled', 'job.failed', 'job.succeeded', 'system.alert')),
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK(scope IN ('work', 'research', 'personal', 'quant')),
    source TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'normal' CHECK(severity IN ('p0', 'normal')),
    summary TEXT NOT NULL,
    artifact_ref TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '',
    has_anomaly INTEGER NOT NULL DEFAULT 0 CHECK(has_anomaly IN (0, 1)),
    is_critical INTEGER NOT NULL DEFAULT 0 CHECK(is_critical IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'processed', 'suppressed')),
    created_at TEXT NOT NULL,
    processed_at TEXT,
    note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_steps_project ON steps(project_id, state, sort_order);
CREATE INDEX IF NOT EXISTS idx_steps_due ON steps(due_date) WHERE due_date IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_inbox_open ON inbox(status, to_agent, scope);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_trigger_events_pending ON trigger_events(status, project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_trigger_events_cooldown ON trigger_events(project_id, source, event_type, status, created_at);
"""


class BoardStore:
    """Thread/process-safe SQLite WAL store with Outbox audit log & post-commit EventBus."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        read_only: bool = False,
        event_bus: EventBus | None = None,
        enforce_work_width: bool = True,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else DEFAULT_BASE_DIR
        self.data_dir = self.base_dir / "data"
        self.state_dir = self.base_dir / "state"
        self.archive_dir = self.base_dir / "archive"
        self.db_path = self.data_dir / "board.db"
        self.events_jsonl = self.archive_dir / "events.jsonl"
        self.read_only = read_only
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self.enforce_work_width = enforce_work_width

        if not read_only:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            uri = f"file:{self.db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.row_factory = sqlite3.Row
        return conn

    def _migrate_projects_and_scopes_schema(self, conn: sqlite3.Connection) -> None:
        """Idempotently migrate legacy Chinese project statuses / narrower scope CHECK constraints."""
        p_row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'projects'").fetchone()
        if p_row and p_row["sql"]:
            ddl = p_row["sql"]
            p_cols = {c["name"] for c in conn.execute("PRAGMA table_info(projects)").fetchall()}
            needs_rebuild = ("'active'" not in ddl) or ("'research'" not in ddl)
            if needs_rebuild:
                mc_expr = "CASE WHEN max_concurrency BETWEEN 1 AND 8 THEN max_concurrency ELSE 1 END" if "max_concurrency" in p_cols else "1"
                conn.execute("PRAGMA foreign_keys=OFF;")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        CREATE TABLE projects_new (
                            id TEXT PRIMARY KEY,
                            name TEXT NOT NULL,
                            track TEXT NOT NULL,
                            scope TEXT NOT NULL CHECK(scope IN ('work', 'research', 'personal', 'quant')),
                            status TEXT NOT NULL CHECK(status IN ('blocked', 'active', 'review', 'planned', 'done', 'archived')),
                            goal TEXT NOT NULL DEFAULT '',
                            priority INTEGER NOT NULL DEFAULT 50,
                            max_concurrency INTEGER NOT NULL DEFAULT 1 CHECK(max_concurrency >= 1 AND max_concurrency <= 8),
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        f"""
                        INSERT INTO projects_new(id, name, track, scope, status, goal, priority, max_concurrency, updated_at)
                        SELECT id, name, track, scope,
                            CASE status
                                WHEN '已阻塞' THEN 'blocked'
                                WHEN '进行中' THEN 'active'
                                WHEN '待验证' THEN 'review'
                                WHEN '计划中' THEN 'planned'
                                WHEN '已完成' THEN 'done'
                                WHEN '已归档' THEN 'archived'
                                WHEN 'blocked' THEN 'blocked'
                                WHEN 'active' THEN 'active'
                                WHEN 'review' THEN 'review'
                                WHEN 'planned' THEN 'planned'
                                WHEN 'done' THEN 'done'
                                WHEN 'archived' THEN 'archived'
                                ELSE 'planned'
                            END,
                            goal, priority, {mc_expr}, updated_at
                        FROM projects
                        """
                    )
                    conn.execute("DROP TABLE projects")
                    conn.execute("ALTER TABLE projects_new RENAME TO projects")
                    conn.execute("COMMIT")
                except Exception:
                    self._safe_rollback(conn)
                    raise
                finally:
                    conn.execute("PRAGMA foreign_keys=ON;")
            elif "max_concurrency" not in p_cols:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "ALTER TABLE projects ADD COLUMN max_concurrency INTEGER NOT NULL DEFAULT 1 CHECK(max_concurrency >= 1 AND max_concurrency <= 8)"
                    )
                    conn.execute("COMMIT")
                except Exception:
                    self._safe_rollback(conn)
                    raise

        # Expand inbox & trigger_events scope CHECK to include 'research' when upgrading older DBs
        for tbl, create_sql, cols_csv in (
            (
                "inbox",
                """
                CREATE TABLE inbox_new (
                    id TEXT PRIMARY KEY,
                    from_agent TEXT NOT NULL,
                    to_agent TEXT NOT NULL,
                    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
                    scope TEXT NOT NULL CHECK(scope IN ('work', 'research', 'personal', 'quant')),
                    kind TEXT NOT NULL CHECK(kind IN ('handoff', 'blocker', 'review', 'decision', 'action')),
                    priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('p0', 'normal')),
                    text TEXT NOT NULL,
                    artifact_ref TEXT NOT NULL DEFAULT '',
                    due_date TEXT,
                    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'acked', 'done')),
                    idempotency_key TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                )
                """,
                "id, from_agent, to_agent, project_id, scope, kind, priority, text, artifact_ref, due_date, status, idempotency_key, created_at, resolved_at",
            ),
            (
                "trigger_events",
                """
                CREATE TABLE trigger_events_new (
                    id TEXT PRIMARY KEY,
                    event_key TEXT UNIQUE NOT NULL,
                    event_type TEXT NOT NULL CHECK(event_type IN ('thread.run_settled', 'job.failed', 'job.succeeded', 'system.alert')),
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    scope TEXT NOT NULL CHECK(scope IN ('work', 'research', 'personal', 'quant')),
                    source TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'normal' CHECK(severity IN ('p0', 'normal')),
                    summary TEXT NOT NULL,
                    artifact_ref TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '',
                    has_anomaly INTEGER NOT NULL DEFAULT 0 CHECK(has_anomaly IN (0, 1)),
                    is_critical INTEGER NOT NULL DEFAULT 0 CHECK(is_critical IN (0, 1)),
                    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'processed', 'suppressed')),
                    created_at TEXT NOT NULL,
                    processed_at TEXT,
                    note TEXT NOT NULL DEFAULT ''
                )
                """,
                "id, event_key, event_type, project_id, scope, source, severity, summary, artifact_ref, payload, has_anomaly, is_critical, status, created_at, processed_at, note",
            ),
        ):
            r = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (tbl,)).fetchone()
            if r and r["sql"] and "'research'" not in r["sql"]:
                tcols = {c["name"] for c in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if tbl == "trigger_events":
                    sel_exprs = [
                        c if c in tcols else ("0" if c in ("has_anomaly", "is_critical") else "''")
                        for c in [x.strip() for x in cols_csv.split(",")]
                    ]
                else:
                    sel_exprs = [
                        c if c in tcols else ("NULL" if c == "due_date" else "''")
                        for c in [x.strip() for x in cols_csv.split(",")]
                    ]
                conn.execute("PRAGMA foreign_keys=OFF;")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(create_sql)
                    conn.execute(f"INSERT INTO {tbl}_new({cols_csv}) SELECT {', '.join(sel_exprs)} FROM {tbl}")
                    conn.execute(f"DROP TABLE {tbl}")
                    conn.execute(f"ALTER TABLE {tbl}_new RENAME TO {tbl}")
                    conn.execute("COMMIT")
                except Exception:
                    self._safe_rollback(conn)
                    raise
                finally:
                    conn.execute("PRAGMA foreign_keys=ON;")

    def _migrate_steps_schema(self, conn: sqlite3.Connection) -> None:
        """Idempotently migrate legacy steps table to 8 states + spec/wake_at/human_action/priority/review_tier/depends_on."""
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'steps'").fetchone()
        if not row or not row["sql"]:
            return
        ddl = row["sql"]
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(steps)").fetchall()}
        has_all_states = all(f"'{st}'" in ddl for st in ("done", "active", "blocked", "waiting_human", "waiting_time", "needs_review", "planned", "cancelled"))

        if has_all_states and "spec" in cols and "wake_at" in cols:
            missing = [c for c in ("human_action", "priority", "review_tier", "depends_on") if c not in cols]
            if missing:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if "human_action" not in cols:
                        conn.execute("ALTER TABLE steps ADD COLUMN human_action TEXT NOT NULL DEFAULT ''")
                    if "priority" not in cols:
                        conn.execute("ALTER TABLE steps ADD COLUMN priority TEXT NOT NULL DEFAULT 'p1' CHECK(priority IN ('p0', 'p1', 'p2'))")
                    if "review_tier" not in cols:
                        conn.execute("ALTER TABLE steps ADD COLUMN review_tier TEXT NOT NULL DEFAULT 'l0' CHECK(review_tier IN ('l0', 'l1', 'l2'))")
                    if "depends_on" not in cols:
                        conn.execute("ALTER TABLE steps ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]'")
                    conn.execute("COMMIT")
                except Exception:
                    self._safe_rollback(conn)
                    raise
            conn.execute("CREATE INDEX IF NOT EXISTS idx_steps_wake ON steps(wake_at) WHERE wake_at IS NOT NULL")
            return

        spec_expr = "COALESCE(spec, '')" if "spec" in cols else "''"
        wake_expr = "wake_at" if "wake_at" in cols else "NULL"
        ha_expr = "COALESCE(human_action, '')" if "human_action" in cols else "''"
        prio_expr = "CASE WHEN priority IN ('p0', 'p1', 'p2') THEN priority ELSE 'p1' END" if "priority" in cols else "'p1'"
        rt_expr = "CASE WHEN review_tier IN ('l0', 'l1', 'l2') THEN review_tier ELSE 'l0' END" if "review_tier" in cols else "'l0'"
        dep_expr = "COALESCE(depends_on, '[]')" if "depends_on" in cols else "'[]'"

        conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE steps_new (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    state TEXT NOT NULL CHECK(state IN ('done', 'active', 'blocked', 'waiting_human', 'waiting_time', 'needs_review', 'planned', 'cancelled')),
                    text TEXT NOT NULL,
                    human_action TEXT NOT NULL DEFAULT '',
                    due_date TEXT,
                    wake_at TEXT,
                    spec TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    artifact_ref TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'p1' CHECK(priority IN ('p0', 'p1', 'p2')),
                    review_tier TEXT NOT NULL DEFAULT 'l0' CHECK(review_tier IN ('l0', 'l1', 'l2')),
                    depends_on TEXT NOT NULL DEFAULT '[]',
                    sort_order INTEGER NOT NULL DEFAULT 50,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
                """
            )
            conn.execute(
                f"""
                INSERT INTO steps_new(
                    id, project_id, state, text, human_action, due_date, wake_at, spec, owner, artifact_ref, priority, review_tier, depends_on, sort_order, updated_at, completed_at
                )
                SELECT id, project_id, state, text, {ha_expr}, due_date, {wake_expr}, {spec_expr}, owner, artifact_ref, {prio_expr}, {rt_expr}, {dep_expr}, sort_order, updated_at, completed_at
                FROM steps
                """
            )
            conn.execute("DROP TABLE steps")
            conn.execute("ALTER TABLE steps_new RENAME TO steps")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_steps_project ON steps(project_id, state, sort_order)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_steps_due ON steps(due_date) WHERE due_date IS NOT NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_steps_wake ON steps(wake_at) WHERE wake_at IS NOT NULL")
            fk_issues = conn.execute("PRAGMA foreign_key_check(steps)").fetchall()
            if fk_issues:
                raise sqlite3.IntegrityError(f"Foreign key check failed after steps migration: {fk_issues}")
            conn.execute("COMMIT")
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON;")

    def _migrate_inbox_schema(self, conn: sqlite3.Connection) -> None:
        """Idempotently add optional `due_date` column to `inbox` for standalone dated ad-hoc todos."""
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(inbox)").fetchall()}
        if cols and "due_date" not in cols:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ALTER TABLE inbox ADD COLUMN due_date TEXT")
                conn.execute("COMMIT")
            except Exception:
                self._safe_rollback(conn)
                raise
        conn.execute("CREATE INDEX IF NOT EXISTS idx_inbox_due ON inbox(due_date) WHERE due_date IS NOT NULL")

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(SCHEMA_SQL)
            self._migrate_projects_and_scopes_schema(conn)
            self._migrate_steps_schema(conn)
            self._migrate_inbox_schema(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_steps_wake ON steps(wake_at) WHERE wake_at IS NOT NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_inbox_open ON inbox(status, to_agent, scope)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trigger_events_pending ON trigger_events(status, project_id, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trigger_events_cooldown ON trigger_events(project_id, source, event_type, status, created_at)")
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
        finally:
            conn.close()

    @staticmethod
    def _safe_rollback(conn: sqlite3.Connection) -> None:
        if conn.in_transaction:
            conn.execute("ROLLBACK")

    def _record_event(
        self,
        conn: sqlite3.Connection,
        actor: str,
        entity_type: str,
        entity_id: str,
        op: str,
        payload: dict[str, Any],
    ) -> DomainEvent:
        ts = utc_now_iso()
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        cur = conn.execute(
            "INSERT INTO events(ts, actor, entity_type, entity_id, op, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
            (ts, actor, entity_type, entity_id, op, payload_json),
        )
        ev_id = int(cur.lastrowid) if cur.lastrowid is not None else None
        return DomainEvent(
            id=ev_id,
            ts=ts,
            actor=actor,
            entity_type=entity_type,
            entity_id=entity_id,
            op=op,
            payload=payload,
            fingerprint=str(ev_id or 0),
        )

    def _finalize_event(self, ev: DomainEvent) -> None:
        """Append to JSONL archive and publish on in-process EventBus strictly AFTER SQLite COMMIT."""
        try:
            with open(self.events_jsonl, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            pass
        self.event_bus.publish(ev)

    @staticmethod
    def _find_active_dependents(conn: sqlite3.Connection, target_step_id: str) -> list[str]:
        dependents: list[str] = []
        for r in conn.execute(
            "SELECT id, depends_on FROM steps WHERE state NOT IN ('done', 'cancelled') AND depends_on != '[]' AND id != ?",
            (target_step_id,),
        ).fetchall():
            if target_step_id in parse_depends_on_json(r["depends_on"]):
                dependents.append(r["id"])
        return sorted(dependents)

    @staticmethod
    def _build_project_open_summary(
        conn: sqlite3.Connection,
        project_id: str,
        stored_status: str,
        all_step_states: dict[str, str],
        *,
        limit: int = 8,
    ) -> dict[str, Any]:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, state, text, priority, review_tier, depends_on, sort_order, updated_at "
                "FROM steps WHERE project_id = ? AND state != 'cancelled'",
                (project_id,),
            ).fetchall()
        ]
        derived = derive_project_status(stored_status, rows)
        open_steps = [r for r in rows if r["state"] != "done"]
        open_steps.sort(
            key=lambda s: (
                _SUMMARY_STATE_ORDER.get(s["state"], 9),
                step_priority_rank(s.get("priority")),
                int(s.get("sort_order", 50)),
                str(s.get("id", "")),
            )
        )
        compact: list[dict[str, Any]] = []
        for s in open_steps[:limit]:
            deps = parse_depends_on_json(s.get("depends_on"))
            unmet = [{"id": d, "state": all_step_states.get(d, "missing")} for d in deps if all_step_states.get(d) != "done"]
            item: dict[str, Any] = {
                "id": s["id"],
                "state": s["state"],
                "priority": s.get("priority", DEFAULT_STEP_PRIORITY),
                "review_tier": s.get("review_tier", DEFAULT_REVIEW_TIER),
                "is_ready": len(unmet) == 0,
                "text": s["text"],
            }
            if unmet:
                item["unmet_dep_details"] = unmet
            compact.append(item)
        p_meta = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        mc = int(p_meta["max_concurrency"]) if (p_meta and "max_concurrency" in p_meta.keys() and p_meta["max_concurrency"] is not None) else DEFAULT_MAX_CONCURRENCY
        active_count = sum(1 for r in rows if r["state"] == "active")
        return {
            "project_id": project_id,
            "status": derived,
            "open_count": len(open_steps),
            "max_concurrency": mc,
            "active_count": active_count,
            "available_slots": max(0, mc - active_count),
            "steps": compact,
        }

    # --- Config ---
    def set_config(self, key: str, value: str) -> None:
        if self.read_only:
            raise PermissionError("Read-only store cannot write")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO config(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            conn.execute("COMMIT")
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()

    def get_config(self, key: str, default: str = "") -> str:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default
        finally:
            conn.close()

    # --- Write Commands ---
    def upsert_project(
        self,
        *,
        id: str = "",
        name: str | None = None,
        track: str | None = None,
        scope: str | None = None,
        status: str | None = None,
        goal: str | None = None,
        priority: int | None = None,
        max_concurrency: int | None = None,
        actor: str = "agent",
    ) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("Read-only store cannot write")
        proj_id = id.strip() or _gen_id("p")
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM projects WHERE id = ?", (proj_id,)).fetchone()
            if existing is None:
                if not scope or not scope.strip():
                    raise ValueError(
                        f"Creating project '{proj_id}' requires explicit `scope` ({', '.join(VALID_SCOPES)}); "
                        "never defaults implicitly into 'work'."
                    )
                final_name = (name or "").strip()
                final_track = (track or "").strip()
                final_scope = scope.strip().lower()
                final_status = "active" if status is None else status.strip()
                final_goal = (goal or "").strip()
                final_priority = 50 if priority is None else int(priority)
                final_mc = DEFAULT_MAX_CONCURRENCY if max_concurrency is None else validate_max_concurrency(max_concurrency)
                op = "create"
            else:
                final_name = existing["name"] if name is None else name.strip()
                final_track = existing["track"] if track is None else track.strip()
                final_scope = existing["scope"] if scope is None else scope.strip().lower()
                if final_scope != existing["scope"]:
                    raise ValueError(
                        f"Cannot change scope of existing project '{proj_id}' from '{existing['scope']}' to '{final_scope}'; "
                        "create a new project in the target scope instead to preserve scope isolation."
                    )
                final_status = existing["status"] if status is None else status.strip()
                final_goal = existing["goal"] if goal is None else goal.strip()
                final_priority = existing["priority"] if priority is None else int(priority)
                prev_mc = int(existing["max_concurrency"]) if ("max_concurrency" in existing.keys() and existing["max_concurrency"] is not None) else DEFAULT_MAX_CONCURRENCY
                final_mc = prev_mc if max_concurrency is None else validate_max_concurrency(max_concurrency)
                op = "update"

            canonical_status = guard_project_fields(
                name=final_name,
                track=final_track,
                scope=final_scope,
                status=final_status,
                is_create=existing is None,
                name_provided=name is not None,
                track_provided=track is not None,
                max_concurrency=final_mc,
                enforce_work_width=self.enforce_work_width,
            )

            conn.execute(
                """
                INSERT INTO projects(id, name, track, scope, status, goal, priority, max_concurrency, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    track=excluded.track,
                    scope=excluded.scope,
                    status=excluded.status,
                    goal=excluded.goal,
                    priority=excluded.priority,
                    max_concurrency=excluded.max_concurrency,
                    updated_at=excluded.updated_at
                """,
                (proj_id, final_name, final_track, final_scope, canonical_status, final_goal, final_priority, final_mc, now),
            )
            row = dict(conn.execute("SELECT * FROM projects WHERE id = ?", (proj_id,)).fetchone())
            ev = self._record_event(conn, actor, "project", proj_id, op, row)
            conn.execute("COMMIT")
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()
        self._finalize_event(ev)
        return row

    def upsert_step(
        self,
        *,
        project_id: str,
        text: str | None = None,
        human_action: str | None = None,
        state: str | None = None,
        due_date: str | None = None,
        wake_at: str | None = None,
        spec: str | None = None,
        owner: str | None = None,
        artifact_ref: str | None = None,
        priority: str | None = None,
        review_tier: str | None = None,
        depends_on: list[str] | str | None = None,
        inbox_id: str = "",
        force: bool = False,
        sort_order: int | None = None,
        id: str = "",
        step_id: str = "",
        actor: str = "agent",
        include_project_summary: bool = False,
    ) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("Read-only store cannot write")
        id_clean = (id or "").strip()
        step_id_clean = (step_id or "").strip()
        if id_clean and step_id_clean and id_clean != step_id_clean:
            raise ValueError(f"Conflicting 'id' ('{id_clean}') and 'step_id' ('{step_id_clean}') arguments; pass only one or identical values")
        resolved_step_id = id_clean or step_id_clean or _gen_id("s")
        project_id = project_id.strip()
        inbox_id_clean = (inbox_id or "").strip()
        now = utc_now_iso()

        events_to_emit: list[DomainEvent] = []
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            proj = conn.execute("SELECT id, scope, status FROM projects WHERE id = ?", (project_id,)).fetchone()
            if not proj:
                raise ValueError(f"Unknown project_id '{project_id}'")
            proj_scope = proj["scope"]
            existing = conn.execute("SELECT * FROM steps WHERE id = ?", (resolved_step_id,)).fetchone()

            if existing is None:
                prev_state = None
                prev_review_tier = None
                prev_owner = ""
                final_text = (text or "").strip()
                final_human_action = (human_action or "").strip()
                final_state = (state or "active").strip()
                final_due = (due_date or "").strip() or None
                final_wake = (wake_at or "").strip() or None
                final_spec = (spec or "").strip()
                final_owner = (owner or "").strip()
                final_artifact = (artifact_ref or "").strip()
                final_priority = DEFAULT_STEP_PRIORITY if priority is None else priority.strip().lower()
                final_review_tier = DEFAULT_REVIEW_TIER if review_tier is None else review_tier.strip().lower()
                final_depends_on = [] if depends_on is None else normalize_depends_on_input(depends_on)
                final_sort = 50 if sort_order is None else int(sort_order)
                op = "create"
            else:
                prev_state = existing["state"]
                prev_review_tier = (existing["review_tier"] or DEFAULT_REVIEW_TIER).strip().lower()
                prev_owner = existing["owner"] or ""
                final_text = existing["text"] if text is None else text.strip()
                final_human_action = existing["human_action"] if human_action is None else human_action.strip()
                final_state = existing["state"] if state is None else state.strip()
                final_due = existing["due_date"] if due_date is None else (due_date.strip() or None)
                final_wake = existing["wake_at"] if wake_at is None else (wake_at.strip() or None)
                final_spec = existing["spec"] if spec is None else spec.strip()
                final_owner = existing["owner"] if owner is None else owner.strip()
                final_artifact = existing["artifact_ref"] if artifact_ref is None else artifact_ref.strip()
                final_priority = (existing["priority"] or DEFAULT_STEP_PRIORITY) if priority is None else priority.strip().lower()
                final_review_tier = prev_review_tier if review_tier is None else review_tier.strip().lower()
                final_depends_on = (
                    parse_depends_on_json(existing["depends_on"])
                    if depends_on is None
                    else normalize_depends_on_input(depends_on)
                )
                final_sort = existing["sort_order"] if sort_order is None else int(sort_order)
                op = "update"

            # Guard 1: Enums + backfill empty owner when submitting to needs_review (closes empty-owner self-approval)
            guard_step_enums(text=final_text, state=final_state, priority=final_priority, review_tier=final_review_tier)
            if final_state == "needs_review" and not final_owner and normalize_actor(actor) not in ("", "agent"):
                final_owner = actor.strip()

            # Cross-scope reparenting check: cannot move step to another scope if downstream steps in old scope depend on it
            if existing is not None and existing["project_id"] != project_id:
                old_proj = conn.execute("SELECT scope FROM projects WHERE id = ?", (existing["project_id"],)).fetchone()
                if old_proj and old_proj["scope"] != proj_scope:
                    cross_dependents: list[str] = []
                    for r in conn.execute(
                        "SELECT s.id, s.depends_on, p.scope AS dep_scope FROM steps s "
                        "JOIN projects p ON s.project_id = p.id WHERE s.depends_on != '[]' AND s.id != ?",
                        (resolved_step_id,),
                    ).fetchall():
                        if r["dep_scope"] != proj_scope and resolved_step_id in parse_depends_on_json(r["depends_on"]):
                            cross_dependents.append(f"{r['id']}({r['dep_scope']})")
                    if cross_dependents:
                        raise ValueError(
                            f"Cannot move step '{resolved_step_id}' to scope '{proj_scope}': referenced as prerequisite "
                            f"by step(s) in another scope {sorted(cross_dependents)}"
                        )

            # Guard 2: DAG integrity, cross-scope privacy, anti-preemption & downstream cancel lock
            dep_states: dict[str, str] = {}
            dep_scopes: dict[str, str] = {}
            all_adjacency: dict[str, list[str]] = {resolved_step_id: list(final_depends_on)}
            if final_depends_on:
                ph = ",".join("?" for _ in final_depends_on)
                for r in conn.execute(
                    f"SELECT s.id, s.state, p.scope AS dep_scope FROM steps s JOIN projects p ON s.project_id = p.id WHERE s.id IN ({ph})",
                    final_depends_on,
                ).fetchall():
                    dep_states[r["id"]] = r["state"]
                    dep_scopes[r["id"]] = r["dep_scope"]
                if existing is None or depends_on is not None or existing["project_id"] != project_id:
                    for r in conn.execute(
                        "SELECT id, depends_on FROM steps WHERE depends_on != '[]' AND id != ?",
                        (resolved_step_id,),
                    ).fetchall():
                        all_adjacency[r["id"]] = parse_depends_on_json(r["depends_on"])

            active_dependents = (
                self._find_active_dependents(conn, resolved_step_id)
                if existing is not None and final_state == "cancelled" and prev_state != "cancelled"
                else []
            )
            unmet_deps, unmet_dep_details, dep_forced = guard_step_dependencies(
                step_id=resolved_step_id,
                proj_scope=proj_scope,
                is_create=existing is None,
                depends_on_provided=depends_on is not None,
                reparented=existing is not None and existing["project_id"] != project_id,
                final_depends_on=final_depends_on,
                dep_states=dep_states,
                dep_scopes=dep_scopes,
                all_adjacency=all_adjacency,
                prev_state=prev_state,
                final_state=final_state,
                active_dependents=active_dependents,
                force=force,
            )

            # Guard 3: Review-tier Poka-yoke
            rt_forced = guard_review_tier(
                step_id=resolved_step_id,
                is_create=existing is None,
                prev_state=prev_state,
                final_state=final_state,
                prev_review_tier=prev_review_tier,
                final_review_tier=final_review_tier,
                prev_owner=prev_owner,
                final_owner=final_owner,
                actor=actor,
                force=force,
            )
            forced_override = dep_forced or rt_forced

            # Declarative transition side-effect cleanup BEFORE date validation
            if prev_state == "waiting_time" and final_state != "waiting_time" and wake_at is None:
                final_wake = None

            completed_at = None
            req = STATE_REQUIREMENTS.get(final_state, {})
            if req.get("sets_completed_at"):
                completed_at = existing["completed_at"] if existing and existing["completed_at"] else now
            if req.get("clears_wake_at"):
                final_wake = None

            # Guard 4: Dates & optional work display-width guard
            guard_step_dates_and_display(
                proj_scope=proj_scope,
                is_create=existing is None,
                prev_state=prev_state,
                final_state=final_state,
                final_text=final_text,
                final_human_action=final_human_action,
                final_due=final_due,
                final_wake=final_wake,
                text_provided=text is not None,
                human_action_provided=human_action is not None,
                enforce_work_width=self.enforce_work_width,
            )

            # Optional one-way inbox_id auto-link (validated & applied inside the SAME transaction)
            linked_inbox_info: dict[str, Any] | None = None
            if inbox_id_clean:
                ib = conn.execute("SELECT * FROM inbox WHERE id = ?", (inbox_id_clean,)).fetchone()
                if not ib:
                    raise ValueError(f"Unknown inbox_id '{inbox_id_clean}'")
                if ib["scope"] != proj_scope:
                    raise ValueError(
                        f"Cross-scope inbox_id link forbidden: inbox '{inbox_id_clean}' is in scope '{ib['scope']}', "
                        f"step project '{project_id}' is in scope '{proj_scope}'"
                    )
                if ib["project_id"] and ib["project_id"] != project_id:
                    raise ValueError(
                        f"Mismatched inbox_id project: inbox '{inbox_id_clean}' belongs to project '{ib['project_id']}', "
                        f"not '{project_id}'"
                    )
                to_norm = normalize_actor(ib["to_agent"])
                actor_norm = normalize_actor(actor)
                owner_norms = {x for x in (normalize_actor(prev_owner), normalize_actor(final_owner)) if x}
                if to_norm == "human":
                    if actor_norm != "human":
                        raise ValueError(
                            f"Cannot auto-link human inbox '{inbox_id_clean}' from non-human actor '{actor}'"
                        )
                elif to_norm and actor_norm not in (to_norm, "human") and to_norm not in owner_norms:
                    raise ValueError(
                        f"Inbox '{inbox_id_clean}' is addressed to '{ib['to_agent']}', which does not match "
                        f"actor '{actor}' or step owner '{final_owner or prev_owner}'"
                    )

                new_ib_status = ib["status"]
                if final_state == "active" and ib["status"] == "open":
                    new_ib_status = "acked"
                elif final_state == "done" and ib["status"] in ("open", "acked"):
                    new_ib_status = "done"

                changed = new_ib_status != ib["status"]
                if changed:
                    resolved_at = now if new_ib_status == "done" else None
                    conn.execute(
                        "UPDATE inbox SET status = ?, resolved_at = ? WHERE id = ?",
                        (new_ib_status, resolved_at, inbox_id_clean),
                    )
                    ib_ev = self._record_event(
                        conn,
                        actor,
                        "inbox",
                        inbox_id_clean,
                        f"mark_{new_ib_status}",
                        {
                            "status": new_ib_status,
                            "scope": ib["scope"],
                            "project_id": ib["project_id"],
                            "note": f"auto-linked from step:{resolved_step_id}",
                            "text": ib["text"],
                        },
                    )
                    events_to_emit.append(ib_ev)
                linked_inbox_info = {"id": inbox_id_clean, "status": new_ib_status, "changed": changed}

            depends_json = json.dumps(final_depends_on, ensure_ascii=False, separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO steps(
                    id, project_id, state, text, human_action, due_date, wake_at, spec, owner,
                    artifact_ref, priority, review_tier, depends_on, sort_order, updated_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    project_id=excluded.project_id,
                    state=excluded.state,
                    text=excluded.text,
                    human_action=excluded.human_action,
                    due_date=excluded.due_date,
                    wake_at=excluded.wake_at,
                    spec=excluded.spec,
                    owner=excluded.owner,
                    artifact_ref=excluded.artifact_ref,
                    priority=excluded.priority,
                    review_tier=excluded.review_tier,
                    depends_on=excluded.depends_on,
                    sort_order=excluded.sort_order,
                    updated_at=excluded.updated_at,
                    completed_at=excluded.completed_at
                """,
                (
                    resolved_step_id,
                    project_id,
                    final_state,
                    final_text,
                    final_human_action,
                    final_due,
                    final_wake,
                    final_spec,
                    final_owner,
                    final_artifact,
                    final_priority,
                    final_review_tier,
                    depends_json,
                    final_sort,
                    now,
                    completed_at,
                ),
            )
            conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
            row = dict(conn.execute("SELECT * FROM steps WHERE id = ?", (resolved_step_id,)).fetchone())
            row["depends_on"] = final_depends_on
            row["unmet_deps"] = unmet_deps
            row["unmet_dep_details"] = unmet_dep_details
            row["is_ready"] = len(unmet_deps) == 0
            if linked_inbox_info is not None:
                row["linked_inbox"] = linked_inbox_info
            if include_project_summary:
                all_states = {r["id"]: r["state"] for r in conn.execute("SELECT id, state FROM steps").fetchall()}
                row["project_open_summary"] = self._build_project_open_summary(
                    conn, project_id, proj["status"], all_states
                )

            ev_payload = {**row, "forced": True} if forced_override else row
            ev = self._record_event(conn, actor, "step", resolved_step_id, op, ev_payload)
            events_to_emit.append(ev)
            conn.execute("COMMIT")
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()

        for e in events_to_emit:
            self._finalize_event(e)
        return row

    def wake_due_steps(
        self,
        *,
        scopes: tuple[str, ...] | list[str] = ("work", "personal"),
        project_id: str = "",
        owners: tuple[str, ...] | list[str] = (),
        actor: str = "agent:patrol",
        now_utc: str | None = None,
        today_local: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Wake due waiting_time steps with per-step exception isolation and auto idempotent inbox for ready agents."""
        if self.read_only:
            raise PermissionError("Read-only store cannot write")
        now_utc_s = now_utc or utc_now_iso()
        today_s = today_local or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        scope_set = {s.strip() for s in scopes if s.strip()}
        owner_set = {o.strip() for o in owners if o.strip()}

        board = self.read_board(project_id=project_id, include_done=False, include_spec=False)
        woken: list[dict[str, Any]] = []
        wake_errors: list[dict[str, Any]] = []
        for p in board.get("projects", []):
            scope_match = (not scope_set) or (p.get("scope") in scope_set)
            for st in p.get("steps", []):
                wa = str(st.get("wake_at") or "").strip()
                if st.get("state") != "waiting_time" or not wa:
                    continue
                owner_str = str(st.get("owner") or "").strip()
                if not scope_match and not (owner_set and owner_str in owner_set):
                    continue
                wa_cmp = (wa[:-1] + ":00Z") if (len(wa) == 17 and wa.endswith("Z")) else wa
                is_due = (len(wa) == 10 and wa <= today_s) or ("T" in wa and wa_cmp <= now_utc_s)
                if not is_due:
                    continue
                next_state = "waiting_human" if owner_str == "human" else "planned"
                kwargs: dict[str, Any] = {
                    "id": st["id"],
                    "project_id": p["id"],
                    "state": next_state,
                    "wake_at": "",
                    "actor": actor,
                }
                if (
                    next_state == "waiting_human"
                    and p.get("scope") == "work"
                    and self.enforce_work_width
                    and not (st.get("human_action") or "").strip()
                    and (visual_width(st["text"]) > WORK_HUMAN_ACTION_MAX_WIDTH or "\n" in st["text"] or "\r" in st["text"])
                ):
                    kwargs["human_action"] = truncate_visual_width(st["text"], WORK_HUMAN_ACTION_MAX_WIDTH)
                try:
                    updated = self.upsert_step(**kwargs)
                    is_ready = bool(updated.get("is_ready", True))
                    unmet = list(updated.get("unmet_deps") or [])
                    inbox_id = ""
                    if next_state == "planned" and owner_str.startswith("agent:") and is_ready:
                        inbox_prio = "p0" if step_priority_rank(st.get("priority")) == 0 else "normal"
                        inbox_res = self.post_inbox(
                            to_agent=owner_str,
                            text=f"Scheduled wake for step {st['id']} ({p['name']}): {str(st['text'])[:120]}",
                            kind="handoff",
                            project_id=p["id"],
                            priority=inbox_prio,
                            from_agent=actor,
                            artifact_ref=f"step:{st['id']}",
                            idempotency_key=f"wake:{st['id']}:{wa}",
                        )
                        inbox_id = str(inbox_res.get("id") or "")
                    woken.append(
                        {
                            "id": st["id"],
                            "project_id": p["id"],
                            "scope": p.get("scope", ""),
                            "owner": owner_str,
                            "next_state": next_state,
                            "is_ready": is_ready,
                            "unmet_deps": unmet,
                            "inbox_id": inbox_id,
                            "text": str(st["text"])[:80],
                        }
                    )
                except Exception as exc:
                    wake_errors.append({"id": st["id"], "project_id": p["id"], "error": str(exc)})
        return {"woken": woken, "errors": wake_errors}

    def delete_step(self, step_id: str, actor: str = "agent", force: bool = False) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("Read-only store cannot write")
        sid = step_id.strip()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM steps WHERE id = ?", (sid,)).fetchone()
            if not row:
                raise ValueError(f"Unknown step id '{step_id}'")
            dependents = self._find_active_dependents(conn, sid)
            if dependents and not force:
                raise ValueError(
                    f"Cannot delete step '{sid}': referenced as prerequisite by non-terminal step(s) {dependents}; "
                    "clear downstream depends_on first or pass force=True to override."
                )
            conn.execute("DELETE FROM steps WHERE id = ?", (sid,))
            conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (utc_now_iso(), row["project_id"]))
            ev_payload = {**dict(row), "forced": True} if (dependents and force) else dict(row)
            ev = self._record_event(conn, actor, "step", sid, "delete", ev_payload)
            conn.execute("COMMIT")
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()
        self._finalize_event(ev)
        return {"deleted": True, "id": sid}

    def post_inbox(
        self,
        *,
        to_agent: str,
        text: str,
        kind: str = "handoff",
        project_id: str | None = "",
        scope: str | None = None,
        priority: str = "normal",
        from_agent: str = "agent",
        artifact_ref: str = "",
        due_date: str | None = None,
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("Read-only store cannot write")
        text = text.strip()
        to_agent = to_agent.strip()
        if not text:
            raise ValueError("Inbox text must be non-empty")
        if not to_agent:
            raise ValueError("to_agent must be non-empty")
        if kind not in VALID_INBOX_KINDS:
            raise ValueError(f"Invalid inbox kind '{kind}'; expected one of {VALID_INBOX_KINDS}")
        if priority not in VALID_INBOX_PRIORITIES:
            raise ValueError(f"Invalid inbox priority '{priority}'; expected one of {VALID_INBOX_PRIORITIES}")
        due_val = (due_date or "").strip() or None
        if due_val is not None:
            validate_iso_date(due_val, "due_date")

        pid = (project_id or "").strip() or None
        idem = idempotency_key.strip() or None
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if idem:
                dup = conn.execute("SELECT * FROM inbox WHERE idempotency_key = ?", (idem,)).fetchone()
                if dup:
                    conn.execute("COMMIT")
                    return {**dict(dup), "deduplicated": True}

            if pid:
                proj = conn.execute("SELECT id, scope FROM projects WHERE id = ?", (pid,)).fetchone()
                if not proj:
                    raise ValueError(f"Unknown project_id '{pid}'")
                effective_scope = proj["scope"]
                if scope is not None and scope.strip() and scope.strip().lower() != effective_scope:
                    raise ValueError(
                        f"Scope mismatch: project '{pid}' belongs to scope '{effective_scope}', not '{scope.strip()}'"
                    )
            else:
                if not scope or not scope.strip():
                    raise ValueError(
                        f"Explicit `scope` ({', '.join(VALID_SCOPES)}) is required when `project_id` is omitted; "
                        "inbox items never default into 'work'."
                    )
                effective_scope = scope.strip().lower()
                if effective_scope not in VALID_SCOPES:
                    raise ValueError(f"Invalid scope '{effective_scope}'; expected one of {VALID_SCOPES}")

            if to_agent == "human" and effective_scope == "work":
                guard_inbox_human_work_text(text, enforce_work_width=self.enforce_work_width)

            msg_id = _gen_id("m")
            conn.execute(
                """
                INSERT INTO inbox(
                    id, from_agent, to_agent, project_id, scope, kind, priority,
                    text, artifact_ref, due_date, status, idempotency_key, created_at, resolved_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, NULL)
                """,
                (msg_id, from_agent.strip() or "agent", to_agent, pid, effective_scope, kind, priority, text, artifact_ref.strip(), due_val, idem, now),
            )
            row = dict(conn.execute("SELECT * FROM inbox WHERE id = ?", (msg_id,)).fetchone())
            ev = self._record_event(conn, from_agent.strip() or "agent", "inbox", msg_id, "post", row)
            conn.execute("COMMIT")
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()
        self._finalize_event(ev)
        return row

    def resolve_inbox(
        self,
        *,
        id: str,
        status: str = "done",
        note: str = "",
        actor: str = "agent",
    ) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("Read-only store cannot write")
        if status not in VALID_INBOX_STATUSES:
            raise ValueError(f"Invalid inbox status '{status}'; expected one of {VALID_INBOX_STATUSES}")
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM inbox WHERE id = ?", (id.strip(),)).fetchone()
            if not existing:
                raise ValueError(f"Unknown inbox id '{id}'")
            resolved_at = now if status == "done" else None
            conn.execute("UPDATE inbox SET status = ?, resolved_at = ? WHERE id = ?", (status, resolved_at, id.strip()))
            row = dict(conn.execute("SELECT * FROM inbox WHERE id = ?", (id.strip(),)).fetchone())
            ev = self._record_event(
                conn,
                actor,
                "inbox",
                id.strip(),
                f"mark_{status}",
                {
                    "status": status,
                    "scope": row["scope"],
                    "project_id": row["project_id"],
                    "note": note.strip(),
                    "text": row["text"],
                },
            )
            conn.execute("COMMIT")
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()
        self._finalize_event(ev)
        return row

    # --- Read Queries (CQRS Read Side; compatible with read_only=True & legacy Chinese DBs) ---
    def read_board(
        self,
        *,
        scope: str = "",
        project_id: str = "",
        for_agent: str = "",
        step_id: str = "",
        include_completed: bool = False,
        include_cancelled: bool = False,
        include_done: bool = True,
        include_spec: bool = True,
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            all_step_states = {r["id"]: r["state"] for r in conn.execute("SELECT id, state FROM steps").fetchall()}

            def _hydrate_step(row_dict: dict[str, Any], keep_spec: bool) -> dict[str, Any]:
                d = dict(row_dict)
                d.setdefault("human_action", "")
                d.setdefault("wake_at", None)
                d.setdefault("priority", DEFAULT_STEP_PRIORITY)
                d.setdefault("review_tier", DEFAULT_REVIEW_TIER)
                deps = parse_depends_on_json(d.get("depends_on"))
                unmet = [dep for dep in deps if all_step_states.get(dep) != "done"]
                d["depends_on"] = deps
                d["unmet_deps"] = unmet
                d["unmet_dep_details"] = [{"id": dep, "state": all_step_states.get(dep, "missing")} for dep in unmet]
                d["is_ready"] = len(unmet) == 0
                if not keep_spec:
                    d["has_spec"] = bool(str(d.get("spec") or "").strip())
                    d.pop("spec", None)
                return d

            step_id_clean = step_id.strip()
            if step_id_clean:
                s_row = conn.execute("SELECT * FROM steps WHERE id = ?", (step_id_clean,)).fetchone()
                if not s_row:
                    raise ValueError(f"Unknown step_id '{step_id_clean}'")
                p_row = conn.execute("SELECT * FROM projects WHERE id = ?", (s_row["project_id"],)).fetchone()
                if scope and p_row and p_row["scope"] != scope:
                    raise ValueError(f"Step '{step_id_clean}' belongs to scope '{p_row['scope']}', not '{scope}'")
                if project_id and s_row["project_id"] != project_id:
                    raise ValueError(f"Step '{step_id_clean}' belongs to project '{s_row['project_id']}', not '{project_id}'")
                step_full = _hydrate_step(dict(s_row), keep_spec=True)
                proj_steps = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT state FROM steps WHERE project_id = ? AND state != 'cancelled'",
                        (s_row["project_id"],),
                    ).fetchall()
                ]
                proj_out: list[dict[str, Any]] = []
                if p_row:
                    pd = dict(p_row)
                    mc = int(pd.get("max_concurrency") or DEFAULT_MAX_CONCURRENCY)
                    active_cnt = sum(1 for x in proj_steps if x["state"] == "active")
                    pd["stored_status"] = normalize_project_status(pd["status"])
                    pd["derived_status"] = derive_project_status(pd["stored_status"], proj_steps)
                    pd["status"] = pd["derived_status"]
                    pd["done_count"] = sum(1 for x in proj_steps if x["state"] == "done")
                    pd["max_concurrency"] = mc
                    pd["active_count"] = active_cnt
                    pd["available_slots"] = max(0, mc - active_cnt)
                    pd["steps"] = [step_full]
                    proj_out.append(pd)
                cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM config").fetchall()}
                return {
                    "generated_at": utc_now_iso(),
                    "config": cfg,
                    "step": step_full,
                    "projects": proj_out,
                    "milestones": (
                        [step_full]
                        if (step_full.get("due_date") or step_full.get("wake_at"))
                        and step_full["state"] not in ("done", "cancelled")
                        else []
                    ),
                    "inbox": [],
                }

            p_where: list[str] = []
            p_params: list[Any] = []
            if scope:
                p_where.append("scope = ?")
                p_params.append(scope)
            if project_id:
                p_where.append("id = ?")
                p_params.append(project_id)
            if not include_completed:
                # Works transparently on both canonical English DBs and legacy read-only Chinese DBs
                p_where.append("status NOT IN ('done', 'archived', '已完成', '已归档')")
            p_sql = "SELECT * FROM projects"
            if p_where:
                p_sql += " WHERE " + " AND ".join(p_where)
            proj_rows = [dict(r) for r in conn.execute(p_sql, p_params).fetchall()]
            proj_ids = [p["id"] for p in proj_rows]
            all_steps_by_proj: dict[str, list[dict[str, Any]]] = {pid: [] for pid in proj_ids}
            out_steps_by_proj: dict[str, list[dict[str, Any]]] = {pid: [] for pid in proj_ids}
            done_count_by_proj: dict[str, int] = {pid: 0 for pid in proj_ids}
            milestones: list[dict[str, Any]] = []

            if proj_ids:
                placeholders = ",".join("?" for _ in proj_ids)
                state_filter = "" if include_cancelled else " AND state != 'cancelled'"
                s_cols = {r["name"] for r in conn.execute("PRAGMA table_info(steps)").fetchall()}
                order_sql = (
                    "CASE priority WHEN 'p0' THEN 0 WHEN 'p1' THEN 1 WHEN 'p2' THEN 2 ELSE 1 END ASC, sort_order ASC, updated_at DESC"
                    if "priority" in s_cols
                    else "sort_order ASC, updated_at DESC"
                )
                s_rows = conn.execute(
                    f"SELECT * FROM steps WHERE project_id IN ({placeholders}){state_filter} ORDER BY {order_sql}",
                    proj_ids,
                ).fetchall()
                for r in s_rows:
                    raw_d = dict(r)
                    pid = raw_d["project_id"]
                    all_steps_by_proj[pid].append(raw_d)
                    if raw_d["state"] == "done":
                        done_count_by_proj[pid] += 1
                    if not include_done and raw_d["state"] == "done":
                        continue
                    hydrated = _hydrate_step(raw_d, keep_spec=include_spec)
                    out_steps_by_proj[pid].append(hydrated)
                    if (hydrated.get("due_date") or hydrated.get("wake_at")) and hydrated["state"] not in ("done", "cancelled"):
                        milestones.append(hydrated)

            milestones.sort(
                key=lambda m: (
                    m.get("due_date") or str(m.get("wake_at") or "")[:10],
                    step_priority_rank(m.get("priority")),
                    m["sort_order"],
                    m.get("id", ""),
                )
            )
            for p in proj_rows:
                pid = p["id"]
                proj_all_steps = all_steps_by_proj[pid]
                mc = int(p.get("max_concurrency") or DEFAULT_MAX_CONCURRENCY)
                active_cnt = sum(1 for s in proj_all_steps if s["state"] == "active")
                p["steps"] = out_steps_by_proj[pid]
                p["done_count"] = done_count_by_proj[pid]
                p["max_concurrency"] = mc
                p["active_count"] = active_cnt
                p["available_slots"] = max(0, mc - active_cnt)
                p["stored_status"] = normalize_project_status(p["status"])
                p["derived_status"] = derive_project_status(p["stored_status"], proj_all_steps)
                p["status"] = p["derived_status"]

            proj_rows.sort(key=project_sort_key)

            i_where = ["status IN ('open', 'acked')"]
            i_params: list[Any] = []
            eff_inbox_scope = scope
            if project_id and not eff_inbox_scope:
                if proj_rows:
                    eff_inbox_scope = proj_rows[0]["scope"]
                else:
                    eff_inbox_scope = "__no_match__"
            if eff_inbox_scope == "__no_match__":
                inbox_rows = []
            else:
                if eff_inbox_scope:
                    i_where.append("scope = ?")
                    i_params.append(eff_inbox_scope)
                if project_id:
                    i_where.append("(project_id = ? OR project_id IS NULL)")
                    i_params.append(project_id)
                if for_agent:
                    i_where.append("to_agent = ?")
                    i_params.append(for_agent)
                i_sql = "SELECT * FROM inbox WHERE " + " AND ".join(i_where)
                i_sql += " ORDER BY CASE priority WHEN 'p0' THEN 0 ELSE 1 END, created_at ASC"
                inbox_rows = [{**dict(r), "due_date": r["due_date"] if "due_date" in r.keys() else None} for r in conn.execute(i_sql, i_params).fetchall()]

            cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM config").fetchall()}

            return {
                "generated_at": utc_now_iso(),
                "config": cfg,
                "projects": proj_rows,
                "milestones": milestones,
                "inbox": inbox_rows,
            }
        finally:
            conn.close()

    def read_history(self, *, since_days: int = 7, scope: str = "") -> dict[str, Any]:
        clean_scope = (scope or "").strip().lower()
        if clean_scope and clean_scope not in VALID_SCOPES:
            raise ValueError(f"Invalid scope '{scope}'; expected one of {VALID_SCOPES}")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(since_days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = self._connect()
        try:
            proj_scope = {r["id"]: r["scope"] for r in conn.execute("SELECT id, scope FROM projects").fetchall()}

            done_sql = """
                SELECT s.*, p.name AS project_name, p.track AS project_track, p.scope AS project_scope
                FROM steps s JOIN projects p ON s.project_id = p.id
                WHERE s.state = 'done' AND s.completed_at >= ?
            """
            ds_params: list[Any] = [cutoff]
            if clean_scope:
                done_sql += " AND p.scope = ?"
                ds_params.append(clean_scope)
            done_sql += " ORDER BY s.completed_at DESC"
            done_steps = [dict(r) for r in conn.execute(done_sql, ds_params).fetchall()]

            ev_rows = conn.execute("SELECT * FROM events WHERE ts >= ? ORDER BY id DESC LIMIT 200", (cutoff,)).fetchall()
            events: list[dict[str, Any]] = []
            for r in ev_rows:
                payload = json.loads(r["payload_json"])
                ev_scope = payload.get("scope") or proj_scope.get(payload.get("project_id", ""), "")
                # Fail-closed scope isolation: events with unknown/missing scope never leak into scoped queries
                if clean_scope and ev_scope != clean_scope:
                    continue
                events.append(
                    {
                        "id": r["id"],
                        "ts": r["ts"],
                        "actor": r["actor"],
                        "entity_type": r["entity_type"],
                        "entity_id": r["entity_id"],
                        "op": r["op"],
                        "payload": payload,
                    }
                )
            return {
                "since": cutoff,
                "scope": clean_scope or "all",
                "completed_steps": done_steps,
                "events": events,
            }
        finally:
            conn.close()

    def data_fingerprint(self) -> str:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM events").fetchone()
            return str(row["max_id"])
        finally:
            conn.close()

    def emit_trigger_event(self, **kwargs: Any) -> dict[str, Any]:
        return _emit_trigger_event(self, **kwargs)

    def list_pending_events(self, **kwargs: Any) -> list[dict[str, Any]]:
        return _list_pending_events(self, **kwargs)

    def ack_trigger_events(self, event_ids: list[str] | tuple[str, ...], **kwargs: Any) -> dict[str, Any]:
        return _ack_trigger_events(self, event_ids, **kwargs)
