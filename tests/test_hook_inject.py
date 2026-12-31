"""Tests for `agentbus.hooks.inject` (<30ms local SQLite, lane separation, review_tier, redteam zero-output)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agentbus.hooks import inject as hook_inject
from agentbus.store import BoardStore


def test_hook_separates_runnable_queue_from_waiting_time_and_exposes_review_tier(tmp_path: Path):
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_app", name="Web App", track="Core", scope="work", status="active", priority=10)
    store.upsert_project(id="p_priv", name="Personal", track="Life", scope="personal", status="active", priority=20)

    store.upsert_step(id="s_blk", project_id="p_app", text="Fix CI flake", state="blocked", priority="p1", owner="agent:dev")
    store.upsert_step(id="s_run_p0", project_id="p_app", text="Ship hotfix", state="planned", priority="p0", review_tier="l1", owner="agent:dev")
    store.upsert_step(id="s_dep", project_id="p_app", text="Deploy v2", state="planned", priority="p0", review_tier="l2", depends_on=["s_blk"], owner="agent:dev")
    store.upsert_step(id="s_wt", project_id="p_app", text="Recheck vendor", state="waiting_time", wake_at="2027-02-01", owner="human")
    store.upsert_step(id="s_priv", project_id="p_priv", text="Dentist appointment", state="active")

    snap = hook_inject._read_local_sqlite(str(store.db_path))
    assert snap is not None
    entry = {"id": "app", "scope": "work", "project_ids": ["p_app"], "agents": ["agent:dev"]}
    out = hook_inject._render_snippet(snap, entry)

    # Immediate lane shows blocked + runnable P0|L1 queue head, NOT crowded out by future waiting_time!
    assert "[s_blk|blocked]" in out
    assert "Next(1+1 dep-locked): [s_run_p0|planned|P0|L1] Ship hotfix" in out
    # Future waiting_time appears on its own separate Scheduled/Milestones lane
    assert "Scheduled/Milestones:" in out and "[s_wt|waiting_time]" in out
    # Unified width hint matches guards.py (text<=20 / human_action<=16)
    assert "text<=20" in out and "human_action<=16" in out
    # Zero cross-scope personal leak
    assert "Dentist appointment" not in out


def test_hook_cli_latency_idle_zero_and_redteam_sandbox_isolation(tmp_path: Path):
    store = BoardStore(base_dir=tmp_path)
    store.upsert_project(id="p_app", name="Web App", track="Core", scope="work", status="active")
    store.upsert_project(id="p_idle", name="Idle Repo", track="Core", scope="work", status="planned")
    store.upsert_step(id="s_1", project_id="p_app", text="Build API", state="active", review_tier="l2", owner="agent:dev")

    work_dir = tmp_path / "ws_app"
    idle_dir = tmp_path / "ws_idle"
    rt_dir = tmp_path / "redteam-sandbox"
    for d in (work_dir, idle_dir, rt_dir):
        d.mkdir()

    reg_path = tmp_path / "registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "deny_prefixes": [],
                "deny_segments": ["redteam-sandbox"],
                "entries": [
                    {"id": "app", "scope": "work", "repo_paths": [str(work_dir)], "project_ids": ["p_app"], "agents": ["agent:dev"]},
                    {"id": "idle", "scope": "work", "repo_paths": [str(idle_dir)], "project_ids": ["p_idle"], "agents": ["agent:idle"]},
                ],
            }
        ),
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "AGENTBUS_DIR": str(tmp_path),
        "AGENTBUS_REGISTRY": str(reg_path),
        "AGENTBUS_LOCAL_DB": str(store.db_path),
        "T3CODE_THREAD_ID": "",
    }

    def run(harness: str, cwd: Path, prompt: str = "") -> str:
        res = subprocess.run(
            [sys.executable, "-m", "agentbus.hooks.inject", "--harness", harness],
            input=json.dumps({"cwd": str(cwd), "hookEventName": "SessionStart", "prompt": prompt}),
            text=True,
            capture_output=True,
            env=env,
            timeout=5,
            check=True,
        )
        return res.stdout

    # 1. Active workspace gets injected with L2 tag
    out_app = json.loads(run("antigravity", work_dir))
    assert "[s_1|active|L2]" in out_app["injectSteps"][0]["systemMessage"]["systemMessage"]

    # 2. Idle subproject -> strictly zero injection
    assert json.loads(run("antigravity", idle_dir)) == {}
    assert run("claude", idle_dir) == ""

    # 3. Red-team sandbox -> strictly zero injection
    assert json.loads(run("antigravity", rt_dir)) == {}
    assert run("claude", rt_dir) == ""

    # 4. In-process SQLite read + render stays well under 30ms
    t0 = time.perf_counter()
    snap = hook_inject._read_local_sqlite(str(store.db_path))
    assert snap is not None
    _ = hook_inject._render_snippet(snap, {"id": "app", "scope": "work", "project_ids": ["p_app"], "agents": ["agent:dev"]})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 30.0

    # 5. L2 R1 P2-2: malformed invocationNum fails open cleanly without crashing hook
    res_bad_inv = subprocess.run(
        [sys.executable, "-m", "agentbus.hooks.inject", "--harness", "antigravity"],
        input=json.dumps({"cwd": str(work_dir), "hookEventName": "PreInvocation", "invocationNum": "not-an-int"}),
        text=True,
        capture_output=True,
        env=env,
        timeout=5,
        check=True,
    )
    assert "[s_1|active|L2]" in json.loads(res_bad_inv.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
