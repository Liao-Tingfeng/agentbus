#!/usr/bin/env python3
"""USB-serial sync CLI for Seeed Studio reTerminal E1001 (pushes 800x480 4-gray frames over USB-C)."""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import time
import zlib
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional

import serial
import serial.tools.list_ports
from PIL import Image

BAUD = 460800
FRAME_W, FRAME_H = 800, 480
FRAME_2BPP_BYTES = FRAME_W * FRAME_H // 4
CHUNK_SIZE = 4000
CH340_VID = 0x1A86
CH340_PID = 0x7523
MAGIC = b"E101"
CMD_PING = 0x01
CMD_FRAME_4GRAY = 0x02
CMD_CLEAR_WHITE = 0x03


def find_e1001_port(explicit_port: Optional[str] = None) -> Optional[str]:
    if explicit_port:
        return explicit_port if Path(explicit_port).exists() else None
    for p in serial.tools.list_ports.comports():
        if p.vid == CH340_VID and p.pid == CH340_PID:
            dev = p.device.replace("/dev/tty.", "/dev/cu.")
            if Path(dev).exists():
                return dev
    return None


def png_bytes_to_2bpp(png_bytes: bytes) -> bytes:
    im = Image.open(BytesIO(png_bytes)).convert("L")
    if im.size != (FRAME_W, FRAME_H):
        im = im.resize((FRAME_W, FRAME_H), Image.Resampling.LANCZOS)
    raw = im.tobytes()
    out = bytearray(FRAME_2BPP_BYTES)
    for oi, i in enumerate(range(0, len(raw), 4)):
        b = 0
        for k in range(4):
            v = raw[i + k]
            lvl = 0 if v < 68 else (1 if v < 150 else (2 if v < 218 else 3))
            b = (b << 2) | lvl
        out[oi] = b
    return bytes(out)


def open_serial(port: str) -> serial.Serial:
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = BAUD
    ser.timeout = 1.5
    ser.write_timeout = 5.0
    ser.dtr = False
    ser.rts = False
    ser.open()
    time.sleep(0.25)
    ser.reset_input_buffer()
    return ser


def readline_filtered(
    ser: serial.Serial,
    timeout_s: float = 4.0,
    *,
    accept: Optional[Callable[[str], bool]] = None,
) -> str:
    matcher = accept or (
        lambda line: line == "READY" or any(line.startswith(p) for p in ("PONG ", "OK ", "ERR:"))
    )
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        line = ser.readline().decode("ascii", errors="ignore").strip()
        if not line:
            continue
        if matcher(line):
            return line
    return ""


def _handshake_frame(ser: serial.Serial, hdr: bytes, *, attempts: int = 2) -> str:
    """Send frame header and wait for exact `READY` (tolerating CH340 boot banner `READY:E1001-USB ...`)."""
    last_resp = ""
    for attempt in range(attempts):
        ser.reset_input_buffer()
        ser.write(hdr)
        ser.flush()
        saw_boot_banner = False
        deadline = time.monotonic() + (2.5 if attempt == 0 and attempts > 1 else 4.0)
        while time.monotonic() < deadline:
            line = ser.readline().decode("ascii", errors="ignore").strip()
            if not line:
                continue
            if line.startswith("READY:E1001-USB"):
                # macOS CH340 open can trigger an ESP32-S3 reset; retry header cleanly once booted
                saw_boot_banner = True
                break
            if line == "READY" or line.startswith("ERR:"):
                return line
        if saw_boot_banner and attempt + 1 < attempts:
            time.sleep(0.15)
            continue
        if attempt + 1 < attempts:
            time.sleep(0.2)
            continue
    return last_resp


def send_frame(ser: serial.Serial, frame_2bpp: bytes, hash12: str, clear_first: bool = False) -> str:
    h12 = (hash12 + "000000000000")[:12].encode("ascii", errors="replace")
    crc = zlib.crc32(frame_2bpp) & 0xFFFFFFFF
    hdr = MAGIC + struct.pack("<BB12sII", CMD_FRAME_4GRAY, 0x01 if clear_first else 0x00, h12, len(frame_2bpp), crc)
    resp = _handshake_frame(ser, hdr, attempts=2)
    if resp != "READY":
        raise RuntimeError(f"Expected READY, got {resp!r}")
    for off in range(0, len(frame_2bpp), CHUNK_SIZE):
        ser.write(frame_2bpp[off : off + CHUNK_SIZE])
        ser.flush()
        if ser.read(1) != b"K":
            raise RuntimeError(f"Chunk ACK failed at offset {off}")
    done = readline_filtered(
        ser,
        15.0,
        accept=lambda line: line.startswith("OK ") or line.startswith("ERR:"),
    )
    if not done.startswith("OK "):
        raise RuntimeError(f"Frame render failed: {done!r}")
    return done


def main() -> int:
    p = argparse.ArgumentParser(prog="e1001-usb-sync")
    p.add_argument("--png", default=os.path.expanduser("~/.agentbus/state/screen.png"))
    p.add_argument("--port", default=None)
    p.add_argument("--clear-first", action="store_true")
    args = p.parse_args()

    port = find_e1001_port(args.port)
    if not port:
        raise SystemExit("No E1001 USB serial device found (pass --port explicitly)")
    png_bytes = Path(args.png).read_bytes()
    h12 = hashlib.sha256(png_bytes).hexdigest()[:12]
    with open_serial(port) as ser:
        print(send_frame(ser, png_bytes_to_2bpp(png_bytes), h12, clear_first=args.clear_first))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
