#!/usr/bin/env python3
"""Resilient stdlib stdio MCP bridge to a remote `agentbus serve-mcp` host over SSH."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
from typing import Any

READ_TIMEOUT_SEC = float(os.environ.get("AGENTBUS_READ_TIMEOUT", "25"))
SSH_HOST = os.environ.get("AGENTBUS_SSH_HOST", "").strip()
REMOTE_CMD = os.environ.get("AGENTBUS_REMOTE_CMD", "agentbus serve-mcp").strip()
LOG_PATH = os.environ.get("AGENTBUS_BRIDGE_LOG", "/tmp/agentbus-bridge.log")

READ_ONLY_TOOLS = {"board_read", "board_history"}


def _log(msg: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def _is_retryable(msg: dict[str, Any]) -> bool:
    method = msg.get("method", "")
    if method in ("initialize", "ping", "tools/list", "resources/list", "prompts/list"):
        return True
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if name in READ_ONLY_TOOLS:
            return True
        if name == "inbox_post" and str(args.get("idempotency_key", "")).strip():
            return True
        if name in ("board_upsert_project", "board_upsert_step") and (
            str(args.get("id", "")).strip() or str(args.get("step_id", "")).strip()
        ):
            return True
    return False


class RemoteBridge:
    def __init__(self, ssh_host: str = SSH_HOST, remote_cmd: str = REMOTE_CMD) -> None:
        if not ssh_host:
            raise ValueError("AGENTBUS_SSH_HOST must be set (e.g. an alias in ~/.ssh/config)")
        self.ssh_host = ssh_host
        self.remote_cmd = remote_cmd
        self.proc: subprocess.Popen[bytes] | None = None
        self.init_req: bytes | None = None
        self.initialized_notif: bytes | None = None
        self._stderr_file = open(LOG_PATH, "ab")

    def _kill_proc(self) -> None:
        if self.proc is not None:
            try:
                self.proc.kill()
                self.proc.wait(timeout=2)
            except Exception:
                pass
            self.proc = None

    def _spawn(self) -> subprocess.Popen[bytes]:
        self._kill_proc()
        cmd = [
            "ssh",
            "-T",
            "-q",
            "-o",
            "BatchMode=yes",
            "-o",
            "LogLevel=ERROR",
            "-o",
            "ServerAliveInterval=10",
            "-o",
            "ServerAliveCountMax=2",
            "-o",
            "ControlMaster=no",
            "-o",
            "ConnectTimeout=8",
            self.ssh_host,
            self.remote_cmd,
        ]
        _log(f"spawning ssh bridge -> {self.ssh_host}")
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,
            bufsize=0,
        )
        return self.proc

    def _read_matching_response(self, proc: subprocess.Popen[bytes], expected_id: Any) -> bytes:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + READ_TIMEOUT_SEC
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out after {READ_TIMEOUT_SEC:.0f}s waiting for remote MCP response")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                raise TimeoutError(f"Timed out after {READ_TIMEOUT_SEC:.0f}s waiting for remote MCP response")
            resp = proc.stdout.readline()
            if not resp:
                raise ConnectionError("EOF from remote agentbus MCP")
            parsed = json.loads(resp.decode("utf-8"))
            if "id" not in parsed:
                continue
            if parsed.get("id") == expected_id:
                return resp
            _log(f"discarded mismatched id={parsed.get('id')} expected={expected_id}")

    def _ensure_ready(self, replay_init: bool = True) -> subprocess.Popen[bytes]:
        if self.proc is not None and self.proc.poll() is None:
            return self.proc
        proc = self._spawn()
        if replay_init and self.init_req is not None:
            assert proc.stdin is not None and proc.stdout is not None
            init_obj = json.loads(self.init_req.decode("utf-8"))
            proc.stdin.write(self.init_req)
            proc.stdin.flush()
            self._read_matching_response(proc, init_obj.get("id"))
            if self.initialized_notif is not None:
                proc.stdin.write(self.initialized_notif)
                proc.stdin.flush()
            _log("replayed initialize handshake after reconnect")
        return proc

    def forward_line(self, raw_line: bytes) -> bytes | None:
        try:
            msg = json.loads(raw_line.decode("utf-8"))
        except Exception:
            return None

        method = msg.get("method", "")
        is_notification = "id" not in msg
        if method == "initialize":
            self.init_req = raw_line
        elif method == "notifications/initialized":
            self.initialized_notif = raw_line

        attempts = 2 if _is_retryable(msg) else 1
        last_err = ""
        for attempt in range(attempts):
            try:
                proc = self._ensure_ready(replay_init=(method != "initialize"))
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(raw_line)
                proc.stdin.flush()
                if is_notification:
                    return None
                return self._read_matching_response(proc, msg.get("id"))
            except Exception as exc:
                last_err = str(exc)
                _log(f"attempt {attempt + 1}/{attempts} failed ({method}): {last_err}")
                self._kill_proc()
                if attempt + 1 < attempts:
                    time.sleep(0.3)

        if is_notification:
            return None
        err_resp = {
            "jsonrpc": "2.0",
            "id": msg.get("id"),
            "error": {
                "code": -32000,
                "message": f"Remote agentbus unreachable over SSH ({last_err}). Check network and retry.",
            },
        }
        return (json.dumps(err_resp, ensure_ascii=False) + "\n").encode("utf-8")


def main() -> None:
    bridge = RemoteBridge()
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    try:
        while True:
            line = stdin_buf.readline()
            if not line:
                break
            if not line.strip():
                continue
            resp = bridge.forward_line(line)
            if resp is not None:
                stdout_buf.write(resp)
                stdout_buf.flush()
    finally:
        bridge._kill_proc()


if __name__ == "__main__":
    main()
