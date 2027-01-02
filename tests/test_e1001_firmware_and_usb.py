"""Tests for E1001 first-boot welcome firmware invariants & macOS CH340 usb_sync.py handshake."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EINK_DIR = REPO_ROOT / "plugins" / "eink-e1001"
FW_DIR = EINK_DIR / "firmware"


def _load_usb_sync():
    spec = importlib.util.spec_from_file_location("usb_sync_under_test", EINK_DIR / "usb_sync.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
    assert len(rle) < 40000

    decoded = bytearray()
    for i in range(0, len(rle), 2):
        cnt, val = rle[i], rle[i + 1]
        assert cnt > 0
        decoded.extend(bytes([val]) * cnt)
    assert len(decoded) == 96000
    assert len(set(decoded)) >= 10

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


class _FakeSerial:
    """Minimal serial stub simulating macOS CH340 boot banner and chunk ACKs."""

    def __init__(self, responses: list[bytes], *, ack_bytes: bytes = b"K" * 24):
        self._lines = list(responses)
        self._ack_buf = bytearray(ack_bytes)
        self.writes: list[bytes] = []
        self.reset_calls = 0

    def reset_input_buffer(self) -> None:
        self.reset_calls += 1

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        return None

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def read(self, n: int = 1) -> bytes:
        chunk = bytes(self._ack_buf[:n])
        del self._ack_buf[:n]
        return chunk


def test_usb_sync_ignores_ch340_boot_banner_and_retries_handshake():
    usb_sync = _load_usb_sync()
    frame = bytes([0xFF]) * usb_sync.FRAME_2BPP_BYTES

    # Case 1: macOS CH340 triggers ESP32 reset; boot banner arrives before retry header succeeds
    ser = _FakeSerial(
        [
            b"\n",
            b"READY:E1001-USB welcome 8192\n",
            b"READY\n",
            b"OK abcdef123456\n",
        ]
    )
    res = usb_sync.send_frame(ser, frame, "abcdef123456")
    assert res == "OK abcdef123456"
    # Header sent twice (initial + clean retry after boot banner) + 24 payload chunks
    assert len(ser.writes) == 2 + 24
    assert ser.writes[0].startswith(b"E101\x02")
    assert ser.writes[1] == ser.writes[0]

    # Case 2: readline_filtered ignores READY:E1001-USB by default and matches exact READY
    ser2 = _FakeSerial([b"READY:E1001-USB 1234567890ab 8192\n", b"READY\n"])
    assert usb_sync.readline_filtered(ser2, timeout_s=1.0) == "READY"

    # Case 3: firmware error response fails immediately without retrying blindly
    ser3 = _FakeSerial([b"ERR:BAD_LEN 123\n"])
    with pytest.raises(RuntimeError, match="ERR:BAD_LEN 123"):
        usb_sync.send_frame(ser3, frame, "abcdef123456")
