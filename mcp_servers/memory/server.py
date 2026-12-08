"""長期記憶 MCP 伺服器組裝與工具定義（Factory ＋ Command / Registrar Pattern）。"""

from typing import Any

from mcp_servers._shared import AuditLogger, create_mcp_server, t, validate_positive_int
from mcp_servers.memory import policy
from mcp_servers.memory.store import JsonMemoryStore, MemoryEntry, check_entry_staleness

AUDIT = AuditLogger("memory", redaction_policy=policy.MEMORY_REDACTION)
STORE = JsonMemoryStore()


def _format_tool_error(tool_name: str, cmd_desc: str, exc: Exception) -> str:
    status = "BLOCKED" if isinstance(exc, PermissionError) else "ERROR"
    # 例外訊息可能含有記憶內容，只回傳遮罩後的訊息，不寫入稽核日誌。
    AUDIT.log(tool_name, cmd_desc, status=status)
    safe_err = policy.MEMORY_REDACTION.clip_text(policy.MEMORY_REDACTION.redact(str(exc)), 400)
    if isinstance(exc, PermissionError):
        return f"[ERROR] {safe_err}"
    return f"[ERROR] {t('memory_mcp.store_error', reason=safe_err)}"


def _format_entries_with_staleness(entries: list[MemoryEntry]) -> tuple[list[str], int]:
    """格式化記憶項目並檢查工作區引用檔案是否過期。"""
    ws_dir = STORE.resolve_workspace_dir()
    lines: list[str] = []
    stale_count = 0
    for entry in entries:
        line = f"- [{entry.scope}] {entry.key}: {entry.value}"
        changed, missing = check_entry_staleness(entry, ws_dir)
        if changed or missing:
            stale_count += 1
            parts: list[str] = []
            if changed:
                parts.append(f"modified: {', '.join(changed)}")
            if missing:
                parts.append(f"missing: {', '.join(missing)}")
            line += " " + t("memory_mcp.stale_tag", details="; ".join(parts))
        lines.append(line)
    return lines, stale_count


def _audit_scope(scope: str) -> str:
    """將已驗證的範圍轉為固定稽核標籤，不記錄原始輸入。"""
    if scope == "global":
        return "global"
    if scope == "all":
        return "all"
    return "workspace"


def memory_store_fact(key: str, value: str, scope: str = "workspace") -> str:
    """儲存或更新長期記憶（預設寫入當前 workspace 隔離區；跨專案偏好請設 scope='global'）。"""
    if not policy.is_memory_enabled():
        AUDIT.log("memory_store_fact", "PUT", status="DISABLED")
        return t("memory_mcp.disabled")

    try:
        clean_scope = policy.validate_scope(scope, allow_all=False)
        clean_key = policy.validate_key(key)
        clean_value = policy.validate_value(value)
        target = _audit_scope(clean_scope)

        secret_reason = policy.MEMORY_REDACTION.check_write_secret(clean_key, clean_value)
        if secret_reason is not None:
            AUDIT.log("memory_store_fact", "PUT", target=target, status="BLOCKED", detail="secret_blocked")
            return f"[ERROR] {t('memory_mcp.secret_blocked', reason=secret_reason)}"

        is_update = STORE.put(clean_scope, clean_key, clean_value)
        AUDIT.log(
            "memory_store_fact",
            "PUT",
            target=target,
            status="OK",
            detail="updated" if is_update else "created",
        )
        msg_key = "memory_mcp.updated" if is_update else "memory_mcp.stored"
        return t(msg_key, scope=clean_scope, key=clean_key, value=clean_value)
    except OverflowError:
        AUDIT.log("memory_store_fact", "PUT", status="BLOCKED", detail="entry_limit")
        return f"[ERROR] {t('memory_mcp.entry_limit_reached', scope=scope, max_entries=policy.MAX_ENTRIES_PER_SCOPE)}"
    except Exception as exc:
        return _format_tool_error("memory_store_fact", "PUT", exc)


def memory_search(
    query: str,
    top_k: int = policy.DEFAULT_TOP_K,
    scope: str = "all",
) -> str:
    """透過關鍵字檢索記憶（scope='all' 僅搜尋當前 workspace 與 global，絕不跨工作區讀取）。"""
    if not policy.is_memory_enabled():
        AUDIT.log("memory_search", "SEARCH", status="DISABLED")
        return t("memory_mcp.disabled")

    cmd_desc = "SEARCH"
    try:
        clean_scope = policy.validate_scope(scope, allow_all=True)
        target = _audit_scope(clean_scope)
        clean_top_k = validate_positive_int(top_k, "top_k", max_val=policy.MAX_TOP_K)
        keywords = policy.validate_query(query)

        entries = STORE.list_entries(clean_scope)
        if not entries:
            AUDIT.log("memory_search", cmd_desc, target=target, status="OK", detail="empty")
            return t("memory_mcp.empty", scope=clean_scope)

        hits = STORE.search(keywords, scope=clean_scope, top_k=clean_top_k)
        if not hits:
            AUDIT.log("memory_search", cmd_desc, target=target, status="OK", detail="hits=0")
            return t("memory_mcp.not_found", scope=clean_scope)

        lines = [t("memory_mcp.found_header", scope=clean_scope, count=len(hits))]
        item_lines, stale_count = _format_entries_with_staleness(hits)
        if stale_count > 0:
            lines.insert(0, t("memory_mcp.stale_warning", count=stale_count))
        lines.extend(item_lines)
        output, was_truncated = policy.MEMORY_REDACTION.sanitize_output(
            "\n".join(lines),
            hint="請縮小 top_k 或使用更精準的關鍵字。",
        )
        AUDIT.log(
            "memory_search",
            cmd_desc,
            target=target,
            status="TRUNCATED" if was_truncated else "OK",
            detail=f"hits={len(hits)}",
        )
        return output
    except Exception as exc:
        return _format_tool_error("memory_search", cmd_desc, exc)


def memory_retrieve_context(
    scope: str = "workspace",
    max_items: int = policy.MAX_RETRIEVE_ITEMS,
) -> str:
    """列出指定範圍的近期記憶清單（預設僅限當前 workspace，並受筆數與字元上限保護）。"""
    if not policy.is_memory_enabled():
        AUDIT.log("memory_retrieve_context", "LIST", status="DISABLED")
        return t("memory_mcp.disabled")

    cmd_desc = "LIST"
    try:
        clean_scope = policy.validate_scope(scope, allow_all=True)
        target = _audit_scope(clean_scope)
        clean_max = validate_positive_int(max_items, "max_items", max_val=policy.MAX_RETRIEVE_ITEMS)
        entries = STORE.list_entries(clean_scope)
        if not entries:
            AUDIT.log("memory_retrieve_context", cmd_desc, target=target, status="OK", detail="empty")
            return t("memory_mcp.empty", scope=clean_scope)

        shown = entries[:clean_max]
        lines = [t("memory_mcp.retrieve_header", scope=clean_scope, shown=len(shown), total=len(entries))]
        item_lines, stale_count = _format_entries_with_staleness(shown)
        if stale_count > 0:
            lines.insert(0, t("memory_mcp.stale_warning", count=stale_count))
        lines.extend(item_lines)
        output, was_truncated = policy.MEMORY_REDACTION.sanitize_output(
            "\n".join(lines),
            hint="請改用 memory_search 並縮小範圍。",
        )
        AUDIT.log(
            "memory_retrieve_context",
            cmd_desc,
            target=target,
            status="TRUNCATED" if was_truncated else "OK",
            detail=f"shown={len(shown)}/{len(entries)}",
        )
        return output
    except Exception as exc:
        return _format_tool_error("memory_retrieve_context", cmd_desc, exc)


def memory_delete_fact(key: str, scope: str = "workspace") -> str:
    """從指定範圍刪除特定鍵名的記憶。"""
    if not policy.is_memory_enabled():
        AUDIT.log("memory_delete_fact", "DELETE", status="DISABLED")
        return t("memory_mcp.disabled")

    cmd_desc = "DELETE"
    try:
        clean_scope = policy.validate_scope(scope, allow_all=False)
        clean_key = policy.validate_key(key)
        target = _audit_scope(clean_scope)

        removed = STORE.delete(clean_scope, clean_key)
        AUDIT.log(
            "memory_delete_fact",
            cmd_desc,
            target=target,
            status="OK",
            detail="deleted" if removed else "not_found",
        )
        if removed:
            return t("memory_mcp.deleted", scope=clean_scope, key=clean_key)
        return t("memory_mcp.delete_not_found", scope=clean_scope, key=clean_key)
    except Exception as exc:
        return _format_tool_error("memory_delete_fact", cmd_desc, exc)


def register(mcp_server: Any) -> None:
    """註冊長期記憶工具至 MCPServer。"""
    for fn in (
        memory_store_fact,
        memory_search,
        memory_retrieve_context,
        memory_delete_fact,
    ):
        mcp_server.tool()(fn)


mcp = create_mcp_server("memory", [register])
