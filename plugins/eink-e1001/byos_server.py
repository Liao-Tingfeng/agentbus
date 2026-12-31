"""Physically read-only TRMNL / reTerminal E1001 BYOS HTTP server + debounced renderer."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agentbus.store import BoardStore, DEFAULT_BASE_DIR

HOST = os.environ.get("E1001_HOST", "127.0.0.1")
PORT = int(os.environ.get("E1001_PORT", "8765"))
PUBLIC_BASE = os.environ.get("E1001_PUBLIC_BASE", f"http://{HOST}:{PORT}").rstrip("/")
BASE_DIR = Path(os.environ.get("AGENTBUS_DIR", str(DEFAULT_BASE_DIR)))
STATE_DIR = BASE_DIR / "state"
DEVICE_STATE_PATH = STATE_DIR / "device_state.json"
MEDIA_TOKEN_PATH = STATE_DIR / "media_token"
SCREEN_PNG_PATH = STATE_DIR / "screen.png"
SCREEN_META_PATH = STATE_DIR / "screen_meta.json"
ALLOW_SETUP_FLAG = STATE_DIR / "allow_setup"
ALLOWED_MACS = {m.strip().upper() for m in os.environ.get("E1001_ALLOWED_MACS", "").split(",") if m.strip()}
RENDER_SCRIPT = Path(__file__).resolve().parent / "render_e1001.py"

_state_lock = threading.Lock()
_render_lock = threading.Lock()
_media_token_lock = threading.Lock()
_MEDIA_TOKEN: str = ""


def _get_media_token() -> str:
    global _MEDIA_TOKEN
    with _media_token_lock:
        if _MEDIA_TOKEN:
            return _MEDIA_TOKEN
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if MEDIA_TOKEN_PATH.exists():
            tok = MEDIA_TOKEN_PATH.read_text(encoding="utf-8").strip()
            if tok:
                _MEDIA_TOKEN = tok
                return _MEDIA_TOKEN
        tok = secrets.token_urlsafe(24)
        MEDIA_TOKEN_PATH.write_text(tok + "\n", encoding="utf-8")
        os.chmod(MEDIA_TOKEN_PATH, 0o600)
        _MEDIA_TOKEN = tok
        return _MEDIA_TOKEN


def _load_device_state() -> dict:
    with _state_lock:
        if DEVICE_STATE_PATH.exists():
            try:
                return json.loads(DEVICE_STATE_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"devices": {}, "last_device_id": None}


def _save_device_state(data: dict) -> None:
    with _state_lock:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = DEVICE_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, DEVICE_STATE_PATH)


def _read_screen_meta() -> dict:
    if SCREEN_META_PATH.exists():
        try:
            return json.loads(SCREEN_META_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"hash": "init", "bytes": 0, "data_fingerprint": "", "date_utc": ""}


def _run_render_subprocess() -> bool:
    if not _render_lock.acquire(blocking=False):
        return False
    try:
        res = subprocess.run(
            [sys.executable, str(RENDER_SCRIPT)],
            env={**os.environ, "AGENTBUS_DIR": str(BASE_DIR)},
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False
    finally:
        _render_lock.release()


def _watcher_loop() -> None:
    while True:
        try:
            if (BASE_DIR / "data" / "board.db").exists():
                store = BoardStore(base_dir=BASE_DIR, read_only=True)
                fp = store.data_fingerprint()
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                meta = _read_screen_meta()
                if not SCREEN_PNG_PATH.exists() or meta.get("data_fingerprint") != fp or meta.get("date_utc") != today:
                    time.sleep(1.0)
                    _run_render_subprocess()
        except Exception as exc:
            sys.stderr.write(f"[e1001 watcher] {exc}\n")
        time.sleep(3.0)


class E1001Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _is_authorized_device(self) -> tuple[bool, str]:
        dev_id = (self.headers.get("ID") or "").strip().upper()
        access_tok = (self.headers.get("Access-Token") or "").strip()
        devices = _load_device_state().get("devices", {})
        if dev_id in devices:
            saved = (devices[dev_id].get("api_key") or "").strip()
            if saved and access_tok and secrets.compare_digest(access_tok, saved):
                return True, dev_id
        return False, dev_id

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/health":
            self._send_json(200, {"ok": True, "read_only": True})
            return

        if parsed.path == "/api/setup":
            dev_id = (self.headers.get("ID") or "").strip().upper()
            if not dev_id or ":" not in dev_id:
                self._send_json(400, {"status": 400, "message": "Missing valid ID header"})
                return
            state = _load_device_state()
            devices = state.setdefault("devices", {})
            already_paired = dev_id in devices
            pairing_open = ALLOW_SETUP_FLAG.exists()
            # Issue credentials ONLY during an explicit pairing window or first-time pairing of an allowlisted MAC
            if already_paired and not pairing_open:
                self._send_json(403, {"status": 403, "message": "Device already paired; create state/allow_setup to re-pair"})
                return
            if not already_paired and dev_id not in ALLOWED_MACS and not pairing_open:
                self._send_json(403, {"status": 403, "message": "Device pairing locked; configure E1001_ALLOWED_MACS or state/allow_setup"})
                return
            entry = devices.get(dev_id) or {}
            api_key = entry.get("api_key") or secrets.token_urlsafe(24)
            friendly = entry.get("friendly_id") or f"E1001-{dev_id.replace(':', '')[-4:]}"
            entry.update({"id": dev_id, "api_key": api_key, "friendly_id": friendly, "last_setup_at": datetime.now(timezone.utc).isoformat()})
            devices[dev_id] = entry
            state["last_device_id"] = dev_id
            _save_device_state(state)
            h = _read_screen_meta().get("hash", "init")
            media_tok = _get_media_token()
            self._send_json(200, {"status": 200, "api_key": api_key, "friendly_id": friendly, "image_url": f"{PUBLIC_BASE}/screen.png?k={media_tok}&v={h}", "filename": f"setup-{h}.png"})
            return

        if parsed.path == "/api/display":
            ok, dev_id = self._is_authorized_device()
            if not ok:
                self._send_json(401, {"status": 401, "message": "Unregistered device"})
                return
            h = _read_screen_meta().get("hash", "init")
            media_tok = _get_media_token()
            self._send_json(200, {"status": 0, "image_url": f"{PUBLIC_BASE}/screen.png?k={media_tok}&v={h}", "filename": f"screen-{h}.png", "refresh_rate": 600, "reset_firmware": False, "update_firmware": False, "firmware_url": "", "special_function": "none"})
            return

        if parsed.path == "/screen.png":
            tok = (qs.get("k") or [""])[0]
            if not secrets.compare_digest(tok, _get_media_token()):
                self.send_error(404)
                return
            if not SCREEN_PNG_PATH.exists():
                _run_render_subprocess()
            if not SCREEN_PNG_PATH.exists():
                self.send_error(503)
                return
            data = SCREEN_PNG_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(404)


def main() -> None:
    _get_media_token()
    threading.Thread(target=_watcher_loop, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), E1001Handler)
    sys.stderr.write(f"[e1001] Read-only BYOS server listening at http://{HOST}:{PORT}\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()
