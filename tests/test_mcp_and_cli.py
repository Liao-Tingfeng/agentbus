"""Tests for the 6-tool MCP facade, `agentbus init`, CLI commands, trigger events, and check-registry."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agentbus import cli
from agentbus.mcp_server import create_mcp_server
from agentbus.store import BoardStore


def _call_mcp_tool(mcp, name: str, arguments: dict) -> dict:
    res = asyncio.run(mcp.call_tool(name, arguments))
    if hasattr(res, "content"):
        if getattr(res, "is_error", False) or getattr(res, "isError", False):
            raise RuntimeError(res.content[0].text)
        return json.loads(res.content[0].text)
    contents = res[0] if isinstance(res, tuple) else res
    return json.loads(contents[0].text)


def test_mcp_six_tools_step_id_alias_inbox_autolink_and_open_summary(tmp_path: Path):
    mcp = create_mcp_server(base_dir=tmp_path)
    tools = asyncio.run(mcp.list_tools())
    assert sorted(t.name for t in tools) == [
        "board_history",
        "board_read",
        "board_upsert_project",
        "board_upsert_step",
        "inbox_post",
        "inbox_resolve",
    ]

    # Create project & inbox via MCP (with max_concurrency)
    proj = _call_mcp_tool(
        mcp,
        "board_upsert_project",
        {"id": "p_api", "name": "Gateway", "track": "Core", "scope": "work", "status": "active", "max_concurrency": 2, "actor": "agent:lead"},
    )
    assert proj["id"] == "p_api" and proj["status"] == "active" and proj["max_concurrency"] == 2

    ib = _call_mcp_tool(
        mcp,
        "inbox_post",
        {"to_agent": "agent:dev", "text": "Add rate limiter", "project_id": "p_api", "from_agent": "agent:lead"},
    )
    ib_adhoc = _call_mcp_tool(
        mcp,
        "inbox_post",
        {
            "to_agent": "human",
            "text": "File expense report",
            "scope": "work",
            "priority": "p0",
            "due_date": "2027-02-01",
            "from_agent": "agent:assistant",
        },
    )
    assert ib_adhoc["project_id"] is None and ib_adhoc["due_date"] == "2027-02-01"

    # Create step via step_id alias + inbox_id auto-link -> returns project_open_summary + linked_inbox
    st = _call_mcp_tool(
        mcp,
        "board_upsert_step",
        {
            "step_id": "s_rl",
            "project_id": "p_api",
            "text": "Add token bucket",
            "state": "active",
            "priority": "p0",
            "review_tier": "l1",
            "owner": "agent:dev",
            "spec": "Detailed rate-limiter design spec",
            "inbox_id": ib["id"],
            "actor": "agent:dev",
        },
    )
    assert st["id"] == "s_rl"
    assert st["linked_inbox"] == {"id": ib["id"], "status": "acked", "changed": True}
    assert st["project_open_summary"]["open_count"] == 1
    assert st["project_open_summary"]["steps"][0]["id"] == "s_rl"

    # Compact default board_read omits spec and surfaces concurrency counts; step_id expands spec
    compact = _call_mcp_tool(mcp, "board_read", {"scope": "work"})
    p_compact = compact["projects"][0]
    assert p_compact["max_concurrency"] == 2 and p_compact["active_count"] == 1 and p_compact["available_slots"] == 1
    s_compact = p_compact["steps"][0]
    assert "spec" not in s_compact and s_compact["has_spec"] is True

    expanded = _call_mcp_tool(mcp, "board_read", {"step_id": "s_rl"})
    assert expanded["step"]["spec"] == "Detailed rate-limiter design spec"

    # History returns immutable audit events
    hist = _call_mcp_tool(mcp, "board_history", {"since_days": 1, "scope": "work"})
    assert len(hist["events"]) >= 3

    # Conflicting id + step_id and unknown extra parameters MUST be rejected at MCP boundary
    with pytest.raises(Exception):
        _call_mcp_tool(
            mcp,
            "board_upsert_step",
            {"id": "s_rl", "step_id": "s_other", "project_id": "p_api", "text": "Mismatch"},
        )
    with pytest.raises(Exception):
        _call_mcp_tool(
            mcp,
            "board_upsert_step",
            {"id": "s_rl", "project_id": "p_api", "unknown_ghost_param": "boom"},
        )


def test_cli_init_demo_snippets_trigger_events_and_check_registry(tmp_path: Path, capsys):
    base = tmp_path / "ab"
    assert cli.main(["--base-dir", str(base), "init", "--demo", "--json"]) == 0
    init_res = json.loads(capsys.readouterr().out)
    assert init_res["ok"] is True
    assert init_res["demo_seeded"] is True
    assert (base / "data" / "board.db").is_file()
    assert (base / "registry.json").is_file()
    # Ensure install snippets NEVER suggest `pip install agentbus` (PyPI name collision)
    snippets_blob = json.dumps(init_res["snippets"])
    assert "pip install agentbus" not in snippets_blob
    assert "Liao-Tingfeng/agentbus" in snippets_blob
    assert "status_command" in init_res["snippets"]
    assert "observer_command" not in init_res["snippets"]

    # Core CLI is strictly headless: `serve-observer` is NOT a core subcommand, while `status` renders read-only view
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["serve-observer"])
    # Missing DB prints a friendly error instead of raw SQLite traceback
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--base-dir", str(tmp_path / "uninit_dir"), "status"])
    assert exc_info.value.code == 1
    assert "agentbus init" in capsys.readouterr().err

    assert cli.main(["--base-dir", str(base), "status"]) == 0
    status_out = capsys.readouterr().out
    assert "AgentBus Status (read-only" in status_out
    assert "Needs Your Attention:" in status_out
    assert "Approve rollout" in status_out
    assert "Demo Service (p_demo)" in status_out
    assert "after=s_demo_1" in status_out

    # Open inbox attached to a completed project keeps its project_id label (never mislabeled ad-hoc)
    st_done_proj = BoardStore(base_dir=base)
    st_done_proj.upsert_project(id="p_archived_ref", name="Done Proj", scope="work", status="done")
    st_done_proj.post_inbox(to_agent="human", text="Postmortem sign-off", project_id="p_archived_ref", from_agent="agent:qa")
    assert cli.main(["--base-dir", str(base), "status", "--scope", "work"]) == 0
    status_out2 = capsys.readouterr().out
    assert "(p_archived_ref) Postmortem sign-off" in status_out2
    assert "(ad-hoc/work) Postmortem sign-off" not in status_out2

    # post-inbox --due-date creates a standalone ad-hoc human todo with due_date surfaced in compact snapshot
    assert (
        cli.main(
            [
                "--base-dir", str(base), "post-inbox",
                "--to", "human", "--scope", "work", "--priority", "p0",
                "--due-date", "2027-03-15", "--text", "File Q1 expense",
            ]
        )
        == 0
    )
    ib_cli = json.loads(capsys.readouterr().out)
    assert ib_cli["posted"] is True and ib_cli["id"]
    # set-project --max-concurrency updates project and exposes counts in compact snapshot
    assert cli.main(["--base-dir", str(base), "set-project", "--id", "p_demo", "--max-concurrency", "3"]) == 0
    proj_cli = json.loads(capsys.readouterr().out)
    assert proj_cli["max_concurrency"] == 3
    assert cli.main(["--base-dir", str(base), "snapshot", "--scope", "work", "--compact"]) == 0
    snap_cli = json.loads(capsys.readouterr().out)
    cli_item = next(x for x in snap_cli["inbox"] if x["id"] == ib_cli["id"])
    assert cli_item["project_id"] is None and cli_item["due_date"] == "2027-03-15"
    p_demo_snap = next(p for p in snap_cli["projects"] if p["id"] == "p_demo")
    assert p_demo_snap["max_concurrency"] == 3 and p_demo_snap["active_count"] == 1 and p_demo_snap["available_slots"] == 2

    # check-registry passes for demo project (registered in template registry.json)
    assert cli.main(["--base-dir", str(base), "check-registry"]) == 0
    chk = json.loads(capsys.readouterr().out)
    assert chk["ok"] is True and chk["orphan_work_projects"] == []

    # emit-event redacts secrets, computes pre-truncation critical flag, and deduplicates by event_key
    secret_payload = json.dumps({"api_key": "sk-supersecret1234567890", "risk": {"kill_switch": True}})
    assert (
        cli.main(
            [
                "--base-dir", str(base), "emit-event",
                "--type", "job_failed", "--project", "p_demo", "--source", "nightly-ci",
                "--key", "ci:run-1", "--summary", "Nightly job failed", "--payload", secret_payload,
            ]
        )
        == 0
    )
    ev1 = json.loads(capsys.readouterr().out)
    assert ev1["event_type"] == "job.failed"
    assert ev1["is_critical"] is True and ev1["has_anomaly"] is True
    assert "sk-supersecret" not in ev1["payload"] and "[REDACTED]" in ev1["payload"]

    # Same event_key deduplicates
    assert (
        cli.main(
            [
                "--base-dir", str(base), "emit-event",
                "--type", "job.failed", "--project", "p_demo", "--source", "nightly-ci",
                "--key", "ci:run-1", "--summary", "Nightly job failed",
            ]
        )
        == 0
    )
    ev_dup = json.loads(capsys.readouterr().out)
    assert ev_dup["deduplicated"] is True and ev_dup["should_trigger"] is False

    # ack-events marks processed
    assert cli.main(["--base-dir", str(base), "ack-events", "--ids", ev1["id"], "--note", "triaged"]) == 0
    ack = json.loads(capsys.readouterr().out)
    assert ack["updated"] == 1

    # wake-and-snapshot skips unready agent step inbox while waking ready due step
    store = BoardStore(base_dir=base)
    store.upsert_step(
        id="s_due_ready",
        project_id="p_demo",
        text="Due ready task",
        state="waiting_time",
        wake_at="2020-01-01T00:00:00Z",
        owner="agent:worker",
    )
    assert cli.main(["--base-dir", str(base), "wake-and-snapshot", "--scopes", "work", "--compact"]) == 0
    wake_out = json.loads(capsys.readouterr().out)
    assert [w["id"] for w in wake_out["woken_steps"]] == ["s_due_ready"]
    assert wake_out["woken_steps"][0]["inbox_id"]

    # L2 R1 P1-3: multi-scope wake-and-snapshot strictly excludes unselected scopes (e.g. research)
    store.upsert_project(id="p_res_hid", name="Hidden Research", track="R&D", scope="research", status="active")
    store.upsert_project(id="p_per_vis", name="Personal List", track="Life", scope="personal", status="active")
    store.upsert_step(id="s_res_ms", project_id="p_res_hid", text="Research deadline", state="planned", due_date="2027-03-01")
    store.post_inbox(to_agent="human", text="Research secret inbox", project_id="p_res_hid", from_agent="agent:res")
    assert cli.main(["--base-dir", str(base), "wake-and-snapshot", "--scopes", "work,personal", "--compact"]) == 0
    multi = json.loads(capsys.readouterr().out)
    assert {p["scope"] for p in multi["projects"]} <= {"work", "personal"}
    assert "p_res_hid" not in {p["id"] for p in multi["projects"]}
    assert "s_res_ms" not in {m["id"] for m in multi["milestones"]}
    assert all(i["scope"] in {"work", "personal"} for i in multi["inbox"])


def test_e1001_synthetic_demo_scenes_and_privacy_lock(tmp_path: Path):
    import importlib.util
    import sys

    eink_dir = Path(__file__).resolve().parent.parent / "plugins" / "eink-e1001"
    sys.path.insert(0, str(eink_dir))
    try:
        spec_r = importlib.util.spec_from_file_location("render_e1001", eink_dir / "render_e1001.py")
        mod_r = importlib.util.module_from_spec(spec_r)
        assert spec_r and spec_r.loader
        spec_r.loader.exec_module(mod_r)

        spec_d = importlib.util.spec_from_file_location("demo_showcase", eink_dir / "demo_showcase.py")
        mod_d = importlib.util.module_from_spec(spec_d)
        assert spec_d and spec_d.loader
        spec_d.loader.exec_module(mod_d)

        demo_dir = tmp_path / "demo_e1001"
        r1 = mod_d.run_scene(demo_dir, scene=1, locale="zh", reset=True, render=False)
        assert r1["ok"] is True and r1["synthetic_data_only"] is True

        # Privacy lock: personal scope life projects & ad-hoc todos exist in SQLite but MUST NOT appear in E1001 HTML
        store = BoardStore(base_dir=demo_dir, read_only=True)
        full_board = store.read_board()
        assert any(p["id"] == "p_bills" and p["scope"] == "personal" for p in full_board["projects"])
        assert any(p["id"] == "p_weekend" and p["scope"] == "personal" for p in full_board["projects"])
        assert any(
            i["project_id"] is None and i["scope"] == "work" and i["due_date"]
            for i in full_board["inbox"]
        )
        html_doc = mod_r.build_e1001_html(full_board, locale="zh")
        assert "新年促销上线" in html_doc
        assert "提交12月差旅报销单" in html_doc
        assert ">临<" in html_doc
        # Unified left-to-right visual priority on E1001: top-left actions -> bottom-left schedule -> right projects
        assert html_doc.index('class="act-zone"') < html_doc.index('class="dl-zone"') < html_doc.index('class="right"')
        assert "家里账单与缴费" not in html_doc
        assert "丰巢" not in html_doc
        assert "猫粮" not in html_doc

        # Scene 2 must trigger both anti-preemption and L2 self-approval hard blocks
        r2 = mod_d.run_scene(demo_dir, scene=2, locale="zh", render=False)
        assert r2["preemption_guard_triggered"]
        assert r2["self_approval_guard_triggered"]
        assert store.read_board(step_id="s_app_audit")["step"]["state"] == "done"
        assert store.read_board(step_id="s_app_beta")["step"]["state"] == "active"

        # Scene 3 clears waiting_human + all 3 work human inbox items (2 ad-hoc + 1 project) and unlocks s_launch_rollout
        r3 = mod_d.run_scene(demo_dir, scene=3, locale="zh", render=False)
        assert len(r3["resolved_inbox"]) == 3
        assert store.read_board(step_id="s_launch_kv")["step"]["state"] == "done"
        assert store.read_board(step_id="s_launch_rollout")["step"]["state"] == "active"
        assert store.read_board(scope="work", for_agent="human")["inbox"] == []
    finally:
        if str(eink_dir) in sys.path:
            sys.path.remove(str(eink_dir))
