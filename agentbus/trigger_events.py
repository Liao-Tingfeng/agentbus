"""Idempotent external trigger events (event_key UNIQUE + per-source cooldown + pre-truncation anomaly flags)."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from agentbus.events import DomainEvent
from agentbus.sanitize import (
    classify_payload_anomaly,
    payload_has_soft_anomalies,
    redact_payload,
    redact_secrets,
    truncate_utf8,
)

if TYPE_CHECKING:
    from agentbus.store import BoardStore

VALID_TRIGGER_EVENT_TYPES = ("thread.run_settled", "job.failed", "job.succeeded", "system.alert")
EVENT_TYPE_ALIASES = {
    "agent_done": "thread.run_settled",
    "job_failed": "job.failed",
    "job_succeeded": "job.succeeded",
    "alert": "system.alert",
}
VALID_TRIGGER_EVENT_STATUSES = ("pending", "processed", "suppressed")
DEFAULT_EVENT_COOLDOWNS = {
    "thread.run_settled": 120,
    "job.failed": 1800,
    "system.alert": 1800,
    "job.succeeded": 3600,
}
EVENT_SUMMARY_MAX_CHARS = 240
EVENT_PAYLOAD_MAX_BYTES = 4096
VALID_SEVERITIES = ("p0", "normal")


def normalize_event_type(raw: str) -> str:
    et = str(raw or "").strip()
    et = EVENT_TYPE_ALIASES.get(et, et)
    if et not in VALID_TRIGGER_EVENT_TYPES:
        raise ValueError(
            f"Invalid event_type '{raw}'; expected one of {VALID_TRIGGER_EVENT_TYPES} "
            f"(aliases: {tuple(EVENT_TYPE_ALIASES)})"
        )
    return et


def emit_trigger_event(
    store: BoardStore,
    *,
    event_type: str,
    project_id: str,
    source: str,
    event_key: str,
    summary: str,
    artifact_ref: str = "",
    payload: str = "",
    severity: str = "",
    cooldown_sec: int | None = None,
    bypass_cooldown: bool = False,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Idempotently persist an external trigger event with authoritative scope inheritance,
    secret scrubbing, payload truncation, per-(project, source, event_type) cooldown,
    and post-commit EventBus publication."""
    if store.read_only:
        raise PermissionError("Read-only store cannot write")
    et = normalize_event_type(event_type)
    pid = project_id.strip()
    src = source.strip()
    ek = event_key.strip()
    if not pid or not src or not ek:
        raise ValueError("project_id, source, and event_key must be non-empty")

    # Classify anomaly & critical flags BEFORE redaction & truncation
    raw_payload = str(payload or "")
    ha_flag, crit_flag = classify_payload_anomaly(raw_payload, summary or "")
    is_crit = 1 if crit_flag else 0
    has_anom = 1 if (ha_flag or crit_flag) else 0

    clean_summary = redact_secrets(summary).strip()[:EVENT_SUMMARY_MAX_CHARS]
    if not clean_summary:
        raise ValueError("summary must be non-empty")
    clean_payload = truncate_utf8(redact_payload(raw_payload), EVENT_PAYLOAD_MAX_BYTES)
    clean_artifact = redact_secrets(artifact_ref).strip()[:240]

    sev = severity.strip() if severity and severity.strip() else ("p0" if (et == "job.failed" or is_crit == 1) else "normal")
    if sev not in VALID_SEVERITIES:
        raise ValueError(f"Invalid severity '{sev}'; expected one of {VALID_SEVERITIES}")
    eff_cd = DEFAULT_EVENT_COOLDOWNS[et] if cooldown_sec is None else max(0, int(cooldown_sec))
    eff_bypass = bool(bypass_cooldown or has_anom == 1 or is_crit == 1)

    now_dt = datetime.strptime(now_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if now_utc else datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    retain_cutoff = (now_dt - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cd_cutoff = (now_dt - timedelta(seconds=eff_cd)).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = store._connect()
    domain_ev: DomainEvent | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        proj = conn.execute("SELECT scope FROM projects WHERE id = ?", (pid,)).fetchone()
        if not proj:
            raise ValueError(f"Unknown project_id '{pid}'")
        scope = proj["scope"]

        # 1. Strict event_key idempotency
        existing = conn.execute("SELECT * FROM trigger_events WHERE event_key = ?", (ek,)).fetchone()
        if existing:
            conn.execute("COMMIT")
            ex = dict(existing)
            ex["has_anomaly"] = bool(ex.get("has_anomaly"))
            ex["is_critical"] = bool(ex.get("is_critical"))
            return {**ex, "deduplicated": True, "suppressed": ex["status"] == "suppressed", "should_trigger": False}

        # Lazy 30-day retention cleanup
        conn.execute(
            "DELETE FROM trigger_events WHERE status IN ('processed', 'suppressed') AND created_at < ?",
            (retain_cutoff,),
        )

        # 2. Per-(project_id, source, event_type) cooldown anti-storm guard
        hit = None
        if not eff_bypass and eff_cd > 0:
            hit = conn.execute(
                """
                SELECT id, created_at FROM trigger_events
                WHERE project_id = ? AND source = ? AND event_type = ?
                  AND status IN ('pending', 'processed') AND created_at >= ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (pid, src, et, cd_cutoff),
            ).fetchone()

        ev_id = f"ev_{secrets.token_hex(4)}"
        if hit:
            status, proc_at, note = "suppressed", now, f"cooldown({eff_cd}s) by {hit['id']}"
        else:
            status, proc_at = "pending", None
            note = "bypass_cooldown" if bypass_cooldown else ("critical_bypass" if is_crit == 1 else ("anomaly_bypass" if has_anom == 1 else ""))

        conn.execute(
            """
            INSERT INTO trigger_events(
                id, event_key, event_type, project_id, scope, source, severity,
                summary, artifact_ref, payload, has_anomaly, is_critical, status, created_at, processed_at, note
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ev_id, ek, et, pid, scope, src, sev, clean_summary, clean_artifact, clean_payload, has_anom, is_crit, status, now, proc_at, note),
        )
        row = dict(conn.execute("SELECT * FROM trigger_events WHERE id = ?", (ev_id,)).fetchone())
        row["has_anomaly"] = bool(row.get("has_anomaly"))
        row["is_critical"] = bool(row.get("is_critical"))
        if status == "pending":
            domain_ev = store._record_event(conn, f"source:{src}", "trigger_event", ev_id, et, row)
        conn.execute("COMMIT")
    except Exception:
        store._safe_rollback(conn)
        raise
    finally:
        conn.close()

    if domain_ev is not None:
        store._finalize_event(domain_ev)
    return {**row, "deduplicated": False, "suppressed": status == "suppressed", "should_trigger": status == "pending"}


def list_pending_events(
    store: BoardStore,
    *,
    project_id: str = "",
    scopes: tuple[str, ...] | list[str] | None = None,
    expire_green_hours: int = 24,
    now_utc: str | None = None,
) -> list[dict[str, Any]]:
    now_dt = datetime.strptime(now_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if now_utc else datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    expire_cutoff = (now_dt - timedelta(hours=max(1, int(expire_green_hours)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    scope_list = [s.strip() for s in (scopes or []) if s.strip()]

    conn = store._connect()
    try:
        clauses = ["status = 'pending'"]
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id.strip())
        if scope_list:
            clauses.append(f"scope IN ({','.join('?' for _ in scope_list)})")
            params.extend(scope_list)
        sql = (
            f"SELECT * FROM trigger_events WHERE {' AND '.join(clauses)} "
            "ORDER BY CASE event_type WHEN 'job.failed' THEN 0 WHEN 'system.alert' THEN 1 "
            "WHEN 'job.succeeded' THEN 2 ELSE 3 END, created_at ASC"
        )
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        for r in rows:
            r["has_anomaly"] = bool(r.get("has_anomaly"))
            r["is_critical"] = bool(r.get("is_critical"))

        if not store.read_only and expire_green_hours > 0:
            expired_ids = [
                r["id"]
                for r in rows
                if r["event_type"] == "job.succeeded"
                and r["created_at"] < expire_cutoff
                and not r["has_anomaly"]
                and not r["is_critical"]
                and not payload_has_soft_anomalies(r.get("payload") or "")
            ]
            if expired_ids:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    f"UPDATE trigger_events SET status = 'suppressed', processed_at = ?, note = 'expired_green_24h' "
                    f"WHERE status = 'pending' AND id IN ({','.join('?' for _ in expired_ids)})",
                    [now, *expired_ids],
                )
                conn.execute("COMMIT")
                exp_set = set(expired_ids)
                rows = [r for r in rows if r["id"] not in exp_set]
        return rows
    except Exception:
        if not store.read_only:
            store._safe_rollback(conn)
        raise
    finally:
        conn.close()


def ack_trigger_events(
    store: BoardStore,
    event_ids: list[str] | tuple[str, ...],
    *,
    status: str = "processed",
    note: str = "",
    now_utc: str | None = None,
) -> dict[str, Any]:
    if store.read_only:
        raise PermissionError("Read-only store cannot write")
    st = status.strip()
    if st not in ("processed", "suppressed"):
        raise ValueError(f"Invalid ack status '{st}'; expected 'processed' or 'suppressed'")
    ids = [x.strip() for x in event_ids if x and x.strip()]
    if not ids:
        return {"updated": 0, "ids": []}
    now = now_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_note = redact_secrets(note).strip()[:200]
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            f"UPDATE trigger_events SET status = ?, processed_at = ?, "
            f"note = CASE WHEN ? != '' THEN ? ELSE note END "
            f"WHERE status = 'pending' AND id IN ({','.join('?' for _ in ids)})",
            [st, now, clean_note, clean_note, *ids],
        )
        conn.execute("COMMIT")
        return {"updated": cur.rowcount, "ids": ids, "status": st}
    except Exception:
        store._safe_rollback(conn)
        raise
    finally:
        conn.close()
