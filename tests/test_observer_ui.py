"""Tests for the strictly physically read-only `plugins/web-observer` plugin."""

from __future__ import annotations

import http.client
import importlib
import importlib.util
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentbus.events import EventBus
from agentbus.store import BoardStore


def _load_web_observer_module():
    plugin_path = Path(__file__).resolve().parent.parent / "plugins" / "web-observer" / "server.py"
    spec = importlib.util.spec_from_file_location("agentbus_plugin_web_observer", plugin_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_OBS = _load_web_observer_module()
DEFAULT_HOST = _OBS.DEFAULT_HOST
DEFAULT_PORT = _OBS.DEFAULT_PORT
build_observer_payload = _OBS.build_observer_payload
create_observer_server = _OBS.create_observer_server
format_elapsed_age = _OBS.format_elapsed_age
is_loopback_host = _OBS.is_loopback_host


def _seed(tmp_path: Path) -> tuple[BoardStore, EventBus]:
    bus = EventBus()
    store = BoardStore(base_dir=tmp_path, event_bus=bus)
    store.upsert_project(id="p_work", name="API <script>x</script>", track="Core", scope="work", status="active", priority=10)
    store.upsert_project(id="p_res", name="Research Lab", track="ML", scope="research", status="active", priority=20)
    store.upsert_project(id="p_life", name="Home Tasks", track="Life", scope="personal", status="planned", priority=30)

    store.upsert_step(
        id="s_pre",
        project_id="p_work",
        text="Run bench suite",
        state="blocked",
        priority="p1",
        review_tier="l1",
        owner="agent:dev",
        spec="Bench details <img src=x onerror=alert(1)>",
    )
    store.upsert_step(
        id="s_wh",
        project_id="p_work",
        text="Confirm canary budget and deploy",
        human_action="Approve canary",
        state="waiting_human",
        priority="p0",
        due_date="2027-01-10",
        owner="human",
        spec="Full canary approval context (loaded on demand only)",
    )
    store.upsert_step(
        id="s_locked",
        project_id="p_work",
        text="Ship v1.0 release",
        state="planned",
        priority="p0",
        review_tier="l2",
        depends_on=["s_pre"],
        owner="agent:dev",
    )
    store.upsert_step(
        id="s_done",
        project_id="p_work",
        text="Land auth tests",
        state="done",
        owner="agent:dev",
        artifact_ref="commit:1122334",
        spec="Long test log hidden from /api/board",
    )
    store.post_inbox(
        to_agent="human",
        text="Sign off budget",
        kind="decision",
        project_id="p_work",
        priority="p0",
        from_agent="agent:dev",
        artifact_ref="<b>unsafe-ref</b>",
    )
    store.post_inbox(
        to_agent="human",
        text="Submit travel receipts",
        kind="action",
        project_id=None,
        scope="work",
        priority="p0",
        due_date="2027-01-05",
        from_agent="agent:assistant",
    )
    return store, bus


def _req(host: str, port: int, method: str, path: str, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_observer_lives_only_in_plugins_and_has_standalone_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("agentbus.observer_ui")

    args = _OBS.build_parser().parse_args(
        ["--base-dir", str(tmp_path), "--host", "127.0.0.1", "--port", "8799", "--locale", "zh"]
    )
    assert args.base_dir == tmp_path
    assert args.host == "127.0.0.1"
    assert args.port == 8799
    assert args.locale == "zh"
    assert args.allow_remote is False

    # Tilde in --base-dir must expand even when invoked without a shell (e.g. systemd / LaunchAgent)
    monkeypatch.setenv("HOME", str(tmp_path))
    srv = create_observer_server(base_dir="~/.agentbus-tilde", host="127.0.0.1", port=0)
    try:
        assert srv.base_dir == tmp_path / ".agentbus-tilde"
    finally:
        srv.server_close()


def test_observer_loopback_lock_readonly_sqlite_and_elapsed_age(tmp_path: Path):
    assert DEFAULT_HOST == "127.0.0.1"
    assert DEFAULT_PORT == 8788
    assert is_loopback_host("127.0.0.1") and is_loopback_host("::1") and not is_loopback_host("0.0.0.0")

    with pytest.raises(ValueError, match="loopback"):
        create_observer_server(base_dir=tmp_path, host="0.0.0.0", port=0)

    store, _ = _seed(tmp_path)
    with pytest.raises(PermissionError, match="read_only"):
        build_observer_payload(store)

    ro = BoardStore(base_dir=tmp_path, read_only=True)
    conn = ro._connect()
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM steps")
    finally:
        conn.close()

    # Elapsed age formatting + 24h stale detection
    now = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
    assert format_elapsed_age((now - timedelta(minutes=12)).strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc=now) == ("12m", False)
    assert format_elapsed_age((now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc=now) == ("6h", False)
    assert format_elapsed_age((now - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc=now) == ("1d", True)


def test_observer_http_405_xss_escaping_copy_context_age_and_sse(tmp_path: Path):
    _, bus = _seed(tmp_path)
    srv = create_observer_server(base_dir=tmp_path, host="127.0.0.1", port=0, sse_poll_interval=0.05, event_bus=bus)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    host, port = srv.server_address[:2]
    try:
        # Mutating HTTP verbs strictly 405
        for verb in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            st, hdrs, body = _req(host, port, verb, "/api/board")
            assert st == 405 and hdrs.get("Allow") == "GET, HEAD" and json.loads(body)["ok"] is False

        # /api/board returns lean payload with age_label, unmet_dep_details, review_tier, zero inline specs,
        # and merges standalone dated human inbox into milestones without creating a fake project
        st, hdrs, body = _req(host, port, "GET", "/api/board")
        assert st == 200 and hdrs.get("X-Frame-Options") == "DENY"
        data = json.loads(body)
        assert data["read_only"] is True
        assert "Full canary approval context" not in body.decode("utf-8")
        work_p = next(p for p in data["projects"] if p["id"] == "p_work")
        assert work_p["max_concurrency"] == 1 and work_p["active_count"] == 0 and work_p["available_slots"] == 1
        locked = next(s for s in work_p["steps"] if s["id"] == "s_locked")
        assert locked["unmet_dep_details"] == [{"id": "s_pre", "state": "blocked"}]
        assert locked["review_tier"] == "l2"
        assert data["waiting_human"][0]["age_label"]
        adhoc_ms = next(m for m in data["milestones"] if m["source"] == "inbox")
        assert adhoc_ms["text"] == "Submit travel receipts"
        assert adhoc_ms["due_date"] == "2027-01-05"
        assert adhoc_ms["step_id"] is None and adhoc_ms["is_adhoc"] is True
        # Earlier ad-hoc due_date (2027-01-05) sorts before project milestone (2027-01-10)
        assert data["milestones"][0]["source"] == "inbox"

        # 304 Not Modified on matching fp
        assert _req(host, port, "GET", f"/api/board?fp={data['fp']}")[0] == 304

        # On-demand /api/step expands full spec and structured dependency titles/states
        st_s, _, body_s = _req(host, port, "GET", "/api/step?id=s_wh")
        assert st_s == 200 and "Full canary approval context" in json.loads(body_s)["step"]["spec"]
        st_l, _, body_l = _req(host, port, "GET", "/api/step?id=s_locked")
        assert st_l == 200
        locked_detail = json.loads(body_l)
        assert locked_detail["dep_steps"] == [{"id": "s_pre", "text": "Run bench suite", "state": "blocked", "met": False}]

        # SSE emits fp cleanly
        st_sse, hdrs_sse, body_sse = _req(host, port, "GET", "/api/events?once=1")
        assert st_sse == 200 and "text/event-stream" in hdrs_sse.get("Content-Type", "")
        assert f'"fp": "{data["fp"]}"' in body_sse.decode("utf-8")

        # HTML: strict CSP, zero <form>/<input>/innerHTML, soft calm light UI, drawer + XSS escaping
        st_h, hdrs_h, body_h = _req(host, port, "GET", "/")
        assert st_h == 200 and "form-action 'none'" in hdrs_h.get("Content-Security-Policy", "")
        html_str = body_h.decode("utf-8")
        assert "<form" not in html_str.lower() and "<input" not in html_str.lower() and "innerHTML" not in html_str
        assert "--bg: #F6F5F2" in html_str and "--alert: #C94536" in html_str and "--accent: #3A6A9B" in html_str
        assert "Copy Context" in html_str and 'data-copy-step-id="s_wh"' in html_str
        assert 'id="detail-drawer"' in html_str and "After Run bench" in html_str
        assert 'join("\\n")' in html_str  # ensure raw JS escape stays valid
        # Unified left-to-right visual priority: Left (col-side: actions + schedule) precedes Right (col-main: projects)
        assert html_str.index('class="col-side"') < html_str.index('id="projects-col"')
        assert "Ad-hoc" in html_str and "Submit travel receipts" in html_str
        assert 'class="m-row is-static"' in html_str
        # Machine clutter kept off main view (moved into on-demand drawer)
        assert "kpi-strip" not in html_str and "s_pre(blocked)" not in html_str
        assert "<script>x</script>" not in html_str and "&lt;script&gt;x&lt;/script&gt;" in html_str
        assert "<b>unsafe-ref</b>" not in html_str and "&lt;b&gt;unsafe-ref&lt;/b&gt;" in html_str
    finally:
        srv.shutdown()
        thread.join(timeout=3)
        srv.server_close()
