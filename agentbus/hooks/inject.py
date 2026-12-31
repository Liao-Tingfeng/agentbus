#!/usr/bin/env python3
"""Ultra-thin agentbus session context injector (< 30ms, fail-open, stdlib-only).

Invariants:
- Pure local SQLite `mode=ro` by default (`$AGENTBUS_DIR/data/board.db` or `~/.agentbus/data/board.db`),
  with optional JSON cache fallback (`AGENTBUS_CACHE_FILE`) for remote SSH-bridge setups.
- Project-scoped privacy: non-HQ workspaces ONLY receive their own mapped projects & scoped inbox.
- Hard isolation: denied workspaces (e.g. `redteam-sandbox`) and delegated subagents receive zero output.
- Quiet by default: idle subprojects with zero open steps and zero matched inbox emit zero tokens.
- Clear lane separation: actionable queue head is rendered separately from future `waiting_time` & milestones.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import unicodedata

HOME = os.path.expanduser("~")
DEFAULT_BASE = os.environ.get("AGENTBUS_DIR", os.path.join(HOME, ".agentbus"))
REGISTRY_FILE = os.environ.get("AGENTBUS_REGISTRY", os.path.join(DEFAULT_BASE, "registry.json"))
LOCAL_DB = os.environ.get("AGENTBUS_LOCAL_DB", os.path.join(DEFAULT_BASE, "data", "board.db"))
CACHE_FILE = os.environ.get("AGENTBUS_CACHE_FILE", "")
MAX_STALE_SEC = int(os.environ.get("AGENTBUS_MAX_STALE", "86400"))

REDTEAM_MARKERS = ("cold-start red team", "independent red-team", "物理零记忆冷启动红队", "独立红队审计员")
STEP_PRIO_RANK = {"p0": 0, "p1": 1, "p2": 2}
ATTENTION_STATUSES = ("waiting_human", "blocked", "review", "待拍板", "已阻塞", "待验证")
LEGACY_STATUS = {
    "待拍板": "waiting_human",
    "已阻塞": "blocked",
    "进行中": "active",
    "待验证": "review",
    "计划中": "planned",
    "已完成": "done",
    "已归档": "archived",
}


def _prio_rank(step: dict) -> int:
    return STEP_PRIO_RANK.get(str(step.get("priority") or "p1").strip().lower(), 1)


def _norm(raw: str) -> str:
    return unicodedata.normalize("NFC", os.path.normpath(os.path.expanduser(raw.strip()))) if raw else ""


def _within(cand: str, prefix: str) -> bool:
    c, p = _norm(cand), _norm(prefix).rstrip("/")
    return c == p or c.startswith(p + "/")


def _trunc(text: str, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: max(1, limit - 1)] + "…"


def _fmt_step(step: dict, limit: int = 26) -> str:
    prio = str(step.get("priority") or "p1").strip().lower()
    ptag = f"|{prio.upper()}" if prio in ("p0", "p2") else ""
    tier = str(step.get("review_tier") or "l0").strip().lower()
    rtag = f"|{tier.upper()}" if tier in ("l1", "l2") else ""
    return f"[{step['id']}|{step.get('state', '')}{ptag}{rtag}] {_trunc(step.get('text', ''), limit)}"


def _fmt_unmet(step: dict) -> str:
    details = step.get("unmet_dep_details")
    if isinstance(details, list) and details:
        return ",".join(f"{d.get('id', '?')}({d.get('state', '?')})" for d in details[:2])
    return ",".join(str(x) for x in (step.get("unmet_deps") or ())[:2])


def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _derive_status(stored: str, steps: list[dict]) -> str:
    norm_stored = LEGACY_STATUS.get(str(stored or "").strip(), str(stored or "planned").strip().lower())
    if norm_stored in ("done", "archived"):
        return norm_stored
    states = {s.get("state") for s in steps if s.get("state") not in ("done", "cancelled")}
    if "waiting_human" in states and "active" not in states:
        return "waiting_human"
    if "active" in states:
        return "active"
    if "needs_review" in states:
        return "review"
    if "blocked" in states or "waiting_time" in states:
        return "blocked"
    return "planned" if "planned" in states else norm_stored


def _is_denied(raw: str, reg: dict) -> bool:
    if not raw:
        return False
    prefixes = reg.get("deny_prefixes") or ()
    segs = {str(x).lower() for x in (reg.get("deny_segments") or ("redteam-sandbox",))}
    checks = {_norm(raw)}
    try:
        checks.add(_norm(os.path.realpath(raw)))
    except OSError:
        pass
    for p in checks:
        if any(_within(p, d) for d in prefixes if d) or any(s.lower() in segs for s in p.split("/") if s):
            return True
    return False


def _git_main_root(directory: str) -> str:
    cur = _norm(directory)
    for _ in range(10):
        dg = os.path.join(cur, ".git")
        if os.path.isdir(dg):
            return cur
        if os.path.isfile(dg):
            try:
                for line in open(dg, encoding="utf-8", errors="ignore"):
                    if line.strip().lower().startswith("gitdir:"):
                        gd = line.split(":", 1)[1].strip()
                        gd = gd if os.path.isabs(gd) else os.path.normpath(os.path.join(cur, gd))
                        cf = os.path.join(gd, "commondir")
                        if os.path.isfile(cf):
                            rel = open(cf, encoding="utf-8", errors="ignore").read().strip()
                            common = rel if os.path.isabs(rel) else os.path.normpath(os.path.join(gd, rel))
                            if os.path.basename(common) == ".git":
                                return _norm(os.path.dirname(common))
            except OSError:
                return ""
            return ""
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def _match_entry(paths: list[str], reg: dict) -> dict | None:
    entries = reg.get("entries") or []
    expanded: list[str] = []
    for raw in paths:
        for p in (_norm(raw),):
            if p and p not in expanded:
                expanded.append(p)
        try:
            rp = _norm(os.path.realpath(raw))
            if rp and rp not in expanded:
                expanded.append(rp)
        except OSError:
            pass

    def _best(cands: list[str]) -> dict | None:
        best_len, best = -1, None
        for cand in cands:
            for e in entries:
                for pre in e.get("repo_paths") or ():
                    if pre and _within(cand, pre) and len(pre) > best_len:
                        best_len, best = len(pre), e
        return best

    hit = _best(expanded)
    if hit is not None:
        return hit
    roots = [r for c in expanded if os.path.isdir(c) and (r := _git_main_root(c)) and not _is_denied(r, reg)]
    return _best(roots) if roots else None


def _read_local_sqlite(db_path: str) -> dict | None:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.15)
        conn.execute("PRAGMA busy_timeout=150;")
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        projs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, scope, status, priority FROM projects "
                "WHERE status NOT IN ('done', 'archived', '已完成', '已归档')"
            ).fetchall()
        ]
        by_pid: dict[str, list[dict]] = {p["id"]: [] for p in projs}
        milestones: list[dict] = []
        if projs:
            ph = ",".join("?" for _ in projs)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(steps)").fetchall()}
            wa = "wake_at" if "wake_at" in cols else "NULL AS wake_at"
            ha = "human_action" if "human_action" in cols else "'' AS human_action"
            pr = "priority" if "priority" in cols else "'p1' AS priority"
            rt = "review_tier" if "review_tier" in cols else "'l0' AS review_tier"
            dep = "depends_on" if "depends_on" in cols else "'[]' AS depends_on"
            all_states = {r["id"]: r["state"] for r in conn.execute("SELECT id, state FROM steps").fetchall()} if "depends_on" in cols else {}
            order_sql = (
                "CASE priority WHEN 'p0' THEN 0 WHEN 'p1' THEN 1 WHEN 'p2' THEN 2 ELSE 1 END ASC, sort_order ASC, updated_at DESC"
                if "priority" in cols
                else "sort_order ASC, updated_at DESC"
            )
            for r in conn.execute(
                f"SELECT id, project_id, state, text, {ha}, {pr}, {rt}, {dep}, due_date, {wa}, owner, sort_order FROM steps "
                f"WHERE project_id IN ({ph}) AND state NOT IN ('done','cancelled') ORDER BY {order_sql}",
                [p["id"] for p in projs],
            ).fetchall():
                d = dict(r)
                try:
                    raw_deps = json.loads(d.get("depends_on") or "[]")
                    deps = [str(x).strip() for x in raw_deps if str(x).strip()] if isinstance(raw_deps, list) else []
                except ValueError:
                    deps = []
                unmet = [x for x in deps if all_states.get(x) != "done"]
                d["depends_on"] = deps
                d["unmet_deps"] = unmet
                d["unmet_dep_details"] = [{"id": x, "state": all_states.get(x, "missing")} for x in unmet]
                d["is_ready"] = len(unmet) == 0
                by_pid[d["project_id"]].append(d)
                if d.get("due_date") or d.get("wake_at"):
                    milestones.append(d)
        milestones.sort(key=lambda m: (m.get("due_date") or str(m.get("wake_at") or "")[:10], _prio_rank(m), m["sort_order"]))
        for p in projs:
            p["steps"] = by_pid[p["id"]]
            p["status"] = _derive_status(p["status"], p["steps"])
        projs.sort(key=lambda p: (1 if p["status"] in ("done", "archived") else 0, p["priority"], p["id"]))
        inbox = [
            dict(r)
            for r in conn.execute(
                "SELECT id, to_agent, project_id, scope, kind, priority, status, text FROM inbox "
                "WHERE status IN ('open','acked') ORDER BY CASE priority WHEN 'p0' THEN 0 ELSE 1 END, created_at ASC"
            ).fetchall()
        ]
        return {"projects": projs, "milestones": milestones, "inbox": inbox}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _load_board() -> dict | None:
    if LOCAL_DB and os.path.isfile(LOCAL_DB):
        return _read_local_sqlite(LOCAL_DB)
    if CACHE_FILE and os.path.isfile(CACHE_FILE):
        try:
            age = max(0.0, time.time() - os.stat(CACHE_FILE).st_mtime)
            if age <= MAX_STALE_SEC:
                raw = _load_json(CACHE_FILE)
                if isinstance(raw.get("projects"), list):
                    return raw
        except OSError:
            pass
    return None


def _render_snippet(board: dict, entry: dict) -> str:
    projects, milestones, inbox = board.get("projects") or [], board.get("milestones") or [], board.get("inbox") or []
    if entry.get("global_view"):
        attention_by_scope: dict[str, list[str]] = {}
        quiet_count = 0
        for p in projects:
            sc = str(p.get("scope") or "work")
            st = LEGACY_STATUS.get(str(p.get("status") or ""), str(p.get("status") or ""))
            has_wh = any(s.get("state") == "waiting_human" for s in (p.get("steps") or []))
            if st in ATTENTION_STATUSES or has_wh:
                label = st if st in ATTENTION_STATUSES else f"{st}+waiting_human"
                attention_by_scope.setdefault(sc, []).append(f"{_trunc(p.get('name', p.get('id', '')), 14)}({label})")
            else:
                quiet_count += 1
        scope_parts = [
            f"{sc}: {'/'.join(items[:4])}{'…' if len(items) > 4 else ''}"
            for sc, items in attention_by_scope.items()
            if items
        ]
        if scope_parts and quiet_count:
            header = f"[agentbus global] {' | '.join(scope_parts)} | +{quiet_count} active/planned"
        elif scope_parts:
            header = f"[agentbus global] {' | '.join(scope_parts)}"
        elif quiet_count:
            header = f"[agentbus global] All {quiet_count} projects on track"
        else:
            header = ""
        lines = [header] if header else []
        if inbox:
            ib_items = [f"{i['id']}({i.get('to_agent', '')})" for i in inbox[:4]]
            suffix = "…" if len(inbox) > 4 else ""
            lines.append(f"Open inbox({len(inbox)}): {' / '.join(ib_items)}{suffix}")
        if milestones:
            ms_items = [
                f"{str(m.get('due_date') or m.get('wake_at') or '')[5:10]}({m.get('project_id', '')}){_trunc(m.get('human_action') or m.get('text', ''), 18)}"
                for m in milestones[:2]
            ]
            lines.append(f"Upcoming: {'; '.join(ms_items)}")
        if not lines:
            return ""
        lines.append("Tip: include step_id/spec when dispatching; update agentbus on state changes.")
        return "<agentbus>\n" + "\n".join(lines) + "\n</agentbus>"

    proj_ids = list(entry.get("project_ids") or ())
    if not proj_ids:
        return ""
    agents, entry_scope = set(entry.get("agents") or ()), str(entry.get("scope") or "")
    proj_map = {p.get("id"): p for p in projects if isinstance(p, dict)}
    now_rank = {"waiting_human": 0, "active": 1, "needs_review": 2, "blocked": 3}

    lines: list[str] = []
    scheduled_notes: list[str] = []
    for pid in proj_ids[:2]:
        p = proj_map.get(pid)
        if not p:
            continue
        open_st = [s for s in (p.get("steps") or []) if s.get("state") not in ("done", "cancelled")]
        if not open_st:
            continue

        # Lane 1: Immediate actionable / in-flight work (excludes future waiting_time so it never crowds out runnable queue)
        now_items = sorted(
            [s for s in open_st if s.get("state") in now_rank],
            key=lambda s: (now_rank[s["state"]], _prio_rank(s)),
        )
        queued_all = sorted([s for s in open_st if s.get("state") == "planned"], key=_prio_rank)
        queued_ready = [s for s in queued_all if s.get("is_ready", True)]
        queued_waiting = [s for s in queued_all if not s.get("is_ready", True)]

        # Lane 2: Scheduled waiting_time & upcoming dated milestones (kept on separate line)
        waiting_time = sorted(
            [s for s in open_st if s.get("state") == "waiting_time"],
            key=lambda s: str(s.get("wake_at") or ""),
        )
        for wt in waiting_time[:2]:
            scheduled_notes.append(f"{str(wt.get('wake_at') or '')[5:10]} [{wt['id']}|waiting_time] {_trunc(wt.get('text', ''), 20)}")
        for ms in [s for s in open_st if s.get("state") != "waiting_time" and s.get("due_date")][:2]:
            scheduled_notes.append(f"due {str(ms.get('due_date') or '')[5:10]} [{ms['id']}] {_trunc(ms.get('human_action') or ms.get('text', ''), 18)}")

        parts: list[str] = []
        if now_items:
            parts.append("; ".join(_fmt_step(s, 26) for s in now_items[:2]))
            if queued_ready:
                w_suf = f"+{len(queued_waiting)} dep-locked" if queued_waiting else ""
                parts.append(f"Next({len(queued_ready)}{w_suf}): {_fmt_step(queued_ready[0], 20)}")
            elif queued_waiting:
                parts.append(f"Next(0 ready/{len(queued_waiting)} dep-locked: {_fmt_unmet(queued_waiting[0])})")
        elif queued_ready:
            parts.append("Runnable: " + "; ".join(_fmt_step(s, 26) for s in queued_ready[:2]))
            if queued_waiting:
                parts.append(f"+{len(queued_waiting)} dep-locked")
        elif queued_waiting:
            first_w = queued_waiting[0]
            parts.append(f"Dep-locked: {_fmt_step(first_w, 22)} <- {_fmt_unmet(first_w)}")

        if parts:
            lines.append(f"[agentbus] {p.get('name', pid)}({pid},{p.get('status', '')}) | " + " | ".join(parts))

    if scheduled_notes:
        lines.append("Scheduled/Milestones: " + "; ".join(scheduled_notes[:3]))

    matched = [
        i for i in inbox
        if i.get("project_id") in proj_ids
        or (i.get("project_id") is None and i.get("to_agent") in agents and i.get("scope") == entry_scope)
    ]
    matched.sort(key=lambda i: (0 if i.get("to_agent") in agents else 1, 0 if i.get("priority") == "p0" else 1))
    if matched:
        lines.append("Inbox: " + "; ".join(f"[{i['id']}->{i.get('to_agent', '')}] {_trunc(i.get('text', ''), 28)}" for i in matched[:2]))

    if not lines:
        return ""
    # Unified width hint matching guards.py (work: text<=20, human_action<=16; details in spec)
    lines.append(
        "Tip: call board_upsert_step(state='active') before starting work (priority p0>p1>p2; "
        "work-scope text<=20 / human_action<=16 visual width, full details in spec); update when done."
    )
    return "<agentbus>\n" + "\n".join(lines) + "\n</agentbus>"


def _emit(harness: str, text: str, event_name: str = "SessionStart") -> None:
    if harness == "antigravity":
        sys.stdout.write(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}, ensure_ascii=False) + "\n")
    elif text:
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": event_name or "SessionStart", "additionalContext": text}}, ensure_ascii=False) + "\n")


def run_hook(harness: str) -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    ev = str(payload.get("hookEventName") or payload.get("hook_event_name") or "SessionStart")
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "")
    prompt = str(payload.get("lastUserInput") or payload.get("prompt") or "")

    try:
        inv_num = int(payload.get("invocationNum") or 0)
    except (TypeError, ValueError):
        inv_num = 0

    if (
        (harness == "antigravity" and ev == "PreInvocation" and inv_num > 0)
        or os.environ.get("T3CODE_THREAD_ID", "").strip().startswith("thread:delegated-task:")
        or (
            harness == "antigravity"
            and (
                payload.get("parentConversationId")
                or (payload.get("rootConversationId") and conv_id and str(payload["rootConversationId"]) != conv_id)
            )
        )
        or any(m in prompt.lower() for m in REDTEAM_MARKERS)
    ):
        _emit(harness, "", ev)
        return 0

    cands = [
        p.strip()
        for p in (
            [payload.get("cwd")]
            + (payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else [])
            + [os.environ.get("CLAUDE_PROJECT_DIR")]
        )
        if isinstance(p, str) and p.strip()
    ]
    reg = _load_json(REGISTRY_FILE)
    if not cands or any(_is_denied(p, reg) for p in cands):
        _emit(harness, "", ev)
        return 0

    entry = _match_entry(cands, reg)
    if entry is None:
        _emit(harness, "", ev)
        return 0

    board = _load_board()
    text = _render_snippet(board, entry) if board else ""
    _emit(harness, text, ev)
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="agentbus-hook-inject")
    p.add_argument("--harness", choices=["antigravity", "claude"], default="claude")
    args = p.parse_args(argv)
    return run_hook(args.harness)


if __name__ == "__main__":
    raise SystemExit(main())
