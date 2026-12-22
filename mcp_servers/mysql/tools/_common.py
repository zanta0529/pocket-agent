"""MySQL MCP 工具群組共用輔助與 Template Method 執行包裝器。"""

import os
from collections.abc import Callable
from typing import Any

from mcp_servers._shared import (
    clean_param,
    format_db_tool_error,
    run_readonly_db_tool,
    validate_identifier,
)
from mcp_servers._shared import (
    truncate_text as truncate_text,
)
from mcp_servers.mysql.adapter import MYSQL_ADAPTER

SYSTEM_SCHEMAS_SQL = "('information_schema', 'performance_schema', 'mysql', 'sys')"


def parse_mysql_target(table_name: str, database: str) -> tuple[str, str]:
    """解析 table_name（支援 schema.table）與 database 並嚴格驗證識別字。"""
    clean_tbl = (table_name or "").strip().strip("'\"`")
    clean_db = clean_param(database)
    if clean_tbl and "." in clean_tbl:
        schema_part, tbl_part = clean_tbl.split(".", 1)
        return (
            validate_identifier(schema_part.strip("`'\""), "schema_name"),
            validate_identifier(tbl_part.strip("`'\""), "table_name"),
        )
    validated_schema = validate_identifier(clean_db, "database") if clean_db else ""
    validated_tbl = validate_identifier(clean_tbl, "table_name") if clean_tbl else ""
    return validated_schema, validated_tbl


def resolve_target_schema(explicit_schema: str, mysql_database: str) -> str:
    """依「顯式參數 → 注入資料庫 → 快取 → 環境變數」解析生效的目標資料庫。"""
    return (
        explicit_schema
        or clean_param(mysql_database)
        or MYSQL_ADAPTER.cache.get("MYSQL_DATABASE")
        or clean_param(os.getenv("MYSQL_DATABASE"))
    )


def format_mysql_error(
    tool_name: str,
    exc: Exception,
    *,
    sql: str,
    target: str,
    status: str = "ERROR",
    message_key: str = "",
) -> str:
    """記錄集中化稽核日誌並回傳經機密遮罩之 [ERROR] 訊息。"""
    return format_db_tool_error(
        MYSQL_ADAPTER.audit,
        tool_name,
        exc,
        sql=sql,
        target=target,
        status=status,
        message_key=message_key,
    )


def run_readonly_tool(
    tool_name: str,
    fn: Callable[[Any, str, str], str],
    *,
    sql_hint: str,
    mysql_host: str = "",
    mysql_port: str = "",
    mysql_user: str = "",
    mysql_password: str = "",
    mysql_database: str = "",
    explicit_schema: str = "",
    error_key: str = "",
) -> str:
    """唯讀工具標準執行樣板：建立連線 → 執行回呼 → 稽核與遮罩錯誤 → 強制 rollback/close。"""
    return run_readonly_db_tool(
        adapter=MYSQL_ADAPTER,
        tool_name=tool_name,
        fn=fn,
        sql_hint=sql_hint,
        host=mysql_host,
        port=mysql_port,
        user=mysql_user,
        password=mysql_password,
        database=mysql_database,
        explicit_target=explicit_schema,
        resolve_target_fn=resolve_target_schema,
        error_key=error_key,
    )
