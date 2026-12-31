#!/usr/bin/env python3
"""100% synthetic fake-data interactive showcase for AgentBus + Seeed Studio reTerminal E1001.

Runs strictly inside an isolated demo directory (default: <tempdir>/agentbus-e1001-demo),
refusing to touch ~/.agentbus unless --allow-default-dir is explicitly passed.

Scenes:
  --scene 1 : Seed 4 fictional work projects (waiting_human / active / needs_review / planned)
              + 1 fictional personal project (proves E1001 hardware privacy lock).
  --scene 2 : Multi-agent progression + live demonstration of the code-enforced L2
              self-approval block, followed by independent reviewer sign-off & DAG unlock.
  --scene 3 : Human approval clears waiting_human + inbox, automatically unlocking downstream
              hardware step into active state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# Allow running directly as a standalone script inside plugins/eink-e1001/
_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parent.parent
for _p in (str(_REPO_ROOT), str(_THIS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agentbus.store import BoardStore, DEFAULT_BASE_DIR  # noqa: E402
from render_e1001 import render_board_to_cache  # noqa: E402


DEFAULT_DEMO_DIR = Path(tempfile.gettempdir()) / "agentbus-e1001-demo"


def _seed_scene_1(store: BoardStore, *, locale: str) -> dict[str, Any]:
    is_zh = locale.lower().startswith("zh")
    today = date.today()
    d_soon = (today + timedelta(days=4)).isoformat()
    d_mid = (today + timedelta(days=10)).isoformat()
    d_later = (today + timedelta(days=16)).isoformat()

    store.set_config("e1001_title", "AgentBus 指挥屏" if is_zh else "AgentBus Desk")

    if is_zh:
        projects = [
            ("p_lamp", "智能语音台灯", "硬件研发", "work", 10, "基于 ESP32-S3 的离线语音控制桌面台灯原型（演示数据）"),
            ("p_wx", "气象站低功耗固件", "嵌入式", "work", 20, "太阳能温湿度节点深度休眠与 OTA 升级（演示数据）"),
            ("p_note", "开源笔记同步器", "效率工具", "work", 30, "端到端加密本地优先 Markdown 同步工具（演示数据）"),
            ("p_energy", "家庭能源看板", "IoT 看板", "work", 40, "接入智能插座功耗数据并生成每日曲线（演示数据）"),
            ("p_reading", "个人阅读清单", "个人成长", "personal", 50, "隐私域示例：仅在浏览器观测页可见，绝不上墨水屏"),
        ]
    else:
        projects = [
            ("p_lamp", "Voice Desk Lamp", "Hardware", "work", 10, "Offline voice-controlled ESP32-S3 desk lamp prototype (synthetic demo)"),
            ("p_wx", "Weather Station FW", "Embedded", "work", 20, "Low-power deep sleep & OTA firmware for solar sensor node (synthetic demo)"),
            ("p_note", "Local Note Sync", "Tools", "work", 30, "End-to-end encrypted local-first Markdown sync utility (synthetic demo)"),
            ("p_energy", "Home Energy Board", "IoT UI", "work", 40, "Smart-plug watt telemetry and daily dashboard (synthetic demo)"),
            ("p_reading", "Personal Reading List", "Personal", "personal", 50, "Personal-scope demo item: visible in Web Observer, blocked from E1001"),
        ]

    for pid, name, track, scope, prio, goal in projects:
        store.upsert_project(
            id=pid,
            name=name,
            track=track,
            scope=scope,
            status="active" if pid != "p_energy" else "planned",
            priority=prio,
            goal=goal,
            actor="agent:hq",
        )

    if is_zh:
        store.upsert_step(
            id="s_lamp_mic",
            project_id="p_lamp",
            state="waiting_human",
            priority="p0",
            review_tier="l0",
            owner="human",
            text="确认麦克风阵列选型",
            human_action="确认麦克风阵列选型",
            due_date=d_soon,
            spec="备选方案 A（双麦 MEMS，成本低）与方案 B（四麦环形，远场拾音更佳），需负责人拍板后启动 PCB 打样。",
            actor="agent:hardware",
        )
        store.upsert_step(
            id="s_lamp_pcb",
            project_id="p_lamp",
            state="planned",
            priority="p1",
            review_tier="l1",
            owner="agent:hardware",
            depends_on=["s_lamp_mic"],
            text="完成主控板打样与测试",
            spec="依赖 s_lamp_mic 拍板结果；输出原理图、BOM 与实测功耗报告。",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_wx_sleep",
            project_id="p_wx",
            state="active",
            priority="p0",
            review_tier="l1",
            owner="agent:firmware",
            text="优化深度休眠与采样功耗",
            spec="目标：深度休眠电流 < 25uA，单次温湿度采集+上报耗时 < 1.8s。",
            actor="agent:firmware",
        )
        store.upsert_step(
            id="s_wx_ota",
            project_id="p_wx",
            state="planned",
            priority="p1",
            review_tier="l1",
            owner="agent:firmware",
            depends_on=["s_wx_sleep"],
            due_date=d_mid,
            text="验证 OTA 差分升级流程",
            spec="在双分区闪存上验证断电回滚与 SHA-256 签名校验。",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_note_enc",
            project_id="p_note",
            state="needs_review",
            priority="p1",
            review_tier="l2",
            owner="agent:backend",
            text="端到端加密模块红队审验",
            spec="已实现 XChaCha20-Poly1305 密钥派生与分块校验，因涉及安全边界设定为 L2 独立红队审验。",
            actor="agent:backend",
        )
        store.upsert_step(
            id="s_note_cli",
            project_id="p_note",
            state="planned",
            priority="p1",
            review_tier="l0",
            owner="agent:backend",
            depends_on=["s_note_enc"],
            text="发布跨平台 CLI 安装包",
            spec="加密模块 L2 审验通过后解锁打包发布。",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_energy_api",
            project_id="p_energy",
            state="planned",
            priority="p2",
            review_tier="l0",
            owner="agent:iot",
            due_date=d_later,
            text="接入智能插座功耗接口",
            spec="支持 MQTT 本地订阅，每分钟归档一次瞬时功率。",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_read_01",
            project_id="p_reading",
            state="active",
            priority="p1",
            review_tier="l0",
            owner="human",
            text="周末读完《数据密集型应用系统设计》第 5 章（仅网页可见，绝不上墨水屏）",
            actor="human",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:iot",
            project_id="p_energy",
            scope="work",
            kind="handoff",
            priority="normal",
            text="核对开源硬件接线图",
            idempotency_key="demo:inbox:wiring",
        )
    else:
        store.upsert_step(
            id="s_lamp_mic",
            project_id="p_lamp",
            state="waiting_human",
            priority="p0",
            review_tier="l0",
            owner="human",
            text="Pick mic array module",
            human_action="Pick mic array",
            due_date=d_soon,
            spec="Compare dual-MEMS vs 4-mic ring array before PCB fabrication.",
            actor="agent:hardware",
        )
        store.upsert_step(
            id="s_lamp_pcb",
            project_id="p_lamp",
            state="planned",
            priority="p1",
            review_tier="l1",
            owner="agent:hardware",
            depends_on=["s_lamp_mic"],
            text="Fab & test main PCB",
            spec="Unlocks after s_lamp_mic decision.",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_wx_sleep",
            project_id="p_wx",
            state="active",
            priority="p0",
            review_tier="l1",
            owner="agent:firmware",
            text="Tune deep-sleep current",
            spec="Target < 25uA sleep draw and < 1.8s wake-measure-publish cycle.",
            actor="agent:firmware",
        )
        store.upsert_step(
            id="s_wx_ota",
            project_id="p_wx",
            state="planned",
            priority="p1",
            review_tier="l1",
            owner="agent:firmware",
            depends_on=["s_wx_sleep"],
            due_date=d_mid,
            text="Verify OTA rollback flow",
            spec="Validate dual-slot rollback and SHA-256 signature verification.",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_note_enc",
            project_id="p_note",
            state="needs_review",
            priority="p1",
            review_tier="l2",
            owner="agent:backend",
            text="L2 audit crypto module",
            spec="XChaCha20-Poly1305 key derivation ready for independent L2 audit.",
            actor="agent:backend",
        )
        store.upsert_step(
            id="s_note_cli",
            project_id="p_note",
            state="planned",
            priority="p1",
            review_tier="l0",
            owner="agent:backend",
            depends_on=["s_note_enc"],
            text="Package cross-OS CLI",
            spec="Unlocks once L2 crypto audit passes.",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_energy_api",
            project_id="p_energy",
            state="planned",
            priority="p2",
            review_tier="l0",
            owner="agent:iot",
            due_date=d_later,
            text="Connect smart-plug MQTT",
            spec="Subscribe to local MQTT power topics.",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_read_01",
            project_id="p_reading",
            state="active",
            priority="p1",
            review_tier="l0",
            owner="human",
            text="Read Chapter 5 of DDIA (Web Observer only, blocked from E1001)",
            actor="human",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:iot",
            project_id="p_energy",
            scope="work",
            kind="handoff",
            priority="normal",
            text="Check wiring diagram",
            idempotency_key="demo:inbox:wiring",
        )

    return {"scene": 1, "summary": "Seeded 4 fictional work projects + 1 personal privacy-lock project"}


def _apply_scene_2(store: BoardStore) -> dict[str, Any]:
    # 1. Demonstrate anti-preemption guard: trying to start s_lamp_pcb while s_lamp_mic is unfinished
    preemption_blocked = ""
    try:
        store.upsert_step(id="s_lamp_pcb", project_id="p_lamp", state="active", actor="agent:hardware")
    except ValueError as exc:
        preemption_blocked = str(exc)

    # 2. Demonstrate L2 self-approval guard: agent:backend tries to approve its own L2 step
    self_approval_blocked = ""
    try:
        store.upsert_step(id="s_note_enc", project_id="p_note", state="done", actor="agent:backend")
    except ValueError as exc:
        self_approval_blocked = str(exc)

    # 3. Independent L2 reviewer approves s_note_enc -> unlocks s_note_cli
    store.upsert_step(
        id="s_note_enc",
        project_id="p_note",
        state="done",
        artifact_ref="commit:demo-l2-pass",
        actor="agent:redteam",
    )
    store.upsert_step(id="s_note_cli", project_id="p_note", state="active", actor="agent:backend")

    # 4. Firmware agent completes sleep tuning and submits for L1 diff review
    store.upsert_step(
        id="s_wx_sleep",
        project_id="p_wx",
        state="needs_review",
        artifact_ref="sleep_draw=19.4uA",
        actor="agent:firmware",
    )
    return {
        "scene": 2,
        "preemption_guard_triggered": preemption_blocked,
        "self_approval_guard_triggered": self_approval_blocked,
        "actions": [
            "agent:redteam approved s_note_enc (L2) -> unlocked s_note_cli (active)",
            "agent:firmware submitted s_wx_sleep for L1 review",
        ],
    }


def _apply_scene_3(store: BoardStore) -> dict[str, Any]:
    # 1. Human makes the mic-array decision and clears the open human inbox
    store.upsert_step(
        id="s_lamp_mic",
        project_id="p_lamp",
        state="done",
        artifact_ref="decision:dual-mems",
        actor="human",
    )
    board = store.read_board(scope="work", for_agent="human")
    resolved_inbox = []
    for item in board.get("inbox", []):
        if item.get("to_agent") == "human":
            store.resolve_inbox(id=item["id"], status="done", note="Approved in demo scene 3", actor="human")
            resolved_inbox.append(item["id"])

    # 2. Downstream hardware step automatically ready -> starts active
    store.upsert_step(id="s_lamp_pcb", project_id="p_lamp", state="active", actor="agent:hardware")

    # 3. Independent QA agent approves L1 firmware review -> unlocks OTA step
    store.upsert_step(
        id="s_wx_sleep",
        project_id="p_wx",
        state="done",
        artifact_ref="qa:pass-24h-soak",
        actor="agent:qa",
    )
    store.upsert_step(id="s_wx_ota", project_id="p_wx", state="active", actor="agent:firmware")

    return {
        "scene": 3,
        "resolved_inbox": resolved_inbox,
        "actions": [
            "human approved s_lamp_mic -> unlocked s_lamp_pcb (active)",
            "agent:qa approved s_wx_sleep (L1) -> unlocked s_wx_ota (active)",
            "human inbox cleared",
        ],
    }


def run_scene(
    base_dir: Path,
    *,
    scene: int,
    locale: str = "zh",
    reset: bool = False,
    render: bool = True,
    output_path: Path | None = None,
    push_usb: bool = False,
    usb_port: str | None = None,
    clear_first: bool = False,
    allow_default_dir: bool = False,
) -> dict[str, Any]:
    resolved_base = base_dir.expanduser().resolve()
    if resolved_base == DEFAULT_BASE_DIR.resolve() and not allow_default_dir:
        raise SystemExit(
            f"Refusing to run synthetic demo inside production default dir ({resolved_base}). "
            "Use an isolated --base-dir (default: /tmp/agentbus-e1001-demo) or pass --allow-default-dir."
        )

    if reset or scene == 1:
        if resolved_base.exists():
            shutil.rmtree(resolved_base)
    resolved_base.mkdir(parents=True, exist_ok=True)
    store = BoardStore(base_dir=resolved_base)

    # Ensure prerequisite scenes exist if jumping directly to scene 2 or 3
    if scene == 1:
        scene_res = _seed_scene_1(store, locale=locale)
    elif scene == 2:
        if not store.read_board(scope="work").get("projects"):
            _seed_scene_1(store, locale=locale)
        scene_res = _apply_scene_2(store)
    elif scene == 3:
        if not store.read_board(scope="work").get("projects"):
            _seed_scene_1(store, locale=locale)
            _apply_scene_2(store)
        elif store.read_board(step_id="s_note_enc")["step"]["state"] != "done":
            _apply_scene_2(store)
        scene_res = _apply_scene_3(store)
    else:
        raise ValueError(f"Unsupported scene: {scene}")

    result: dict[str, Any] = {
        "ok": True,
        "base_dir": str(resolved_base),
        "locale": locale,
        "synthetic_data_only": True,
        **scene_res,
    }

    if render:
        meta = render_board_to_cache(resolved_base, locale=locale, output_path=output_path)
        result["render"] = meta
        png_file = Path(output_path) if output_path is not None else (resolved_base / "state" / "screen.png")
        result["png_path"] = str(png_file)

        if push_usb:
            from usb_sync import find_e1001_port, open_serial, png_bytes_to_2bpp, send_frame

            port = find_e1001_port(usb_port)
            if not port:
                raise SystemExit("No E1001 USB serial device found (connect USB-C or pass --port)")
            png_bytes = png_file.read_bytes()
            h12 = hashlib.sha256(png_bytes).hexdigest()[:12]
            with open_serial(port) as ser:
                ack = send_frame(ser, png_bytes_to_2bpp(png_bytes), h12, clear_first=clear_first)
            result["usb_sync"] = {"port": port, "ack": ack, "hash": h12}

    return result


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="e1001-demo-showcase")
    p.add_argument("--base-dir", type=Path, default=DEFAULT_DEMO_DIR, help=f"Isolated demo dir (default: {DEFAULT_DEMO_DIR})")
    p.add_argument("--scene", type=int, default=1, choices=[1, 2, 3], help="Demo progression scene (1=initial, 2=guards+review, 3=human approval+unlock)")
    p.add_argument("--locale", default="zh", choices=["zh", "en"], help="Display language")
    p.add_argument("--reset", action="store_true", help="Reset demo directory before running")
    p.add_argument("--no-render", action="store_true", help="Skip PNG rendering (seed DB only)")
    p.add_argument("--output", type=Path, default=None, help="Optional explicit output PNG path")
    p.add_argument("--usb", action="store_true", help="Push rendered 4-gray frame directly to E1001 over USB-C")
    p.add_argument("--port", default=None, help="Optional explicit E1001 USB serial port")
    p.add_argument("--clear-first", action="store_true", help="Full white wipe before pushing E1001 frame")
    p.add_argument("--allow-default-dir", action="store_true", help="Allow targeting ~/.agentbus (not recommended)")
    args = p.parse_args(argv)

    res = run_scene(
        args.base_dir,
        scene=args.scene,
        locale=args.locale,
        reset=args.reset,
        render=not args.no_render,
        output_path=args.output,
        push_usb=args.usb,
        usb_port=args.port,
        clear_first=args.clear_first,
        allow_default_dir=args.allow_default_dir,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
