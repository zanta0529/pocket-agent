"""離線去敏靜態 HTML 與確定性 JSON 會話匯出協作者。"""

import html
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from pocket_agent.tools.fs import validate_safe_path

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9\-_]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/=]{16,}\b"),
)
_ENV_SECRET_MARKERS = ("TOKEN", "KEY", "SECRET", "PASSWORD")


def _collect_env_secrets() -> tuple[str, ...]:
    vals: list[str] = []
    for k, v in os.environ.items():
        if not v or len(v) < 8:
            continue
        upper_k = k.upper()
        if any(marker in upper_k for marker in _ENV_SECRET_MARKERS):
            vals.append(v)
    vals.sort(key=len, reverse=True)
    return tuple(dict.fromkeys(vals))


def redact_secrets(text: str, *, extra_secrets: tuple[str, ...] = ()) -> tuple[str, int]:
    """遮罩常見憑證樣式與環境變數機密值，回傳 (去敏後文字, 遮罩次數)。"""
    if not text:
        return text, 0
    count = 0
    result = text

    for pattern in _SECRET_PATTERNS:
        result, n = pattern.subn("[REDACTED]", result)
        count += n

    literals = tuple(s for s in (*_collect_env_secrets(), *extra_secrets) if s and len(s) >= 8)
    for lit in literals:
        if lit in result:
            hits = result.count(lit)
            result = result.replace(lit, "[REDACTED]")
            count += hits

    return result, count


def _sanitize_content(raw_content: Any, *, redact: bool) -> tuple[str, int]:
    if isinstance(raw_content, str):
        return redact_secrets(raw_content) if redact else (raw_content, 0)
    if isinstance(raw_content, list):
        parts: list[str] = []
        total_redacted = 0
        for part in raw_content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type", "")
            if ptype in ("input_text", "text", "output_text"):
                txt = str(part.get("text") or "")
                cleaned, n = redact_secrets(txt) if redact else (txt, 0)
                total_redacted += n
                parts.append(cleaned)
            elif "image" in str(ptype):
                parts.append("[Image attachment]")
        return "\n".join(parts), total_redacted
    return redact_secrets(str(raw_content or "")) if redact else (str(raw_content or ""), 0)


def _normalize_history_entries(history: list[dict], *, redact: bool) -> tuple[list[dict[str, Any]], int]:
    entries: list[dict[str, Any]] = []
    redacted_total = 0

    for item in history:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "function_call":
            raw_args = str(item.get("arguments") or "")
            args_str, n = redact_secrets(raw_args) if redact else (raw_args, 0)
            redacted_total += n
            entries.append(
                {
                    "kind": "tool_call",
                    "call_id": str(item.get("call_id") or ""),
                    "name": str(item.get("name") or ""),
                    "arguments": args_str,
                }
            )
        elif itype == "function_call_output":
            raw_out = str(item.get("output") or "")
            out_str, n = redact_secrets(raw_out) if redact else (raw_out, 0)
            redacted_total += n
            entries.append(
                {
                    "kind": "tool_output",
                    "call_id": str(item.get("call_id") or ""),
                    "output": out_str,
                }
            )
        else:
            role = str(item.get("role") or "unknown")
            text, n = _sanitize_content(item.get("content", ""), redact=redact)
            redacted_total += n
            entries.append({"kind": "message", "role": role, "content": text})

    return entries, redacted_total


def export_session_json(
    history: list[dict],
    *,
    title: str,
    redact: bool = True,
) -> tuple[str, int]:
    """產生確定性 JSON 會話匯出（無時間戳、固定鍵排序，便於 diff 與重現）。"""
    entries, redacted_total = _normalize_history_entries(history, redact=redact)
    clean_title, title_redacted = redact_secrets(title) if redact else (title, 0)
    redacted_total += title_redacted
    payload = {
        "entries": entries,
        "redacted_count": redacted_total,
        "title": clean_title,
        "version": 1,
    }
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n", redacted_total


def export_session_html(
    history: list[dict],
    *,
    title: str,
    redact: bool = True,
) -> tuple[str, int]:
    """產生零 JavaScript、嚴格 CSP 阻斷所有網路請求之離線靜態 HTML 頁面。"""
    entries, redacted_total = _normalize_history_entries(history, redact=redact)
    clean_title, title_redacted = redact_secrets(title) if redact else (title, 0)
    redacted_total += title_redacted

    blocks: list[str] = []
    for entry in entries:
        kind = entry["kind"]
        if kind == "message":
            role = entry["role"]
            role_cls = "user" if role == "user" else ("assistant" if role == "assistant" else "system")
            body = html.escape(entry["content"])
            blocks.append(
                f'<section class="msg {role_cls}">'
                f'<div class="role">{html.escape(role.upper())}</div>'
                f"<pre>{body}</pre></section>"
            )
        elif kind == "tool_call":
            name = html.escape(entry["name"])
            args = html.escape(entry["arguments"])
            blocks.append(f'<details class="tool"><summary>Tool Call: {name}</summary><pre>{args}</pre></details>')
        else:
            out = html.escape(entry["output"])
            blocks.append(f'<details class="tool"><summary>Tool Output</summary><pre>{out}</pre></details>')

    safe_title = html.escape(clean_title or "PocketAgent Session")
    body_html = "\n".join(blocks) if blocks else '<p class="empty">Empty session.</p>'
    doc = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline';\">\n"
        f"  <title>{safe_title}</title>\n"
        "  <style>\n"
        "    body{font-family:system-ui,-apple-system,sans-serif;max-width:920px;"
        "margin:2rem auto;padding:0 1rem;background:#0f172a;color:#e2e8f0;line-height:1.5;}\n"
        "    h1{font-size:1.3rem;border-bottom:1px solid #334155;padding-bottom:.5rem;}\n"
        "    .meta{color:#94a3b8;font-size:.85rem;margin-bottom:1.5rem;}\n"
        "    .msg{border:1px solid #334155;border-radius:8px;padding:.75rem 1rem;margin:.75rem 0;}\n"
        "    .msg.user{background:#1e293b;border-color:#3b82f6;}\n"
        "    .msg.assistant{background:#111827;}\n"
        "    .msg.system{background:#1c1917;border-color:#a855f7;}\n"
        "    .role{font-size:.75rem;font-weight:700;color:#93c5fd;margin-bottom:.35rem;}\n"
        "    details.tool{border:1px dashed #475569;border-radius:6px;padding:.5rem .75rem;margin:.5rem 0;}\n"
        "    summary{cursor:pointer;color:#cbd5e1;font-size:.85rem;}\n"
        "    pre{white-space:pre-wrap;word-break:break-word;margin:.4rem 0 0;font-size:.88rem;}\n"
        "  </style>\n"
        "</head>\n"
        "<body>\n"
        f"  <h1>{safe_title}</h1>\n"
        f'  <div class="meta">Offline static export · Secrets redacted: {redacted_total}</div>\n'
        f"  {body_html}\n"
        "</body>\n"
        "</html>\n"
    )
    return doc, redacted_total


def _default_share_path(title: str, ext: str) -> Path:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (title or "session").strip()).strip("-").lower()[:32] or "session"
    date_tag = time.strftime("%Y%m%d")
    base = Path.cwd() / f"share-{slug}-{date_tag}.{ext}"
    if not base.exists():
        return base
    idx = 2
    while True:
        cand = Path.cwd() / f"share-{slug}-{date_tag}-{idx}.{ext}"
        if not cand.exists():
            return cand
        idx += 1


def write_share_export(
    history: list[dict],
    *,
    title: str,
    output_path: str | None = None,
    as_json: bool = False,
    redact: bool = True,
    workspace_dirs: list[str] | None = None,
) -> tuple[Path, int]:
    """將去敏後之會話寫入工作區內安全路徑，回傳 (輸出路徑, 遮罩數量)。"""
    use_json = bool(as_json or (output_path and output_path.lower().endswith(".json")))
    ext = "json" if use_json else "html"
    if output_path:
        target = validate_safe_path(output_path, workspace_dirs, is_write=True)
    else:
        target = validate_safe_path(str(_default_share_path(title, ext)), workspace_dirs, is_write=True)

    content, redacted_count = (
        export_session_json(history, title=title, redact=redact)
        if use_json
        else export_session_html(history, title=title, redact=redact)
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target, redacted_count
