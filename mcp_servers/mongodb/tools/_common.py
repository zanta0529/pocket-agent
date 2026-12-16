"""MongoDB MCP 工具群組共用輔助與 Template Method 執行包裝器。"""

import os
from collections.abc import Callable
from typing import Any

from mcp_servers._shared import (
    DEFAULT_REDACTION_POLICY,
    ConnAuthError,
    clean_param,
    t,
)
from mcp_servers._shared import (
    truncate_text as truncate_text,
)
from mcp_servers.mongodb.adapter import MONGODB_ADAPTER
from mcp_servers.mongodb.query_guard import MONGO_QUERY_GUARD


def parse_mongo_target(collection: str, database: str) -> tuple[str, str]:
    """解析目標集合與資料庫（支援 db.collection 語法或分開指定，保留集合名內之點號）。"""
    clean_coll = (collection or "").strip().strip("'\"`")
    clean_db = clean_param(database)
    if clean_db:
        validated_db = MONGO_QUERY_GUARD.validate_database_name(clean_db, "database")
        validated_coll = MONGO_QUERY_GUARD.validate_collection_name(clean_coll, "collection") if clean_coll else ""
        return validated_db, validated_coll
    if clean_coll and "." in clean_coll:
        db_part, coll_part = clean_coll.split(".", 1)
        return (
            MONGO_QUERY_GUARD.validate_database_name(db_part, "database"),
            MONGO_QUERY_GUARD.validate_collection_name(coll_part, "collection"),
        )
    validated_coll = MONGO_QUERY_GUARD.validate_collection_name(clean_coll, "collection") if clean_coll else ""
    return "", validated_coll


def resolve_target_database(explicit_db: str, mongodb_database: str, default_db: str = "") -> str:
    """依「顯式參數 → 注入資料庫 → URI/預設資料庫 → 快取 → 環境變數」解析目標資料庫。"""
    return (
        explicit_db
        or clean_param(mongodb_database)
        or default_db
        or MONGODB_ADAPTER.cache.get("MONGODB_DATABASE")
        or clean_param(os.getenv("MONGODB_DATABASE"))
    )


def is_mongo_permission_error(exc: Exception) -> bool:
    """區分 MongoDB 授權不足（code 13）與連線認證失敗，避免權限不足時誤清憑證快取。"""
    if getattr(exc, "code", None) == 13:
        return True
    msg = str(exc).lower()
    return (
        "not authorized" in msg
        or "unauthorized" in msg
        or "requires authentication" in msg
        or "command listdatabases requires" in msg
    )


def format_mongo_error(
    tool_name: str,
    exc: Exception,
    *,
    op: str,
    target: str,
    status: str = "ERROR",
    message_key: str = "",
) -> str:
    """記錄集中化稽核日誌並回傳經機密遮罩之 [ERROR] 訊息。"""
    safe_err = DEFAULT_REDACTION_POLICY.redact(str(exc))
    MONGODB_ADAPTER.audit.log(tool_name, op, target=target, status=status, detail=safe_err)
    if message_key and not isinstance(exc, ConnAuthError):
        return f"[ERROR] {t(message_key, error=safe_err)}"
    if safe_err.startswith("[ERROR]"):
        return safe_err
    return f"[ERROR] {safe_err}"


def run_readonly_tool(
    tool_name: str,
    fn: Callable[[Any, str, str], str],
    *,
    op_hint: str,
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
    explicit_db: str = "",
    error_key: str = "",
) -> str:
    """唯讀工具標準執行樣板：建立連線 → 解析目標庫 → 執行回呼 → 稽核與遮罩錯誤 → 安全關閉連線。"""
    client = None
    audit_target = MONGODB_ADAPTER.format_audit_target(
        mongodb_host,
        mongodb_port,
        mongodb_user,
        explicit_db or mongodb_database,
        mongodb_uri,
    )
    try:
        client, default_db = MONGODB_ADAPTER.connect(
            mongodb_host,
            mongodb_port,
            mongodb_user,
            mongodb_password,
            mongodb_database,
            mongodb_uri,
        )
        target_db = resolve_target_database(explicit_db, mongodb_database, default_db)
        audit_target = MONGODB_ADAPTER.format_audit_target(
            mongodb_host,
            mongodb_port,
            mongodb_user,
            target_db,
            mongodb_uri,
        )
        return fn(client, target_db, audit_target)
    except ConnAuthError as exc:
        return format_mongo_error(
            tool_name,
            exc,
            op=op_hint,
            target=audit_target,
            status="AUTH_FAIL",
        )
    except Exception as exc:
        return format_mongo_error(
            tool_name,
            exc,
            op=op_hint,
            target=audit_target,
            status="ERROR",
            message_key=error_key,
        )
    finally:
        MONGODB_ADAPTER.close_safely(client)
