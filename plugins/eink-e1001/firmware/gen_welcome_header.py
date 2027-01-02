#!/usr/bin/env python3
"""Generate the embedded first-boot 4-gray welcome dashboard header (`welcome_screen.h`).

100% synthetic, zero-jargon welcome board rendered at 800x480 2bpp (96,000 bytes)
and compressed with simple byte-RLE `(count: 1..255, value: uint8_t)` pairs so it
fits in ~10-14 KB of ESP32-S3 Flash PROGMEM.

Only displayed on the very first boot after a fresh firmware flash (when NVS hash
is "none"); once drawn, NVS hash becomes "welcome", keeping all future USB
reconnects 100% Boot-Safe (zero flicker).
"""

from __future__ import annotations

import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_EINK_DIR = _THIS_DIR.parent
_REPO_ROOT = _EINK_DIR.parent.parent
for _p in (str(_REPO_ROOT), str(_EINK_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from render_e1001 import render_html_to_2bit_png  # noqa: E402
from usb_sync import FRAME_2BPP_BYTES, png_bytes_to_2bpp  # noqa: E402

WELCOME_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    width: 800px;
    height: 480px;
    background: #FFFFFF;
    color: #000000;
    font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
    padding: 20px 24px 18px 24px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }
  .hdr {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    border-bottom: 2px solid #000000;
    padding-bottom: 10px;
  }
  .hdr-title {
    font-size: 26px;
    font-weight: 800;
    letter-spacing: 0.5px;
  }
  .hdr-meta {
    font-size: 16px;
    font-weight: 700;
  }
  .body {
    flex: 1;
    display: grid;
    grid-template-columns: 306px 1fr;
    gap: 22px;
    padding: 12px 0 12px 0;
  }
  .left {
    border-right: 1.5px solid #000000;
    padding-right: 20px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }
  .sec-label {
    font-size: 14px;
    font-weight: 800;
    margin-bottom: 10px;
  }
  .todo-item {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 15px;
    font-weight: 700;
    margin-bottom: 10px;
    line-height: 1.3;
  }
  .tag-blk {
    background: #000000;
    color: #FFFFFF;
    font-size: 12px;
    font-weight: 800;
    padding: 2px 6px;
    border-radius: 2px;
    flex-shrink: 0;
  }
  .tag-box {
    border: 1.5px solid #000000;
    color: #000000;
    font-size: 12px;
    font-weight: 800;
    padding: 1px 5px;
    border-radius: 2px;
    flex-shrink: 0;
  }
  .guide-box {
    border-top: 1.5px solid #000000;
    padding-top: 12px;
  }
  .guide-big {
    font-size: 20px;
    font-weight: 800;
    margin-bottom: 6px;
  }
  .guide-line {
    font-size: 13px;
    font-weight: 600;
    color: #555555;
    line-height: 1.55;
  }
  .right {
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }
  .proj {
    border-bottom: 1px solid #AAAAAA;
    padding-bottom: 10px;
    margin-bottom: 8px;
  }
  .proj:last-child {
    border-bottom: none;
    margin-bottom: 0;
    padding-bottom: 0;
  }
  .proj-top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 7px;
  }
  .proj-name {
    font-size: 18px;
    font-weight: 800;
  }
  .proj-sub {
    font-size: 13px;
    font-weight: 600;
    color: #555555;
    margin-left: 6px;
  }
  .status-pill {
    border: 1.5px solid #000000;
    font-size: 12px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 2px;
  }
  .step {
    font-size: 14px;
    font-weight: 600;
    margin: 5px 0 0 12px;
    line-height: 1.4;
  }
  .step.done {
    color: #555555;
  }
  .foot {
    border-top: 1px solid #AAAAAA;
    padding-top: 8px;
    display: flex;
    justify-content: space-between;
    font-size: 12px;
    font-weight: 700;
    color: #555555;
  }
</style>
</head>
<body>
  <div class="hdr">
    <div class="hdr-title">工作总览（固件已就绪）</div>
    <div class="hdr-meta">AgentBus × E1001</div>
  </div>

  <div class="body">
    <div class="left">
      <div>
        <div class="sec-label">示例待办</div>
        <div class="todo-item"><span class="tag-blk">01</span><span>确认活动主视觉终稿</span></div>
        <div class="todo-item"><span class="tag-blk">临</span><span>提交差旅报销单</span></div>
        <div class="todo-item"><span class="tag-box">02</span><span>审批新成员仓库权限</span></div>
      </div>

      <div class="guide-box">
        <div class="sec-label">即刻开始</div>
        <div class="guide-big">浏览器插线直刷</div>
        <div class="guide-line">
          1. 保持 USB-C 连接电脑<br/>
          2. 打开网页端推图工具点击连接<br/>
          3. 填待办或拖图片，2 秒四灰上屏
        </div>
      </div>
    </div>

    <div class="right">
      <div class="proj">
        <div class="proj-top">
          <div><span class="proj-name">01 新年促销上线</span><span class="proj-sub">| 示例项目</span></div>
          <span class="status-pill">进行中</span>
        </div>
        <div class="step">▶ 确认活动主视觉终稿（等你拍板）</div>
        <div class="step done">✓ 完成优惠券接口联调测试</div>
      </div>

      <div class="proj">
        <div class="proj-top">
          <div><span class="proj-name">02 App 2.4 发布</span><span class="proj-sub">| 研发协作</span></div>
          <span class="status-pill">待复核</span>
        </div>
        <div class="step">◆ 登录模块安全压测复核</div>
        <div class="step done">✓ 修复首页冷启动偶发闪烁</div>
      </div>

      <div class="proj">
        <div class="proj-top">
          <div><span class="proj-name">03 桌面即刻可用</span><span class="proj-sub">| 免配 Wi-Fi</span></div>
          <span class="status-pill">已就绪</span>
        </div>
        <div class="step">→ 首次烧录自动展示本示例页，后续重插绝不闪屏</div>
      </div>
    </div>
  </div>

  <div class="foot">
    <span>开源仓库：github.com/Liao-Tingfeng/agentbus</span>
    <span>插拔不闪屏 / 四级灰阶直驱</span>
  </div>
</body>
</html>
"""


def encode_rle(raw: bytes) -> bytes:
    """Encode raw bytes into `(count: 1..255, value)` pairs."""
    if not raw:
        return b""
    out = bytearray()
    prev = raw[0]
    run = 1
    for b in raw[1:]:
        if b == prev and run < 255:
            run += 1
        else:
            out.append(run)
            out.append(prev)
            prev = b
            run = 1
    out.append(run)
    out.append(prev)
    return bytes(out)


def decode_rle(rle: bytes) -> bytes:
    if len(rle) % 2 != 0:
        raise ValueError("RLE byte stream must have even length")
    out = bytearray()
    for i in range(0, len(rle), 2):
        out.extend(bytes([rle[i + 1]]) * rle[i])
    return bytes(out)


def generate_welcome_header(
    header_path: Path = _THIS_DIR / "welcome_screen.h",
    preview_png_path: Path | None = None,
) -> dict[str, int]:
    png_bytes = render_html_to_2bit_png(WELCOME_HTML)
    if preview_png_path is not None:
        preview_png_path.parent.mkdir(parents=True, exist_ok=True)
        preview_png_path.write_bytes(png_bytes)
    frame_2bpp = png_bytes_to_2bpp(png_bytes)
    assert len(frame_2bpp) == FRAME_2BPP_BYTES
    rle = encode_rle(frame_2bpp)
    assert decode_rle(rle) == frame_2bpp

    lines = [
        "/* Auto-generated by gen_welcome_header.py — 100% synthetic 800x480 2bpp 4-gray welcome screen. */",
        "#pragma once",
        "#include <stdint.h>",
        "#include <stddef.h>",
        "#include <pgmspace.h>",
        "",
        f"static constexpr size_t WELCOME_2BPP_RLE_LEN = {len(rle)};",
        "static const uint8_t WELCOME_2BPP_RLE[WELCOME_2BPP_RLE_LEN] PROGMEM = {",
    ]
    for off in range(0, len(rle), 16):
        chunk = rle[off : off + 16]
        lines.append("  " + ", ".join(f"0x{b:02X}" for b in chunk) + ",")
    lines.append("};")
    lines.append("")
    header_path.write_text("\n".join(lines), encoding="utf-8")
    return {"png_bytes": len(png_bytes), "raw_2bpp_bytes": len(frame_2bpp), "rle_bytes": len(rle)}


if __name__ == "__main__":
    stats = generate_welcome_header(
        preview_png_path=Path("/tmp/e1001_welcome_preview.png"),
    )
    print(stats)
