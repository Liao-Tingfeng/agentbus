"""Unified `agentbus` CLI: init, serve-mcp, status, snapshot, wake, mark-step, inbox, events, check-registry."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agentbus.guards import step_priority_rank
from agentbus.store import BoardStore, DEFAULT_BASE_DIR


def _dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _compact_board(board: dict[str, Any]) -> dict[str, Any]:
    return {
        "generated_at": board.get("generated_at", ""),
        "projects": [
            {
                "id": p["id"],
                "name": p["name"],
                "scope": p["scope"],
                "status": p["status"],
                "stored_status": p.get("stored_status", p["status"]),
                "done_count": int(p.get("done_count", 0)),
                "max_concurrency": int(p.get("max_concurrency", 1)),
                "active_count": int(p.get("active_count", 0)),
                "available_slots": int(p.get("available_slots", 0)),
                "updated_at": p.get("updated_at", ""),
                "steps": [
                    {
                        "id": s["id"],
                        "state": s["state"],
                        "text": s["text"],
                        "human_action": s.get("human_action", ""),
                        "due_date": s.get("due_date"),
                        "wake_at": s.get("wake_at"),
                        "owner": s.get("owner", ""),
                        "priority": s.get("priority", "p1"),
                        "review_tier": s.get("review_tier", "l0"),
                        "depends_on": s.get("depends_on", []),
                        "is_ready": bool(s.get("is_ready", True)),
                        "unmet_deps": s.get("unmet_deps", []),
                        "unmet_dep_details": s.get("unmet_dep_details", []),
                        "updated_at": s.get("updated_at", ""),
                    }
                    for s in p.get("steps", [])
                    if s.get("state") not in ("done", "cancelled")
                ],
            }
            for p in board.get("projects", [])
        ],
        "milestones": [
            {
                "id": m["id"],
                "project_id": m["project_id"],
                "due_date": m.get("due_date"),
                "wake_at": m.get("wake_at"),
                "priority": m.get("priority", "p1"),
                "text": m["text"],
                "human_action": m.get("human_action", ""),
            }
            for m in board.get("milestones", [])
        ],
        "inbox": [
            {
                "id": i["id"],
                "from_agent": i.get("from_agent", ""),
                "to_agent": i["to_agent"],
                "project_id": i.get("project_id"),
                "scope": i["scope"],
                "kind": i["kind"],
                "priority": i["priority"],
                "status": i.get("status", "open"),
                "text": i["text"],
                "due_date": i.get("due_date"),
                "created_at": i.get("created_at", ""),
            }
            for i in board.get("inbox", [])
        ],
    }


def _default_registry_template() -> dict[str, Any]:
    return {
        "deny_prefixes": [],
        "deny_segments": ["redteam-sandbox"],
        "entries": [
            {
                "id": "hq",
                "name": "Coordinator HQ",
                "scope": "global",
                "global_view": True,
                "repo_paths": [],
                "project_ids": [],
                "agents": ["agent:hq"],
            },
            {
                "id": "demo",
                "name": "Demo Workspace",
                "scope": "work",
                "repo_paths": [],
                "project_ids": ["p_demo"],
                "agents": ["agent:worker"],
            },
        ],
    }


def _build_client_snippets(base_dir: Path) -> dict[str, str]:
    base_str = str(base_dir)
    uvx_spec = "git+https://github.com/Liao-Tingfeng/agentbus"
    mcp_block = json.dumps(
        {
            "mcpServers": {
                "agentbus": {
                    "command": "agentbus",
                    "args": ["--base-dir", base_str, "serve-mcp"],
                }
            }
        },
        indent=2,
    )
    uvx_block = json.dumps(
        {
            "mcpServers": {
                "agentbus": {
                    "command": "uvx",
                    "args": ["--from", uvx_spec, "agentbus", "--base-dir", base_str, "serve-mcp"],
                }
            }
        },
        indent=2,
    )
    codex_toml = (
        "[mcp_servers.agentbus]\n"
        'command = "agentbus"\n'
        f'args = ["--base-dir", "{base_str}", "serve-mcp"]\n'
    )
    hook_cmd = f"python3 -m agentbus.hooks.inject --harness claude"
    return {
        "claude_code_mcp": f"claude mcp add agentbus -- agentbus --base-dir {base_str} serve-mcp",
        "cursor_or_antigravity_mcp_json": mcp_block,
        "uvx_zero_install_mcp_json": uvx_block,
        "codex_config_toml": codex_toml,
        "session_hook_command": hook_cmd,
        "status_command": f"agentbus --base-dir {base_str} status",
    }


def cmd_init(args: argparse.Namespace) -> dict[str, Any] | None:
    base_dir = Path(args.base_dir).expanduser() if args.base_dir else DEFAULT_BASE_DIR
    store = BoardStore(base_dir=base_dir)
    reg_path = base_dir / "registry.json"
    registry_created = False
    if not reg_path.exists():
        reg_path.write_text(json.dumps(_default_registry_template(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        registry_created = True

    demo_seeded = False
    if args.demo:
        existing = store.read_board(project_id="p_demo", include_completed=True).get("projects", [])
        if not existing:
            store.upsert_project(
                id="p_demo",
                name="Demo Service",
                track="Backend",
                scope="work",
                status="active",
                goal="Sample project created by `agentbus init --demo`",
                priority=10,
                actor="human",
            )
            store.upsert_step(
                id="s_demo_1",
                project_id="p_demo",
                text="Verify local API tests",
                state="active",
                priority="p1",
                owner="agent:worker",
                spec="Run pytest and record baseline latency before refactoring.",
                actor="human",
            )
            store.upsert_step(
                id="s_demo_2",
                project_id="p_demo",
                text="Release v0.2 build",
                state="planned",
                priority="p0",
                review_tier="l1",
                depends_on=["s_demo_1"],
                owner="agent:worker",
                spec="Depends on s_demo_1 passing; requires independent L1 diff sign-off.",
                actor="human",
            )
            store.upsert_step(
                id="s_demo_3",
                project_id="p_demo",
                text="Approve prod rollout",
                human_action="Approve rollout",
                state="waiting_human",
                priority="p0",
                owner="human",
                spec="Confirm canary error budget before enabling production traffic.",
                actor="agent:worker",
            )
            demo_seeded = True

    snippets = _build_client_snippets(base_dir)
    payload = {
        "ok": True,
        "base_dir": str(base_dir),
        "db_path": str(store.db_path),
        "registry_path": str(reg_path),
        "registry_created": registry_created,
        "demo_seeded": demo_seeded,
        "snippets": snippets,
    }
    if args.json:
        return payload

    sys.stdout.write(
        f"Initialized agentbus at {base_dir}\n"
        f"  SQLite DB : {store.db_path}\n"
        f"  Registry  : {reg_path} ({'created' if registry_created else 'kept existing'})\n"
        + ("  Demo data : seeded project p_demo (3 steps)\n" if demo_seeded else "")
        + "\n--- 1. Claude Code (MCP) ---\n"
        + snippets["claude_code_mcp"]
        + "\n\n--- 2. Cursor / Antigravity / Claude Desktop (mcp.json) ---\n"
        + snippets["cursor_or_antigravity_mcp_json"]
        + "\n\n--- 3. Codex CLI (~/.codex/config.toml) ---\n"
        + snippets["codex_config_toml"]
        + "\n--- 4. Zero-Install via uvx (optional) ---\n"
        + snippets["uvx_zero_install_mcp_json"]
        + "\n\n--- 5. Inspect Live State in Terminal (read-only) ---\n"
        + snippets["status_command"]
        + "\n(Optional UI plugins: plugins/web-observer/server.py, plugins/eink-e1001/)\n"
    )
    return None


def cmd_serve_mcp(args: argparse.Namespace) -> None:
    from agentbus.mcp_server import run_mcp_server

    run_mcp_server(base_dir=args.base_dir)
    return None


_STATUS_STATE_ORDER = {
    "waiting_human": 0,
    "active": 1,
    "needs_review": 2,
    "blocked": 3,
    "waiting_time": 4,
    "planned": 5,
}
_STATUS_MARKER = {
    "waiting_human": "!",
    "active": ">",
    "needs_review": "?",
    "blocked": "x",
    "waiting_time": "@",
    "planned": "-",
}


def format_status(board: dict[str, Any], *, base_dir: Path) -> str:
    projects = board.get("projects", [])
    inbox = board.get("inbox", [])
    proj_names = {p["id"]: p["name"] for p in projects}

    waiting_human = [
        (p, s)
        for p in projects
        for s in p.get("steps", [])
        if s.get("state") == "waiting_human"
    ]
    waiting_human.sort(key=lambda pair: (step_priority_rank(pair[1].get("priority")), pair[1]["id"]))
    human_inbox = [i for i in inbox if i.get("to_agent") == "human"]
    agent_inbox = [i for i in inbox if i.get("to_agent") != "human"]
    total_active = sum(int(p.get("active_count", 0)) for p in projects)

    lines = [
        f"AgentBus Status (read-only · {base_dir})",
        f"Summary: {len(projects)} projects · {total_active} active · "
        f"{len(waiting_human)} waiting_human · {len(human_inbox)} human_inbox",
    ]

    if waiting_human or human_inbox:
        lines.append("")
        lines.append("Needs Your Attention:")
        for p, s in waiting_human:
            label = str(s.get("human_action") or s.get("text") or "").strip()
            due = f" due={s['due_date']}" if s.get("due_date") else ""
            lines.append(f"  ! [{s.get('priority', 'p1')}] ({p['name']}) {label}  [{s['id']}{due}]")
        for i in human_inbox:
            pid = str(i.get("project_id") or "").strip()
            ctx = proj_names.get(pid, pid) if pid else f"ad-hoc/{i.get('scope', '')}"
            due = f" due={i['due_date']}" if i.get("due_date") else ""
            lines.append(f"  ! [{i.get('priority', 'p1')}] ({ctx}) {i['text']}  [{i['id']}{due}]")

    lines.append("")
    if not projects:
        lines.append("No active projects.")
    else:
        lines.append("Projects:")
        for p in projects:
            lines.append(
                f"  [{p['scope']}] {p['name']} ({p['id']})  status={p['status']}  "
                f"slots={p.get('active_count', 0)}/{p.get('max_concurrency', 1)}  done={p.get('done_count', 0)}"
            )
            open_steps = [s for s in p.get("steps", []) if s.get("state") not in ("done", "cancelled")]
            open_steps.sort(
                key=lambda s: (_STATUS_STATE_ORDER.get(s.get("state", ""), 9), step_priority_rank(s.get("priority")), s["id"])
            )
            if not open_steps:
                lines.append("    (all clear)")
            for s in open_steps:
                st = str(s.get("state", ""))
                mark = _STATUS_MARKER.get(st, "-")
                tier = str(s.get("review_tier") or "l0")
                tag = f"{st}/{s.get('priority', 'p1')}" + (f"/{tier}" if tier != "l0" else "")
                meta = [s["id"]]
                if s.get("owner"):
                    meta.append(f"owner={s['owner']}")
                if s.get("due_date"):
                    meta.append(f"due={s['due_date']}")
                if s.get("wake_at"):
                    meta.append(f"wake={str(s['wake_at'])[:16]}")
                if s.get("unmet_deps"):
                    meta.append(f"after={','.join(s['unmet_deps'])}")
                lines.append(f"    {mark} [{tag}] {s['text']}  ({', '.join(meta)})")

    if agent_inbox:
        lines.append("")
        lines.append(f"Agent Inbox ({len(agent_inbox)}):")
        for i in agent_inbox:
            pid = str(i.get("project_id") or "").strip()
            ctx = proj_names.get(pid, pid) if pid else i.get("scope", "")
            lines.append(f"  · [{i.get('priority', 'normal')}] -> {i['to_agent']} ({ctx}): {i['text']}  [{i['id']}]")

    return "\n".join(lines) + "\n"


def cmd_status(args: argparse.Namespace) -> None:
    resolved_base = Path(args.base_dir).expanduser() if args.base_dir else DEFAULT_BASE_DIR
    store = BoardStore(base_dir=resolved_base, read_only=True)
    if not store.db_path.is_file():
        sys.stderr.write(f"agentbus database not found at {store.db_path} — run 'agentbus init' first.\n")
        raise SystemExit(1)
    board = store.read_board(
        scope=args.scope,
        project_id=args.project_id,
        include_done=False,
        include_spec=False,
    )
    sys.stdout.write(format_status(board, base_dir=resolved_base))
    return None


def cmd_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    store = BoardStore(base_dir=args.base_dir, read_only=True)
    board = store.read_board(
        scope=args.scope,
        project_id=args.project_id,
        include_done=not args.compact,
        include_spec=not args.compact,
    )
    out = _compact_board(board) if args.compact else board
    out["fp"] = store.data_fingerprint()
    return out


def cmd_wake_and_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    also_owners = [o.strip() for o in (args.also_owners or "").split(",") if o.strip()]
    store = BoardStore(base_dir=args.base_dir)
    wake_res = store.wake_due_steps(
        scopes=scopes,
        project_id=args.project_id,
        owners=also_owners,
        actor=args.actor,
    )
    read_scope = scopes[0] if len(scopes) == 1 else ""
    board = store.read_board(
        scope=read_scope,
        project_id=args.project_id,
        include_done=not args.compact,
        include_spec=not args.compact,
    )
    if len(scopes) > 1:
        scope_set = set(scopes)
        owner_set = set(also_owners)
        board["projects"] = [p for p in board.get("projects", []) if p.get("scope") in scope_set]
        allowed_pids = {p["id"] for p in board["projects"]}
        board["milestones"] = [m for m in board.get("milestones", []) if m.get("project_id") in allowed_pids]
        board["inbox"] = [
            i for i in board.get("inbox", [])
            if i.get("scope") in scope_set or (owner_set and i.get("to_agent") in owner_set)
        ]

    inbox = board.get("inbox", [])
    projects = board.get("projects", [])
    human_inbox_ids = sorted(str(x["id"]) for x in inbox if x.get("to_agent") == "human" and x.get("id"))
    waiting_human_step_ids = sorted(
        str(s["id"])
        for p in projects
        for s in p.get("steps", [])
        if s.get("state") == "waiting_human" and s.get("id")
    )
    agent_ids = (
        sorted(
            str(x["id"])
            for x in inbox
            if x.get("to_agent") == args.agent
            and (x.get("from_agent") != args.actor or str(x.get("idempotency_key") or "").startswith("wake:"))
            and x.get("id")
        )
        if args.agent
        else []
    )
    pending_events = store.list_pending_events(project_id=args.project_id, scopes=scopes)
    out = _compact_board(board) if args.compact else board
    out.update(
        {
            "fp": store.data_fingerprint(),
            "woken_steps": wake_res["woken"],
            "wake_errors": wake_res["errors"],
            "pending_events": pending_events,
            "human_inbox_ids": human_inbox_ids,
            "waiting_human_step_ids": waiting_human_step_ids,
            "agent_inbox_fp": ",".join(agent_ids) if agent_ids else "none",
        }
    )
    return out


def cmd_post_inbox(args: argparse.Namespace) -> dict[str, Any]:
    store = BoardStore(base_dir=args.base_dir)
    pid = args.project_id.strip()
    if pid and args.allow_unknown_project:
        known = {p["id"] for p in store.read_board(include_completed=True).get("projects", [])}
        if pid not in known:
            pid = ""
    if args.dedupe_open_text:
        open_items = store.read_board(scope=args.scope or "").get("inbox", [])
        if any(x.get("text") == args.text.strip() and x.get("to_agent") == args.to.strip() for x in open_items):
            return {"posted": False, "skippedReason": "already_open", "error": ""}
    res = store.post_inbox(
        to_agent=args.to,
        text=args.text,
        kind=args.kind,
        project_id=pid,
        scope=args.scope or None,
        priority=args.priority,
        from_agent=args.from_agent,
        artifact_ref=args.artifact_ref,
        due_date=args.due_date or None,
        idempotency_key=args.idem,
    )
    dedup = bool(res.get("deduplicated"))
    return {
        "posted": not dedup,
        "skippedReason": "idempotent_dup" if dedup else "",
        "id": res.get("id", ""),
        "error": "",
    }


def cmd_set_project(args: argparse.Namespace) -> dict[str, Any]:
    store = BoardStore(base_dir=args.base_dir)
    return store.upsert_project(
        id=args.id,
        name=args.name,
        track=args.track,
        scope=args.scope,
        status=args.status,
        goal=args.goal,
        priority=args.priority,
        max_concurrency=args.max_concurrency,
        actor=args.actor,
    )


def cmd_mark_step(args: argparse.Namespace) -> dict[str, Any]:
    store = BoardStore(base_dir=args.base_dir)
    return store.upsert_step(
        id=args.id,
        step_id=args.step_id,
        project_id=args.project_id,
        state=args.state,
        text=args.text,
        human_action=args.human_action,
        due_date=args.due_date,
        wake_at=args.wake_at,
        spec=args.spec,
        owner=args.owner,
        artifact_ref=args.artifact_ref,
        priority=args.priority,
        review_tier=args.review_tier,
        depends_on=args.depends_on,
        inbox_id=args.inbox_id,
        force=args.force,
        actor=args.actor,
    )


def cmd_emit_event(args: argparse.Namespace) -> dict[str, Any]:
    payload_text = args.payload or ""
    if args.payload_file:
        p = Path(args.payload_file)
        with p.open("rb") as fh:
            payload_text = fh.read(32768).decode("utf-8", errors="replace")
    store = BoardStore(base_dir=args.base_dir)
    return store.emit_trigger_event(
        event_type=args.event_type,
        project_id=args.project_id,
        source=args.source,
        event_key=args.event_key,
        summary=args.summary,
        artifact_ref=args.artifact_ref,
        payload=payload_text,
        severity=args.severity,
        cooldown_sec=args.cooldown_sec,
        bypass_cooldown=args.bypass_cooldown,
        now_utc=args.now_utc,
    )


def cmd_ack_events(args: argparse.Namespace) -> dict[str, Any]:
    ids: list[str] = []
    if args.ids:
        ids.extend(x.strip() for x in args.ids.split(",") if x.strip())
    if args.id:
        ids.extend(x.strip() for x in args.id if x.strip())
    store = BoardStore(base_dir=args.base_dir)
    return store.ack_trigger_events(ids, status=args.status, note=args.note)


def cmd_check_registry(args: argparse.Namespace) -> dict[str, Any]:
    base_dir = Path(args.base_dir).expanduser() if args.base_dir else DEFAULT_BASE_DIR
    reg_path = Path(args.registry).expanduser() if args.registry else (base_dir / "registry.json")
    if not reg_path.is_file():
        return {"ok": False, "error": f"registry not found: {reg_path}"}
    try:
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"registry JSON invalid: {exc}"}
    if not isinstance(reg, dict):
        return {"ok": False, "error": "registry JSON root must be an object"}

    routed_pids: set[str] = set()
    for entry in reg.get("entries") or ():
        if isinstance(entry, dict):
            for pid in entry.get("project_ids") or ():
                if isinstance(pid, str) and pid.strip():
                    routed_pids.add(pid.strip())

    store = BoardStore(base_dir=base_dir, read_only=True)
    board = store.read_board(scope=args.scope, include_done=False, include_spec=False)
    active_projects = board.get("projects", [])
    active_ids = {p["id"] for p in active_projects}

    orphan_projects = [
        {"id": p["id"], "name": p["name"], "scope": p["scope"], "status": p["status"]}
        for p in active_projects
        if p["id"] not in routed_pids
    ]
    orphan_work = [p for p in orphan_projects if p["scope"] == "work"]
    orphan_research = [p for p in orphan_projects if p["scope"] in ("research", "quant")]
    unrouted_personal = [p for p in orphan_projects if p["scope"] == "personal"]
    dangling_registry = sorted(pid for pid in routed_pids if pid not in active_ids) if not args.scope else []

    return {
        "ok": len(orphan_work) == 0 and len(orphan_research) == 0,
        "registry": str(reg_path),
        "active_project_count": len(active_projects),
        "routed_project_count": len(routed_pids),
        "orphan_projects": orphan_projects,
        "orphan_work_projects": orphan_work,
        "orphan_research_projects": orphan_research,
        "unrouted_personal_projects": unrouted_personal,
        "dangling_registry_projects": dangling_registry,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentbus", allow_abbrev=False)
    p.add_argument("--base-dir", type=Path, default=None, help="Data directory (default: $AGENTBUS_DIR or ~/.agentbus)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_init = sub.add_parser("init", allow_abbrev=False, help="Initialize local ~/.agentbus and print client snippets")
    sp_init.add_argument("--demo", action="store_true", help="Seed a small demo project for quick testing")
    sp_init.add_argument("--json", action="store_true", help="Output initialization result as JSON")
    sp_init.set_defaults(fn=cmd_init)

    sp_mcp = sub.add_parser("serve-mcp", allow_abbrev=False, help="Run the 6-tool stdio MCP server")
    sp_mcp.set_defaults(fn=cmd_serve_mcp)

    sp_status = sub.add_parser("status", allow_abbrev=False, help="Print read-only terminal overview of projects, queue, and attention items")
    sp_status.add_argument("--scope", default="")
    sp_status.add_argument("--project-id", default="")
    sp_status.set_defaults(fn=cmd_status)

    sp_snap = sub.add_parser("snapshot", allow_abbrev=False, help="Dump read-only JSON snapshot")
    sp_snap.add_argument("--scope", default="")
    sp_snap.add_argument("--project-id", default="")
    sp_snap.add_argument("--compact", action="store_true")
    sp_snap.set_defaults(fn=cmd_snapshot)

    sp_wake = sub.add_parser("wake-and-snapshot", allow_abbrev=False, help="Wake due waiting_time steps and dump snapshot")
    sp_wake.add_argument("--scopes", default="work,personal")
    sp_wake.add_argument("--project-id", default="")
    sp_wake.add_argument("--also-owners", default="")
    sp_wake.add_argument("--actor", default="agent:patrol")
    sp_wake.add_argument("--agent", default="")
    sp_wake.add_argument("--compact", action="store_true")
    sp_wake.set_defaults(fn=cmd_wake_and_snapshot)

    sp_post = sub.add_parser("post-inbox", allow_abbrev=False, help="Post an async inbox item")
    sp_post.add_argument("--to", required=True)
    sp_post.add_argument("--text", required=True)
    sp_post.add_argument("--kind", default="handoff")
    sp_post.add_argument("--project-id", default="")
    sp_post.add_argument("--scope", default="")
    sp_post.add_argument("--priority", default="normal")
    sp_post.add_argument("--from-agent", default="agent")
    sp_post.add_argument("--artifact-ref", default="")
    sp_post.add_argument("--due-date", default="")
    sp_post.add_argument("--idem", default="")
    sp_post.add_argument("--dedupe-open-text", action="store_true")
    sp_post.add_argument("--allow-unknown-project", action="store_true")
    sp_post.set_defaults(fn=cmd_post_inbox)

    sp_proj = sub.add_parser("set-project", allow_abbrev=False, help="Create or PATCH-update a project (e.g. --max-concurrency)")
    sp_proj.add_argument("--id", default="")
    sp_proj.add_argument("--name", default=None)
    sp_proj.add_argument("--track", default=None)
    sp_proj.add_argument("--scope", default=None)
    sp_proj.add_argument("--status", default=None)
    sp_proj.add_argument("--goal", default=None)
    sp_proj.add_argument("--priority", type=int, default=None)
    sp_proj.add_argument("--max-concurrency", type=int, default=None)
    sp_proj.add_argument("--actor", default="agent")
    sp_proj.set_defaults(fn=cmd_set_project)

    sp_mark = sub.add_parser("mark-step", allow_abbrev=False, help="Create or PATCH-update a step")
    sp_mark.add_argument("--id", default="")
    sp_mark.add_argument("--step-id", dest="step_id", default="")
    sp_mark.add_argument("--project-id", required=True)
    sp_mark.add_argument("--state", default=None)
    sp_mark.add_argument("--text", default=None)
    sp_mark.add_argument("--human-action", default=None)
    sp_mark.add_argument("--due-date", default=None)
    sp_mark.add_argument("--wake-at", default=None)
    sp_mark.add_argument("--spec", default=None)
    sp_mark.add_argument("--owner", default=None)
    sp_mark.add_argument("--artifact-ref", default=None)
    sp_mark.add_argument("--priority", default=None)
    sp_mark.add_argument("--review-tier", default=None)
    sp_mark.add_argument("--depends-on", default=None)
    sp_mark.add_argument("--inbox-id", default="")
    sp_mark.add_argument("--force", action="store_true")
    sp_mark.add_argument("--actor", default="agent")
    sp_mark.set_defaults(fn=cmd_mark_step)

    sp_emit = sub.add_parser("emit-event", allow_abbrev=False, help="Emit an idempotent external trigger event")
    sp_emit.add_argument("--type", dest="event_type", required=True)
    sp_emit.add_argument("--project", "--project-id", dest="project_id", required=True)
    sp_emit.add_argument("--source", required=True)
    sp_emit.add_argument("--key", "--event-key", dest="event_key", required=True)
    sp_emit.add_argument("--summary", required=True)
    sp_emit.add_argument("--artifact", "--artifact-ref", dest="artifact_ref", default="")
    sp_emit.add_argument("--payload", default="")
    sp_emit.add_argument("--payload-file", default="")
    sp_emit.add_argument("--severity", default="")
    sp_emit.add_argument("--cooldown-sec", type=int, default=None)
    sp_emit.add_argument("--bypass-cooldown", action="store_true")
    sp_emit.add_argument("--now-utc", default=None)
    sp_emit.set_defaults(fn=cmd_emit_event)

    sp_ack = sub.add_parser("ack-events", allow_abbrev=False, help="Acknowledge pending trigger events")
    sp_ack.add_argument("--ids", default="")
    sp_ack.add_argument("--id", action="append", default=[])
    sp_ack.add_argument("--status", default="processed", choices=["processed", "suppressed"])
    sp_ack.add_argument("--note", default="")
    sp_ack.set_defaults(fn=cmd_ack_events)

    sp_chk = sub.add_parser("check-registry", allow_abbrev=False, help="Detect active projects missing workspace routing")
    sp_chk.add_argument("--registry", default="")
    sp_chk.add_argument("--scope", default="")
    sp_chk.set_defaults(fn=cmd_check_registry)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = args.fn(args)
    if result is not None:
        sys.stdout.write(_dump_json(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
