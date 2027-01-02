"""Physically read-only local browser observer UI for agentbus.

Soft, calm, light-first editorial minimalism (inspired by Things 3 & Apple Notes):
- Storage layer: strictly `BoardStore(read_only=True)` (SQLite `mode=ro`).
- HTTP layer: strictly `GET` and `HEAD` (`POST`/`PUT`/`PATCH`/`DELETE`/`OPTIONS` return `405`).
- Network layer: binds `127.0.0.1:8788` by default and refuses non-loopback unless explicitly allowed.
- Frontend: single-file stdlib + pure-DOM vanilla JS (`textContent` & `createElementNS` only,
  zero `innerHTML`, zero `<form>`/`<input>`, zero CDN).
- Restraint: calm off-white canvas, soft white cards, ONLY neutral grays + 1 calm accent + 1 warm alert,
  and a single quiet 7px dot indicator per step; full details live in the slide-out drawer (`/api/step`).
"""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
import signal
import sys
import threading
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

_REPO_ROOT = Path(__file__).resolve().parents[2]
if (_REPO_ROOT / "agentbus").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentbus.events import DomainEvent, EventBus
from agentbus.guards import VALID_SCOPES, localize_status, step_priority_rank
from agentbus.store import BoardStore, DEFAULT_BASE_DIR

DEFAULT_HOST = os.environ.get("AGENTBUS_OBSERVER_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("AGENTBUS_OBSERVER_PORT", "8788"))
DEFAULT_LOCALE = "zh" if str(os.environ.get("AGENTBUS_LOCALE", "en")).strip().lower().startswith("zh") else "en"
VALID_FILTER_SCOPES = ("", "all", *VALID_SCOPES)

_WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_STATE_ORDER = {
    "waiting_human": 0,
    "active": 1,
    "needs_review": 2,
    "blocked": 3,
    "waiting_time": 4,
    "planned": 5,
    "done": 6,
    "cancelled": 7,
}

_STATE_LABELS = {
    "en": {
        "waiting_human": "Needs You",
        "active": "In Progress",
        "needs_review": "In Review",
        "blocked": "Blocked",
        "waiting_time": "Scheduled",
        "planned": "Up Next",
        "done": "Done",
        "cancelled": "Cancelled",
    },
    "zh": {
        "waiting_human": "待你处理",
        "active": "进行中",
        "needs_review": "待复核",
        "blocked": "受阻",
        "waiting_time": "待提醒",
        "planned": "待安排",
        "done": "已完成",
        "cancelled": "已取消",
    },
}

_SCOPE_LABELS = {
    "en": {"all": "All", "work": "Work", "research": "Research", "personal": "Life", "quant": "Quant"},
    "zh": {"all": "全部", "work": "工作", "research": "研究", "personal": "生活", "quant": "量化"},
}

_UI_STRINGS = {
    "en": {
        "title": "AgentBus",
        "ro_hint": "Read-only",
        "no_projects": "Nothing active in this view",
        "no_steps": "All clear",
        "wait_prefix": "After ",
        "dep_waiting": "Waiting",
        "more_steps": "+{n} more",
        "upcoming": "Upcoming",
        "no_milestones": "No upcoming dates",
        "needs_action": "Needs Your Attention",
        "no_actions": "Nothing waiting on you",
        "adhoc": "Ad-hoc",
        "recent_done": "Done Today",
        "copy": "Copy",
        "copy_ctx": "Copy Context",
        "copied": "Copied",
        "close": "Close",
        "live_ok": "Synced",
        "drawer_loading": "Loading…",
        "drawer_no_spec": "No extra notes.",
        "drawer_deps": "Waiting on",
        "drawer_spec": "Notes",
    },
    "zh": {
        "title": "AgentBus",
        "ro_hint": "只读同步",
        "no_projects": "这里暂时没有进行中的事项",
        "no_steps": "目前都处理完了",
        "wait_prefix": "等 ",
        "dep_waiting": "待前置",
        "more_steps": "还有 {n} 项",
        "upcoming": "近期日程",
        "no_milestones": "近期没有截止日程",
        "needs_action": "需要你处理",
        "no_actions": "暂时没有需要你拍板的事",
        "adhoc": "临时",
        "recent_done": "今天已完成",
        "copy": "复制",
        "copy_ctx": "复制详情",
        "copied": "已复制",
        "close": "关闭",
        "live_ok": "实时同步",
        "drawer_loading": "加载中…",
        "drawer_no_spec": "暂无补充说明。",
        "drawer_deps": "前置事项",
        "drawer_spec": "详细说明",
    },
}

_SVG_CHECK = (
    '<svg class="ic-chk" viewBox="0 0 14 14" aria-hidden="true">'
    '<path d="M3.2 7.4 L5.8 10.0 L11.0 4.4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)

_SVG_CLOSE = (
    '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">'
    '<path d="M4 4 L12 12 M12 4 L4 12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>'
    "</svg>"
)

_CSP_HEADER = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _norm_locale(locale: str | None) -> str:
    return "zh" if str(locale or "").strip().lower().startswith("zh") else "en"


def _parse_utc(iso_ts: str | None) -> datetime | None:
    raw = str(iso_ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def format_elapsed_age(iso_ts: str | None, *, now_utc: datetime | None = None) -> tuple[str, bool]:
    """Return `(human_age, is_stale_24h)` e.g. `('12m', False)`, `('6h', False)`, `('2d', True)`."""
    dt = _parse_utc(iso_ts)
    if dt is None:
        return "", False
    ref = now_utc or datetime.now(timezone.utc)
    secs = max(0, int((ref - dt).total_seconds()))
    if secs < 60:
        return "<1m", False
    mins = secs // 60
    if mins < 60:
        return f"{mins}m", False
    hrs = mins // 60
    if hrs < 24:
        return f"{hrs}h", False
    days = hrs // 24
    return f"{days}d", True


def _fmt_ts(iso_ts: str | None, short: bool = False) -> str:
    raw = str(iso_ts or "").strip()
    if not raw:
        return ""
    if len(raw) == 10:
        return raw[5:].replace("-", "/") if short else raw
    dt = _parse_utc(raw)
    if dt is None:
        return raw[:16]
    return dt.strftime("%m/%d %H:%MZ") if short else dt.strftime("%Y-%m-%d %H:%MZ")


def _fmt_date_human(iso_val: str | None, today: date, loc: str) -> tuple[str, str, bool]:
    """Return `(mmdd, natural_label, is_urgent)` e.g. `('01/01', '明天', True)`."""
    raw = str(iso_val or "").strip()[:10]
    if not raw:
        return "", "", False
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        return raw[5:].replace("-", "/"), raw[5:].replace("-", "/"), False
    mmdd = d.strftime("%m/%d")
    delta = (d - today).days
    is_zh = loc == "zh"
    if delta < 0:
        return mmdd, (f"已超 {-delta} 天" if is_zh else f"{-delta}d overdue"), True
    if delta == 0:
        return mmdd, ("今天" if is_zh else "Today"), True
    if delta == 1:
        return mmdd, ("明天" if is_zh else "Tomorrow"), True
    if delta == 2:
        return mmdd, ("后天" if is_zh else "In 2 days"), False
    return mmdd, (f"{delta} 天后" if is_zh else f"In {delta}d"), False


def _step_sort_key(step: dict[str, Any]) -> tuple[int, int, int, int, str]:
    state = str(step.get("state") or "planned")
    unready_rank = 0 if step.get("is_ready", True) else 1
    return (
        _STATE_ORDER.get(state, 9),
        unready_rank if state == "planned" else 0,
        step_priority_rank(step.get("priority")),
        int(step.get("sort_order", 50)),
        str(step.get("id") or ""),
    )


def _short_text(text: str, max_chars: int = 12) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= max_chars else s[: max_chars - 1] + "…"


def build_observer_payload(
    store: BoardStore,
    *,
    scope: str = "",
    include_completed: bool = False,
    locale: str = DEFAULT_LOCALE,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Assemble lean physically read-only observer snapshot (raw `spec` omitted; fetched via /api/step)."""
    if not store.read_only:
        raise PermissionError("Observer UI requires a read_only BoardStore")
    loc = _norm_locale(locale)
    clean_scope = (scope or "").strip().lower()
    if clean_scope not in VALID_FILTER_SCOPES:
        raise ValueError(f"Invalid scope '{scope}'; expected one of all, {', '.join(VALID_SCOPES)}")
    effective_scope = "" if clean_scope in ("", "all") else clean_scope
    ref_now = now_utc or datetime.now(timezone.utc)
    local_now = ref_now.astimezone() if now_utc is None else ref_now
    today_local = local_now.date()

    all_board = store.read_board(
        scope="",
        include_completed=include_completed,
        include_done=False,
        include_spec=False,
    )
    all_projects = all_board.get("projects", [])
    scope_counts: dict[str, int] = {"all": len(all_projects), **{s: 0 for s in VALID_SCOPES}}
    step_title_map: dict[str, str] = {}
    for p in all_projects:
        sc = p.get("scope", "")
        if sc in scope_counts:
            scope_counts[sc] += 1
        for st in p.get("steps", []):
            step_title_map[st["id"]] = str(st.get("human_action") or st.get("text") or st["id"])

    board = (
        all_board
        if not effective_scope
        else store.read_board(
            scope=effective_scope,
            include_completed=include_completed,
            include_done=False,
            include_spec=False,
        )
    )

    projects_out: list[dict[str, Any]] = []
    waiting_human: list[dict[str, Any]] = []
    counts = {
        "projects": 0,
        "waiting_human": 0,
        "active": 0,
        "needs_review": 0,
        "blocked": 0,
        "waiting_time": 0,
        "planned": 0,
        "unready": 0,
        "inbox_open": 0,
        "inbox_human": 0,
        "recent_done_24h": 0,
    }

    for p in board.get("projects", []):
        raw_steps = sorted(p.get("steps", []), key=_step_sort_key)
        hydrated_steps: list[dict[str, Any]] = []
        counts["projects"] += 1
        for s in raw_steps:
            st = s.get("state", "")
            if st in counts:
                counts[st] += 1
            if not s.get("is_ready", True) and st not in ("done", "cancelled"):
                counts["unready"] += 1
            age_label, is_stale = format_elapsed_age(s.get("updated_at"), now_utc=ref_now)
            unmet_titles = [step_title_map.get(uid, uid) for uid in (s.get("unmet_deps") or [])]
            eff_date = s.get("due_date") or s.get("wake_at")
            mmdd, cd_lbl, is_urg = _fmt_date_human(eff_date, today_local, loc)
            s_out = {
                **s,
                "age_label": age_label,
                "is_stale": bool(is_stale and st == "active"),
                "unmet_dep_titles": unmet_titles,
                "date_mmdd": mmdd,
                "date_label": cd_lbl,
                "date_urgent": is_urg,
            }
            hydrated_steps.append(s_out)
            if st == "waiting_human":
                ha = str(s.get("human_action") or "").strip()
                waiting_human.append(
                    {
                        "id": s["id"],
                        "project_id": p["id"],
                        "project_name": p["name"],
                        "scope": p["scope"],
                        "priority": s.get("priority", "p1"),
                        "review_tier": s.get("review_tier", "l0"),
                        "display_action": ha or s["text"],
                        "human_action": ha,
                        "text": s["text"],
                        "owner": s.get("owner", ""),
                        "artifact_ref": s.get("artifact_ref", ""),
                        "due_date": s.get("due_date"),
                        "date_label": cd_lbl,
                        "date_urgent": is_urg,
                        "updated_at": s.get("updated_at", ""),
                        "age_label": age_label,
                        "has_spec": bool(s.get("has_spec", False)),
                    }
                )
        projects_out.append(
            {
                **p,
                "status_label": localize_status(p["status"], loc),
                "steps": hydrated_steps,
            }
        )

    waiting_human.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    waiting_human.sort(key=lambda x: step_priority_rank(x.get("priority")))

    inbox: list[dict[str, Any]] = []
    for it in board.get("inbox", []):
        mmdd_i, cd_i, urg_i = _fmt_date_human(it.get("due_date"), today_local, loc)
        inbox.append(
            {
                **it,
                "date_mmdd": mmdd_i,
                "date_label": cd_i,
                "date_urgent": urg_i,
                "is_adhoc": not bool(it.get("project_id")),
            }
        )
    counts["inbox_open"] = len(inbox)
    counts["inbox_human"] = sum(1 for x in inbox if x.get("to_agent") == "human")

    hist = store.read_history(since_days=1, scope=effective_scope)
    recent_done: list[dict[str, Any]] = []
    for ds in (hist.get("completed_steps") or [])[:50]:
        recent_done.append(
            {
                "id": ds["id"],
                "project_id": ds["project_id"],
                "project_name": ds.get("project_name", ds["project_id"]),
                "scope": ds.get("project_scope", ""),
                "text": ds["text"],
                "owner": ds.get("owner", ""),
                "priority": ds.get("priority", "p1"),
                "review_tier": ds.get("review_tier", "l0"),
                "artifact_ref": ds.get("artifact_ref", ""),
                "completed_at": ds.get("completed_at") or ds.get("updated_at") or "",
                "has_spec": bool(str(ds.get("spec") or "").strip()),
            }
        )
    counts["recent_done_24h"] = len(recent_done)

    proj_name_map = {p["id"]: p["name"] for p in projects_out}
    milestones_raw: list[dict[str, Any]] = []
    seen_ms_sig: set[tuple[str, str, str]] = set()
    for m in board.get("milestones", []):
        eff = str(m.get("due_date") or m.get("wake_at") or "").strip()
        eff_day = eff[:10]
        mmdd, cd, is_urg = _fmt_date_human(eff, today_local, loc)
        lbl = str(m.get("human_action") or m.get("text") or "").strip()
        seen_ms_sig.add((str(m.get("project_id") or ""), lbl, eff_day))
        milestones_raw.append(
            {
                "id": m["id"],
                "step_id": m["id"],
                "source": "step",
                "is_adhoc": False,
                "project_id": m["project_id"],
                "project_name": proj_name_map.get(m["project_id"], m["project_id"]),
                "state": m.get("state", ""),
                "priority": m.get("priority", "p1"),
                "due_date": m.get("due_date"),
                "wake_at": m.get("wake_at"),
                "mmdd": mmdd,
                "countdown": cd,
                "urgent": is_urg,
                "text": m["text"],
                "human_action": m.get("human_action", ""),
                "is_ready": bool(m.get("is_ready", True)),
                "has_spec": bool(m.get("has_spec", False)),
                "_sort_day": eff_day or "9999-99-99",
                "_prio": step_priority_rank(m.get("priority")),
                "_src": 0,
            }
        )
    for it in inbox:
        if it.get("to_agent") != "human" or not it.get("due_date"):
            continue
        eff_day = str(it["due_date"]).strip()[:10]
        pid = str(it.get("project_id") or "")
        lbl = str(it.get("text") or "").strip()
        if not lbl or (pid, lbl, eff_day) in seen_ms_sig:
            continue
        seen_ms_sig.add((pid, lbl, eff_day))
        inb_prio = 0 if it.get("priority") == "p0" else (2 if it.get("priority") == "low" else 1)
        milestones_raw.append(
            {
                "id": it["id"],
                "step_id": None,
                "source": "inbox",
                "is_adhoc": not bool(pid),
                "project_id": pid,
                "project_name": proj_name_map.get(pid, "") if pid else "",
                "scope": it.get("scope", ""),
                "state": "inbox",
                "priority": it.get("priority", "normal"),
                "due_date": eff_day,
                "wake_at": None,
                "mmdd": it["date_mmdd"],
                "countdown": it["date_label"],
                "urgent": it["date_urgent"],
                "text": lbl,
                "human_action": "",
                "is_ready": True,
                "has_spec": False,
                "_sort_day": eff_day,
                "_prio": inb_prio,
                "_src": 1,
            }
        )
    milestones_raw.sort(key=lambda m: (m["_sort_day"], m["_prio"], m["_src"], str(m["id"])))
    milestones = [
        {k: v for k, v in m.items() if not k.startswith("_")}
        for m in milestones_raw
    ]

    today_pretty = (
        f"{today_local.month}月{today_local.day}日 {_WEEKDAYS_ZH[today_local.weekday()]}"
        if loc == "zh"
        else f"{today_local.strftime('%b %d')} · {_WEEKDAYS_EN[today_local.weekday()]}"
    )

    return {
        "ok": True,
        "read_only": True,
        "locale": loc,
        "fp": store.data_fingerprint(),
        "scope": effective_scope or "all",
        "generated_at": board.get("generated_at", ""),
        "generated_at_label": _fmt_ts(board.get("generated_at", "")),
        "today_pretty": today_pretty,
        "scope_counts": scope_counts,
        "counts": counts,
        "waiting_human": waiting_human,
        "inbox": inbox,
        "projects": projects_out,
        "milestones": milestones,
        "recent_done": recent_done,
    }


def _e(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _merge_human_actions(
    payload: dict[str, Any],
    proj_name_map: dict[str, str],
    loc: str,
) -> list[dict[str, Any]]:
    """Merge waiting_human steps (pinned top) + to_agent='human' open inbox (incl. standalone ad-hoc), deduped."""
    scope_labels = _SCOPE_LABELS[loc]
    adhoc_lbl = _UI_STRINGS[loc]["adhoc"]
    cur_scope = str(payload.get("scope") or "all")
    actions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for w in payload.get("waiting_human", []):
        txt = str(w.get("display_action") or w.get("text") or "").strip()
        pid = str(w.get("project_id") or "")
        if not txt or (pid, txt) in seen:
            continue
        seen.add((pid, txt))
        sub_parts = [w.get("project_name") or proj_name_map.get(pid, "")]
        if w.get("date_label"):
            sub_parts.append(str(w["date_label"]))
        actions.append(
            {
                "kind": "waiting_human",
                "step_id": w["id"],
                "text": txt,
                "sub": " · ".join(x for x in sub_parts if x),
                "urgent": True,
            }
        )
    for it in payload.get("inbox", []):
        if it.get("to_agent") != "human":
            continue
        txt = str(it.get("text") or "").strip()
        pid = str(it.get("project_id") or "")
        if not txt or (pid, txt) in seen:
            continue
        seen.add((pid, txt))
        sub_parts: list[str] = []
        if pid and proj_name_map.get(pid):
            sub_parts.append(proj_name_map[pid])
        else:
            sub_parts.append(adhoc_lbl)
            if cur_scope == "all" and it.get("scope"):
                sub_parts.append(scope_labels.get(str(it["scope"]), str(it["scope"])))
        if it.get("date_label"):
            sub_parts.append(str(it["date_label"]))
        actions.append(
            {
                "kind": "inbox",
                "text": txt,
                "sub": " · ".join(x for x in sub_parts if x),
                "artifact_ref": str(it.get("artifact_ref") or ""),
                "urgent": it.get("priority") == "p0",
            }
        )
    return actions


def _render_dot(state: str, is_ready: bool = True) -> str:
    if state == "done":
        return f'<span class="st-dot is-done">{_SVG_CHECK}</span>'
    if state in ("waiting_human", "blocked"):
        return '<span class="st-dot is-alert"></span>'
    if state == "active":
        return '<span class="st-dot is-accent"></span>'
    if state == "needs_review":
        return '<span class="st-dot is-ink"></span>'
    cls = "st-dot is-ring is-muted" if not is_ready else "st-dot is-ring"
    return f'<span class="{cls}"></span>'


def _render_ssr_body(payload: dict[str, Any]) -> str:
    loc = _norm_locale(payload.get("locale"))
    t = _UI_STRINGS[loc]
    scope_labels = _SCOPE_LABELS[loc]
    scope_counts = payload["scope_counts"]
    cur_scope = payload["scope"]

    # Clean segmented switcher: show scopes that exist (always Work + Life + All)
    visible_scopes = ["work", "personal", "all"]
    for sc in ("research", "quant"):
        if int(scope_counts.get(sc, 0)) > 0 or cur_scope == sc:
            visible_scopes.insert(-1, sc)

    tabs_html = "".join(
        f'<a class="seg-tab{" active" if cur_scope == sc else ""}" data-scope="{_e(sc)}" '
        f'href="/{"" if sc == "all" else "?scope=" + _e(sc)}">'
        f'{_e(scope_labels.get(sc, sc))}'
        f'<span class="seg-cnt">{int(scope_counts.get(sc, 0))}</span></a>'
        for sc in visible_scopes
    )

    projects = payload["projects"]
    proj_name_map = {p["id"]: p["name"] for p in projects}
    done_by_pid: dict[str, list[dict[str, Any]]] = {}
    for d in payload.get("recent_done", []):
        done_by_pid.setdefault(d["project_id"], []).append(d)

    proj_cards: list[str] = []
    for p in projects:
        st_key = p["status"]
        st_tone = "is-alert" if st_key in ("waiting_human", "blocked") else ("is-accent" if st_key == "active" else "is-muted")
        scope_note = (
            f'<span class="p-scope">{_e(scope_labels.get(p["scope"], p["scope"]))}</span>'
            if cur_scope == "all" and p.get("scope")
            else ""
        )
        goal_txt = str(p.get("goal") or "").strip()
        goal_html = f'<p class="p-goal">{_e(goal_txt)}</p>' if goal_txt else ""

        open_steps = list(p.get("steps", []))
        shown_open = open_steps[:6]
        overflow = max(0, len(open_steps) - len(shown_open))
        proj_done = done_by_pid.get(p["id"], [])[:2]

        rows: list[str] = []
        for s in shown_open:
            st = str(s.get("state") or "planned")
            is_ready = bool(s.get("is_ready", True))
            st_lbl = _STATE_LABELS[loc].get(st, st)
            row_cls = ["s-row", f"s-{st}"]
            if not is_ready:
                row_cls.append("is-unready")

            hint_html = ""
            if not is_ready:
                titles = s.get("unmet_dep_titles") or []
                dep_txt = (t["wait_prefix"] + _short_text(titles[0], 11)) if titles else t["dep_waiting"]
                hint_html = f'<span class="s-hint">{_e(dep_txt)}</span>'
            elif s.get("date_label"):
                urg_cls = "s-hint is-alert" if s.get("date_urgent") else "s-hint"
                hint_html = f'<span class="{urg_cls}">{_e(s["date_label"])}</span>'

            rows.append(
                f'<li class="{" ".join(row_cls)}" role="button" tabindex="0" data-step-id="{_e(s["id"])}">'
                f'<span class="s-dot-wrap" title="{_e(st_lbl)}">{_render_dot(st, is_ready)}</span>'
                f'<span class="s-txt">{_e(s["text"])}</span>'
                f"{hint_html}"
                "</li>"
            )
        for d in proj_done:
            rows.append(
                f'<li class="s-row s-done" role="button" tabindex="0" data-step-id="{_e(d["id"])}">'
                f'<span class="s-dot-wrap" title="{_e(_STATE_LABELS[loc]["done"])}">{_render_dot("done")}</span>'
                f'<span class="s-txt">{_e(d["text"])}</span>'
                "</li>"
            )
        if overflow > 0:
            rows.append(f'<li class="s-more">{_e(t["more_steps"].format(n=overflow))}</li>')

        steps_html = (
            f'<ul class="s-list">{"".join(rows)}</ul>'
            if rows
            else f'<div class="soft-empty">{_e(t["no_steps"])}</div>'
        )
        proj_cards.append(
            f'<article class="card p-card">'
            f'<div class="p-head">'
            f'<div class="p-title-wrap"><h2 class="p-name">{_e(p["name"])}</h2>{scope_note}</div>'
            f'<span class="p-status {st_tone}">{_e(p.get("status_label", p["status"]))}</span>'
            f"</div>"
            f"{goal_html}"
            f"{steps_html}"
            f"</article>"
        )

    projects_html = "".join(proj_cards) if proj_cards else f'<div class="card soft-empty">{_e(t["no_projects"])}</div>'

    # Right rail 1: Needs Your Attention (top priority card for humans)
    actions = _merge_human_actions(payload, proj_name_map, loc)
    act_cnt = f'<span class="sec-cnt">{len(actions)}</span>' if actions else ""
    if actions:
        act_rows: list[str] = []
        for a in actions:
            dot_cls = "st-dot is-alert" if a["urgent"] else "st-dot is-ring"
            sub_html = f'<div class="a-sub">{_e(a["sub"])}</div>' if a.get("sub") else ""
            if a["kind"] == "waiting_human":
                act_rows.append(
                    f'<li class="a-row" role="button" tabindex="0" data-step-id="{_e(a["step_id"])}">'
                    f'<span class="s-dot-wrap"><span class="{dot_cls}"></span></span>'
                    f'<div class="a-body"><div class="a-txt">{_e(a["text"])}</div>{sub_html}</div>'
                    f'<button type="button" class="copy-pill" data-copy-step-id="{_e(a["step_id"])}" '
                    f'title="{_e(t["copy_ctx"])}">{_e(t["copy"])}</button>'
                    "</li>"
                )
            else:
                copy_payload = a["text"] + (f"\nref: {a['artifact_ref']}" if a.get("artifact_ref") else "")
                act_rows.append(
                    f'<li class="a-row">'
                    f'<span class="s-dot-wrap"><span class="{dot_cls}"></span></span>'
                    f'<div class="a-body"><div class="a-txt">{_e(a["text"])}</div>{sub_html}</div>'
                    f'<button type="button" class="copy-pill" data-copy-text="{_e(copy_payload)}" '
                    f'title="{_e(t["copy_ctx"])}">{_e(t["copy"])}</button>'
                    "</li>"
                )
        act_body = f'<ul class="a-list">{"".join(act_rows)}</ul>'
    else:
        act_body = f'<div class="soft-empty">{_e(t["no_actions"])}</div>'

    # Left rail 2: Upcoming dates (projects + dated standalone ad-hoc human todos)
    milestones = payload.get("milestones", [])
    if milestones:
        ms_items: list[str] = []
        for m in milestones[:6]:
            sid = m.get("step_id")
            if sid:
                ms_items.append(
                    f'<li class="m-row" role="button" tabindex="0" data-step-id="{_e(sid)}">'
                    f'<span class="m-date">{_e(m.get("mmdd", ""))}</span>'
                    f'<span class="m-txt">{_e(m.get("human_action") or m["text"])}</span>'
                    f'<span class="m-cd{" is-alert" if m.get("urgent") else ""}">{_e(m.get("countdown", ""))}</span>'
                    "</li>"
                )
            else:
                ms_items.append(
                    '<li class="m-row is-static">'
                    f'<span class="m-date">{_e(m.get("mmdd", ""))}</span>'
                    f'<span class="m-txt">{_e(m["text"])}</span>'
                    f'<span class="m-cd{" is-alert" if m.get("urgent") else ""}">{_e(m.get("countdown", ""))}</span>'
                    "</li>"
                )
        ms_body = f'<ul class="m-list">{"".join(ms_items)}</ul>'
    else:
        ms_body = f'<div class="soft-empty">{_e(t["no_milestones"])}</div>'

    # Right rail 3: Completed today (quiet subtle footer only when non-empty)
    recent_done = payload.get("recent_done", [])
    done_section = ""
    if recent_done:
        done_rows = "".join(
            f'<li class="d-row" role="button" tabindex="0" data-step-id="{_e(d["id"])}">'
            f'<span class="s-dot-wrap">{_render_dot("done")}</span>'
            f'<span class="d-txt">{_e(d["text"])}</span>'
            "</li>"
            for d in recent_done[:5]
        )
        done_section = (
            '<section class="card rail-card rail-done" id="recent-done-sec">'
            f'<div class="sec-hd"><span>{_e(t["recent_done"])}</span><span class="sec-cnt">{len(recent_done)}</span></div>'
            f'<ul class="d-list">{done_rows}</ul>'
            "</section>"
        )

    live_tip = f'{t["live_ok"]} · fp #{payload["fp"]} · {payload["generated_at_label"]}'
    return f"""
<header class="topbar">
  <div class="tb-left">
    <span class="brand">{_e(t["title"])}</span>
    <nav class="seg" id="scope-tabs" aria-label="Scope">{tabs_html}</nav>
  </div>
  <div class="tb-right">
    <span class="tb-date" id="tb-date">{_e(payload["today_pretty"])}</span>
    <span id="live-dot" class="live-dot" title="{_e(live_tip)}" aria-label="{_e(t["live_ok"])}"></span>
  </div>
</header>
<main class="layout">
  <aside class="col-side">
    <section class="card rail-card">
      <div class="sec-hd"><span>{_e(t["needs_action"])}</span><span id="actions-cnt">{act_cnt}</span></div>
      <div id="actions-body">{act_body}</div>
    </section>
    <section class="card rail-card">
      <div class="sec-hd"><span>{_e(t["upcoming"])}</span></div>
      <div id="milestones-body">{ms_body}</div>
    </section>
    <div id="recent-done-wrap">{done_section}</div>
  </aside>
  <section class="col-main" id="projects-col">{projects_html}</section>
</main>
<div class="drawer-backdrop" id="drawer-backdrop" aria-hidden="true"></div>
<aside class="drawer" id="detail-drawer" role="dialog" aria-modal="true" aria-hidden="true">
  <div class="drawer-hd">
    <div class="drawer-hd-main">
      <div class="drawer-crumb" id="drawer-crumb"></div>
      <h2 class="drawer-title" id="drawer-title"></h2>
    </div>
    <button type="button" class="drawer-close" id="drawer-close" aria-label="{_e(t["close"])}">{_SVG_CLOSE}</button>
  </div>
  <div class="drawer-body" id="drawer-body"></div>
</aside>
"""


_OBSERVER_CSS = """
:root {
  --bg: #F6F5F2;
  --surface: #FFFFFF;
  --surface-hover: #F5F5F3;
  --seg-bg: #ECEAE5;
  --ink: #1D1D1F;
  --ink-2: #636366;
  --ink-3: #9A9AA0;
  --line: rgba(29, 29, 31, 0.065);
  --line-mid: rgba(29, 29, 31, 0.13);
  --accent: #3A6A9B;
  --accent-soft: rgba(58, 106, 155, 0.09);
  --alert: #C94536;
  --alert-soft: rgba(201, 69, 54, 0.09);
  --backdrop: rgba(29, 29, 31, 0.18);
  --sans: "PingFang SC", "SF Pro Text", "Noto Sans CJK SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --mono: "SF Mono", ui-monospace, Menlo, monospace;
}

*, *::before, *::after { box-sizing: border-box; }
html { background: var(--bg); color: var(--ink); }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: var(--sans);
  font-size: 15px;
  font-weight: 400;
  line-height: 1.6;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
}
.shell {
  max-width: 1240px;
  margin: 0 auto;
  padding: 28px 36px 64px;
}

/* ── Topbar (soft, airy, zero harsh heavy line) ── */
.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  margin-bottom: 26px;
}
.tb-left {
  display: flex;
  align-items: center;
  gap: 22px;
  min-width: 0;
}
.brand {
  font-size: 20px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--ink);
  white-space: nowrap;
}
.seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  background: var(--seg-bg);
  border-radius: 10px;
}
.seg-tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 6px 14px;
  border-radius: 8px;
  text-decoration: none;
  font-size: 14px;
  font-weight: 500;
  color: var(--ink-2);
  transition: background-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
  white-space: nowrap;
}
.seg-tab:hover { color: var(--ink); }
.seg-tab.active {
  background: var(--surface);
  color: var(--ink);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}
.seg-cnt {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
}
.seg-tab.active .seg-cnt { color: var(--ink-2); }

.tb-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}
.tb-date {
  font-size: 14px;
  font-weight: 500;
  color: var(--ink-2);
  font-variant-numeric: tabular-nums;
}
.live-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent);
  opacity: 0.65;
  display: inline-block;
}
.live-dot.stale { background: var(--alert); opacity: 0.85; }

/* ── Main 2-column soft card layout: Left (for You: Actions + Schedule) -> Right (Projects) ── */
.layout {
  display: grid;
  grid-template-columns: minmax(310px, 0.98fr) minmax(0, 1.68fr);
  gap: 22px;
  align-items: start;
}
.col-side { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
.col-main { display: flex; flex-direction: column; gap: 16px; min-width: 0; }

.card {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 14px;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.025);
}

/* ── Left: Soft Project Cards ── */
.p-card { padding: 22px 26px 18px; }
.p-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
}
.p-title-wrap {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}
.p-name {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  line-height: 1.35;
  letter-spacing: -0.015em;
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.p-scope {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--ink-3);
  white-space: nowrap;
}
.p-status {
  font-size: 12.5px;
  font-weight: 500;
  padding: 3px 10px;
  border-radius: 999px;
  white-space: nowrap;
  flex-shrink: 0;
}
.p-status.is-alert { color: var(--alert); background: var(--alert-soft); }
.p-status.is-accent { color: var(--accent); background: var(--accent-soft); }
.p-status.is-muted { color: var(--ink-3); padding: 3px 0; }

.p-goal {
  margin: 5px 0 0;
  font-size: 13.5px;
  line-height: 1.5;
  color: var(--ink-3);
}

/* ── Steps: Single quiet 7px dot, generous breathing room ── */
.s-list {
  list-style: none;
  margin: 14px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.s-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 9px 12px;
  margin: 0 -12px;
  border-radius: 9px;
  cursor: pointer;
  transition: background-color 0.14s ease;
  outline: none;
}
.s-row:hover, .s-row:focus-visible { background: var(--surface-hover); }

.s-dot-wrap {
  width: 16px;
  height: 16px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.st-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  display: inline-block;
}
.st-dot.is-alert { background: var(--alert); }
.st-dot.is-accent { background: var(--accent); }
.st-dot.is-ink { background: var(--ink-2); }
.st-dot.is-ring { background: transparent; border: 1.5px solid #C5C5CA; }
.st-dot.is-ring.is-muted { border-color: #DCDCE0; }
.st-dot.is-done {
  width: 14px;
  height: 14px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: #B4B4BA;
}
.ic-chk { width: 14px; height: 14px; display: block; }

.s-txt {
  flex: 1;
  min-width: 0;
  font-size: 15.5px;
  font-weight: 400;
  line-height: 1.5;
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.s-waiting_human .s-txt { font-weight: 500; }
.s-row.is-unready .s-txt { color: var(--ink-2); }
.s-done .s-txt { color: var(--ink-3); }

.s-hint {
  font-size: 13px;
  font-weight: 400;
  color: var(--ink-3);
  white-space: nowrap;
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}
.s-hint.is-alert { color: var(--alert); font-weight: 500; }

.s-more {
  font-size: 13px;
  color: var(--ink-3);
  padding: 6px 0 0 28px;
}

/* ── Right Side Cards ── */
.rail-card { padding: 20px 24px; }
.sec-hd {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 14px;
  font-weight: 600;
  color: var(--ink);
  margin-bottom: 12px;
}
.sec-cnt {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
}

.a-list, .m-list, .d-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.a-row {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  padding: 9px 10px;
  margin: 0 -10px;
  border-radius: 9px;
  transition: background-color 0.14s ease;
  outline: none;
}
.a-row + .a-row { border-top: 1px solid var(--line); border-top-left-radius: 0; border-top-right-radius: 0; }
.a-row[data-step-id] { cursor: pointer; }
.a-row:hover, .a-row:focus-visible { background: var(--surface-hover); border-radius: 9px; }
.a-row .s-dot-wrap { margin-top: 4px; }
.a-body { flex: 1; min-width: 0; }
.a-txt {
  font-size: 15px;
  font-weight: 500;
  line-height: 1.45;
  color: var(--ink);
  word-break: break-word;
}
.a-sub {
  margin-top: 2px;
  font-size: 13px;
  color: var(--ink-3);
}
.copy-pill {
  appearance: none;
  background: var(--surface);
  color: var(--ink-2);
  border: 1px solid var(--line-mid);
  border-radius: 7px;
  padding: 3px 10px;
  font-family: var(--sans);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  flex-shrink: 0;
  opacity: 0;
  transition: opacity 0.14s ease, color 0.14s ease;
}
.a-row:hover .copy-pill, .a-row:focus-within .copy-pill, .copy-pill:focus-visible { opacity: 1; }
.copy-pill:hover { color: var(--ink); }

.m-row {
  display: grid;
  grid-template-columns: 48px minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 7px 10px;
  margin: 0 -10px;
  border-radius: 9px;
  cursor: pointer;
  transition: background-color 0.14s ease;
  outline: none;
}
.m-row:hover, .m-row:focus-visible { background: var(--surface-hover); }
.m-row.is-static { cursor: default; }
.m-row.is-static:hover { background: transparent; }
.m-date {
  font-family: var(--mono);
  font-variant-numeric: tabular-nums;
  font-size: 13px;
  color: var(--ink-3);
}
.m-txt {
  font-size: 14.5px;
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.m-cd {
  font-size: 13px;
  color: var(--ink-3);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.m-cd.is-alert { color: var(--alert); font-weight: 500; }

#recent-done-wrap:empty { display: none; }
.d-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 7px 10px;
  margin: 0 -10px;
  border-radius: 8px;
  cursor: pointer;
  transition: background-color 0.14s ease;
}
.d-row:hover { background: var(--surface-hover); }
.d-txt {
  font-size: 14px;
  color: var(--ink-2);
  flex: 1;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.soft-empty { font-size: 14px; color: var(--ink-3); padding: 6px 0; }

/* ── Soft Slide-Out Detail Drawer ── */
.drawer-backdrop {
  position: fixed;
  inset: 0;
  background: var(--backdrop);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.2s ease;
  z-index: 40;
}
.drawer-backdrop.open { opacity: 1; pointer-events: auto; }
.drawer-backdrop.no-anim, .drawer.no-anim { transition: none; }

.drawer {
  position: fixed;
  top: 12px;
  right: 12px;
  bottom: 12px;
  width: 448px;
  max-width: calc(100vw - 24px);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 16px;
  box-shadow: 0 12px 40px rgba(0, 0, 0, 0.10);
  display: flex;
  flex-direction: column;
  transform: translateX(calc(100% + 24px));
  transition: transform 0.22s cubic-bezier(0.2, 0.8, 0.2, 1);
  z-index: 50;
}
.drawer.open { transform: translateX(0); }

.drawer-hd {
  padding: 24px 26px 18px;
  border-bottom: 1px solid var(--line);
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
}
.drawer-hd-main { min-width: 0; flex: 1; }
.drawer-crumb {
  font-size: 13px;
  color: var(--ink-3);
  margin-bottom: 5px;
}
.drawer-title {
  margin: 0;
  font-size: 19px;
  font-weight: 600;
  line-height: 1.4;
  letter-spacing: -0.015em;
  color: var(--ink);
  word-break: break-word;
}
.drawer-close {
  appearance: none;
  width: 32px;
  height: 32px;
  padding: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: transparent;
  border: none;
  border-radius: 8px;
  color: var(--ink-3);
  cursor: pointer;
  flex-shrink: 0;
}
.drawer-close:hover { color: var(--ink); background: var(--surface-hover); }

.drawer-body {
  padding: 20px 26px 32px;
  overflow-y: auto;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.dr-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.dr-state {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 500;
  color: var(--ink);
}
.dr-state.is-alert { color: var(--alert); }
.dr-state.is-accent { color: var(--accent); }

.dr-copy-btn {
  appearance: none;
  background: var(--bg);
  color: var(--ink);
  border: 1px solid var(--line-mid);
  border-radius: 8px;
  padding: 6px 14px;
  font-family: var(--sans);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.14s ease;
}
.dr-copy-btn:hover { background: var(--seg-bg); }

.dr-action-box {
  padding: 13px 16px;
  background: var(--alert-soft);
  border-radius: 10px;
}
.dr-action-lbl { font-size: 12px; font-weight: 600; color: var(--alert); margin-bottom: 3px; }
.dr-action-txt { font-size: 15.5px; font-weight: 500; color: var(--ink); }

.dr-meta {
  display: grid;
  grid-template-columns: 88px minmax(0, 1fr);
  row-gap: 10px;
  column-gap: 12px;
  padding: 16px 0;
  border-top: 1px solid var(--line);
  border-bottom: 1px solid var(--line);
  font-size: 13.5px;
  margin: 0;
}
.dr-k { color: var(--ink-3); margin: 0; }
.dr-v {
  color: var(--ink);
  word-break: break-all;
  margin: 0;
  font-variant-numeric: tabular-nums;
}
.dr-v.is-mono { font-family: var(--mono); font-size: 13px; }

.dr-sec-hd {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-2);
  margin-bottom: 9px;
}
.dr-dep-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.dr-dep-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 13px;
  background: var(--bg);
  border-radius: 10px;
  cursor: pointer;
  transition: background-color 0.14s ease;
}
.dr-dep-item:hover { background: var(--seg-bg); }
.dr-dep-left { display: flex; align-items: center; gap: 9px; min-width: 0; flex: 1; }
.dr-dep-name { font-size: 14px; color: var(--ink); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.dr-dep-st { font-size: 12.5px; color: var(--ink-3); white-space: nowrap; flex-shrink: 0; }
.dr-dep-st.is-unmet { color: var(--alert); font-weight: 500; }

.dr-spec-pre {
  margin: 0;
  padding: 15px 17px;
  background: var(--bg);
  border-radius: 10px;
  font-family: var(--sans);
  font-size: 14.5px;
  line-height: 1.7;
  color: var(--ink);
  white-space: pre-wrap;
  word-break: break-word;
}
.dr-spec-pre.is-empty { color: var(--ink-3); }

@media (max-width: 920px) {
  .shell { padding: 18px 18px 44px; }
  .topbar { flex-wrap: wrap; gap: 12px; }
  .layout { grid-template-columns: 1fr; }
  .copy-pill { opacity: 1; }
}
"""

_OBSERVER_JS = r"""
(() => {
  const root = document.body;
  let currentScope = root.dataset.scope || "all";
  let currentFp = root.dataset.fp || "";
  const locale = root.dataset.locale || "en";
  const isZh = locale === "zh";
  const SVG_NS = "http://www.w3.org/2000/svg";
  const detailCache = new Map();
  const urlParams = new URLSearchParams(window.location.search);

  const TXT = isZh ? {
    noProjects: "这里暂时没有进行中的事项",
    noSteps: "目前都处理完了",
    waitPrefix: "等 ",
    depWaiting: "待前置",
    moreSteps: (n) => `还有 ${n} 项`,
    noMilestones: "近期没有截止日程",
    noActions: "暂时没有需要你拍板的事",
    adhoc: "临时",
    recentDone: "今天已完成",
    copy: "复制",
    copyCtx: "复制详情",
    copied: "已复制",
    copyFail: "失败",
    liveOk: "实时同步",
    loading: "加载中…",
    noSpec: "暂无补充说明。",
    depsHd: "前置事项",
    specHd: "详细说明",
    humanActionHd: "需要你处理",
    kId: "编号",
    kPrio: "优先级",
    kReview: "复核要求",
    kOwner: "负责方",
    kDue: "截止时间",
    kWake: "提醒时间",
    kRef: "相关链接",
    kUpdated: "更新时间",
    tiers: { l0: "常规", l1: "快速复核 (L1)", l2: "独立红队复核 (L2)" },
    states: {
      waiting_human: "待你处理", active: "进行中", needs_review: "待复核",
      blocked: "受阻", waiting_time: "待提醒", planned: "待安排",
      done: "已完成", cancelled: "已取消",
    },
    scopes: { all: "全部", work: "工作", research: "研究", personal: "生活", quant: "量化" },
  } : {
    noProjects: "Nothing active in this view",
    noSteps: "All clear",
    waitPrefix: "After ",
    depWaiting: "Waiting",
    moreSteps: (n) => `+${n} more`,
    noMilestones: "No upcoming dates",
    noActions: "Nothing waiting on you",
    adhoc: "Ad-hoc",
    recentDone: "Done Today",
    copy: "Copy",
    copyCtx: "Copy Context",
    copied: "Copied",
    copyFail: "Failed",
    liveOk: "Synced",
    loading: "Loading…",
    noSpec: "No extra notes.",
    depsHd: "Waiting on",
    specHd: "Notes",
    humanActionHd: "Needs Your Attention",
    kId: "ID",
    kPrio: "Priority",
    kReview: "Review",
    kOwner: "Owner",
    kDue: "Due",
    kWake: "Remind",
    kRef: "Reference",
    kUpdated: "Updated",
    tiers: { l0: "Standard", l1: "Fast diff review (L1)", l2: "Independent audit (L2)" },
    states: {
      waiting_human: "Needs You", active: "In Progress", needs_review: "In Review",
      blocked: "Blocked", waiting_time: "Scheduled", planned: "Up Next",
      done: "Done", cancelled: "Cancelled",
    },
    scopes: { all: "All", work: "Work", research: "Research", personal: "Life", quant: "Quant" },
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const n = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, String(v));
    return n;
  }

  function shortText(s, maxLen) {
    const clean = String(s || "").replace(/\s+/g, " ").trim();
    return clean.length <= maxLen ? clean : clean.slice(0, maxLen - 1) + "…";
  }

  function makeDot(state, isReady) {
    if (state === "done") {
      const wrap = el("span", "st-dot is-done");
      const svg = svgEl("svg", { class: "ic-chk", viewBox: "0 0 14 14", "aria-hidden": "true" });
      svg.append(svgEl("path", { d: "M3.2 7.4 L5.8 10.0 L11.0 4.4", fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round" }));
      wrap.append(svg);
      return wrap;
    }
    if (state === "waiting_human" || state === "blocked") return el("span", "st-dot is-alert");
    if (state === "active") return el("span", "st-dot is-accent");
    if (state === "needs_review") return el("span", "st-dot is-ink");
    return el("span", isReady === false ? "st-dot is-ring is-muted" : "st-dot is-ring");
  }

  async function fetchStepDetail(stepId) {
    const key = `${stepId}:${currentFp}`;
    let data = detailCache.get(key);
    if (!data) {
      const res = await fetch(`/api/step?id=${encodeURIComponent(stepId)}&locale=${encodeURIComponent(locale)}`, { cache: "no-store" });
      data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      detailCache.set(key, data);
    }
    return data;
  }

  async function copyText(str, btn) {
    const orig = btn.textContent;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(str);
      btn.textContent = TXT.copied;
      setTimeout(() => { btn.textContent = orig; }, 1500);
    } catch {
      btn.textContent = TXT.copyFail;
      setTimeout(() => { btn.textContent = orig; }, 1500);
    }
  }

  async function copyStepContext(stepId, btn) {
    try {
      const data = await fetchStepDetail(stepId);
      const s = data.step || {};
      const p = data.project || {};
      const md = [
        `[agentbus] ${p.name || s.project_id || ""} (${p.scope || ""})`,
        `step_id: ${s.id} | state: ${s.state} | priority: ${s.priority || "p1"}`,
        `action: ${s.human_action || s.text || ""}`,
        s.owner ? `owner: ${s.owner}` : null,
        s.artifact_ref ? `artifact_ref: ${s.artifact_ref}` : null,
        s.spec ? `--- spec ---\n${s.spec}` : null,
      ].filter(Boolean).join("\n");
      await copyText(md, btn);
    } catch {
      const orig = btn.textContent;
      btn.textContent = TXT.copyFail;
      setTimeout(() => { btn.textContent = orig; }, 1500);
    }
  }

  const drawer = document.getElementById("detail-drawer");
  const backdrop = document.getElementById("drawer-backdrop");
  const drawerCrumb = document.getElementById("drawer-crumb");
  const drawerTitle = document.getElementById("drawer-title");
  const drawerBody = document.getElementById("drawer-body");

  function closeDrawer() {
    drawer.classList.remove("open", "no-anim");
    backdrop.classList.remove("open", "no-anim");
    drawer.setAttribute("aria-hidden", "true");
    backdrop.setAttribute("aria-hidden", "true");
  }

  async function openDrawer(stepId, instant) {
    drawerCrumb.textContent = "";
    drawerTitle.textContent = "";
    drawerBody.replaceChildren(el("div", "soft-empty", TXT.loading));
    drawer.classList.toggle("no-anim", Boolean(instant));
    backdrop.classList.toggle("no-anim", Boolean(instant));
    drawer.classList.add("open");
    backdrop.classList.add("open");
    drawer.setAttribute("aria-hidden", "false");
    backdrop.setAttribute("aria-hidden", "false");
    try {
      const data = await fetchStepDetail(stepId);
      const s = data.step || {};
      const p = data.project || {};
      const crumbParts = [p.name || s.project_id || ""];
      if (p.scope) crumbParts.push(TXT.scopes[p.scope] || p.scope);
      drawerCrumb.textContent = crumbParts.filter(Boolean).join(" · ");
      drawerTitle.textContent = s.text || s.id || "";

      drawerBody.replaceChildren();
      const bar = el("div", "dr-bar");
      const tone = (s.state === "waiting_human" || s.state === "blocked") ? " is-alert"
        : s.state === "active" ? " is-accent" : "";
      const stWrap = el("span", `dr-state${tone}`);
      stWrap.append(makeDot(s.state, s.is_ready), document.createTextNode(TXT.states[s.state] || s.state || ""));
      const copyBtn = el("button", "dr-copy-btn", TXT.copyCtx);
      copyBtn.type = "button";
      copyBtn.addEventListener("click", () => copyStepContext(s.id, copyBtn));
      bar.append(stWrap, copyBtn);
      drawerBody.append(bar);

      if (s.state === "waiting_human" && s.human_action) {
        const ab = el("div", "dr-action-box");
        ab.append(el("div", "dr-action-lbl", TXT.humanActionHd), el("div", "dr-action-txt", s.human_action));
        drawerBody.append(ab);
      }

      const meta = el("dl", "dr-meta");
      const tierKey = String(s.review_tier || "l0").toLowerCase();
      const rows = [
        [TXT.kId, s.id, true],
        [TXT.kPrio, String(s.priority || "p1").toUpperCase(), true],
        tierKey !== "l0" ? [TXT.kReview, TXT.tiers[tierKey] || tierKey.toUpperCase(), false] : null,
        s.owner ? [TXT.kOwner, s.owner, true] : null,
        s.due_date ? [TXT.kDue, s.due_date, true] : null,
        s.wake_at ? [TXT.kWake, String(s.wake_at).slice(0, 16).replace("T", " "), true] : null,
        s.artifact_ref ? [TXT.kRef, s.artifact_ref, true] : null,
        s.updated_at ? [TXT.kUpdated, String(s.updated_at).slice(0, 16).replace("T", " ") + "Z", true] : null,
      ].filter(Boolean);
      for (const [k, v, isMono] of rows) {
        meta.append(el("dt", "dr-k", k), el("dd", isMono ? "dr-v is-mono" : "dr-v", v));
      }
      drawerBody.append(meta);

      const depSteps = Array.isArray(data.dep_steps) ? data.dep_steps : [];
      if (depSteps.length > 0) {
        const depSec = el("div");
        depSec.append(el("div", "dr-sec-hd", TXT.depsHd));
        const ul = el("ul", "dr-dep-list");
        for (const d of depSteps) {
          const li = el("li", "dr-dep-item");
          li.dataset.stepId = d.id;
          const left = el("span", "dr-dep-left");
          left.append(makeDot(d.state || "planned", true), el("span", "dr-dep-name", d.text || d.id));
          li.append(left, el("span", `dr-dep-st${d.met ? "" : " is-unmet"}`, TXT.states[d.state] || d.state));
          ul.append(li);
        }
        depSec.append(ul);
        drawerBody.append(depSec);
      }

      const specSec = el("div");
      specSec.append(el("div", "dr-sec-hd", TXT.specHd));
      const hasSpec = Boolean(s.spec && String(s.spec).trim());
      specSec.append(el("pre", `dr-spec-pre${hasSpec ? "" : " is-empty"}`, hasSpec ? s.spec : TXT.noSpec));
      drawerBody.append(specSec);
    } catch (err) {
      drawerBody.replaceChildren(el("div", "soft-empty", `Error: ${err.message || err}`));
    }
  }

  function renderAll(data) {
    currentFp = data.fp || "";
    currentScope = data.scope || "all";

    const dot = document.getElementById("live-dot");
    if (dot) dot.title = `${TXT.liveOk} · fp #${currentFp} · ${data.generated_at_label || ""}`;
    const tbDate = document.getElementById("tb-date");
    if (tbDate && data.today_pretty) tbDate.textContent = data.today_pretty;

    const tabsEl = document.getElementById("scope-tabs");
    tabsEl.replaceChildren();
    const scCounts = data.scope_counts || {};
    const visibleScopes = ["work", "personal", "all"];
    for (const sc of ["research", "quant"]) {
      if ((scCounts[sc] || 0) > 0 || currentScope === sc) visibleScopes.splice(visibleScopes.length - 1, 0, sc);
    }
    for (const sc of visibleScopes) {
      const a = el("a", `seg-tab${currentScope === sc ? " active" : ""}`);
      a.href = sc === "all" ? "/" : `/?scope=${encodeURIComponent(sc)}`;
      a.dataset.scope = sc;
      a.append(document.createTextNode(TXT.scopes[sc] || sc), el("span", "seg-cnt", Number(scCounts[sc] || 0)));
      tabsEl.append(a);
    }

    const projects = data.projects || [];
    const nameMap = new Map();
    projects.forEach((p) => nameMap.set(p.id, p.name));
    const doneByPid = new Map();
    for (const d of (data.recent_done || [])) {
      if (!doneByPid.has(d.project_id)) doneByPid.set(d.project_id, []);
      doneByPid.get(d.project_id).push(d);
    }

    const pCol = document.getElementById("projects-col");
    pCol.replaceChildren();
    if (!projects.length) {
      pCol.append(el("div", "card soft-empty", TXT.noProjects));
    } else {
      for (const p of projects) {
        const card = el("article", "card p-card");
        const hd = el("div", "p-head");
        const tw = el("div", "p-title-wrap");
        tw.append(el("h2", "p-name", p.name));
        if (currentScope === "all" && p.scope) tw.append(el("span", "p-scope", TXT.scopes[p.scope] || p.scope));
        const stTone = (p.status === "waiting_human" || p.status === "blocked") ? "is-alert" : p.status === "active" ? "is-accent" : "is-muted";
        hd.append(tw, el("span", `p-status ${stTone}`, p.status_label || p.status));
        card.append(hd);

        if (p.goal && String(p.goal).trim()) card.append(el("p", "p-goal", String(p.goal).trim()));

        const openSteps = p.steps || [];
        const shownOpen = openSteps.slice(0, 6);
        const overflow = Math.max(0, openSteps.length - shownOpen.length);
        const projDone = (doneByPid.get(p.id) || []).slice(0, 2);

        if (!shownOpen.length && !projDone.length) {
          card.append(el("div", "soft-empty", TXT.noSteps));
        } else {
          const ul = el("ul", "s-list");
          for (const s of shownOpen) {
            const st = s.state || "planned";
            const isReady = s.is_ready !== false;
            const li = el("li", `s-row s-${st}${isReady ? "" : " is-unready"}`);
            li.setAttribute("role", "button");
            li.tabIndex = 0;
            li.dataset.stepId = s.id;
            const dw = el("span", "s-dot-wrap");
            dw.title = TXT.states[st] || st;
            dw.append(makeDot(st, isReady));
            li.append(dw, el("span", "s-txt", s.text));
            if (!isReady) {
              const titles = Array.isArray(s.unmet_dep_titles) ? s.unmet_dep_titles : [];
              li.append(el("span", "s-hint", titles.length ? `${TXT.waitPrefix}${shortText(titles[0], 11)}` : TXT.depWaiting));
            } else if (s.date_label) {
              li.append(el("span", s.date_urgent ? "s-hint is-alert" : "s-hint", s.date_label));
            }
            ul.append(li);
          }
          for (const d of projDone) {
            const li = el("li", "s-row s-done");
            li.setAttribute("role", "button");
            li.tabIndex = 0;
            li.dataset.stepId = d.id;
            const dw = el("span", "s-dot-wrap");
            dw.title = TXT.states.done;
            dw.append(makeDot("done", true));
            li.append(dw, el("span", "s-txt", d.text));
            ul.append(li);
          }
          if (overflow > 0) ul.append(el("li", "s-more", TXT.moreSteps(overflow)));
          card.append(ul);
        }
        pCol.append(card);
      }
    }

    // Left rail 1: Needs Your Attention (project waiting_human pinned + standalone ad-hoc human todos)
    const actBody = document.getElementById("actions-body");
    const actCnt = document.getElementById("actions-cnt");
    actBody.replaceChildren();
    const seen = new Set();
    const merged = [];
    for (const w of (data.waiting_human || [])) {
      const txt = String(w.display_action || w.text || "").trim();
      const pid = String(w.project_id || "");
      const k = `${pid}|${txt}`;
      if (!txt || seen.has(k)) continue;
      seen.add(k);
      const subParts = [w.project_name || nameMap.get(pid) || ""];
      if (w.date_label) subParts.push(w.date_label);
      merged.push({ kind: "wh", stepId: w.id, text: txt, sub: subParts.filter(Boolean).join(" · "), urgent: true });
    }
    for (const it of (data.inbox || [])) {
      if (it.to_agent !== "human") continue;
      const txt = String(it.text || "").trim();
      const pid = String(it.project_id || "");
      const k = `${pid}|${txt}`;
      if (!txt || seen.has(k)) continue;
      seen.add(k);
      const copyPayload = txt + (it.artifact_ref ? `\nref: ${it.artifact_ref}` : "");
      const subParts = [];
      if (pid && nameMap.get(pid)) {
        subParts.push(nameMap.get(pid));
      } else {
        subParts.push(TXT.adhoc);
        if (currentScope === "all" && it.scope) subParts.push(TXT.scopes[it.scope] || it.scope);
      }
      if (it.date_label) subParts.push(it.date_label);
      merged.push({ kind: "inb", copyPayload, text: txt, sub: subParts.filter(Boolean).join(" · "), urgent: it.priority === "p0" });
    }
    if (actCnt) {
      actCnt.replaceChildren();
      if (merged.length) actCnt.append(el("span", "sec-cnt", merged.length));
    }
    if (!merged.length) {
      actBody.append(el("div", "soft-empty", TXT.noActions));
    } else {
      const ul = el("ul", "a-list");
      for (const a of merged) {
        const li = el("li", "a-row");
        const dw = el("span", "s-dot-wrap");
        dw.append(el("span", a.urgent ? "st-dot is-alert" : "st-dot is-ring"));
        const body = el("div", "a-body");
        body.append(el("div", "a-txt", a.text));
        if (a.sub) body.append(el("div", "a-sub", a.sub));
        const cBtn = el("button", "copy-pill", TXT.copy);
        cBtn.type = "button";
        cBtn.title = TXT.copyCtx;
        if (a.kind === "wh") {
          li.setAttribute("role", "button");
          li.tabIndex = 0;
          li.dataset.stepId = a.stepId;
          cBtn.dataset.copyStepId = a.stepId;
        } else {
          cBtn.dataset.copyText = a.copyPayload;
        }
        li.append(dw, body, cBtn);
        ul.append(li);
      }
      actBody.append(ul);
    }

    // Left rail 2: Upcoming (projects + dated standalone ad-hoc human todos)
    const msBody = document.getElementById("milestones-body");
    msBody.replaceChildren();
    const ms = data.milestones || [];
    if (!ms.length) {
      msBody.append(el("div", "soft-empty", TXT.noMilestones));
    } else {
      const ul = el("ul", "m-list");
      for (const m of ms.slice(0, 6)) {
        const li = el("li", m.step_id ? "m-row" : "m-row is-static");
        if (m.step_id) {
          li.setAttribute("role", "button");
          li.tabIndex = 0;
          li.dataset.stepId = m.step_id;
        }
        li.append(
          el("span", "m-date", m.mmdd || ""),
          el("span", "m-txt", m.human_action || m.text),
          el("span", m.urgent ? "m-cd is-alert" : "m-cd", m.countdown || "")
        );
        ul.append(li);
      }
      msBody.append(ul);
    }

    // Right rail 3: Completed today (omitted when 0)
    const doneWrap = document.getElementById("recent-done-wrap");
    doneWrap.replaceChildren();
    const recent = data.recent_done || [];
    if (recent.length > 0) {
      const sec = el("section", "card rail-card rail-done");
      const hd = el("div", "sec-hd");
      hd.append(el("span", "", TXT.recentDone), el("span", "sec-cnt", recent.length));
      sec.append(hd);
      const ul = el("ul", "d-list");
      for (const d of recent.slice(0, 5)) {
        const li = el("li", "d-row");
        li.setAttribute("role", "button");
        li.tabIndex = 0;
        li.dataset.stepId = d.id;
        const dw = el("span", "s-dot-wrap");
        dw.append(makeDot("done", true));
        li.append(dw, el("span", "d-txt", d.text));
        ul.append(li);
      }
      sec.append(ul);
      doneWrap.append(sec);
    }
  }

  async function refreshBoard(force) {
    const q = new URLSearchParams({ scope: currentScope, locale });
    if (!force && currentFp) q.set("fp", currentFp);
    const res = await fetch(`/api/board?${q.toString()}`, { cache: "no-store" });
    if (res.status === 304 || !res.ok) return;
    const data = await res.json();
    if (data && data.ok) renderAll(data);
  }

  document.addEventListener("click", (ev) => {
    if (ev.target === backdrop || ev.target.closest("#drawer-close")) {
      closeDrawer();
      return;
    }
    const copyStepBtn = ev.target.closest("button[data-copy-step-id]");
    if (copyStepBtn) {
      ev.stopPropagation();
      copyStepContext(copyStepBtn.dataset.copyStepId, copyStepBtn);
      return;
    }
    const copyTxtBtn = ev.target.closest("button[data-copy-text]");
    if (copyTxtBtn) {
      ev.stopPropagation();
      copyText(copyTxtBtn.dataset.copyText || "", copyTxtBtn);
      return;
    }
    const tab = ev.target.closest("a.seg-tab[data-scope]");
    if (tab) {
      ev.preventDefault();
      const sc = tab.dataset.scope || "all";
      if (sc !== currentScope) {
        currentScope = sc;
        const url = sc === "all" ? "/" : `/?scope=${encodeURIComponent(sc)}`;
        history.replaceState(null, "", url);
        refreshBoard(true);
      }
      return;
    }
    const stepTarget = ev.target.closest("[data-step-id]");
    if (stepTarget && stepTarget.dataset.stepId) {
      openDrawer(stepTarget.dataset.stepId, false);
    }
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { closeDrawer(); return; }
    if ((ev.key === "Enter" || ev.key === " ") && document.activeElement?.dataset?.stepId) {
      ev.preventDefault();
      openDrawer(document.activeElement.dataset.stepId, false);
    }
  });

  const dot = document.getElementById("live-dot");
  function connectSSE() {
    if (typeof EventSource === "undefined") return;
    const es = new EventSource("/api/events");
    es.addEventListener("fp", (ev) => {
      if (dot) dot.classList.remove("stale");
      try {
        const msg = JSON.parse(ev.data);
        if (msg.fp && msg.fp !== currentFp) refreshBoard(true);
      } catch {}
    });
    es.onerror = () => { if (dot) dot.classList.add("stale"); };
  }
  window.addEventListener("load", () => setTimeout(connectSSE, 1200));
  setInterval(() => refreshBoard(false).catch(() => {}), 15000);

  const initialStep = urlParams.get("step");
  if (initialStep) openDrawer(initialStep, true);
})();
"""


def render_observer_html(payload: dict[str, Any]) -> str:
    loc = _norm_locale(payload.get("locale"))
    title = _UI_STRINGS[loc]["title"]
    ro_hint = _UI_STRINGS[loc]["ro_hint"]
    body = _render_ssr_body(payload)
    return (
        "<!doctype html>\n"
        f'<html lang="{"zh-CN" if loc == "zh" else "en"}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_e(title)} · {_e(ro_hint)}</title>"
        f"<style>{_OBSERVER_CSS}</style></head>"
        f'<body data-scope="{_e(payload["scope"])}" data-fp="{_e(payload["fp"])}" data-locale="{_e(loc)}">'
        f'<div class="shell">{body}</div>'
        f"<script>{_OBSERVER_JS}</script>"
        "</body></html>\n"
    )


class ObserverHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        base_dir: Path,
        locale: str = DEFAULT_LOCALE,
        sse_poll_interval: float = 2.0,
        event_bus: EventBus | None = None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.locale = _norm_locale(locale)
        self.sse_poll_interval = max(0.05, float(sse_poll_interval))
        self.stop_event = threading.Event()
        self._bus_cond = threading.Condition()
        self._bus_seq = 0
        self._unsub = event_bus.subscribe(self._on_domain_event) if event_bus is not None else None
        super().__init__(server_address, handler_cls)

    def _on_domain_event(self, _ev: DomainEvent) -> None:
        with self._bus_cond:
            self._bus_seq += 1
            self._bus_cond.notify_all()

    def wait_for_change(self, last_seq: int, timeout: float) -> int:
        with self._bus_cond:
            if self._bus_seq == last_seq and not self.stop_event.is_set():
                self._bus_cond.wait(timeout=timeout)
            return self._bus_seq

    def make_store(self) -> BoardStore:
        return BoardStore(base_dir=self.base_dir, read_only=True)

    def shutdown(self) -> None:
        self.stop_event.set()
        with self._bus_cond:
            self._bus_cond.notify_all()
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        super().shutdown()


class ObserverHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ObserverHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("AGENTBUS_OBSERVER_QUIET") == "1":
            return
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sys.stderr.write(f"[observer {ts}] {self.client_address[0]} {fmt % args}\n")

    def _send_security_headers(self, *, is_html: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if is_html:
            self.send_header("Content-Security-Policy", _CSP_HEADER)

    def _send_bytes(
        self,
        code: int,
        body: bytes,
        content_type: str,
        *,
        head_only: bool = False,
        is_html: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers(is_html=is_html)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _send_json(
        self,
        code: int,
        payload: dict[str, Any],
        *,
        head_only: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            code,
            raw,
            "application/json; charset=utf-8",
            head_only=head_only,
            extra_headers=extra_headers,
        )

    def _send_method_not_allowed(self) -> None:
        self._send_json(
            405,
            {"ok": False, "error": "read-only observer: only GET and HEAD are allowed"},
            extra_headers={"Allow": "GET, HEAD"},
        )

    def do_POST(self) -> None:
        self._send_method_not_allowed()

    def do_PUT(self) -> None:
        self._send_method_not_allowed()

    def do_PATCH(self) -> None:
        self._send_method_not_allowed()

    def do_DELETE(self) -> None:
        self._send_method_not_allowed()

    def do_OPTIONS(self) -> None:
        self._send_method_not_allowed()

    def do_HEAD(self) -> None:
        self._handle_read(head_only=True)

    def do_GET(self) -> None:
        self._handle_read(head_only=False)

    def _handle_sse(self, qs: dict[str, list[str]]) -> None:
        once = (qs.get("once") or ["0"])[0] in ("1", "true", "yes")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self._send_security_headers()
        self.end_headers()

        last_fp = ""
        seq = self.server._bus_seq
        ticks_since_ping = 0
        try:
            while not self.server.stop_event.is_set():
                try:
                    fp = self.server.make_store().data_fingerprint()
                except Exception:
                    fp = ""
                if fp != last_fp or last_fp == "":
                    last_fp = fp
                    chunk = f"event: fp\ndata: {json.dumps({'fp': fp})}\n\n".encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    ticks_since_ping = 0
                else:
                    ticks_since_ping += 1
                    if ticks_since_ping >= 10:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        ticks_since_ping = 0
                if once:
                    break
                seq = self.server.wait_for_change(seq, self.server.sse_poll_interval)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _handle_read(self, *, head_only: bool) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        req_locale = _norm_locale((qs.get("locale") or [self.server.locale])[0])

        if path == "/health":
            try:
                fp = self.server.make_store().data_fingerprint()
                self._send_json(200, {"ok": True, "read_only": True, "fp": fp}, head_only=head_only)
            except Exception as exc:
                self._send_json(503, {"ok": False, "read_only": True, "error": str(exc)}, head_only=head_only)
            return

        if path == "/api/events":
            if head_only:
                self._send_bytes(200, b"", "text/event-stream; charset=utf-8", head_only=True)
                return
            self._handle_sse(qs)
            return

        if path == "/api/board":
            scope = (qs.get("scope") or ["all"])[0].strip().lower()
            if scope not in VALID_FILTER_SCOPES:
                self._send_json(
                    400,
                    {"ok": False, "error": f"Invalid scope '{scope}'; expected one of all, {', '.join(VALID_SCOPES)}"},
                    head_only=head_only,
                )
                return
            include_completed = (qs.get("include_completed") or ["0"])[0] in ("1", "true", "yes")
            inm = (self.headers.get("If-None-Match") or "").strip().strip('"')
            client_fp = (qs.get("fp") or [""])[0].strip() or inm
            try:
                store = self.server.make_store()
                cur_fp = store.data_fingerprint()
                if client_fp and client_fp == cur_fp:
                    self.send_response(304)
                    self.send_header("ETag", f'"{cur_fp}"')
                    self._send_security_headers()
                    self.end_headers()
                    return
                payload = build_observer_payload(
                    store,
                    scope=scope,
                    include_completed=include_completed,
                    locale=req_locale,
                )
                self._send_json(200, payload, head_only=head_only, extra_headers={"ETag": f'"{payload["fp"]}"'})
            except Exception as exc:
                self._send_json(503, {"ok": False, "error": str(exc)}, head_only=head_only)
            return

        if path == "/api/step":
            step_id = (qs.get("id") or [""])[0].strip()
            if not step_id:
                self._send_json(400, {"ok": False, "error": "Missing required query param 'id'"}, head_only=head_only)
                return
            try:
                store = self.server.make_store()
                res = store.read_board(step_id=step_id)
                step_obj = res["step"]
                proj = res["projects"][0] if res.get("projects") else None

                dep_steps: list[dict[str, Any]] = []
                for dep_id in step_obj.get("depends_on") or []:
                    try:
                        d_res = store.read_board(step_id=dep_id)
                        ds = d_res["step"]
                        dep_steps.append(
                            {
                                "id": ds["id"],
                                "text": ds.get("text", ds["id"]),
                                "state": ds.get("state", "unknown"),
                                "met": ds.get("state") == "done",
                            }
                        )
                    except Exception:
                        dep_steps.append({"id": dep_id, "text": dep_id, "state": "missing", "met": False})

                self._send_json(
                    200,
                    {
                        "ok": True,
                        "read_only": True,
                        "step": step_obj,
                        "dep_steps": dep_steps,
                        "project": (
                            {
                                "id": proj["id"],
                                "name": proj["name"],
                                "track": proj.get("track", ""),
                                "scope": proj["scope"],
                                "status": proj["status"],
                            }
                            if proj
                            else None
                        ),
                    },
                    head_only=head_only,
                )
            except ValueError as exc:
                self._send_json(404, {"ok": False, "error": str(exc)}, head_only=head_only)
            except Exception as exc:
                self._send_json(503, {"ok": False, "error": str(exc)}, head_only=head_only)
            return

        if path in ("/", "/index.html"):
            scope = (qs.get("scope") or ["all"])[0].strip().lower()
            if scope not in VALID_FILTER_SCOPES:
                scope = "all"
            include_completed = (qs.get("include_completed") or ["0"])[0] in ("1", "true", "yes")
            try:
                store = self.server.make_store()
                payload = build_observer_payload(
                    store,
                    scope=scope,
                    include_completed=include_completed,
                    locale=req_locale,
                )
                page = render_observer_html(payload).encode("utf-8")
                self._send_bytes(200, page, "text/html; charset=utf-8", head_only=head_only, is_html=True)
            except Exception as exc:
                err_html = (
                    f"<!doctype html><meta charset='utf-8'><title>AgentBus</title>"
                    f"<pre>Observer unavailable (read-only): {_e(exc)}</pre>"
                ).encode("utf-8")
                self._send_bytes(503, err_html, "text/html; charset=utf-8", head_only=head_only, is_html=True)
            return

        self._send_json(404, {"ok": False, "error": f"Not found: {path}"}, head_only=head_only)


def create_observer_server(
    base_dir: Path | str | None = None,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    locale: str = DEFAULT_LOCALE,
    allow_remote: bool = False,
    sse_poll_interval: float = 2.0,
    event_bus: EventBus | None = None,
) -> ObserverHTTPServer:
    if not allow_remote and not is_loopback_host(host):
        raise ValueError(
            f"Refusing non-loopback bind '{host}': observer UI is loopback-only by default "
            "(use 127.0.0.1 / ::1, or pass --allow-remote explicitly)"
        )
    resolved_base = Path(base_dir).expanduser() if base_dir is not None else DEFAULT_BASE_DIR
    return ObserverHTTPServer(
        (host, int(port)),
        ObserverHandler,
        base_dir=resolved_base,
        locale=locale,
        sse_poll_interval=sse_poll_interval,
        event_bus=event_bus,
    )


def serve_observer(
    base_dir: Path | str | None = None,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    locale: str = DEFAULT_LOCALE,
    allow_remote: bool = False,
) -> None:
    srv = create_observer_server(
        base_dir=base_dir,
        host=host,
        port=port,
        locale=locale,
        allow_remote=allow_remote,
    )
    actual_host, actual_port = srv.server_address[:2]
    sys.stderr.write(
        f"[observer] Read-only agentbus observer listening at http://{actual_host}:{actual_port} "
        f"(base_dir={srv.base_dir}, sqlite=mode=ro, locale={srv.locale})\n"
    )
    sys.stderr.flush()

    def _on_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    try:
        srv.serve_forever()
    finally:
        srv.stop_event.set()
        srv.server_close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="web-observer",
        allow_abbrev=False,
        description="Run the physically read-only local browser observer plugin for agentbus.",
    )
    p.add_argument("--base-dir", type=Path, default=None, help="Data directory (default: $AGENTBUS_DIR or ~/.agentbus)")
    p.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port (default: {DEFAULT_PORT})")
    p.add_argument("--locale", default=DEFAULT_LOCALE, choices=["en", "zh"], help="UI language (en or zh)")
    p.add_argument("--allow-remote", action="store_true", help="Allow binding non-loopback address")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    serve_observer(
        base_dir=args.base_dir,
        host=args.host,
        port=args.port,
        locale=args.locale,
        allow_remote=args.allow_remote,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
