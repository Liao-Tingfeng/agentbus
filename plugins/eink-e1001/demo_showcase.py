#!/usr/bin/env python3
"""100% synthetic everyday work + personal life showcase for AgentBus + Seeed Studio reTerminal E1001.

Runs strictly inside an isolated demo directory (default: <tempdir>/agentbus-e1001-demo),
refusing to touch ~/.agentbus unless --allow-default-dir is explicitly passed.

Scenes:
  --scene 1 : Seed realistic everyday work projects (launches, meetings, expense/review forms,
              version release) + everyday personal life items (utility/phone bills, groceries,
              parcel pickup, dinner plans — visible in Web Observer, blocked from office E1001).
  --scene 2 : Multi-agent progression + live demonstration of the code-enforced anti-preemption
              and L2 self-approval blocks, followed by independent reviewer sign-off & DAG unlock.
  --scene 3 : Human approves decision & clears work inbox, automatically unlocking downstream step.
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
    d_tomorrow = (today + timedelta(days=1)).isoformat()
    d_2d = (today + timedelta(days=2)).isoformat()
    d_3d = (today + timedelta(days=3)).isoformat()
    d_4d = (today + timedelta(days=4)).isoformat()
    d_5d = (today + timedelta(days=5)).isoformat()
    d_9d = (today + timedelta(days=9)).isoformat()

    store.set_config("e1001_title", "工作总览" if is_zh else "Work Overview")

    # Right column holds ONLY real multi-step projects; standalone chores live in human inbox with due_date!
    if is_zh:
        projects = [
            ("p_launch", "新年促销上线", "项目推进", "work", 10, "跨部门活动联调、主视觉拍板与灰度上线排期"),
            ("p_app24", "App 2.4 发布", "研发协作", "work", 20, "核心登录压测复核、灰度包验收与线上缺陷收敛"),
            ("p_dash", "客户看板改版", "数据产品", "work", 30, "梳理新版转化漏斗与留存核心口径"),
            ("p_bills", "家里账单与缴费", "生活杂务", "personal", 50, "AI 已帮你核对账单周期与缴费入口，到期前自动提醒确认"),
            ("p_weekend", "周末聚餐与出行", "生活安排", "personal", 60, "AI 已提前查好天气、备选餐厅与洗牙档期，等你拍板"),
        ]
    else:
        projects = [
            ("p_launch", "Spring Promo Launch", "Campaign", "work", 10, "Cross-team promo launch, key visual sign-off, and rollout prep"),
            ("p_app24", "App 2.4 Release", "Engineering", "work", 20, "Auth load-test audit, beta build rollout, and UI bug fixes"),
            ("p_dash", "Analytics Refresh", "Data UI", "work", 30, "Redefine core conversion funnel and retention metrics"),
            ("p_bills", "Bills & Renewals", "Home Admin", "personal", 50, "AI tracks billing cycles and renewal links, nudging you before due dates"),
            ("p_weekend", "Weekend & Errands", "Life Plans", "personal", 60, "AI checked forecast, shortlisted dinner spots, and looked up clinic slots"),
        ]

    for pid, name, track, scope, prio, goal in projects:
        store.upsert_project(
            id=pid,
            name=name,
            track=track,
            scope=scope,
            status="active" if pid != "p_dash" else "planned",
            priority=prio,
            goal=goal,
            actor="agent:hq",
        )

    if is_zh:
        # 1. Work: Launch project (waiting_human + meeting + dep-locked + done)
        store.upsert_step(
            id="s_launch_kv",
            project_id="p_launch",
            state="waiting_human",
            priority="p0",
            review_tier="l0",
            owner="human",
            text="确认活动主视觉终稿",
            human_action="确认活动主视觉终稿",
            due_date=d_2d,
            spec="设计已出两版头图：方案 A 偏克制暖白质感、方案 B 节日氛围更浓。拍板后立刻锁版提审灰度发布单。",
            actor="agent:design",
        )
        store.upsert_step(
            id="s_launch_meet",
            project_id="p_launch",
            state="active",
            priority="p1",
            review_tier="l0",
            owner="agent:pm",
            due_date=d_3d,
            text="15:00 跨部门上线评审会",
            spec="对齐运营、前端、客服三方值班表与回滚预案，会议纪要同步项目群。",
            actor="agent:pm",
        )
        store.upsert_step(
            id="s_launch_rollout",
            project_id="p_launch",
            state="planned",
            priority="p1",
            review_tier="l1",
            owner="agent:pm",
            depends_on=["s_launch_kv"],
            due_date=d_5d,
            text="提交灰度发布审批单",
            spec="需先完成活动主视觉终稿确认，附压测链接与回滚开关清单后提交 OA 审批。",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_launch_api",
            project_id="p_launch",
            state="done",
            priority="p1",
            owner="agent:backend",
            text="联调优惠券发放接口",
            artifact_ref="pr:#412",
            spec="已完成边界库存并发压测与幂等校验，全量集成测试通过。",
            actor="agent:backend",
        )

        # 2. Work: App 2.4 release (L2 review + dep-locked + done)
        store.upsert_step(
            id="s_app_audit",
            project_id="p_app24",
            state="needs_review",
            priority="p1",
            review_tier="l2",
            owner="agent:backend",
            text="登录模块安全压测复核",
            spec="已完成 Token 续签与防重放压测，因涉及鉴权核心边界设为 L2 独立复核。",
            actor="agent:backend",
        )
        store.upsert_step(
            id="s_app_beta",
            project_id="p_app24",
            state="planned",
            priority="p1",
            review_tier="l0",
            owner="agent:mobile",
            depends_on=["s_app_audit"],
            due_date=d_9d,
            text="打灰度包发测试群验收",
            spec="待安全压测 L2 复核通过后，自动打包 iOS/Android 灰度版并通知 QA 回归。",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_app_fix",
            project_id="p_app24",
            state="done",
            priority="p1",
            owner="agent:mobile",
            text="修复首页加载偶发闪烁",
            artifact_ref="commit:demo-ui-fix",
            spec="排查骨架屏切换时序抖动，已在冷启动 20 次回归中稳定归零。",
            actor="agent:mobile",
        )

        # 3. Work: Planned dashboard project
        store.upsert_step(
            id="s_dash_funnel",
            project_id="p_dash",
            state="planned",
            priority="p2",
            review_tier="l0",
            owner="agent:data",
            due_date=d_9d,
            text="梳理核心转化漏斗口径",
            spec="对齐产品与数仓团队的新客转化及 7 日留存统计维度。",
            actor="agent:hq",
        )

        # 4. Personal: Bills & home admin (NEVER shown on office E1001!)
        store.upsert_step(
            id="s_bill_tel",
            project_id="p_bills",
            state="waiting_human",
            priority="p0",
            review_tier="l0",
            owner="human",
            text="确认给家里续费宽带并充手机话费",
            human_action="交家里宽带和手机话费",
            due_date=d_tomorrow,
            spec="【你发消息给 AI 后自动记录】AI 已核对宽带包年套餐（本月到期、续费 799 元/年）并查到爸妈手机余额不足 30 元，等你确认后支付。",
            actor="agent:life",
        )
        store.upsert_step(
            id="s_bill_park",
            project_id="p_bills",
            state="planned",
            priority="p1",
            review_tier="l0",
            owner="agent:life",
            due_date=d_5d,
            text="物业群填车位续费登记表",
            spec="【AI 已填好草稿】已整理好车牌号与上季度缴费单号，付款完成后直接发给楼栋管家。",
            actor="agent:life",
        )
        store.upsert_step(
            id="s_bill_water",
            project_id="p_bills",
            state="done",
            priority="p1",
            owner="agent:life",
            text="核对本月水电燃气自动扣款账单无异常",
            spec="AI 自动拉取本月家庭水电燃气账单，均在正常波动范围内且已自动扣款成功。",
            actor="agent:life",
        )

        # 5. Personal: Weekend dinner & errands (AI preps options -> you pick!)
        store.upsert_step(
            id="s_wk_dinner",
            project_id="p_weekend",
            state="waiting_human",
            priority="p1",
            review_tier="l0",
            owner="human",
            text="从 AI 选的 3 家店定周六聚餐",
            human_action="定周六同学聚餐餐厅",
            due_date=d_2d,
            spec="【AI 已自动筛选】按地铁便利与 6 人包间条件挑出 3 家高分餐厅（人均 150-220），含评分与订座电话，拍板后 AI 自动发群通知。",
            actor="agent:life",
        )
        store.upsert_step(
            id="s_wk_dentist",
            project_id="p_weekend",
            state="planned",
            priority="p2",
            review_tier="l0",
            owner="agent:life",
            depends_on=["s_wk_dinner"],
            due_date=d_9d,
            text="错开聚餐时间预约周末上午口腔洗牙",
            spec="等周六聚餐时间敲定后，AI 自动避开冲突时段帮你约周六/周日上午 10:00 档期。",
            actor="agent:life",
        )

        # Standalone ad-hoc work human todos (project_id=None -> NEVER clutter right projects column, appear in actions + schedule!)
        store.post_inbox(
            to_agent="human",
            from_agent="agent:assistant",
            project_id=None,
            scope="work",
            kind="action",
            priority="p0",
            due_date=d_tomorrow,
            text="提交12月差旅报销单",
            idempotency_key="demo:inbox:travel_exp",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:assistant",
            project_id=None,
            scope="work",
            kind="action",
            priority="normal",
            due_date=d_4d,
            text="填完Q4绩效自评表",
            idempotency_key="demo:inbox:q4_self_review",
        )
        # Project-linked work inbox
        store.post_inbox(
            to_agent="human",
            from_agent="agent:ops",
            project_id="p_app24",
            scope="work",
            kind="action",
            priority="normal",
            text="给新入职同学批仓库权限",
            idempotency_key="demo:inbox:repo_perm",
        )
        # Standalone ad-hoc personal human todos (NEVER shown on E1001!)
        store.post_inbox(
            to_agent="human",
            from_agent="agent:life",
            project_id=None,
            scope="personal",
            kind="action",
            priority="p0",
            due_date=d_tomorrow,
            text="下班去丰巢取羽绒服快递",
            idempotency_key="demo:inbox:parcel_locker",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:life",
            project_id=None,
            scope="personal",
            kind="action",
            priority="normal",
            due_date=d_2d,
            text="确认猫粮和折叠伞购物车并下单",
            idempotency_key="demo:inbox:cart_checkout",
        )
    else:
        store.upsert_step(
            id="s_launch_kv",
            project_id="p_launch",
            state="waiting_human",
            priority="p0",
            review_tier="l0",
            owner="human",
            text="Approve promo key visual",
            human_action="Approve key visual",
            due_date=d_2d,
            spec="Design delivered Option A (warm editorial) vs Option B (bold festive). Sign-off unlocks rollout form.",
            actor="agent:design",
        )
        store.upsert_step(
            id="s_launch_meet",
            project_id="p_launch",
            state="active",
            priority="p1",
            review_tier="l0",
            owner="agent:pm",
            due_date=d_3d,
            text="15:00 launch review meeting",
            spec="Align engineering, ops, and support on on-call roster and rollback checklist.",
            actor="agent:pm",
        )
        store.upsert_step(
            id="s_launch_rollout",
            project_id="p_launch",
            state="planned",
            priority="p1",
            review_tier="l1",
            owner="agent:pm",
            depends_on=["s_launch_kv"],
            due_date=d_5d,
            text="Submit staged rollout form",
            spec="Requires final key visual approval and load-test link before filing rollout request.",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_launch_api",
            project_id="p_launch",
            state="done",
            priority="p1",
            owner="agent:backend",
            text="Verify coupon API integration",
            artifact_ref="pr:#412",
            spec="Idempotency and peak load tests passed across staging.",
            actor="agent:backend",
        )
        store.upsert_step(
            id="s_app_audit",
            project_id="p_app24",
            state="needs_review",
            priority="p1",
            review_tier="l2",
            owner="agent:backend",
            text="Audit auth load-test report",
            spec="Token refresh & replay protection verified; gated by independent L2 security review.",
            actor="agent:backend",
        )
        store.upsert_step(
            id="s_app_beta",
            project_id="p_app24",
            state="planned",
            priority="p1",
            review_tier="l0",
            owner="agent:mobile",
            depends_on=["s_app_audit"],
            due_date=d_9d,
            text="Ship beta build to QA group",
            spec="Unlocks after L2 auth audit sign-off.",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_app_fix",
            project_id="p_app24",
            state="done",
            priority="p1",
            owner="agent:mobile",
            text="Fix home screen cold-start flicker",
            artifact_ref="commit:demo-ui-fix",
            spec="Verified 20/20 clean cold boots without layout flash.",
            actor="agent:mobile",
        )
        store.upsert_step(
            id="s_dash_funnel",
            project_id="p_dash",
            state="planned",
            priority="p2",
            review_tier="l0",
            owner="agent:data",
            due_date=d_9d,
            text="Define conversion funnel metrics",
            spec="Align product and analytics definitions for activation and D7 retention.",
            actor="agent:hq",
        )
        store.upsert_step(
            id="s_bill_tel",
            project_id="p_bills",
            state="waiting_human",
            priority="p0",
            review_tier="l0",
            owner="human",
            text="Confirm home broadband & phone top-up",
            human_action="Pay broadband & phone",
            due_date=d_tomorrow,
            spec="AI checked renewal rate and parents' mobile balance (<30 CNY); ready for your confirmation.",
            actor="agent:life",
        )
        store.upsert_step(
            id="s_bill_park",
            project_id="p_bills",
            state="planned",
            priority="p1",
            review_tier="l0",
            owner="agent:life",
            due_date=d_5d,
            text="Submit parking renewal form (draft pre-filled)",
            spec="AI filled plate number and prior receipt reference; ready to send after payment.",
            actor="agent:life",
        )
        store.upsert_step(
            id="s_bill_water",
            project_id="p_bills",
            state="done",
            priority="p1",
            owner="agent:life",
            text="Verified monthly utilities autopay bills",
            spec="Water, electricity, and gas bills within normal range; autopay succeeded.",
            actor="agent:life",
        )
        store.upsert_step(
            id="s_wk_dinner",
            project_id="p_weekend",
            state="waiting_human",
            priority="p1",
            review_tier="l0",
            owner="human",
            text="Pick Saturday dinner spot from AI shortlist",
            human_action="Pick Saturday restaurant",
            due_date=d_2d,
            spec="AI shortlisted 3 top-rated spots near subway with 6-seat rooms; pick one to notify the group.",
            actor="agent:life",
        )
        store.upsert_step(
            id="s_wk_dentist",
            project_id="p_weekend",
            state="planned",
            priority="p2",
            review_tier="l0",
            owner="agent:life",
            depends_on=["s_wk_dinner"],
            due_date=d_9d,
            text="Book weekend dental cleaning around dinner",
            spec="Once Saturday dinner time is locked, AI will book a non-conflicting morning slot.",
            actor="agent:life",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:assistant",
            project_id=None,
            scope="work",
            kind="action",
            priority="p0",
            due_date=d_tomorrow,
            text="Submit Dec travel expenses",
            idempotency_key="demo:inbox:travel_exp",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:assistant",
            project_id=None,
            scope="work",
            kind="action",
            priority="normal",
            due_date=d_4d,
            text="Complete Q4 self-review",
            idempotency_key="demo:inbox:q4_self_review",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:ops",
            project_id="p_app24",
            scope="work",
            kind="action",
            priority="normal",
            text="Approve repo access for hire",
            idempotency_key="demo:inbox:repo_perm",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:life",
            project_id=None,
            scope="personal",
            kind="action",
            priority="p0",
            due_date=d_tomorrow,
            text="Pick up coat from parcel locker",
            idempotency_key="demo:inbox:parcel_locker",
        )
        store.post_inbox(
            to_agent="human",
            from_agent="agent:life",
            project_id=None,
            scope="personal",
            kind="action",
            priority="normal",
            due_date=d_2d,
            text="Review AI cart for cat food & umbrella",
            idempotency_key="demo:inbox:cart_checkout",
        )

    return {"scene": 1, "summary": "Seeded 3 real work projects + 2 personal themes + standalone dated ad-hoc todos"}


def _apply_scene_2(store: BoardStore) -> dict[str, Any]:
    # 1. Anti-preemption guard: trying to start s_launch_rollout before s_launch_kv is approved
    preemption_blocked = ""
    try:
        store.upsert_step(id="s_launch_rollout", project_id="p_launch", state="active", actor="agent:pm")
    except ValueError as exc:
        preemption_blocked = str(exc)

    # 2. L2 self-approval guard: agent:backend tries to approve its own L2 security audit
    self_approval_blocked = ""
    try:
        store.upsert_step(id="s_app_audit", project_id="p_app24", state="done", actor="agent:backend")
    except ValueError as exc:
        self_approval_blocked = str(exc)

    # 3. Independent L2 reviewer signs off s_app_audit -> unlocks s_app_beta
    store.upsert_step(
        id="s_app_audit",
        project_id="p_app24",
        state="done",
        artifact_ref="audit:l2-pass",
        actor="agent:security",
    )
    store.upsert_step(id="s_app_beta", project_id="p_app24", state="active", actor="agent:mobile")

    return {
        "scene": 2,
        "preemption_guard_triggered": preemption_blocked,
        "self_approval_guard_triggered": self_approval_blocked,
        "actions": [
            "agent:security approved s_app_audit (L2) -> unlocked s_app_beta (active)",
        ],
    }


def _apply_scene_3(store: BoardStore) -> dict[str, Any]:
    # 1. Human approves key visual + clears all work human inbox (including standalone ad-hoc todos)
    store.upsert_step(
        id="s_launch_kv",
        project_id="p_launch",
        state="done",
        artifact_ref="decision:option-a",
        actor="human",
    )
    board = store.read_board(scope="work", for_agent="human")
    resolved_inbox = []
    for item in board.get("inbox", []):
        if item.get("to_agent") == "human":
            store.resolve_inbox(id=item["id"], status="done", note="Approved in demo scene 3", actor="human")
            resolved_inbox.append(item["id"])

    # 2. Downstream rollout submission automatically ready -> starts active
    store.upsert_step(id="s_launch_rollout", project_id="p_launch", state="active", actor="agent:pm")

    return {
        "scene": 3,
        "resolved_inbox": resolved_inbox,
        "actions": [
            "human approved s_launch_kv -> unlocked s_launch_rollout (active)",
            "work human inbox (incl. standalone ad-hoc todos) cleared",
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
        elif store.read_board(step_id="s_app_audit")["step"]["state"] != "done":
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
