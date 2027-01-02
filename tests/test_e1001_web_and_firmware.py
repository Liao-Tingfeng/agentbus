"""Tests for E1001 first-boot welcome firmware header & Chrome WebSerial E101 protocol parity."""

from __future__ import annotations

import hashlib
import json
import re
import struct
import subprocess
import zlib
from io import BytesIO
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
FW_DIR = REPO_ROOT / "plugins" / "eink-e1001" / "firmware"
WEB_STUDIO_HTML = REPO_ROOT / "plugins" / "eink-e1001" / "web-studio" / "index.html"
DOCS_INDEX_HTML = REPO_ROOT / "docs" / "index.html"


def _parse_welcome_rle_bytes(header_text: str) -> bytes:
    m_len = re.search(r"WELCOME_2BPP_RLE_LEN\s*=\s*(\d+);", header_text)
    assert m_len, "WELCOME_2BPP_RLE_LEN missing from welcome_screen.h"
    declared_len = int(m_len.group(1))
    m_arr = re.search(r"WELCOME_2BPP_RLE\[[^\]]*\]\s*PROGMEM\s*=\s*\{(.*?)\};", header_text, re.S)
    assert m_arr, "WELCOME_2BPP_RLE array missing from welcome_screen.h"
    vals = [int(tok, 16) for tok in re.findall(r"0x[0-9A-Fa-f]{2}", m_arr.group(1))]
    assert len(vals) == declared_len
    return bytes(vals)


def test_firmware_welcome_header_rle_and_boot_safe_invariants():
    header = (FW_DIR / "welcome_screen.h").read_text(encoding="utf-8")
    rle = _parse_welcome_rle_bytes(header)
    assert len(rle) > 0 and len(rle) % 2 == 0
    assert len(rle) < 40000  # compact enough to sit comfortably in ESP32-S3 Flash

    # Decode exactly as firmware decode_welcome_rle() does
    decoded = bytearray()
    for i in range(0, len(rle), 2):
        cnt, val = rle[i], rle[i + 1]
        assert cnt > 0
        decoded.extend(bytes([val]) * cnt)
    assert len(decoded) == 96000  # 800 * 480 / 4

    # Must not be all-white or all-black (contains real welcome layout content)
    assert len(set(decoded)) >= 10

    # Verify firmware keeps E101 protocol backward-compatibility & Boot-Safe guard
    ino = (FW_DIR / "e1001_usb_receiver.ino").read_text(encoding="utf-8")
    assert '#include "welcome_screen.h"' in ino
    assert "UART_BAUD = 460800" in ino
    assert "CHUNK_SIZE = 4000" in ino
    assert "{'E', '1', '0', '1'}" in ino
    assert 'strcmp(g_last_hash, "none") != 0' in ino
    assert 'save_hash("welcome")' in ino
    assert "case 0x01: handle_ping()" in ino
    assert "case 0x02: handle_frame_4gray()" in ino
    assert "case 0x03: handle_clear_white()" in ino


def test_web_studio_protocol_matches_python_usb_sync_byte_for_byte():
    import importlib.util

    assert WEB_STUDIO_HTML.is_file()
    assert DOCS_INDEX_HTML.is_file()
    # GitHub Pages mirror must remain byte-for-byte identical to plugin source
    assert WEB_STUDIO_HTML.read_bytes() == DOCS_INDEX_HTML.read_bytes()

    html = WEB_STUDIO_HTML.read_text(encoding="utf-8")
    m_script = re.search(r"<script>(.*)</script>", html, re.S)
    assert m_script, "Inline script missing from web-studio/index.html"
    js_src = m_script.group(1)

    # Load usb_sync.py for ground-truth reference
    spec = importlib.util.spec_from_file_location("usb_sync_ref", REPO_ROOT / "plugins" / "eink-e1001" / "usb_sync.py")
    assert spec and spec.loader
    usb_sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(usb_sync)

    # Build a deterministic 800x480 grayscale gradient test image covering all 4 quantization bands
    im = Image.new("L", (800, 480))
    px = im.load()
    for y in range(480):
        for x in range(800):
            px[x, y] = (x * 255 // 799) if (y % 2 == 0) else ((y * 255 // 479) ^ (x & 0x3F))
    buf = BytesIO()
    im.save(buf, format="PNG")
    py_2bpp = usb_sync.png_bytes_to_2bpp(buf.getvalue())
    py_crc = zlib.crc32(py_2bpp) & 0xFFFFFFFF
    hash12 = "ab12cd34ef56"
    py_hdr = b"E101" + struct.pack("<BB12sII", 0x02, 0x01, hash12.encode("ascii"), len(py_2bpp), py_crc)

    # Run WebSerial JS module inside Node and compare outputs byte-for-byte
    rgba_bytes = im.convert("RGBA").tobytes()
    node_driver = """
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const sandbox = { module: { exports: {} }, exports: {} };
vm.runInNewContext(payload.jsSrc, sandbox);
const proto = sandbox.module.exports;
const rgba = Uint8Array.from(Buffer.from(payload.rgbaB64, "base64"));
const { packed } = proto.quantizeGrayTo2bpp(rgba, 800, 480, false);
const crc = proto.crc32IEEE(packed);
const hdr = proto.buildFrameHeader(packed, payload.hash12, true);
const dithered = proto.quantizeGrayTo2bpp(rgba, 800, 480, true).packed;
process.stdout.write(JSON.stringify({
  baud: proto.UART_BAUD,
  chunkSize: proto.CHUNK_SIZE,
  packedLen: packed.length,
  packedSha256: require("crypto").createHash("sha256").update(packed).digest("hex"),
  crc,
  hdrHex: Buffer.from(hdr).toString("hex"),
  ditherLen: dithered.length,
}));
"""
    import base64

    proc = subprocess.run(
        ["node", "-e", node_driver],
        input=json.dumps(
            {
                "jsSrc": js_src,
                "rgbaB64": base64.b64encode(rgba_bytes).decode("ascii"),
                "hash12": hash12,
            }
        ),
        text=True,
        capture_output=True,
        check=True,
    )
    js_res = json.loads(proc.stdout)

    assert js_res["baud"] == usb_sync.BAUD == 460800
    assert js_res["chunkSize"] == usb_sync.CHUNK_SIZE == 4000
    assert js_res["packedLen"] == len(py_2bpp) == 96000
    assert js_res["ditherLen"] == 96000
    assert js_res["packedSha256"] == hashlib.sha256(py_2bpp).hexdigest()
    assert js_res["crc"] == py_crc
    assert js_res["hdrHex"] == py_hdr.hex()


def test_web_studio_serial_transport_handles_boot_banner_chunk_err_and_timeout_cancel():
    html = WEB_STUDIO_HTML.read_text(encoding="utf-8")
    m_script = re.search(r"<script>(.*)</script>", html, re.S)
    assert m_script
    js_src = m_script.group(1)

    node_test = """
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const { jsSrc } = JSON.parse(fs.readFileSync(0, "utf8"));
const sandbox = { module: { exports: {} }, exports: {}, TextDecoder, setTimeout, clearTimeout };
vm.runInNewContext(jsSrc, sandbox);
const proto = sandbox.module.exports;

function makeMockPair(rxChunks) {
  const queue = rxChunks.map((s) => (typeof s === "string" ? Buffer.from(s, "ascii") : Buffer.from(s)));
  let cancelled = false;
  const writes = [];
  const reader = {
    async read() {
      if (queue.length > 0) return { value: new Uint8Array(queue.shift()), done: false };
      return await new Promise((resolve) => {
        reader._resolvePending = resolve;
      });
    },
    async cancel() {
      cancelled = true;
      if (reader._resolvePending) reader._resolvePending({ value: undefined, done: true });
    },
  };
  const writer = {
    async write(data) { writes.push(Buffer.from(data)); },
  };
  return { reader, writer, writes, isCancelled: () => cancelled };
}

(async () => {
  // 1. Ping ignores boot banner READY:E1001-USB and returns real PONG
  {
    const m = makeMockPair(["\\nREADY:E1001-USB welcome 8192\\nPONG welcome 8192\\n"]);
    const t = proto.createSerialTransport(m.reader, m.writer);
    const pong = await t.sendPing();
    assert.strictEqual(pong, "PONG welcome 8192");
  }

  // 2. sendFrame ignores READY:E1001-USB boot banner, matches exact READY, handles coalesced K + OK
  {
    const frame = new Uint8Array(96000);
    const m = makeMockPair(["READY:E1001-USB welcome 8192\\nREADY\\n" + "K".repeat(24) + "OK web123456780\\n"]);
    const t = proto.createSerialTransport(m.reader, m.writer);
    let lastProg = [0, 0];
    const ok = await t.sendFrame(frame, "web123456780", false, (d, tot) => { lastProg = [d, tot]; });
    assert.strictEqual(ok, "OK web123456780");
    assert.deepStrictEqual(lastProg, [24, 24]);
  }

  // 3. ERR:CHUNK_TIMEOUT must NOT be mistaken for 'K' ACK (even though 'CHUNK' contains 'K')
  {
    const frame = new Uint8Array(96000);
    const m = makeMockPair(["READY\\n", "K", "ERR:CHUNK_TIMEOUT 4000\\n"]);
    const t = proto.createSerialTransport(m.reader, m.writer);
    let caught = "";
    try {
      await t.sendFrame(frame, "web123456780", false);
    } catch (e) {
      caught = e.message;
    }
    assert.ok(caught.includes("ERR:CHUNK_TIMEOUT 4000"), `Unexpected error: ${caught}`);
  }

  // 4. Timeout cancels pending reader.read() cleanly so stream is never left locked
  {
    const m = makeMockPair([]);
    const t = proto.createSerialTransport(m.reader, m.writer);
    let caught = "";
    try {
      await t.readLineMatching((l) => l === "READY", 80);
    } catch (e) {
      caught = e.message;
    }
    assert.ok(caught.includes("超时"), `Expected timeout error, got: ${caught}`);
    assert.strictEqual(m.isCancelled(), true, "reader.cancel() must be called on timeout");
  }

  process.stdout.write("ALL_TRANSPORT_TESTS_OK\\n");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", node_test],
        input=json.dumps({"jsSrc": js_src}),
        text=True,
        capture_output=True,
        check=True,
    )
    assert "ALL_TRANSPORT_TESTS_OK" in proc.stdout
