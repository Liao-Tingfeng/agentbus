"""Pure validation, visual-width measurement, secret redaction, anomaly classification, and DAG cycle helpers.

Zero SQLite/IO dependencies.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime
from typing import Any

PRE_REDACT_MAX_CHARS = 32768
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
WAKE_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?Z)?$")

WORK_PROJ_NAME_MAX_WIDTH = 12.0
WORK_PROJ_TRACK_MAX_WIDTH = 8.0
WORK_STEP_TEXT_MAX_WIDTH = 20.0
WORK_HUMAN_ACTION_MAX_WIDTH = 16.0
WORK_HUMAN_INBOX_MAX_WIDTH = 16.0

_CRITICAL_TEXT_RE = re.compile(
    r"(?i)\b(?:kill_switch|kill_latched|circuit_breaker_tripped|critical_halt|emergency_stop)\b"
    r"(?![\"']?\s*[:=]\s*(?:false|0|no|off)\b)"
    r"|integrity_ok[\"']?\s*[:=]\s*false"
    r"|severity[\"']?\s*[:=]\s*[\"']?critical\b"
)

_SENSITIVE_JSON_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key|"
    r"secrets?|passphrase|password|passwd|credentials?|webhook(?:_url)?|signature|"
    r"(?:^|[_-])(?:token|apikey|auth))$"
)

_SECRET_PATTERNS = (
    # PEM private key blocks (full or truncated)
    (
        re.compile(r"(?s)-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]{0,32}PRIVATE KEY-----|$)"),
        "[REDACTED_PEM]",
    ),
    # Authorization header / Bearer / Basic / token schemes
    (
        re.compile(r"(?i)\b(authorization\s*[:=]\s*['\"]?(?:bearer|basic|token)\s+)(?!\[REDACTED)([^\s'\",;}\]]{4,})"),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+(?!\[REDACTED)[A-Za-z0-9._\-+/=]{8,}"), r"\1 [REDACTED]"),
    # Webhooks & bot tokens
    (
        re.compile(
            r"https?://(?:hooks\.slack\.com|discord(?:app)?\.com/api/webhooks|"
            r"qyapi\.weixin\.qq\.com/cgi-bin/webhook|oapi\.dingtalk\.com/robot/send|"
            r"open\.feishu\.cn/open-apis/bot/v2/hook)[^\s\"'<>]{0,300}"
        ),
        "[REDACTED_WEBHOOK]",
    ),
    (re.compile(r"(?i)\bbot\d{6,15}:[A-Za-z0-9_-]{20,120}"), "bot[REDACTED]"),
    # URL embedded credentials (postgres://user:pass@host)
    (
        re.compile(
            r"(?i)\b((?:postgres(?:ql)?|mysql|mariadb|redis|rediss|mongodb(?:\+srv)?|amqps?|https?)://"
            r"[^/\s:@'\"]{1,64}:)(?!\[REDACTED)([^/\s@'\"]{1,128})(@)"
        ),
        r"\1[REDACTED]\3",
    ),
    # Bare JWT
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,128}\.eyJ[A-Za-z0-9_-]{8,512}\.[A-Za-z0-9_-]{8,256}\b"), "[REDACTED_JWT]"),
    # Known provider token prefixes
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{16,128}|gh[pousr]_[A-Za-z0-9]{12,128}|"
            r"xox[baprs]-[A-Za-z0-9-]{10,128}|AIza[0-9A-Za-z_-]{20,64})\b"
        ),
        "[REDACTED_TOKEN]",
    ),
    # URL query secret/signature parameters
    (
        re.compile(
            r"(?i)([?&](?:x-amz-signature|x-amz-credential|x-amz-security-token|"
            r"sig|signature|access_token|api_key|apikey|token|key)=)(?!\[REDACTED)([^&\s'\"<>]{4,256})"
        ),
        r"\1[REDACTED]",
    ),
    # Quoted KV credentials (allows spaces inside quoted passwords)
    (
        re.compile(
            r"(?i)(^|[\s,'\"{(\[&?])([a-z0-9_.-]{0,40}(?:api[_-]?key|secret[_-]?key|access[_-]?key|"
            r"private[_-]?key|auth[_-]?key|passphrase|secret|token|password|passwd|x-amz-signature))"
            r"(\s*[:=]\s*)(['\"])(?!\[REDACTED)([^'\"\r\n]{1,256})\4"
        ),
        r"\1\2\3\4[REDACTED]\4",
    ),
    # Unquoted KV credentials (O(N) anchored on delimiter boundary)
    (
        re.compile(
            r"(?i)(^|[\s,'\"{(\[&?])([a-z0-9_.-]{0,40}(?:api[_-]?key|secret[_-]?key|access[_-]?key|"
            r"private[_-]?key|auth[_-]?key|passphrase|secret|token|password|passwd|x-amz-signature))"
            r"(['\"]?\s*[:=]\s*['\"]?)(?!\[REDACTED)(?!(?:true|false|null|none)\b)([^\s'\",;}\]]{4,256})"
        ),
        r"\1\2\3[REDACTED]",
    ),
)


def visual_width(text: str) -> float:
    """Visual CJK-equivalent display width: fullwidth/wide = 1.0, halfwidth/ASCII = 0.5."""
    return sum(1.0 if unicodedata.east_asian_width(ch) in ("W", "F") else 0.5 for ch in text)


def truncate_visual_width(text: str, max_width: float) -> str:
    """Collapse whitespace and truncate to <= max_width visual units (CJK=1.0, ASCII=0.5)."""
    s = " ".join(str(text or "").split())
    if visual_width(s) <= max_width:
        return s
    out: list[str] = []
    used = 0.0
    limit = max(1.0, max_width - 1.0)
    for ch in s:
        w = 1.0 if unicodedata.east_asian_width(ch) in ("W", "F") else 0.5
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + "…"


def redact_secrets(text: str) -> str:
    """Linear-time regex scrubbing of credentials/tokens/PEM/webhooks (capped pre-scan against ReDoS)."""
    out = str(text or "")[:PRE_REDACT_MAX_CHARS]
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _redact_json_node(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            ks = str(k)
            if _SENSITIVE_JSON_KEY_RE.search(ks) and v is not None and not isinstance(v, bool):
                if isinstance(v, str):
                    out[ks] = "[REDACTED]" if v.strip() else v
                elif isinstance(v, (int, float)):
                    out[ks] = "[REDACTED]"
                elif isinstance(v, (dict, list)):
                    out[ks] = "[REDACTED]" if len(v) > 0 else v
                else:
                    out[ks] = "[REDACTED]"
            else:
                out[ks] = _redact_json_node(v)
        return out
    if isinstance(node, list):
        return [_redact_json_node(item) for item in node]
    if isinstance(node, str):
        return redact_secrets(node)
    return node


def redact_payload(raw_payload: str) -> str:
    """Traverse JSON AST when payload is valid JSON (preserving booleans & valid syntax); else scrub text."""
    capped = str(raw_payload or "")[:PRE_REDACT_MAX_CHARS].strip()
    if not capped:
        return ""
    if capped.startswith("{") or capped.startswith("["):
        try:
            parsed = json.loads(capped)
            return json.dumps(_redact_json_node(parsed), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            pass
    return redact_secrets(capped)


def truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _walk_json_anomaly(node: Any) -> tuple[bool, bool]:
    """Recursively inspect parsed JSON for (has_anomaly, is_critical) at any nesting depth."""
    has_anom, is_crit = False, False
    if isinstance(node, dict):
        for k, v in node.items():
            kl = str(k).strip().lower()
            if kl in ("kill_switch", "kill_latched", "circuit_breaker_tripped", "critical_halt", "emergency_stop") and v is True:
                has_anom = is_crit = True
            elif kl in ("integrity_ok", "shadow_integrity_ok") and v is False:
                has_anom = is_crit = True
            elif kl == "severity" and isinstance(v, str) and v.strip().lower() == "critical":
                has_anom = is_crit = True
            elif kl == "readiness_verdict" and isinstance(v, str) and v.strip().upper() == "BLOCK":
                has_anom = True
            elif kl == "safety_action" and isinstance(v, str) and v.strip() and v.strip().upper() != "ALLOW":
                has_anom = True
            elif kl == "soft_anomalies" and isinstance(v, list) and len(v) > 0:
                has_anom = True
            sub_a, sub_c = _walk_json_anomaly(v)
            has_anom = has_anom or sub_a
            is_crit = is_crit or sub_c
    elif isinstance(node, list):
        for item in node:
            sub_a, sub_c = _walk_json_anomaly(item)
            has_anom = has_anom or sub_a
            is_crit = is_crit or sub_c
    elif isinstance(node, str):
        if _CRITICAL_TEXT_RE.search(node):
            has_anom = is_crit = True
    return has_anom, is_crit


def classify_payload_anomaly(payload: str, summary: str = "") -> tuple[bool, bool]:
    """Return (has_anomaly, is_critical) from raw un-redacted/un-truncated payload and summary.

    Fail-closed: payloads starting with '{' or '[' that fail JSON parsing (e.g. truncated)
    always return has_anomaly=True.
    """
    has_anom, is_crit = False, False
    if summary and _CRITICAL_TEXT_RE.search(summary):
        has_anom = is_crit = True

    trimmed = str(payload or "").strip()
    if not trimmed:
        return has_anom, is_crit
    if trimmed.startswith("{") or trimmed.startswith("["):
        try:
            parsed = json.loads(trimmed)
        except ValueError:
            crit_in_raw = bool(_CRITICAL_TEXT_RE.search(trimmed))
            return True, (is_crit or crit_in_raw)
        sub_a, sub_c = _walk_json_anomaly(parsed)
        return (has_anom or sub_a), (is_crit or sub_c)
    if _CRITICAL_TEXT_RE.search(trimmed):
        return True, True
    return has_anom, is_crit


def payload_has_soft_anomalies(payload: str) -> bool:
    has_anom, _ = classify_payload_anomaly(payload)
    return has_anom


def validate_iso_date(val: str, field_name: str) -> None:
    if not DATE_RE.match(val):
        raise ValueError(f"Invalid {field_name} '{val}'; expected YYYY-MM-DD")
    try:
        date.fromisoformat(val)
    except ValueError as exc:
        raise ValueError(f"Invalid calendar {field_name} '{val}': {exc}") from exc


def validate_wake_at(val: str) -> None:
    if not WAKE_AT_RE.match(val):
        raise ValueError(f"Invalid wake_at '{val}'; expected YYYY-MM-DD or YYYY-MM-DDTHH:MM(:SS)Z")
    try:
        if len(val) == 10:
            date.fromisoformat(val)
        else:
            fmt = "%Y-%m-%dT%H:%M:%SZ" if len(val) == 20 else "%Y-%m-%dT%H:%MZ"
            datetime.strptime(val, fmt)
    except ValueError as exc:
        raise ValueError(f"Invalid calendar wake_at '{val}': {exc}") from exc


def parse_depends_on_json(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        s = raw.strip()
        if not s or s == "[]":
            return []
        try:
            parsed = json.loads(s)
            items = parsed if isinstance(parsed, list) else []
        except ValueError:
            return []
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        sid = str(it or "").strip()
        if sid and sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


def normalize_depends_on_input(raw: list[str] | str) -> list[str]:
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s == "[]":
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
            except ValueError as exc:
                raise ValueError(f"Invalid depends_on JSON: {exc}") from exc
            if not isinstance(parsed, list):
                raise ValueError("depends_on must be a list of step_ids")
            items: list[Any] = parsed
        else:
            items = [x.strip() for x in s.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ValueError("depends_on must be a list of step_ids or comma-separated string")

    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, str):
            raise ValueError(f"Invalid depends_on entry {it!r}; expected string step_id")
        sid = it.strip()
        if sid and sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


def find_dependency_cycle(start_id: str, adj: dict[str, list[str]]) -> list[str] | None:
    """Iterative DFS from start_id's prerequisites; returns cycle path if start_id is reachable."""
    visited: set[str] = set()
    stack: list[tuple[str, list[str]]] = [(dep, [start_id, dep]) for dep in reversed(adj.get(start_id, []))]
    while stack:
        node, path = stack.pop()
        if node == start_id:
            return path
        if node in visited:
            continue
        visited.add(node)
        for nxt in reversed(adj.get(node, [])):
            if nxt == start_id:
                return path + [start_id]
            if nxt not in visited:
                stack.append((nxt, path + [nxt]))
    return None
