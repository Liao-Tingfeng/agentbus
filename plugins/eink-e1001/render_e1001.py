"""Deterministic 4-level grayscale E1001 renderer: SQLite (mode=ro) -> Single-Source 3-View HTML -> 2-bit PNG."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import shutil
import struct
import subprocess
import tempfile
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentbus.guards import localize_status, step_priority_rank
from agentbus.sanitize import truncate_visual_width
from agentbus.store import BoardStore, DEFAULT_BASE_DIR, derive_project_status, project_sort_key

WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

STATUS_CLASS = {
    "waiting_human": "blocked",
    "blocked": "blocked",
    "active": "active",
    "review": "verify",
    "planned": "planned",
}

SVG_BY_KIND = {
    "human": '<svg width="14" height="14" viewBox="0 0 13 13"><circle cx="6.5" cy="6.5" r="5.7" fill="#000"/><rect x="5.5" y="2.6" width="2.0" height="4.8" fill="#FFF"/><rect x="5.5" y="8.6" width="2.0" height="2.0" fill="#FFF"/></svg>',
    "now": '<svg width="14" height="14" viewBox="0 0 13 13"><path d="M2.5 1.8 L11.0 6.5 L2.5 11.2 Z" fill="#000"/></svg>',
    "review": '<svg width="14" height="14" viewBox="0 0 13 13"><path d="M6.5 1.4 L11.6 6.5 L6.5 11.6 L1.4 6.5 Z" fill="#000"/></svg>',
    "blocked": '<svg width="14" height="14" viewBox="0 0 13 13"><rect x="2.2" y="1.8" width="2.8" height="9.4" fill="#000"/><rect x="7.0" y="1.8" width="2.8" height="9.4" fill="#000"/></svg>',
    "queued": '<svg width="14" height="14" viewBox="0 0 13 13"><path d="M1.5 6.5 H10.0 M6.6 2.7 L10.6 6.5 L6.6 10.3" fill="none" stroke="#000" stroke-width="2.1" stroke-linecap="square" stroke-linejoin="miter"/></svg>',
    "next": '<svg width="14" height="14" viewBox="0 0 13 13"><path d="M1.5 6.5 H10.0 M6.6 2.7 L10.6 6.5 L6.6 10.3" fill="none" stroke="#555" stroke-width="2.1" stroke-linecap="square" stroke-linejoin="miter"/></svg>',
    "done": '<svg width="14" height="14" viewBox="0 0 13 13"><path d="M1.8 6.9 L5.1 10.1 L11.2 2.9" fill="none" stroke="#555" stroke-width="2.3" stroke-linecap="square"/></svg>',
}


def _esc(text: str) -> str:
    return html.escape(text or "", quote=True)


def _format_countdown(due_str: str, today: date, is_zh: bool) -> tuple[str, str]:
    d = date.fromisoformat(due_str)
    mmdd = d.strftime("%m/%d")
    delta = (d - today).days
    if delta == 0:
        return mmdd, ("今日" if is_zh else "Today")
    if delta == 1:
        return mmdd, ("明日" if is_zh else "in 1d")
    if delta > 1:
        return mmdd, (f"{delta} 天后" if is_zh else f"in {delta}d")
    return mmdd, (f"超 {-delta} 天" if is_zh else f"+{-delta}d late")


def _parse_utc_iso(raw: str | None) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _pick_project_steps(
    proj: dict[str, Any],
    max_rows: int,
    max_width: float = 24.0,
    now_dt: datetime | None = None,
) -> list[tuple[str, str, bool]]:
    steps = [s for s in proj.get("steps", []) if s.get("state") != "cancelled"]

    def _by_prio(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(items, key=lambda s: step_priority_rank(s.get("priority")))

    def _by_ready_and_prio(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(items, key=lambda s: (0 if s.get("is_ready", True) else 1, step_priority_rank(s.get("priority"))))

    wh = _by_prio([s for s in steps if s.get("state") == "waiting_human"])
    act = _by_prio([s for s in steps if s.get("state") == "active"])
    rev = _by_prio([s for s in steps if s.get("state") == "needs_review"])
    blk = _by_prio([s for s in steps if s.get("state") in ("blocked", "waiting_time")])
    plan_plain = _by_ready_and_prio([s for s in steps if s.get("state") == "planned" and not s.get("due_date") and not s.get("wake_at")])
    plan_dated = _by_ready_and_prio([s for s in steps if s.get("state") == "planned" and (s.get("due_date") or s.get("wake_at"))])
    done_steps = sorted(
        [s for s in steps if s.get("state") == "done" and not s.get("due_date") and not s.get("wake_at")],
        key=lambda s: (s.get("completed_at") or s.get("updated_at") or "", int(s.get("sort_order") or 0), str(s.get("id") or "")),
        reverse=True,
    )

    now_utc = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    recent_done = [
        ds for ds in done_steps
        if (ts := _parse_utc_iso(ds.get("completed_at") or ds.get("updated_at"))) is not None
        and timedelta(minutes=-5) <= (now_utc - ts) <= timedelta(hours=24)
    ]

    urgent = wh + act + rev
    has_p0_plan = any(s.get("is_ready", True) and step_priority_rank(s.get("priority")) == 0 for s in plan_plain)
    if not urgent and blk and recent_done and not has_p0_plan and max_rows >= 2:
        picked = [blk[0], recent_done[0]]
        for s in blk[1:] + plan_plain + plan_dated + [x for x in done_steps if x is not recent_done[0]]:
            if len(picked) < max_rows:
                picked.append(s)
    else:
        unfinished = (urgent + blk + plan_plain) or plan_dated
        picked = unfinished[:max_rows]
        if len(picked) < max_rows and done_steps:
            picked.extend(done_steps[: (1 if picked else max_rows)])
        if len(picked) < max_rows and unfinished is not plan_dated:
            for s in plan_dated:
                if len(picked) < max_rows:
                    picked.append(s)

    is_planned_proj = (proj.get("derived_status") or proj.get("status")) == "planned"
    rendered: list[tuple[str, str, bool]] = []
    queued_used = False
    for s in picked[:max_rows]:
        st = s.get("state", "planned")
        txt = (s.get("text") or "").strip()
        is_p0 = st != "done" and step_priority_rank(s.get("priority")) == 0
        eff_w = max(16.0, max_width - 1.5) if is_p0 else max_width
        if st == "waiting_human":
            rendered.append(("human", truncate_visual_width(txt, eff_w), is_p0))
        elif st == "active":
            rendered.append(("now", truncate_visual_width(txt, eff_w), is_p0))
        elif st == "needs_review":
            rendered.append(("review", truncate_visual_width(txt, eff_w), is_p0))
        elif st in ("blocked", "waiting_time"):
            rendered.append(("blocked", truncate_visual_width(txt, eff_w), is_p0))
        elif st == "done":
            rendered.append(("done", truncate_visual_width(txt, max_width), False))
        else:
            kind = "queued" if (is_planned_proj and not queued_used) else "next"
            if kind == "queued":
                queued_used = True
            rendered.append((kind, truncate_visual_width(txt, eff_w), is_p0))
    return rendered


def build_e1001_html(board: dict[str, Any], *, now_dt: datetime | None = None, locale: str = "en") -> str:
    is_zh = locale.lower().startswith("zh")
    now = now_dt or datetime.now(timezone.utc)
    today = now.date()
    date_str = now.strftime("%m/%d")
    day_str = (WEEKDAYS_ZH if is_zh else WEEKDAYS_EN)[now.weekday()]

    # Privacy lock: E1001 office display ONLY renders scope="work"
    all_work: list[dict[str, Any]] = []
    for p in board.get("projects", []):
        if p.get("scope") != "work":
            continue
        derived = p.get("derived_status") or derive_project_status(p.get("stored_status") or p.get("status") or "active", p.get("steps", []))
        all_work.append({**p, "derived_status": derived, "status": derived})
    all_work.sort(key=project_sort_key)

    right_projects = all_work[:4]
    all_work_ids = {p["id"] for p in all_work}
    count = len(right_projects)
    idx_map = {p["id"]: f"{i + 1:02d}" for i, p in enumerate(right_projects)}

    def _badge(pid: str | None) -> str:
        if pid and pid in idx_map:
            return idx_map[pid]
        if pid and pid in all_work_ids:
            return "外" if is_zh else "+"
        return "临" if is_zh else "·"

    cfg = board.get("config", {})
    header_title = (cfg.get("e1001_title") or "").strip() or ("工作总览" if is_zh else "Work Overview")
    max_rows = 3 if count <= 2 else 2
    width_lim = 22.0 if count <= 2 else (23.0 if count == 3 else 24.0)

    proj_blocks: list[str] = []
    for i, p in enumerate(right_projects):
        idx = f"{i + 1:02d}"
        st_key = p["derived_status"]
        st_cls = STATUS_CLASS.get(st_key, "active")
        st_lbl = localize_status(st_key, "zh" if is_zh else "en")
        steps = _pick_project_steps(p, max_rows, max_width=width_lim, now_dt=now)
        step_html = "".join(
            f'<div class="step {kind}"><span class="step-ic">{SVG_BY_KIND[kind]}</span>'
            f'<span class="step-txt">{"<span class=p0-tag>P0</span>" if is_p0 else ""}{_esc(txt)}</span></div>'
            for kind, txt, is_p0 in steps
        )
        track_html = f'<span class="proj-sep"></span><span class="proj-track">{_esc(p["track"])}</span>' if p.get("track") else ""
        proj_blocks.append(
            f'<div class="proj"><div class="proj-grid"><div class="proj-num">{idx}</div><div class="proj-body">'
            f'<div class="proj-head"><div class="proj-id"><span class="proj-name">{_esc(p["name"])}</span>{track_html}</div>'
            f'<span class="st {st_cls}">{_esc(st_lbl)}</span></div><div class="steps">{step_html}</div></div></div></div>'
        )
    if not proj_blocks:
        proj_blocks.append(f'<div class="empty-state">{"当前无在途工作项目" if is_zh else "No active work projects"}</div>')

    # Top-left human actions across ALL work projects + standalone work ad-hoc todos
    actions: list[dict[str, Any]] = []
    seen_a: set[tuple[str, str]] = set()
    for p in all_work:
        for s in p.get("steps", []):
            if s.get("state") == "waiting_human":
                txt = (s.get("human_action") or s.get("text") or "").strip()
                if txt and (p["id"], txt) not in seen_a:
                    seen_a.add((p["id"], txt))
                    actions.append(
                        {
                            "project_id": p["id"],
                            "text": txt,
                            "p0": True,
                            "tier": 0,
                            "due": str(s.get("due_date") or "9999-99-99"),
                            "ts": str(s.get("updated_at") or ""),
                        }
                    )
    for it in board.get("inbox", []):
        if it.get("to_agent") == "human" and it.get("scope") == "work":
            txt = (it.get("text") or "").strip()
            k = (str(it.get("project_id") or ""), txt)
            if txt and k not in seen_a:
                seen_a.add(k)
                is_p0 = it.get("priority") == "p0"
                actions.append(
                    {
                        "project_id": it.get("project_id") or None,
                        "text": txt,
                        "p0": is_p0,
                        "tier": 1 if is_p0 else 2,
                        "due": str(it.get("due_date") or "9999-99-99"),
                        "ts": str(it.get("created_at") or ""),
                    }
                )
    actions.sort(key=lambda a: (a["tier"], a["due"], a["ts"]))
    act_rows = "".join(
        f'<div class="act-row{" p0" if a["p0"] else ""}"><span class="idx-badge{" p0" if a["p0"] else ""}">{_esc(_badge(a["project_id"]))}</span>'
        f'<span class="act-txt">{_esc(truncate_visual_width(a["text"], 16.0))}</span></div>'
        for a in actions[:4]
    ) or f'<div class="act-empty">{"当前无待拍板或待办项" if is_zh else "No pending human actions"}</div>'

    # Bottom-left upcoming timeline across ALL work projects + dated standalone work human inbox
    sched: list[dict[str, Any]] = []
    seen_s: set[str] = set()
    seen_s_sig: set[tuple[str, str, str]] = set()
    for item, fb_pid in [(m, m.get("project_id", "")) for m in board.get("milestones", [])] + [
        (s, p["id"]) for p in all_work for s in p.get("steps", [])
    ]:
        pid = item.get("project_id") or fb_pid
        eff = (item.get("due_date") or str(item.get("wake_at") or "")[:10]).strip()
        if eff and pid in all_work_ids and item.get("state") not in ("done", "cancelled"):
            try:
                date.fromisoformat(eff)
            except ValueError:
                continue
            sid = str(item.get("id") or f"{pid}:{eff}")
            lbl = (item.get("human_action") or item.get("text") or "").strip()
            if sid not in seen_s:
                seen_s.add(sid)
                seen_s_sig.add((str(pid or ""), lbl, eff))
                sched.append(
                    {
                        **item,
                        "project_id": pid,
                        "_eff": eff,
                        "_lbl": lbl,
                        "_prio": step_priority_rank(item.get("priority")),
                        "_src": 0,
                    }
                )
    for it in board.get("inbox", []):
        if it.get("to_agent") != "human" or it.get("scope") != "work":
            continue
        eff = str(it.get("due_date") or "").strip()[:10]
        if not eff:
            continue
        try:
            date.fromisoformat(eff)
        except ValueError:
            continue
        pid = it.get("project_id") or None
        if pid and pid not in all_work_ids:
            continue
        lbl = (it.get("text") or "").strip()
        sig = (str(pid or ""), lbl, eff)
        if not lbl or sig in seen_s_sig:
            continue
        seen_s_sig.add(sig)
        inb_prio = 0 if it.get("priority") == "p0" else (2 if it.get("priority") == "low" else 1)
        sched.append(
            {
                "id": f"inbox:{it.get('id') or lbl}",
                "project_id": pid,
                "sort_order": 50,
                "_eff": eff,
                "_lbl": lbl,
                "_prio": inb_prio,
                "_src": 1,
            }
        )
    sched.sort(key=lambda m: (m["_eff"], m["_prio"], m["_src"], m.get("sort_order", 50), str(m.get("id") or "")))
    dl_eyebrow = "近期日程" if is_zh else "Upcoming"
    if sched:
        h = sched[0]
        h_mmdd, h_cd = _format_countdown(h["_eff"], today, is_zh)
        l2 = "".join(
            f'<div class="dl-l2-row"><span>{_esc(_format_countdown(m["_eff"], today, is_zh)[0])}</span>'
            f'<span class="dl-l2-badge">{_esc(_badge(m.get("project_id")))}</span>'
            f'<span class="dl-l2-title">{_esc(truncate_visual_width(m["_lbl"], 12.2))}</span>'
            f'<span class="dl-l2-cd">{_esc(_format_countdown(m["_eff"], today, is_zh)[1])}</span></div>'
            for m in sched[1:4]
        )
        dl_html = (
            f'<div class="dl-zone"><div class="zone-eyebrow">{_esc(dl_eyebrow)}</div>'
            f'<div class="dl-l1-top"><span class="dl-big-date">{_esc(h_mmdd)}</span>'
            f'<span class="dl-cd-pill">{_esc(h_cd)}</span></div>'
            f'<div class="dl-l1-event"><span class="idx-badge">{_esc(_badge(h.get("project_id")))}</span>'
            f'<span class="dl-l1-title">{_esc(truncate_visual_width(h["_lbl"], 15.8))}</span></div>'
            + (f'<div class="dl-l2-list">{l2}</div>' if l2 else "")
            + "</div>"
        )
    else:
        dl_html = (
            f'<div class="dl-zone"><div class="zone-eyebrow">{_esc(dl_eyebrow)}</div>'
            f'<div class="act-empty">{"近期无截止日程" if is_zh else "No upcoming dates"}</div></div>'
        )

    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{box-sizing:border-box;margin:0;padding:0}}
html,body{{width:800px;height:480px;overflow:hidden;background:#FFF;color:#000;font-family:"Noto Sans CJK SC","PingFang SC",sans-serif;font-weight:700}}
.canvas{{width:800px;height:480px;padding:18px 24px 16px;display:flex;flex-direction:column}}
.masthead{{height:42px;padding-bottom:11px;border-bottom:2.5px solid #000;display:flex;align-items:baseline;justify-content:space-between}}
.mh-title{{font-size:24px;line-height:1}}.mh-right{{display:flex;gap:8px;align-items:baseline}}.mh-date{{font-size:20px}}.mh-day{{font-size:16px}}
.workspace{{flex:1;display:grid;grid-template-columns:302px 1fr;border-bottom:2.5px solid #000;min-height:0}}
.left{{padding-right:18px;border-right:1.5px solid #555;display:flex;flex-direction:column;min-height:0}}
.zone-eyebrow{{font-size:13.5px;color:#555;margin-bottom:9px;letter-spacing:0.02em}}
.act-zone{{flex:1;padding:12px 0 11px;display:flex;flex-direction:column;min-height:0}}
.act-eyebrow{{font-size:14px;margin-bottom:10px}}.act-list{{display:flex;flex-direction:column;gap:10px}}
.act-row{{display:grid;grid-template-columns:26px 1fr;gap:10px;align-items:center}}
.idx-badge{{width:26px;height:22px;border:1.5px solid #000;display:flex;align-items:center;justify-content:center;font-size:13px}}
.idx-badge.p0{{background:#000;color:#FFF}}.act-txt{{font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.dl-zone{{flex-shrink:0;padding:11px 0 10px;border-top:1.5px solid #000}}.dl-l1-top{{display:flex;align-items:center;justify-content:space-between}}
.dl-big-date{{font-size:34px;line-height:1}}.dl-cd-pill{{border:2px solid #000;font-size:13.5px;padding:2px 8px}}
.dl-l1-event{{margin-top:8px;display:flex;align-items:center;gap:8px}}.dl-l1-title{{font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.dl-l2-list{{margin-top:9px;padding-top:7px;border-top:1.5px solid #AAA;display:flex;flex-direction:column;gap:5px}}
.dl-l2-row{{display:grid;grid-template-columns:38px 22px 1fr auto;gap:4px;align-items:center;font-size:13px}}
.dl-l2-badge{{width:22px;height:17px;border:1.5px solid #000;font-size:11px;display:flex;align-items:center;justify-content:center}}
.dl-l2-title{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}.dl-l2-cd{{white-space:nowrap}}
.right{{padding-left:18px;display:flex;flex-direction:column;min-height:0}}
.proj{{flex:1;padding:12px 0;border-bottom:1.5px solid #AAA;display:flex;flex-direction:column;justify-content:center}}
.proj:last-child{{border-bottom:none}}.proj-grid{{display:grid;grid-template-columns:28px 1fr;align-items:start}}
.proj-num{{font-size:15px;padding-top:3px}}.proj-body{{min-width:0}}
.proj-head{{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:9px}}
.proj-id{{display:flex;align-items:center;gap:8px;min-width:0;flex:1}}
.proj-name{{font-size:19px;line-height:1.15;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.proj-sep{{width:1.5px;height:14px;background:#555}}.proj-track{{font-size:13.5px;color:#555;white-space:nowrap}}
.st{{min-width:62px;padding:0 6px;text-align:center;font-size:13px;line-height:22px;border:1.5px solid #000}}.st.blocked{{border-width:2.5px}}
.steps{{display:flex;flex-direction:column;gap:8px}}.step{{display:grid;grid-template-columns:20px 1fr;align-items:center}}
.step-txt{{font-size:15.5px;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.step.done .step-txt,.step.next .step-txt{{color:#555}}.p0-tag{{display:inline-block;background:#000;color:#FFF;font-size:10.5px;line-height:14px;padding:0 3px;margin-right:4px}}
.act-empty,.empty-state{{color:#555;font-size:15px}}
</style></head><body><div class="canvas">
<div class="masthead"><div class="mh-title">{_esc(header_title)}</div><div class="mh-right"><span class="mh-date">{_esc(date_str)}</span><span class="mh-day">{_esc(day_str)}</span></div></div>
<div class="workspace"><div class="left"><div class="act-zone"><div class="act-eyebrow">{"本人待办" if is_zh else "Human Actions"}</div><div class="act-list">{act_rows}</div></div>{dl_html}</div><div class="right">{''.join(proj_blocks)}</div></div>
</div></body></html>"""


def encode_2bit_grayscale_png(im_l: Any) -> bytes:
    """Encode an 800x480 Pillow 'L' image into native 2-bit grayscale PNG (color_type=0, bit_depth=2)."""
    from PIL import Image

    im = im_l.convert("L")
    if im.size != (800, 480):
        im = im.resize((800, 480), Image.Resampling.LANCZOS)
    w, h = im.size
    raw = im.tobytes()
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        off = y * w
        for x in range(0, w, 4):
            b = 0
            for k in range(4):
                v = raw[off + x + k]
                lvl = 0 if v < 68 else (1 if v < 150 else (2 if v < 218 else 3))
                b = (b << 2) | lvl
            rows.append(b)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 2, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + _chunk(b"IEND", b"")


def _find_chromium_binary() -> str | None:
    env_bin = os.environ.get("E1001_CHROME_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("msedge"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return str(c)
    return None


def _screenshot_with_chromium(chrome_bin: str, html_path: str, raw_png: str) -> bool:
    cmd = [
        chrome_bin,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-extensions",
        "--force-device-scale-factor=1",
        "--window-size=800,480",
        "--hide-scrollbars",
        f"--screenshot={raw_png}",
        Path(html_path).resolve().as_uri(),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        return res.returncode == 0 and Path(raw_png).is_file() and Path(raw_png).stat().st_size > 100
    except Exception:
        return False


def render_html_to_2bit_png(html_doc: str) -> bytes:
    with tempfile.NamedTemporaryFile("w", suffix=".html", encoding="utf-8", delete=False) as tf:
        tf.write(html_doc)
        html_path = tf.name
    raw_png = html_path + ".png"
    try:
        chrome_bin = _find_chromium_binary()
        rendered = bool(chrome_bin and _screenshot_with_chromium(chrome_bin, html_path, raw_png))
        if not rendered:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise RuntimeError(
                    "No system Chrome/Chromium binary found and Playwright is not installed. "
                    "Install Chrome/Chromium (or set E1001_CHROME_BIN), or install `agentbus[eink-playwright]`."
                ) from exc
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-gpu"])
                page = browser.new_page(viewport={"width": 800, "height": 480}, device_scale_factor=1)
                page.goto(Path(html_path).resolve().as_uri(), wait_until="load", timeout=10000)
                page.screenshot(path=raw_png, full_page=False)
                browser.close()
        from PIL import Image

        return encode_2bit_grayscale_png(Image.open(raw_png))
    finally:
        for pth in (html_path, raw_png):
            try:
                os.unlink(pth)
            except OSError:
                pass


def render_board_to_cache(
    base_dir: Path | str | None = None,
    *,
    locale: str | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    base = Path(base_dir) if base_dir is not None else DEFAULT_BASE_DIR
    store = BoardStore(base_dir=base, read_only=True)
    board = store.read_board(scope="work")
    loc = locale or os.environ.get("AGENTBUS_LOCALE", "en")
    now = datetime.now(timezone.utc)
    png_bytes = render_html_to_2bit_png(build_e1001_html(board, now_dt=now, locale=loc))
    digest = hashlib.sha256(png_bytes).hexdigest()[:12]

    if output_path is not None:
        out_file = Path(output_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_file.with_suffix(f".{os.getpid()}.tmp")
        tmp_out.write_bytes(png_bytes)
        os.replace(tmp_out, out_file)
        return {
            "hash": digest,
            "bytes": len(png_bytes),
            "output": str(out_file),
            "rendered_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "date_utc": now.strftime("%Y-%m-%d"),
            "data_fingerprint": store.data_fingerprint(),
        }

    state_dir = base / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp_png = state_dir / f"screen.{os.getpid()}.png.tmp"
    tmp_png.write_bytes(png_bytes)
    os.replace(tmp_png, state_dir / "screen.png")

    meta = {
        "hash": digest,
        "bytes": len(png_bytes),
        "rendered_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date_utc": now.strftime("%Y-%m-%d"),
        "data_fingerprint": store.data_fingerprint(),
    }
    tmp_meta = state_dir / f"screen_meta.{os.getpid()}.json.tmp"
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_meta, state_dir / "screen_meta.json")
    return meta


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="render-e1001")
    p.add_argument("--base-dir", default=None, help="AgentBus data directory (default: $AGENTBUS_DIR or ~/.agentbus)")
    p.add_argument("--locale", default=None, choices=["en", "zh"], help="Display language")
    p.add_argument("--output", default=None, help="Optional explicit output PNG path")
    args = p.parse_args(argv)
    print(json.dumps(render_board_to_cache(args.base_dir, locale=args.locale, output_path=args.output), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
