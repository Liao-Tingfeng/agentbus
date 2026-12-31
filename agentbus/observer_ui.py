"""Physically read-only local browser observer UI for agentbus.

Agent-Native philosophy: Agents write via 6 atomic MCP tools; humans observe without Jira drag.
- Storage layer: strictly `BoardStore(read_only=True)` (SQLite `mode=ro`).
- HTTP layer: strictly `GET` and `HEAD` (`POST`/`PUT`/`PATCH`/`DELETE`/`OPTIONS` return `405`).
- Network layer: binds `127.0.0.1:8788` by default and refuses non-loopback unless explicitly allowed.
- Frontend: single-file stdlib + Swiss grid HTML/CSS + pure-DOM vanilla JS (`textContent` only, zero `innerHTML`, zero forms, zero CDN).
- Ergonomics: live elapsed age on active cards (`12m`/`6h`, flags >=24h stale), dependency state locks (`s_pre:blocked`),
  review-tier badges (`L1`/`L2`), on-demand `/api/step?id=...` spec accordion, and read-only Copy Context button on `waiting_human`.
"""

from __future__ import annotations

import html
import ipaddress
import json
import os
import signal
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from agentbus.events import DomainEvent, EventBus
from agentbus.guards import VALID_SCOPES, localize_status, step_priority_rank
from agentbus.store import BoardStore, DEFAULT_BASE_DIR

DEFAULT_HOST = os.environ.get("AGENTBUS_OBSERVER_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("AGENTBUS_OBSERVER_PORT", "8788"))
DEFAULT_LOCALE = os.environ.get("AGENTBUS_LOCALE", "en")
VALID_FILTER_SCOPES = ("", "all", *VALID_SCOPES)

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

_STATE_META = {
    "waiting_human": ("!", "Needs Human", "待拍板", "st-wh"),
    "active": ("▶", "Active", "进行中", "st-act"),
    "needs_review": ("◎", "Needs Review", "待验证", "st-rev"),
    "blocked": ("⏸", "Blocked", "已阻塞", "st-blk"),
    "waiting_time": ("◷", "Scheduled", "挂起待唤醒", "st-wt"),
    "planned": ("→", "Planned", "计划中", "st-pln"),
    "done": ("✓", "Done", "已完成", "st-done"),
    "cancelled": ("×", "Cancelled", "已取消", "st-can"),
}

_PROJ_STATUS_CLASS = {
    "waiting_human": "ps-wh",
    "blocked": "ps-blk",
    "active": "ps-act",
    "review": "ps-rev",
    "planned": "ps-pln",
    "done": "ps-done",
    "archived": "ps-done",
}

_SCOPE_LABELS = {
    "en": {"all": "All", "work": "work", "research": "research", "personal": "personal", "quant": "quant"},
    "zh": {"all": "全部", "work": "工作 work", "research": "研究 research", "personal": "个人 personal", "quant": "量化 quant"},
}

_UI_STRINGS = {
    "en": {
        "title": "agentbus Observer",
        "subtitle": "Agent-Native task blackboard · physically read-only projection",
        "quiet_banner": "No waiting_human decisions or open inbox items in this scope.",
        "waiting_human": "Needs Human",
        "open_inbox": "Open Inbox",
        "no_wh": "No items waiting on human",
        "no_inbox": "No open inbox items",
        "projects_hd": "Projects",
        "projects_sub": "Stable spatial order · zero write controls",
        "no_projects": "No active projects in this scope",
        "no_steps": "No open steps",
        "milestones": "Timeline (Due / Wake)",
        "no_milestones": "No upcoming deadlines or wakes",
        "recent_done": "Completed (Last 24h)",
        "no_done": "No steps completed in the last 24h",
        "copy_ctx": "Copy Context",
        "copied": "Copied",
        "details": "Details",
        "kpi": ("Needs Human", "Active", "Blocked", "In Review", "Dep-Locked", "Open Inbox", "Done 24h"),
    },
    "zh": {
        "title": "agentbus 观测台",
        "subtitle": "Agent 原生任务黑板 · 严格物理只读投影",
        "quiet_banner": "当前作用域无待拍板步骤，也无未关闭交接单。",
        "waiting_human": "待拍板",
        "open_inbox": "未关 Inbox",
        "no_wh": "无待拍板项",
        "no_inbox": "无未关交接单",
        "projects_hd": "项目进度",
        "projects_sub": "固定空间排位 · 零写入控件",
        "no_projects": "该作用域下暂无活跃项目",
        "no_steps": "当前无未完步骤",
        "milestones": "时间轴（截止 / 唤醒）",
        "no_milestones": "近期无截止或唤醒节点",
        "recent_done": "近 24h 新完工成果",
        "no_done": "近 24 小时暂无新完工步骤",
        "copy_ctx": "复制上下文",
        "copied": "已复制",
        "details": "详情",
        "kpi": ("待拍板", "进行中", "已阻塞", "待验证", "待前置", "未关 Inbox", "24h 完工"),
    },
}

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
        return raw[5:] if short else raw
    dt = _parse_utc(raw)
    if dt is None:
        return raw[:16]
    return dt.strftime("%m-%d %H:%MZ") if short else dt.strftime("%Y-%m-%d %H:%MZ")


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

    all_board = store.read_board(
        scope="",
        include_completed=include_completed,
        include_done=False,
        include_spec=False,
    )
    all_projects = all_board.get("projects", [])
    scope_counts: dict[str, int] = {"all": len(all_projects), **{s: 0 for s in VALID_SCOPES}}
    for p in all_projects:
        sc = p.get("scope", "")
        if sc in scope_counts:
            scope_counts[sc] += 1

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
            s_out = {**s, "age_label": age_label, "is_stale": bool(is_stale and st == "active")}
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

    inbox = list(board.get("inbox", []))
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
    milestones = [
        {
            "id": m["id"],
            "project_id": m["project_id"],
            "project_name": proj_name_map.get(m["project_id"], m["project_id"]),
            "state": m.get("state", ""),
            "priority": m.get("priority", "p1"),
            "due_date": m.get("due_date"),
            "wake_at": m.get("wake_at"),
            "text": m["text"],
            "human_action": m.get("human_action", ""),
            "is_ready": bool(m.get("is_ready", True)),
            "has_spec": bool(m.get("has_spec", False)),
        }
        for m in board.get("milestones", [])
    ]

    return {
        "ok": True,
        "read_only": True,
        "locale": loc,
        "fp": store.data_fingerprint(),
        "scope": effective_scope or "all",
        "generated_at": board.get("generated_at", ""),
        "generated_at_label": _fmt_ts(board.get("generated_at", "")),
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


def _render_priority_badge(priority: str) -> str:
    p = (priority or "p1").lower()
    if p == "p0":
        return '<span class="badge b-p0">P0</span>'
    if p == "p2":
        return '<span class="badge b-p2">P2</span>'
    return ""


def _render_review_tier_badge(review_tier: str) -> str:
    rt = (review_tier or "l0").lower()
    if rt == "l2":
        return '<span class="badge b-l2" title="L2 cold-start deep red-team">L2</span>'
    if rt == "l1":
        return '<span class="badge b-l1" title="L1 fast diff review">L1</span>'
    return ""


def _render_ssr_body(payload: dict[str, Any]) -> str:
    loc = _norm_locale(payload.get("locale"))
    t = _UI_STRINGS[loc]
    scope_labels = _SCOPE_LABELS[loc]
    counts = payload["counts"]
    scope_counts = payload["scope_counts"]
    cur_scope = payload["scope"]

    visible_scopes = ["all"] + [sc for sc in VALID_SCOPES if sc in ("work", "research", "personal") or scope_counts.get(sc, 0) > 0]
    tabs_html = "".join(
        f'<a class="tab{" active" if cur_scope == sc else ""}" data-scope="{_e(sc)}" '
        f'href="/{"" if sc == "all" else "?scope=" + _e(sc)}">'
        f'{_e(scope_labels.get(sc, sc))} <span class="cnt">{int(scope_counts.get(sc, 0))}</span></a>'
        for sc in visible_scopes
    )

    kpi_labels = t["kpi"]
    kpis = [
        (kpi_labels[0], counts["waiting_human"], "k-wh" if counts["waiting_human"] else ""),
        (kpi_labels[1], counts["active"], "k-act" if counts["active"] else ""),
        (kpi_labels[2], counts["blocked"], "k-blk" if counts["blocked"] else ""),
        (kpi_labels[3], counts["needs_review"], "k-rev" if counts["needs_review"] else ""),
        (kpi_labels[4], counts["unready"], "k-lock" if counts["unready"] else ""),
        (kpi_labels[5], counts["inbox_open"], "k-inb" if counts["inbox_open"] else ""),
        (kpi_labels[6], counts["recent_done_24h"], "k-done" if counts["recent_done_24h"] else ""),
    ]
    kpi_html = "".join(
        f'<div class="kpi {_e(cls)}"><div class="kpi-v">{int(v)}</div><div class="kpi-l">{_e(label)}</div></div>'
        for label, v, cls in kpis
    )

    wh_items = payload["waiting_human"]
    inbox_items = payload["inbox"]
    if not wh_items and not inbox_items:
        attn_html = f'<section class="quiet-banner">{_e(t["quiet_banner"])}</section>'
    else:
        wh_rows = (
            "".join(
                f'<div class="attn-row">'
                f'<div class="attn-top">'
                f'{_render_priority_badge(w["priority"])}'
                f'{_render_review_tier_badge(w.get("review_tier", "l0"))}'
                f'<span class="scope-tag sc-{_e(w["scope"])}">{_e(w["scope"])}</span>'
                f'<span class="proj-mini">{_e(w["project_name"])}</span>'
                + (f'<span class="age-pill">{_e(w["age_label"])}</span>' if w.get("age_label") else "")
                + f'<button type="button" class="copy-btn" data-copy-step-id="{_e(w["id"])}">{_e(t["copy_ctx"])}</button>'
                f'<button type="button" class="spec-btn" data-step-id="{_e(w["id"])}">{_e(t["details"])}</button>'
                f'</div>'
                f'<div class="attn-title">{_e(w["display_action"])}</div>'
                + (
                    f'<div class="attn-sub">{_e(w["text"])}</div>'
                    if w["human_action"] and w["human_action"] != w["text"]
                    else ""
                )
                + f'<div class="spec-slot" data-slot-for="{_e(w["id"])}"></div></div>'
                for w in wh_items
            )
            if wh_items
            else f'<div class="empty-note">{_e(t["no_wh"])}</div>'
        )
        inb_rows = (
            "".join(
                f'<div class="attn-row">'
                f'<div class="attn-top">'
                f'{_render_priority_badge(x["priority"])}'
                f'<span class="to-pill{" to-human" if x["to_agent"] == "human" else ""}">→ {_e(x["to_agent"])}</span>'
                f'<span class="scope-tag sc-{_e(x["scope"])}">{_e(x["scope"])}</span>'
                f'<span class="meta-dim">{_e(x["kind"])} · {_e(x["status"])} · {_e(x["id"])}</span>'
                f'</div>'
                f'<div class="attn-title">{_e(x["text"])}</div>'
                + (f'<div class="attn-sub mono">{_e(x["artifact_ref"])}</div>' if x.get("artifact_ref") else "")
                + "</div>"
                for x in inbox_items
            )
            if inbox_items
            else f'<div class="empty-note">{_e(t["no_inbox"])}</div>'
        )
        attn_html = (
            '<section class="attn-grid">'
            f'<div class="panel panel-wh"><div class="panel-hd">{_e(t["waiting_human"])} <span>{len(wh_items)}</span></div>{wh_rows}</div>'
            f'<div class="panel panel-inb"><div class="panel-hd">{_e(t["open_inbox"])} <span>{len(inbox_items)}</span></div>{inb_rows}</div>'
            "</section>"
        )

    proj_cards: list[str] = []
    for idx, p in enumerate(payload["projects"], 1):
        st_cls = _PROJ_STATUS_CLASS.get(p["status"], "ps-pln")
        step_rows: list[str] = []
        for s in p["steps"]:
            icon, en_lbl, zh_lbl, ic_cls = _STATE_META.get(s["state"], ("·", s["state"], s["state"], "st-pln"))
            st_lbl = zh_lbl if loc == "zh" else en_lbl
            meta_bits: list[str] = []
            if s.get("due_date"):
                meta_bits.append(f'due {_e(s["due_date"])}')
            if s.get("wake_at"):
                meta_bits.append(f'wake {_e(_fmt_ts(s["wake_at"], short=True))}')
            if s.get("owner"):
                meta_bits.append(_e(s["owner"]))

            age_html = ""
            if s.get("state") in ("active", "waiting_human", "needs_review", "blocked") and s.get("age_label"):
                stale_cls = " stale" if s.get("is_stale") else ""
                age_html = f'<span class="age-pill{stale_cls}" title="Updated {_e(s.get("updated_at", ""))}">{_e(s["age_label"])}</span>'

            dep_html = ""
            if not s.get("is_ready", True):
                details = s.get("unmet_dep_details") or [{"id": x, "state": "?"} for x in (s.get("unmet_deps") or [])]
                unmet_txt = ", ".join(f"{d['id']}({d['state']})" for d in details)
                dep_html = f'<span class="dep-lock">🔒 {_e(unmet_txt)}</span>'
            elif s.get("depends_on"):
                dep_html = '<span class="dep-ok">✓ deps met</span>'

            spec_btn = (
                f'<button type="button" class="spec-btn" data-step-id="{_e(s["id"])}">'
                f'{"Spec" if s.get("has_spec") else _e(t["details"])}</button>'
            )
            step_rows.append(
                f'<li class="step-item{" is-unready" if not s.get("is_ready", True) else ""}">'
                f'<div class="step-line">'
                f'<span class="st-ic {_e(ic_cls)}" title="{_e(st_lbl)}">{_e(icon)}</span>'
                f'{_render_priority_badge(s.get("priority", "p1"))}'
                f'{_render_review_tier_badge(s.get("review_tier", "l0"))}'
                f'<span class="step-text">{_e(s["text"])}</span>'
                f'{age_html}'
                f'{spec_btn}'
                f'</div>'
                f'<div class="step-meta"><span class="mono">{_e(s["id"])}</span>'
                + (f'<span>{" · ".join(meta_bits)}</span>' if meta_bits else "")
                + f'{dep_html}</div>'
                f'<div class="spec-slot" data-slot-for="{_e(s["id"])}"></div></li>'
            )
        steps_block = (
            f'<ul class="step-list">{"".join(step_rows)}</ul>'
            if step_rows
            else f'<div class="empty-note">{_e(t["no_steps"])}</div>'
        )
        proj_cards.append(
            f'<article class="card">'
            f'<div class="card-hd">'
            f'<div class="card-title-wrap">'
            f'<span class="proj-idx">{idx:02d}</span>'
            f'<h3 class="card-title">{_e(p["name"])}</h3>'
            f'<span class="scope-tag sc-{_e(p["scope"])}">{_e(p["scope"])}</span>'
            f'<span class="track-tag">{_e(p.get("track", ""))}</span>'
            f'</div>'
            f'<div class="card-badges">'
            f'<span class="done-cnt">✓ {int(p.get("done_count", 0))}</span>'
            f'<span class="proj-st {_e(st_cls)}">{_e(p.get("status_label", p["status"]))}</span>'
            f'</div>'
            f'</div>'
            f'{steps_block}'
            f'</article>'
        )

    projects_html = "".join(proj_cards) if proj_cards else f'<div class="panel empty-note">{_e(t["no_projects"])}</div>'

    ms_rows = (
        "".join(
            f'<div class="side-row">'
            f'<div class="side-top">'
            f'<span class="date-tag">{_e(_fmt_ts(m.get("due_date") or m.get("wake_at"), short=True))}</span>'
            f'{_render_priority_badge(m.get("priority", "p1"))}'
            f'<span class="proj-mini">{_e(m["project_name"])}</span>'
            f'<button type="button" class="spec-btn" data-step-id="{_e(m["id"])}">{_e(t["details"])}</button>'
            f'</div>'
            f'<div class="side-txt">{_e(m.get("human_action") or m["text"])}</div>'
            f'<div class="spec-slot" data-slot-for="{_e(m["id"])}"></div></div>'
            for m in payload["milestones"]
        )
        if payload["milestones"]
        else f'<div class="empty-note">{_e(t["no_milestones"])}</div>'
    )

    done_rows = (
        "".join(
            f'<div class="side-row">'
            f'<div class="side-top">'
            f'<span class="done-time">{_e(_fmt_ts(d["completed_at"], short=True))}</span>'
            f'<span class="scope-tag sc-{_e(d["scope"])}">{_e(d["scope"])}</span>'
            f'<span class="proj-mini">{_e(d["project_name"])}</span>'
            f'<button type="button" class="spec-btn" data-step-id="{_e(d["id"])}">{_e(t["details"])}</button>'
            f'</div>'
            f'<div class="side-txt"><span class="st-ic st-done">✓</span> {_e(d["text"])}</div>'
            + (f'<div class="side-ref mono">{_e(d["artifact_ref"])}</div>' if d.get("artifact_ref") else "")
            + f'<div class="spec-slot" data-slot-for="{_e(d["id"])}"></div></div>'
            for d in payload["recent_done"]
        )
        if payload["recent_done"]
        else f'<div class="empty-note">{_e(t["no_done"])}</div>'
    )

    return f"""
<header class="masthead">
  <div class="brand">
    <span class="brand-mark">AB</span>
    <div>
      <h1>{_e(t["title"])}</h1>
      <div class="brand-sub">{_e(t["subtitle"])}</div>
    </div>
    <span class="ro-pill">READ-ONLY</span>
  </div>
  <div class="live-meta">
    <span id="live-dot" class="live-dot"></span>
    <span id="live-status">fp #{_e(payload["fp"])}</span>
    <span class="sep">·</span>
    <span id="live-time">{_e(payload["generated_at_label"])}</span>
  </div>
</header>
<nav class="tabs" id="scope-tabs">{tabs_html}</nav>
<section class="kpi-strip" id="kpi-strip">{kpi_html}</section>
<div id="attn-wrap">{attn_html}</div>
<main class="workspace">
  <section class="col-main">
    <div class="sec-hd">{_e(t["projects_hd"])} <span>{_e(t["projects_sub"])}</span></div>
    <div class="cards-grid" id="projects-grid">{projects_html}</div>
  </section>
  <aside class="col-side">
    <div class="panel">
      <div class="panel-hd">{_e(t["milestones"])} <span>{len(payload["milestones"])}</span></div>
      <div id="milestones-list">{ms_rows}</div>
    </div>
    <div class="panel">
      <div class="panel-hd">{_e(t["recent_done"])} <span>{len(payload["recent_done"])}</span></div>
      <div id="recent-done-list">{done_rows}</div>
    </div>
  </aside>
</main>
"""


_OBSERVER_CSS = """
:root {
  --bg: #f6f6f3; --card: #ffffff; --line: #dcdcd6; --line-strong: #181816;
  --ink: #161614; --muted: #66665f; --subtle: #efefe9;
  --red: #b42318; --red-bg: #fef2f2;
  --blue: #1d4ed8; --blue-bg: #eff6ff;
  --amber: #b45309; --amber-bg: #fffbeb;
  --green: #15803d; --green-bg: #f0fdf4;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", "Noto Sans CJK SC", sans-serif;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font: 14px/1.5 var(--sans); -webkit-font-smoothing: antialiased; }
.shell { max-width: 1440px; margin: 0 auto; padding: 18px 22px 42px; }
.masthead { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding-bottom: 14px; border-bottom: 2px solid var(--line-strong); }
.brand { display: flex; align-items: center; gap: 12px; }
.brand-mark { display: inline-flex; align-items: center; justify-content: center; width: 34px; height: 34px; background: var(--line-strong); color: #fff; font: 700 13px/1 var(--mono); letter-spacing: .04em; }
.brand h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -.01em; }
.brand-sub { font-size: 12px; color: var(--muted); }
.ro-pill { font: 700 11px/1 var(--mono); padding: 4px 7px; border: 1.5px solid var(--line-strong); background: var(--subtle); letter-spacing: .05em; }
.live-meta { display: flex; align-items: center; gap: 7px; font: 12px/1 var(--mono); color: var(--muted); }
.live-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--green); display: inline-block; }
.live-dot.stale { background: var(--amber); }
.tabs { display: flex; flex-wrap: wrap; gap: 8px; margin: 14px 0 12px; }
.tab { text-decoration: none; color: var(--ink); background: var(--card); border: 1px solid var(--line); padding: 6px 12px; font-size: 13px; font-weight: 600; display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.tab.active { background: var(--line-strong); color: #fff; border-color: var(--line-strong); }
.tab .cnt { font: 600 11px/1 var(--mono); opacity: .75; }
.kpi-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(112px, 1fr)); gap: 8px; margin-bottom: 14px; }
.kpi { background: var(--card); border: 1px solid var(--line); padding: 10px 12px; }
.kpi-v { font: 700 22px/1.1 var(--mono); }
.kpi-l { font-size: 11px; color: var(--muted); margin-top: 3px; }
.kpi.k-wh { border-left: 3px solid var(--red); background: var(--red-bg); }
.kpi.k-act { border-left: 3px solid var(--blue); }
.kpi.k-blk { border-left: 3px solid var(--red); }
.kpi.k-rev { border-left: 3px solid var(--amber); }
.kpi.k-lock { border-left: 3px solid #6b7280; }
.kpi.k-done { border-left: 3px solid var(--green); }
.quiet-banner { background: var(--card); border: 1px solid var(--line); padding: 10px 14px; color: var(--muted); font-size: 13px; margin-bottom: 14px; }
.attn-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 12px; margin-bottom: 16px; }
.panel { background: var(--card); border: 1px solid var(--line); }
.panel-wh { border-top: 3px solid var(--red); }
.panel-inb { border-top: 3px solid var(--line-strong); }
.panel-hd { display: flex; justify-content: space-between; align-items: center; padding: 9px 13px; border-bottom: 1px solid var(--line); font-weight: 700; font-size: 13px; background: #fbfbfa; }
.panel-hd span { font: 600 12px/1 var(--mono); color: var(--muted); }
.attn-row, .side-row { padding: 9px 13px; border-bottom: 1px solid #ecece7; }
.attn-row:last-child, .side-row:last-child { border-bottom: none; }
.attn-top, .side-top { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 4px; font-size: 12px; }
.attn-title { font-weight: 600; font-size: 14px; word-break: break-word; }
.attn-sub, .side-ref { font-size: 12px; color: var(--muted); margin-top: 2px; word-break: break-word; }
.workspace { display: grid; grid-template-columns: minmax(0, 2.15fr) minmax(290px, 1fr); gap: 16px; align-items: start; }
@media (max-width: 960px) { .workspace { grid-template-columns: 1fr; } }
.sec-hd { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 8px; font-weight: 700; font-size: 13px; }
.sec-hd span { font-weight: 400; font-size: 12px; color: var(--muted); }
.cards-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(380px, 1fr)); gap: 12px; }
@media (max-width: 520px) { .cards-grid { grid-template-columns: 1fr; } }
.card { background: var(--card); border: 1px solid var(--line); display: flex; flex-direction: column; }
.card-hd { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; padding: 10px 13px; border-bottom: 1px solid var(--line); background: #fbfbfa; }
.card-title-wrap { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0; }
.proj-idx { font: 700 11px/1 var(--mono); background: var(--line-strong); color: #fff; padding: 3px 5px; }
.card-title { margin: 0; font-size: 15px; font-weight: 700; }
.card-badges { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
.done-cnt { font: 600 11px/1 var(--mono); color: var(--muted); }
.proj-st { font-size: 11px; font-weight: 700; padding: 2px 7px; border: 1px solid var(--line); }
.ps-wh { background: var(--red); color: #fff; border-color: var(--red); }
.ps-blk { background: var(--red-bg); color: var(--red); border-color: #f4b7b2; }
.ps-act { background: var(--blue-bg); color: var(--blue); border-color: #bfdbfe; }
.ps-rev { background: var(--amber-bg); color: var(--amber); border-color: #fde68a; }
.ps-pln { background: var(--subtle); color: var(--muted); }
.ps-done { background: var(--green-bg); color: var(--green); border-color: #bbf7d0; }
.scope-tag { font: 600 10px/1 var(--mono); padding: 2px 5px; border: 1px solid var(--line); text-transform: uppercase; }
.sc-work { background: #f3f4f6; color: #111827; }
.sc-research, .sc-quant { background: #eef2ff; color: #3730a3; border-color: #c7d2fe; }
.sc-personal { background: #f0fdf4; color: #166534; border-color: #bbf7d0; }
.track-tag, .proj-mini, .meta-dim { font-size: 11px; color: var(--muted); }
.to-pill { font: 600 11px/1 var(--mono); padding: 2px 6px; background: var(--subtle); border: 1px solid var(--line); }
.to-pill.to-human { background: var(--line-strong); color: #fff; border-color: var(--line-strong); }
.badge { font: 700 10px/1 var(--mono); padding: 2px 5px; border-radius: 2px; }
.b-p0 { background: var(--line-strong); color: #fff; }
.b-p2 { background: var(--subtle); color: var(--muted); border: 1px solid var(--line); }
.b-l1 { background: var(--blue-bg); color: var(--blue); border: 1px solid #bfdbfe; }
.b-l2 { background: var(--amber-bg); color: var(--amber); border: 1px solid #fde68a; }
.age-pill { font: 600 10.5px/1 var(--mono); padding: 2px 5px; color: var(--muted); background: var(--subtle); border: 1px solid var(--line); flex-shrink: 0; }
.age-pill.stale { color: var(--amber); background: var(--amber-bg); border-color: #fde68a; }
.step-list { list-style: none; margin: 0; padding: 0; }
.step-item { padding: 9px 13px; border-bottom: 1px solid #efefe9; }
.step-item:last-child { border-bottom: none; }
.step-item.is-unready { background: #fafaf7; }
.step-line { display: flex; align-items: baseline; gap: 6px; }
.st-ic { font: 700 13px/1 var(--mono); width: 15px; text-align: center; flex-shrink: 0; }
.st-wh { color: var(--red); }
.st-act { color: var(--blue); }
.st-blk { color: var(--red); }
.st-rev, .st-wt { color: var(--amber); }
.st-pln { color: var(--muted); }
.st-done { color: var(--green); }
.step-text { flex: 1; font-size: 13.5px; word-break: break-word; }
.step-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 3px 0 0 21px; font-size: 11.5px; color: var(--muted); }
.dep-lock { font: 600 11px/1.2 var(--mono); color: var(--amber); background: var(--amber-bg); border: 1px solid #fde68a; padding: 1px 6px; }
.dep-ok { font: 600 11px/1.2 var(--mono); color: var(--green); }
.spec-btn, .copy-btn { background: var(--subtle); color: var(--ink); border: 1px solid var(--line); padding: 1px 7px; font: 600 11px/1.4 var(--mono); cursor: pointer; flex-shrink: 0; }
.spec-btn { margin-left: auto; }
.copy-btn { margin-left: auto; }
.copy-btn + .spec-btn { margin-left: 0; }
.spec-btn:hover, .copy-btn:hover { background: var(--line-strong); color: #fff; border-color: var(--line-strong); }
.spec-box { margin-top: 7px; padding: 9px 11px; background: #fafaf7; border: 1px solid var(--line); font-size: 12px; }
.spec-kv { display: flex; flex-wrap: wrap; gap: 10px; color: var(--muted); font-family: var(--mono); font-size: 11px; margin-bottom: 6px; }
.spec-pre { margin: 0; white-space: pre-wrap; word-break: break-word; font: 12px/1.5 var(--mono); color: var(--ink); max-height: 360px; overflow: auto; }
.col-side { display: flex; flex-direction: column; gap: 12px; }
.date-tag, .done-time { font: 600 11px/1 var(--mono); background: var(--subtle); padding: 2px 6px; border: 1px solid var(--line); }
.side-txt { font-size: 13px; word-break: break-word; }
.empty-note { padding: 14px 13px; font-size: 12.5px; color: var(--muted); }
.mono { font-family: var(--mono); }
"""

_OBSERVER_JS = """
(() => {
  const root = document.body;
  let currentScope = root.dataset.scope || "all";
  let currentFp = root.dataset.fp || "";
  const locale = root.dataset.locale || "en";
  const isZh = locale === "zh";
  const specCache = new Map();

  const STATE_META = {
    waiting_human: ["!", isZh ? "待拍板" : "Needs Human", "st-wh"],
    active: ["▶", isZh ? "进行中" : "Active", "st-act"],
    needs_review: ["◎", isZh ? "待验证" : "In Review", "st-rev"],
    blocked: ["⏸", isZh ? "已阻塞" : "Blocked", "st-blk"],
    waiting_time: ["◷", isZh ? "挂起待唤醒" : "Scheduled", "st-wt"],
    planned: ["→", isZh ? "计划中" : "Planned", "st-pln"],
    done: ["✓", isZh ? "已完成" : "Done", "st-done"],
    cancelled: ["×", isZh ? "已取消" : "Cancelled", "st-can"],
  };
  const PROJ_STATUS_CLASS = {
    waiting_human: "ps-wh", blocked: "ps-blk", active: "ps-act",
    review: "ps-rev", planned: "ps-pln", done: "ps-done", archived: "ps-done",
  };
  const SCOPE_LABELS = isZh
    ? { all: "全部", work: "工作 work", research: "研究 research", personal: "个人 personal", quant: "量化 quant" }
    : { all: "All", work: "work", research: "research", personal: "personal", quant: "quant" };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function prioBadge(prio) {
    const p = String(prio || "p1").toLowerCase();
    if (p === "p0") return el("span", "badge b-p0", "P0");
    if (p === "p2") return el("span", "badge b-p2", "P2");
    return null;
  }

  function reviewTierBadge(tier) {
    const rt = String(tier || "l0").toLowerCase();
    if (rt === "l2") { const b = el("span", "badge b-l2", "L2"); b.title = "L2 cold-start deep red-team"; return b; }
    if (rt === "l1") { const b = el("span", "badge b-l1", "L1"); b.title = "L1 fast diff review"; return b; }
    return null;
  }

  function fmtShort(iso) {
    if (!iso) return "";
    const s = String(iso).trim();
    return s.length === 10 ? s.slice(5) : s.slice(5, 16).replace("T", " ") + "Z";
  }

  async function fetchStepDetail(stepId) {
    const cacheKey = `${stepId}:${currentFp}`;
    let data = specCache.get(cacheKey);
    if (!data) {
      const res = await fetch(`/api/step?id=${encodeURIComponent(stepId)}`, { cache: "no-store" });
      data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      specCache.set(cacheKey, data);
    }
    return data;
  }

  function renderSpecBox(slot, data) {
    slot.replaceChildren();
    const box = el("div", "spec-box");
    const step = data.step || {};
    const kv = el("div", "spec-kv");
    const pairs = [
      ["id", step.id],
      ["state", step.state],
      ["priority", step.priority || "p1"],
      step.review_tier && step.review_tier !== "l0" ? ["review_tier", String(step.review_tier).toUpperCase()] : null,
      step.owner ? ["owner", step.owner] : null,
      step.due_date ? ["due", step.due_date] : null,
      step.wake_at ? ["wake", fmtShort(step.wake_at)] : null,
      step.artifact_ref ? ["ref", step.artifact_ref] : null,
      (step.depends_on && step.depends_on.length) ? ["depends_on", step.depends_on.join(",")] : null,
      (step.unmet_dep_details && step.unmet_dep_details.length)
        ? ["unmet", step.unmet_dep_details.map((d) => `${d.id}(${d.state})`).join(",")]
        : null,
    ].filter(Boolean);
    for (const [k, v] of pairs) kv.append(el("span", "", `${k}=${v}`));
    box.append(kv);
    box.append(el("pre", "spec-pre", (step.spec && String(step.spec).trim()) ? step.spec : "(no spec)"));
    slot.append(box);
  }

  async function toggleSpec(stepId, btn) {
    const slot = btn.closest(".attn-row, .step-item, .side-row")?.querySelector(".spec-slot");
    if (!slot) return;
    if (slot.childElementCount > 0) { slot.replaceChildren(); return; }
    slot.replaceChildren(el("div", "spec-box", isZh ? "只读加载中..." : "Loading (read-only)..."));
    try {
      renderSpecBox(slot, await fetchStepDetail(stepId));
    } catch (err) {
      slot.replaceChildren(el("div", "spec-box", `Error: ${err.message || err}`));
    }
  }

  async function copyStepContext(stepId, btn) {
    const orig = btn.textContent;
    try {
      const data = await fetchStepDetail(stepId);
      const s = data.step || {};
      const p = data.project || {};
      const lines = [
        `[agentbus] ${p.name || s.project_id || ""} (${p.id || s.project_id || ""}, ${p.scope || ""})`,
        `step_id: ${s.id} | state: ${s.state} | priority: ${s.priority || "p1"} | review_tier: ${s.review_tier || "l0"}`,
        `action: ${s.human_action || s.text || ""}`,
        s.human_action && s.human_action !== s.text ? `title: ${s.text}` : null,
        s.artifact_ref ? `artifact_ref: ${s.artifact_ref}` : null,
        s.spec ? `--- spec ---\n${s.spec}` : null,
      ].filter(Boolean).join("\n");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(lines);
      }
      btn.textContent = isZh ? "已复制" : "Copied";
      setTimeout(() => { btn.textContent = orig; }, 1600);
    } catch {
      btn.textContent = isZh ? "复制失败" : "Copy failed";
      setTimeout(() => { btn.textContent = orig; }, 1600);
    }
  }

  function makeSpecBtn(stepId, label) {
    const b = el("button", "spec-btn", label || (isZh ? "详情" : "Details"));
    b.type = "button";
    b.dataset.stepId = stepId;
    return b;
  }

  function makeCopyBtn(stepId) {
    const b = el("button", "copy-btn", isZh ? "复制上下文" : "Copy Context");
    b.type = "button";
    b.dataset.copyStepId = stepId;
    return b;
  }

  function renderAll(data) {
    currentFp = data.fp || "";
    currentScope = data.scope || "all";
    document.getElementById("live-status").textContent = `fp #${currentFp}`;
    document.getElementById("live-time").textContent = data.generated_at_label || "";

    const tabsEl = document.getElementById("scope-tabs");
    tabsEl.replaceChildren();
    const scCounts = data.scope_counts || {};
    const visibleScopes = ["all", "work", "research", "personal"].concat((scCounts.quant || 0) > 0 ? ["quant"] : []);
    for (const sc of visibleScopes) {
      const a = el("a", `tab${currentScope === sc ? " active" : ""}`);
      a.href = sc === "all" ? "/" : `/?scope=${sc}`;
      a.dataset.scope = sc;
      a.append(document.createTextNode(`${SCOPE_LABELS[sc] || sc} `), el("span", "cnt", scCounts[sc] ?? 0));
      tabsEl.append(a);
    }

    const c = data.counts || {};
    const kLabels = isZh
      ? ["待拍板", "进行中", "已阻塞", "待验证", "待前置", "未关 Inbox", "24h 完工"]
      : ["Needs Human", "Active", "Blocked", "In Review", "Dep-Locked", "Open Inbox", "Done 24h"];
    const kpis = [
      [kLabels[0], c.waiting_human || 0, c.waiting_human ? "k-wh" : ""],
      [kLabels[1], c.active || 0, c.active ? "k-act" : ""],
      [kLabels[2], c.blocked || 0, c.blocked ? "k-blk" : ""],
      [kLabels[3], c.needs_review || 0, c.needs_review ? "k-rev" : ""],
      [kLabels[4], c.unready || 0, c.unready ? "k-lock" : ""],
      [kLabels[5], c.inbox_open || 0, c.inbox_open ? "k-inb" : ""],
      [kLabels[6], c.recent_done_24h || 0, c.recent_done_24h ? "k-done" : ""],
    ];
    const kpiStrip = document.getElementById("kpi-strip");
    kpiStrip.replaceChildren();
    for (const [label, val, cls] of kpis) {
      const box = el("div", `kpi ${cls}`.trim());
      box.append(el("div", "kpi-v", val), el("div", "kpi-l", label));
      kpiStrip.append(box);
    }

    const attnWrap = document.getElementById("attn-wrap");
    attnWrap.replaceChildren();
    const wh = data.waiting_human || [];
    const inb = data.inbox || [];
    if (!wh.length && !inb.length) {
      attnWrap.append(el("section", "quiet-banner", isZh ? "当前作用域无待拍板步骤，也无未关闭交接单。" : "No waiting_human decisions or open inbox items in this scope."));
    } else {
      const grid = el("section", "attn-grid");
      const pWh = el("div", "panel panel-wh");
      const hdWh = el("div", "panel-hd", isZh ? "待拍板 " : "Needs Human ");
      hdWh.append(el("span", "", wh.length));
      pWh.append(hdWh);
      if (!wh.length) pWh.append(el("div", "empty-note", isZh ? "无待拍板项" : "No items waiting on human"));
      for (const w of wh) {
        const row = el("div", "attn-row");
        const top = el("div", "attn-top");
        const pb = prioBadge(w.priority); if (pb) top.append(pb);
        const rb = reviewTierBadge(w.review_tier); if (rb) top.append(rb);
        top.append(el("span", `scope-tag sc-${w.scope}`, w.scope), el("span", "proj-mini", w.project_name));
        if (w.age_label) top.append(el("span", "age-pill", w.age_label));
        top.append(makeCopyBtn(w.id), makeSpecBtn(w.id));
        row.append(top, el("div", "attn-title", w.display_action));
        if (w.human_action && w.human_action !== w.text) row.append(el("div", "attn-sub", w.text));
        row.append(el("div", "spec-slot"));
        pWh.append(row);
      }

      const pInb = el("div", "panel panel-inb");
      const hdInb = el("div", "panel-hd", isZh ? "未关 Inbox " : "Open Inbox ");
      hdInb.append(el("span", "", inb.length));
      pInb.append(hdInb);
      if (!inb.length) pInb.append(el("div", "empty-note", isZh ? "无未关交接单" : "No open inbox items"));
      for (const x of inb) {
        const row = el("div", "attn-row");
        const top = el("div", "attn-top");
        const pb = prioBadge(x.priority); if (pb) top.append(pb);
        top.append(
          el("span", `to-pill${x.to_agent === "human" ? " to-human" : ""}`, `→ ${x.to_agent}`),
          el("span", `scope-tag sc-${x.scope}`, x.scope),
          el("span", "meta-dim", `${x.kind} · ${x.status} · ${x.id}`)
        );
        row.append(top, el("div", "attn-title", x.text));
        if (x.artifact_ref) row.append(el("div", "attn-sub mono", x.artifact_ref));
        pInb.append(row);
      }
      grid.append(pWh, pInb);
      attnWrap.append(grid);
    }

    const pGrid = document.getElementById("projects-grid");
    pGrid.replaceChildren();
    const projs = data.projects || [];
    if (!projs.length) pGrid.append(el("div", "panel empty-note", isZh ? "该作用域下暂无活跃项目" : "No active projects in this scope"));
    projs.forEach((p, idx) => {
      const card = el("article", "card");
      const hd = el("div", "card-hd");
      const tw = el("div", "card-title-wrap");
      tw.append(
        el("span", "proj-idx", String(idx + 1).padStart(2, "0")),
        el("h3", "card-title", p.name),
        el("span", `scope-tag sc-${p.scope}`, p.scope),
        el("span", "track-tag", p.track || "")
      );
      const bd = el("div", "card-badges");
      bd.append(
        el("span", "done-cnt", `✓ ${p.done_count || 0}`),
        el("span", `proj-st ${PROJ_STATUS_CLASS[p.status] || "ps-pln"}`, p.status_label || p.status)
      );
      hd.append(tw, bd);
      card.append(hd);

      if (!p.steps || !p.steps.length) {
        card.append(el("div", "empty-note", isZh ? "当前无未完步骤" : "No open steps"));
      } else {
        const ul = el("ul", "step-list");
        for (const s of p.steps) {
          const [ic, label, icCls] = STATE_META[s.state] || ["·", s.state, "st-pln"];
          const li = el("li", `step-item${s.is_ready === false ? " is-unready" : ""}`);
          const line = el("div", "step-line");
          const icEl = el("span", `st-ic ${icCls}`, ic); icEl.title = label;
          line.append(icEl);
          const pb = prioBadge(s.priority); if (pb) line.append(pb);
          const rb = reviewTierBadge(s.review_tier); if (rb) line.append(rb);
          line.append(el("span", "step-text", s.text));
          if (["active", "waiting_human", "needs_review", "blocked"].includes(s.state) && s.age_label) {
            line.append(el("span", `age-pill${s.is_stale ? " stale" : ""}`, s.age_label));
          }
          line.append(makeSpecBtn(s.id, s.has_spec ? "Spec" : (isZh ? "详情" : "Details")));
          const meta = el("div", "step-meta");
          meta.append(el("span", "mono", s.id));
          const bits = [];
          if (s.due_date) bits.push(`due ${s.due_date}`);
          if (s.wake_at) bits.push(`wake ${fmtShort(s.wake_at)}`);
          if (s.owner) bits.push(s.owner);
          if (bits.length) meta.append(el("span", "", bits.join(" · ")));
          if (s.is_ready === false) {
            const det = (s.unmet_dep_details && s.unmet_dep_details.length)
              ? s.unmet_dep_details.map((d) => `${d.id}(${d.state})`).join(", ")
              : (s.unmet_deps || []).join(", ");
            meta.append(el("span", "dep-lock", `🔒 ${det}`));
          } else if (s.depends_on && s.depends_on.length) {
            meta.append(el("span", "dep-ok", "✓ deps met"));
          }
          li.append(line, meta, el("div", "spec-slot"));
          ul.append(li);
        }
        card.append(ul);
      }
      pGrid.append(card);
    });

    const msEl = document.getElementById("milestones-list");
    msEl.replaceChildren();
    const ms = data.milestones || [];
    msEl.previousElementSibling.querySelector("span").textContent = String(ms.length);
    if (!ms.length) msEl.append(el("div", "empty-note", isZh ? "近期无截止或唤醒节点" : "No upcoming deadlines or wakes"));
    for (const m of ms) {
      const row = el("div", "side-row");
      const top = el("div", "side-top");
      top.append(el("span", "date-tag", fmtShort(m.due_date || m.wake_at)));
      const pb = prioBadge(m.priority); if (pb) top.append(pb);
      top.append(el("span", "proj-mini", m.project_name), makeSpecBtn(m.id));
      row.append(top, el("div", "side-txt", m.human_action || m.text), el("div", "spec-slot"));
      msEl.append(row);
    }

    const doneEl = document.getElementById("recent-done-list");
    doneEl.replaceChildren();
    const done = data.recent_done || [];
    doneEl.previousElementSibling.querySelector("span").textContent = String(done.length);
    if (!done.length) doneEl.append(el("div", "empty-note", isZh ? "近 24 小时暂无新完工步骤" : "No steps completed in the last 24h"));
    for (const d of done) {
      const row = el("div", "side-row");
      const top = el("div", "side-top");
      top.append(
        el("span", "done-time", fmtShort(d.completed_at)),
        el("span", `scope-tag sc-${d.scope}`, d.scope),
        el("span", "proj-mini", d.project_name),
        makeSpecBtn(d.id)
      );
      const txt = el("div", "side-txt");
      txt.append(el("span", "st-ic st-done", "✓"), document.createTextNode(` ${d.text}`));
      row.append(top, txt);
      if (d.artifact_ref) row.append(el("div", "side-ref mono", d.artifact_ref));
      row.append(el("div", "spec-slot"));
      doneEl.append(row);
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
    const tab = ev.target.closest("a.tab[data-scope]");
    if (tab) {
      ev.preventDefault();
      const sc = tab.dataset.scope || "all";
      if (sc !== currentScope) {
        currentScope = sc;
        history.replaceState(null, "", sc === "all" ? "/" : `/?scope=${encodeURIComponent(sc)}`);
        refreshBoard(true);
      }
      return;
    }
    const copyBtn = ev.target.closest("button.copy-btn[data-copy-step-id]");
    if (copyBtn) { copyStepContext(copyBtn.dataset.copyStepId, copyBtn); return; }
    const btn = ev.target.closest("button.spec-btn[data-step-id]");
    if (btn) toggleSpec(btn.dataset.stepId, btn);
  });

  const dot = document.getElementById("live-dot");
  if (typeof EventSource !== "undefined") {
    const es = new EventSource("/api/events");
    es.addEventListener("fp", (ev) => {
      dot.classList.remove("stale");
      try {
        const msg = JSON.parse(ev.data);
        if (msg.fp && msg.fp !== currentFp) refreshBoard(true);
      } catch {}
    });
    es.onerror = () => dot.classList.add("stale");
  }
  setInterval(() => refreshBoard(false).catch(() => {}), 15000);
})();
"""


def render_observer_html(payload: dict[str, Any]) -> str:
    loc = _norm_locale(payload.get("locale"))
    title = _UI_STRINGS[loc]["title"]
    body = _render_ssr_body(payload)
    return (
        "<!doctype html>\n"
        f'<html lang="{"zh-CN" if loc == "zh" else "en"}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_e(title)} (READ-ONLY)</title>"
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
        # Strictly physical SQLite mode=ro on every request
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
                res = self.server.make_store().read_board(step_id=step_id)
                proj = res["projects"][0] if res.get("projects") else None
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "read_only": True,
                        "step": res["step"],
                        "project": (
                            {"id": proj["id"], "name": proj["name"], "scope": proj["scope"], "status": proj["status"]}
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
                    f"<!doctype html><meta charset='utf-8'><title>agentbus Observer</title>"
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
    resolved_base = Path(base_dir) if base_dir is not None else DEFAULT_BASE_DIR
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


if __name__ == "__main__":
    serve_observer()
