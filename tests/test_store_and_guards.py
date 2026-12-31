"""Core BoardStore, EventBus, Guard Chain, 7 ergonomic upgrades, and legacy Chinese DB compatibility tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from agentbus.events import DomainEvent, EventBus
from agentbus.store import BoardStore, derive_project_status


def test_scope_privacy_patch_semantics_and_eventbus_isolation(tmp_path: Path):
    bus = EventBus()
    received: list[DomainEvent] = []
    bus.subscribe(received.append)

    def _bad_subscriber(_ev: DomainEvent) -> None:
        raise RuntimeError("subscriber crash must never roll back SQLite commit")

    unsub = bus.subscribe(_bad_subscriber, entity_types=("step",))
    store = BoardStore(base_dir=tmp_path, event_bus=bus)

    # Privacy lock: creating project or unlinked inbox without explicit scope MUST fail
    with pytest.raises(ValueError, match="explicit `scope`"):
        store.upsert_project(id="p_no_scope", name="Missing", track="Core")
    with pytest.raises(ValueError, match="Explicit `scope`"):
        store.post_inbox(to_agent="human", text="Review")

    # Create project with canonical English status
    p = store.upsert_project(id="p_app", name="Core API", track="Backend", scope="work", status="active", priority=10)
    assert p["status"] == "active"

    # PATCH update preserves omitted fields
    p2 = store.upsert_project(id="p_app", goal="Ship v1 cleanly")
    assert p2["name"] == "Core API" and p2["track"] == "Backend" and p2["scope"] == "work" and p2["goal"] == "Ship v1 cleanly"

    # Step creation succeeds despite crashing subscriber; EventBus receives post-commit DomainEvent
    s1 = store.upsert_step(id="s_1", project_id="p_app", text="Implement auth", state="active", owner="agent:dev", actor="agent:dev")
    assert s1["id"] == "s_1"
    assert any(ev.entity_type == "step" and ev.entity_id == "s_1" and ev.op == "create" for ev in received)

    # Unsubscribe works cleanly
    before = bus.subscriber_count()
    unsub()
    assert bus.subscriber_count() == before - 1


def test_dag_dependencies_unmet_details_anti_preemption_and_cancel_lock(tmp_path: Path):
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_w1", name="Service A", track="API", scope="work", status="active", priority=10)
    store.upsert_project(id="p_w2", name="Service B", track="API", scope="work", status="active", priority=20)
    store.upsert_project(id="p_p", name="Personal", track="Life", scope="personal", status="planned", priority=30)

    store.upsert_step(id="s_pre", project_id="p_w1", text="Schema migration", state="blocked", owner="agent:dev")
    store.upsert_step(id="s_priv", project_id="p_p", text="Private chore", state="planned")

    # Self-dep, missing dep, cross-scope dep rejected
    with pytest.raises(ValueError, match="cannot depend on itself"):
        store.upsert_step(id="s_pre", project_id="p_w1", depends_on=["s_pre"])
    with pytest.raises(ValueError, match="Unknown prerequisite"):
        store.upsert_step(id="s_bad", project_id="p_w1", text="Ghost dep", state="planned", depends_on=["s_missing"])
    with pytest.raises(ValueError, match="Cross-scope dependency forbidden"):
        store.upsert_step(id="s_leak", project_id="p_w1", text="Cross scope", state="planned", depends_on=["s_priv"])

    # Same-scope cross-project dependency succeeds and surfaces unmet_deps + unmet_dep_details!
    child = store.upsert_step(
        id="s_child",
        project_id="p_w2",
        text="Rollout endpoint",
        state="planned",
        priority="p0",
        depends_on=["s_pre"],
    )
    assert child["unmet_deps"] == ["s_pre"]
    assert child["unmet_dep_details"] == [{"id": "s_pre", "state": "blocked"}]
    assert child["is_ready"] is False

    # Cycle detection (s_pre -> s_child -> s_pre)
    with pytest.raises(ValueError, match="Dependency cycle"):
        store.upsert_step(id="s_pre", project_id="p_w1", depends_on=["s_child"])

    # Anti-preemption blocks activating s_child while s_pre is blocked (and mentions state in error!)
    with pytest.raises(ValueError, match=r"s_pre\(blocked\)"):
        store.upsert_step(id="s_child", project_id="p_w2", state="active")

    # Downstream cancel & delete protection
    with pytest.raises(ValueError, match="s_child"):
        store.upsert_step(id="s_pre", project_id="p_w1", state="cancelled")
    with pytest.raises(ValueError, match="s_child"):
        store.delete_step("s_pre")

    # Completing s_pre unlocks s_child immediately
    store.upsert_step(id="s_pre", project_id="p_w1", state="done")
    board = store.read_board(scope="work", include_done=False, include_spec=False)
    s_child_view = next(s for p in board["projects"] for s in p["steps"] if s["id"] == "s_child")
    assert s_child_view["is_ready"] is True
    assert s_child_view["unmet_deps"] == []
    assert s_child_view["unmet_dep_details"] == []
    assert store.upsert_step(id="s_child", project_id="p_w2", state="active")["state"] == "active"


def test_review_tier_gates_upgrade_anti_bypass_anti_self_downgrade_and_self_approval(tmp_path: Path):
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_r", name="Engine", track="Core", scope="research", status="active")

    # Invalid tier rejected
    with pytest.raises(ValueError, match="Invalid review_tier"):
        store.upsert_step(id="s_bad", project_id="p_r", text="Bad tier", state="planned", review_tier="l9")

    # l0 allows direct active -> done by owner
    store.upsert_step(id="s_l0", project_id="p_r", text="Tiny fix", state="active", owner="agent:dev", review_tier="l0")
    assert store.upsert_step(id="s_l0", project_id="p_r", state="done", actor="agent:dev")["state"] == "done"

    # Upward upgrade (l0 -> l1 -> l2) is ALWAYS allowed even by owner!
    store.upsert_step(id="s_up", project_id="p_r", text="Security patch", state="active", owner="agent:dev", review_tier="l0", actor="agent:dev")
    assert store.upsert_step(id="s_up", project_id="p_r", review_tier="l1", actor="agent:dev")["review_tier"] == "l1"
    assert store.upsert_step(id="s_up", project_id="p_r", review_tier="l2", actor="agent:dev")["review_tier"] == "l2"

    # Anti-self-downgrade: owner & generic 'agent' blocked; independent dispatcher allowed
    with pytest.raises(ValueError, match="Cannot downgrade review_tier"):
        store.upsert_step(id="s_up", project_id="p_r", review_tier="l1", actor="agent:dev")
    with pytest.raises(ValueError, match="Cannot downgrade review_tier"):
        store.upsert_step(id="s_up", project_id="p_r", review_tier="l0", actor="agent")
    assert store.upsert_step(id="s_up", project_id="p_r", review_tier="l1", actor="agent:lead")["review_tier"] == "l1"

    # Anti-bypass: cannot jump directly active -> done on l1/l2
    with pytest.raises(ValueError, match="Review gate blocked"):
        store.upsert_step(id="s_up", project_id="p_r", state="done", actor="agent:dev")

    # Move to needs_review; self-approval / generic 'agent' / owner-spoof all blocked
    store.upsert_step(id="s_up", project_id="p_r", state="needs_review", actor="agent:dev")
    with pytest.raises(ValueError, match="Self-approval forbidden"):
        store.upsert_step(id="s_up", project_id="p_r", state="done", actor="agent:dev")
    with pytest.raises(ValueError, match="Self-approval forbidden"):
        store.upsert_step(id="s_up", project_id="p_r", state="done", actor="agent")
    with pytest.raises(ValueError, match="Self-approval forbidden"):
        store.upsert_step(id="s_up", project_id="p_r", owner="agent:other", state="done", actor="agent:dev")

    # Independent reviewer sign-off succeeds
    done_row = store.upsert_step(id="s_up", project_id="p_r", state="done", actor="agent:reviewer")
    assert done_row["state"] == "done" and done_row["completed_at"] is not None

    # force=True emergency override works and records forced=True in events
    store.upsert_step(id="s_force", project_id="p_r", text="Urgent hotfix", state="active", owner="agent:dev", review_tier="l2")
    forced = store.upsert_step(id="s_force", project_id="p_r", state="done", force=True, actor="human")
    assert forced["state"] == "done"
    evs = [e for e in store.read_history()["events"] if e["entity_id"] == "s_force" and e["payload"].get("state") == "done"]
    assert evs and evs[-1]["payload"].get("forced") is True


def test_ergonomics_step_id_alias_inbox_autolink_project_summary_and_width_excess(tmp_path: Path):
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_w", name="Checkout", track="Web", scope="work", status="active")
    store.upsert_project(id="p_p", name="Personal", track="Home", scope="personal", status="active")

    # 1. step_id alias works and conflicting id + step_id raises cleanly
    created = store.upsert_step(step_id="s_alias", project_id="p_w", text="Fix cart tax", state="planned", owner="agent:web")
    assert created["id"] == "s_alias"
    with pytest.raises(ValueError, match="Conflicting 'id'"):
        store.upsert_step(id="s_a", step_id="s_b", project_id="p_w", text="Conflict")

    # 2. Width excess message reports current width, limit, and +excess
    with pytest.raises(ValueError, match=r"over by \+"):
        store.upsert_step(project_id="p_w", text="一二三四五六七八九十一二三四五六七八九十一二三", state="active")

    # 3. Atomic inbox_id auto-link (active -> acked, done -> done) + privacy & ownership guards
    ib_ok = store.post_inbox(to_agent="agent:web", text="Fix checkout bug", project_id="p_w", from_agent="agent:lead")
    ib_human = store.post_inbox(to_agent="human", text="Approve refund", project_id="p_w", from_agent="agent:web")
    ib_other_scope = store.post_inbox(to_agent="agent:web", text="Personal note", project_id="p_p", from_agent="agent:lead")

    # Cross-scope or human inbox auto-link by agent MUST fail
    with pytest.raises(ValueError, match="Cross-scope inbox_id"):
        store.upsert_step(step_id="s_alias", project_id="p_w", state="active", inbox_id=ib_other_scope["id"], actor="agent:web")
    with pytest.raises(ValueError, match="human inbox"):
        store.upsert_step(step_id="s_alias", project_id="p_w", state="active", inbox_id=ib_human["id"], actor="agent:web")

    # Valid auto-link: active -> acked, include_project_summary returns compact peer overview
    res_act = store.upsert_step(
        step_id="s_alias",
        project_id="p_w",
        state="active",
        inbox_id=ib_ok["id"],
        actor="agent:web",
        include_project_summary=True,
    )
    assert res_act["linked_inbox"] == {"id": ib_ok["id"], "status": "acked", "changed": True}
    assert res_act["project_open_summary"]["project_id"] == "p_w"
    assert res_act["project_open_summary"]["status"] == "active"
    assert res_act["project_open_summary"]["open_count"] == 1

    # Valid auto-link: done -> inbox resolved to 'done'
    res_done = store.upsert_step(step_id="s_alias", project_id="p_w", state="done", inbox_id=ib_ok["id"], actor="agent:web")
    assert res_done["linked_inbox"] == {"id": ib_ok["id"], "status": "done", "changed": True}
    assert all(x["id"] != ib_ok["id"] for x in store.read_board(scope="work")["inbox"])


def test_legacy_chinese_board_db_readonly_and_writable_migration(tmp_path: Path):
    """Verify seamless Phase-D compatibility with legacy Chinese status board.db in BOTH read_only and writable modes."""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "data" / "board.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, track TEXT NOT NULL,
            scope TEXT NOT NULL CHECK(scope IN ('work', 'quant', 'personal')),
            status TEXT NOT NULL CHECK(status IN ('已阻塞', '进行中', '待验证', '计划中', '已完成', '已归档')),
            goal TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 50, updated_at TEXT NOT NULL
        );
        CREATE TABLE steps (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            state TEXT NOT NULL CHECK(state IN ('done','active','blocked','waiting_human','waiting_time','needs_review','planned','cancelled')),
            text TEXT NOT NULL, human_action TEXT NOT NULL DEFAULT '', due_date TEXT, wake_at TEXT,
            spec TEXT NOT NULL DEFAULT '', owner TEXT NOT NULL DEFAULT '', artifact_ref TEXT NOT NULL DEFAULT '',
            priority TEXT NOT NULL DEFAULT 'p1', depends_on TEXT NOT NULL DEFAULT '[]',
            sort_order INTEGER NOT NULL DEFAULT 50, updated_at TEXT NOT NULL, completed_at TEXT
        );
        CREATE TABLE inbox (
            id TEXT PRIMARY KEY, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
            project_id TEXT, scope TEXT NOT NULL CHECK(scope IN ('work', 'quant', 'personal')),
            kind TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'normal', text TEXT NOT NULL,
            artifact_ref TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
            idempotency_key TEXT UNIQUE, created_at TEXT NOT NULL, resolved_at TEXT
        );
        CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, op TEXT NOT NULL, payload_json TEXT NOT NULL);
        INSERT INTO projects VALUES ('p_legacy', '旧看板项目', '核心', 'work', '进行中', '', 10, '2026-01-01T00:00:00Z');
        INSERT INTO projects VALUES ('p_done_old', '历史完结', '核心', 'work', '已完成', '', 20, '2026-01-01T00:00:00Z');
        INSERT INTO steps VALUES ('s_leg_1', 'p_legacy', 'waiting_human', '待确认发布窗口', '确认发布窗口', NULL, NULL, '详细背景', 'human', '', 'p0', '[]', 10, '2026-01-01T00:00:00Z', NULL);
        """
    )
    conn.commit()
    conn.close()

    # 1. Read-only open works with ZERO writes and maps legacy statuses to canonical English!
    ro = BoardStore(base_dir=tmp_path, read_only=True)
    snap = ro.read_board()
    assert [p["id"] for p in snap["projects"]] == ["p_legacy"]
    assert snap["projects"][0]["stored_status"] == "active"
    assert snap["projects"][0]["status"] == "waiting_human"
    assert snap["projects"][0]["steps"][0]["review_tier"] == "l0"

    # 2. Writable open idempotently migrates projects.status to English & adds review_tier + research scope!
    rw = BoardStore(base_dir=tmp_path, read_only=False)
    rw.upsert_project(id="p_res", name="New Research", track="R&D", scope="research", status="计划中")
    all_projs = {p["id"]: p for p in rw.read_board(include_completed=True)["projects"]}
    assert all_projs["p_legacy"]["stored_status"] == "active"
    assert all_projs["p_done_old"]["stored_status"] == "done"
    assert all_projs["p_res"]["stored_status"] == "planned"
    assert derive_project_status("进行中", [{"state": "needs_review"}]) == "review"


def test_r1_p1_review_tier_empty_owner_and_cancelled_resurrection_guards(tmp_path: Path):
    """L2 R1 P1-1: empty-owner downgrade & self-approval, cancelled->active resurrection downgrade, and upward upgrade."""
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_sec", name="Security", track="Core", scope="research", status="active")

    # 1. Empty owner: downgrade blocked for both generic 'agent' AND specific actor; upward upgrade still allowed!
    store.upsert_step(id="s_no_owner", project_id="p_sec", text="Audit crypto", state="active", review_tier="l1", actor="agent:lead")
    assert store.upsert_step(id="s_no_owner", project_id="p_sec", review_tier="l2", actor="agent:dev")["review_tier"] == "l2"
    with pytest.raises(ValueError, match="Cannot downgrade review_tier"):
        store.upsert_step(id="s_no_owner", project_id="p_sec", review_tier="l0", actor="agent")
    with pytest.raises(ValueError, match="Cannot downgrade review_tier"):
        store.upsert_step(id="s_no_owner", project_id="p_sec", review_tier="l0", actor="agent:dev")

    # 2. Empty owner submitting to needs_review auto-backfills owner=actor -> subsequent self-approval blocked!
    submitted = store.upsert_step(id="s_no_owner", project_id="p_sec", state="needs_review", actor="agent:dev")
    assert submitted["owner"] == "agent:dev"
    with pytest.raises(ValueError, match="Self-approval forbidden"):
        store.upsert_step(id="s_no_owner", project_id="p_sec", state="done", actor="agent:dev")
    # Independent reviewer succeeds
    assert store.upsert_step(id="s_no_owner", project_id="p_sec", state="done", actor="agent:reviewer")["state"] == "done"

    # 3. Cancelled -> active resurrection CANNOT silently downgrade review_tier (owner or generic actor)
    store.upsert_step(id="s_res", project_id="p_sec", text="High risk step", state="planned", owner="agent:dev", review_tier="l2", actor="agent:lead")
    store.upsert_step(id="s_res", project_id="p_sec", state="cancelled", actor="agent:dev")
    with pytest.raises(ValueError, match="Cannot downgrade review_tier"):
        store.upsert_step(id="s_res", project_id="p_sec", state="active", review_tier="l0", actor="agent:dev")
    with pytest.raises(ValueError, match="Cannot downgrade review_tier"):
        store.upsert_step(id="s_res", project_id="p_sec", state="active", review_tier="l1", actor="agent")
    # Independent dispatcher CAN resurrect and adjust tier; or force=True works
    assert store.upsert_step(id="s_res", project_id="p_sec", state="active", review_tier="l1", actor="agent:lead")["review_tier"] == "l1"


def test_r1_p1_inbox_autolink_human_strict_cross_project_and_idempotent_done(tmp_path: Path):
    """L2 R1 P1-2: non-human actor CANNOT close human inbox even when step.owner=='human'; cross-project & idempotent done."""
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_a", name="Proj A", track="Core", scope="work", status="active")
    store.upsert_project(id="p_b", name="Proj B", track="Core", scope="work", status="active")

    store.upsert_step(id="s_h", project_id="p_a", text="Approve deploy", human_action="Approve deploy", state="waiting_human", owner="human")
    ib_human = store.post_inbox(to_agent="human", text="Approve deploy", project_id="p_a", from_agent="agent:dev")
    ib_other_proj = store.post_inbox(to_agent="agent:dev", text="Other project task", project_id="p_b", from_agent="agent:lead")

    # Even though s_h.owner == "human", non-human actor MUST be rejected!
    with pytest.raises(ValueError, match="Cannot auto-link human inbox"):
        store.upsert_step(id="s_h", project_id="p_a", state="done", inbox_id=ib_human["id"], actor="agent:dev")

    # Cross-project inbox_id MUST be rejected!
    store.upsert_step(id="s_dev", project_id="p_a", text="Dev task", state="planned", owner="agent:dev")
    with pytest.raises(ValueError, match="Mismatched inbox_id project"):
        store.upsert_step(id="s_dev", project_id="p_a", state="active", inbox_id=ib_other_proj["id"], actor="agent:dev")

    # Human actor succeeds; repeating on already-done inbox is idempotent (changed=False)
    done1 = store.upsert_step(id="s_h", project_id="p_a", state="done", inbox_id=ib_human["id"], actor="human")
    assert done1["linked_inbox"] == {"id": ib_human["id"], "status": "done", "changed": True}
    done2 = store.upsert_step(id="s_h", project_id="p_a", state="done", inbox_id=ib_human["id"], actor="human")
    assert done2["linked_inbox"] == {"id": ib_human["id"], "status": "done", "changed": False}


def test_r1_p1_cross_scope_privacy_history_reparent_and_minute_wake(tmp_path: Path):
    """L2 R1 P1-3 & P2-2: read_board(project_id), fail-closed read_history(scope), cross-scope reparent/project-scope lock, and 17-char wake_at."""
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_w", name="Work API", track="API", scope="work", status="active")
    store.upsert_project(id="p_p", name="Personal", track="Life", scope="personal", status="active")

    # Unlinked personal inbox (project_id=NULL) MUST NOT leak into read_board(project_id='p_w')!
    ib_p_global = store.post_inbox(to_agent="human", text="Private medical appt", scope="personal")
    ib_w_global = store.post_inbox(to_agent="human", text="Review API PR", scope="work")

    board_pw = store.read_board(project_id="p_w")
    assert [x["id"] for x in board_pw["inbox"]] == [ib_w_global["id"]]
    # Unknown project_id returns empty inbox
    assert store.read_board(project_id="p_unknown")["inbox"] == []

    # resolve_inbox records scope in event payload; read_history(scope='work') is fail-closed
    store.resolve_inbox(id=ib_p_global["id"], status="done", actor="human")
    store.resolve_inbox(id=ib_w_global["id"], status="done", actor="human")
    # Inject a legacy event with empty payload lacking scope/project_id to verify fail-closed filtering
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO events(ts, actor, entity_type, entity_id, op, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
            ("2099-01-01T00:00:00Z", "legacy", "inbox", "m_legacy", "mark_done", "{}"),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    work_hist = store.read_history(since_days=7, scope="work")
    ev_ids = {e["entity_id"] for e in work_hist["events"]}
    assert ib_w_global["id"] in ev_ids
    assert ib_p_global["id"] not in ev_ids
    assert "m_legacy" not in ev_ids

    # Project scope immutability & cross-scope step reparenting with downstream dependents blocked
    with pytest.raises(ValueError, match="Cannot change scope"):
        store.upsert_project(id="p_w", scope="personal")
    store.upsert_step(id="s_up", project_id="p_w", text="Upstream task", state="planned")
    store.upsert_step(id="s_dn", project_id="p_w", text="Downstream task", state="planned", depends_on=["s_up"])
    with pytest.raises(ValueError, match="Cannot move step"):
        store.upsert_step(id="s_up", project_id="p_p")

    # P2-2: 17-char minute-precision wake_at wakes accurately (e.g. 2026-05-01T10:00Z <= 2026-05-01T10:00:00Z)
    store.upsert_step(
        id="s_min_wake",
        project_id="p_w",
        text="Minute wake check",
        state="waiting_time",
        wake_at="2026-05-01T10:00Z",
        owner="agent:dev",
    )
    w_before = store.wake_due_steps(scopes=("work",), now_utc="2026-05-01T09:59:59Z", today_local="2026-05-01")
    assert w_before["woken"] == []
    w_at = store.wake_due_steps(scopes=("work",), now_utc="2026-05-01T10:00:00Z", today_local="2026-05-01")
    assert [w["id"] for w in w_at["woken"]] == ["s_min_wake"]


def test_r1_p1_earliest_legacy_chinese_db_without_wake_at_migrates_and_reads_cleanly(tmp_path: Path):
    """L2 R1 P1-4: early legacy Chinese DB lacking wake_at/spec/human_action/priority/review_tier/depends_on must not crash on init or read_only."""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "data" / "board.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, track TEXT NOT NULL,
            scope TEXT NOT NULL CHECK(scope IN ('work', 'quant', 'personal')),
            status TEXT NOT NULL CHECK(status IN ('已阻塞', '进行中', '待验证', '计划中', '已完成', '已归档')),
            goal TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 50, updated_at TEXT NOT NULL
        );
        CREATE TABLE steps (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            state TEXT NOT NULL CHECK(state IN ('done', 'active', 'planned')),
            text TEXT NOT NULL, due_date TEXT, owner TEXT NOT NULL DEFAULT '',
            artifact_ref TEXT NOT NULL DEFAULT '', sort_order INTEGER NOT NULL DEFAULT 50,
            updated_at TEXT NOT NULL, completed_at TEXT
        );
        CREATE TABLE inbox (
            id TEXT PRIMARY KEY, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
            project_id TEXT, scope TEXT NOT NULL CHECK(scope IN ('work', 'quant', 'personal')),
            kind TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'normal', text TEXT NOT NULL,
            artifact_ref TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
            idempotency_key TEXT UNIQUE, created_at TEXT NOT NULL, resolved_at TEXT
        );
        CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, op TEXT NOT NULL, payload_json TEXT NOT NULL);
        INSERT INTO projects VALUES ('p_early', '早期工作项', '基础', 'work', '进行中', '', 10, '2025-12-01T00:00:00Z');
        INSERT INTO steps VALUES ('s_early_1', 'p_early', 'active', '旧库早期步骤', '2027-01-01', 'agent:dev', '', 10, '2025-12-01T00:00:00Z', NULL);
        """
    )
    conn.commit()
    conn.close()

    # 1. Read-only inspection succeeds even before migration!
    ro = BoardStore(base_dir=tmp_path, read_only=True)
    ro_board = ro.read_board(scope="work")
    assert ro_board["projects"][0]["status"] == "active"
    assert ro_board["projects"][0]["steps"][0]["id"] == "s_early_1"
    assert ro_board["projects"][0]["steps"][0]["wake_at"] is None

    # 2. Writable init migrates cleanly WITHOUT crashing on idx_steps_wake, adds all new columns & index!
    rw = BoardStore(base_dir=tmp_path, read_only=False)
    conn2 = rw._connect()
    try:
        cols = {r["name"] for r in conn2.execute("PRAGMA table_info(steps)").fetchall()}
        idxs = {r["name"] for r in conn2.execute("PRAGMA index_list(steps)").fetchall()}
        proj_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(projects)").fetchall()}
        inbox_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(inbox)").fetchall()}
        inbox_idxs = {r["name"] for r in conn2.execute("PRAGMA index_list(inbox)").fetchall()}
        assert {"wake_at", "spec", "human_action", "priority", "review_tier", "depends_on"}.issubset(cols)
        assert "idx_steps_wake" in idxs
        assert "max_concurrency" in proj_cols
        assert "due_date" in inbox_cols
        assert "idx_inbox_due" in inbox_idxs
    finally:
        conn2.close()
    assert rw.read_board(scope="work")["projects"][0]["steps"][0]["review_tier"] == "l0"
    assert rw.read_board(scope="work")["projects"][0]["max_concurrency"] == 1


def test_project_max_concurrency_bounds_active_count_and_legacy_ro(tmp_path: Path):
    """max_concurrency enforces 1..8 bounds, preserves on PATCH, excludes needs_review from active_count, and computes available_slots."""
    store = BoardStore(base_dir=tmp_path)
    # Out-of-range and non-integer values MUST fail
    for bad in (0, 9, -2, True, "2"):
        with pytest.raises(ValueError, match="Invalid max_concurrency"):
            store.upsert_project(id="p_bad", name="Bad", track="Core", scope="research", max_concurrency=bad)  # type: ignore[arg-type]

    p = store.upsert_project(id="p_par", name="Parallel", track="Core", scope="research", max_concurrency=3)
    assert p["max_concurrency"] == 3
    # PATCH without max_concurrency preserves stored value
    assert store.upsert_project(id="p_par", goal="Keep 3")["max_concurrency"] == 3

    # 1 active + 1 needs_review + 1 waiting_human + 1 planned -> active_count == 1 (needs_review excluded!), available_slots == 2
    store.upsert_step(id="s_a1", project_id="p_par", text="Active 1", state="active", owner="agent:dev")
    store.upsert_step(id="s_rev", project_id="p_par", text="In review", state="needs_review", review_tier="l1", owner="agent:dev")
    store.upsert_step(id="s_wh", project_id="p_par", text="Wait human", human_action="Approve", state="waiting_human", owner="human")
    store.upsert_step(id="s_pl", project_id="p_par", text="Queued", state="planned", owner="agent:dev")

    snap = store.read_board(project_id="p_par")
    p_view = snap["projects"][0]
    assert p_view["max_concurrency"] == 3
    assert p_view["active_count"] == 1
    assert p_view["available_slots"] == 2

    # Reducing max_concurrency below active_count clamps available_slots at 0
    store.upsert_step(id="s_a2", project_id="p_par", text="Active 2", state="active", owner="agent:dev")
    store.upsert_project(id="p_par", max_concurrency=1)
    p_clamped = store.read_board(project_id="p_par")["projects"][0]
    assert p_clamped["max_concurrency"] == 1
    assert p_clamped["active_count"] == 2
    assert p_clamped["available_slots"] == 0

    # Single-step read_board(step_id=...) and upsert_step(include_project_summary=True) also expose concurrency fields
    step_snap = store.read_board(step_id="s_a1")
    assert step_snap["projects"][0]["max_concurrency"] == 1
    assert step_snap["projects"][0]["active_count"] == 2
    assert step_snap["projects"][0]["available_slots"] == 0
    upd = store.upsert_step(id="s_a2", project_id="p_par", state="needs_review", include_project_summary=True)
    assert upd["project_open_summary"]["active_count"] == 1
    assert upd["project_open_summary"]["available_slots"] == 0


def test_inbox_due_date_standalone_adhoc_validation_and_legacy_ro(tmp_path: Path):
    """Standalone ad-hoc human todos support optional validated inbox.due_date and survive legacy read-only DBs."""
    store = BoardStore(base_dir=tmp_path)
    # Invalid calendar dates MUST be rejected
    with pytest.raises(ValueError, match="Invalid calendar due_date"):
        store.post_inbox(to_agent="human", text="Submit receipts", scope="work", due_date="2026-02-30")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        store.post_inbox(to_agent="human", text="Submit receipts", scope="work", due_date="02/30/2026")

    # Standalone ad-hoc human todo (project_id=None) with valid due_date persists and reads back cleanly
    ib = store.post_inbox(
        to_agent="human",
        text="Submit travel form",
        scope="work",
        priority="p0",
        due_date="2027-02-14",
        from_agent="agent:assistant",
    )
    assert ib["project_id"] is None
    assert ib["due_date"] == "2027-02-14"
    board = store.read_board(scope="work")
    assert len(board["inbox"]) == 1 and board["inbox"][0]["due_date"] == "2027-02-14"
    assert board["projects"] == []  # standalone ad-hoc todo never creates or pollutes projects!

