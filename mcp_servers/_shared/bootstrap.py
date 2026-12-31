"""MCP 伺服器啟動輔助、常數載入與多語系降級模組。"""

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def ensure_project_paths() -> Path:
    """確保專案根目錄與 src/ 位於 sys.path，支援獨立執行與 --internal-mcp-server 模式。"""
    repo_root = Path(__file__).resolve().parent.parent.parent
    src_dir = repo_root / "src"
    for candidate in (repo_root, src_dir):
        if candidate.is_dir():
            text = str(candidate)
            if text not in sys.path:
                sys.path.insert(0, text)
    return repo_root


ensure_project_paths()


class ConnAuthError(RuntimeError):
    """表示連線參數驗證失敗、憑證缺失或遠端認證失敗（供上層識別 [CONN_AUTH] 並清除快取）。"""


@dataclass(frozen=True)
class McpConstants:
    """集中管理 MCP 伺服器常用上限與門檻常數（優先讀取 pocket_agent.system.constants）。"""

    max_output_chars: int = 12000
    network_timeout_sec: float = 15.0
    max_redirects: int = 5
    max_response_bytes: int = 2 * 1024 * 1024
    max_capture_bytes: int = 1024 * 1024
    db_health_max_tables: int = 500
    mysql_check_table_max_bytes: int = 2 * 1024 * 1024 * 1024
    sqlite_quick_check_max_bytes: int = 500 * 1024 * 1024
    db_fragmentation_warn_ratio: float = 0.20
    db_fragmentation_min_free_bytes: int = 10 * 1024 * 1024
    db_autoinc_warn_ratio: float = 0.75
    netdiag_default_timeout_sec: float = 10.0
    netdiag_min_timeout_sec: float = 3.0
    netdiag_max_timeout_sec: float = 15.0
    netdiag_max_samples: int = 3
    netdiag_max_header_value_chars: int = 512
    netdiag_dns_max_nameservers: int = 4
    netdiag_dns_max_cname_hops: int = 10
    netdiag_default_allowed_ports: tuple[int, ...] = (80, 443, 8080, 8443)
    netdiag_cert_expiry_warn_days: int = 30
    rhel_creds_cache_ttl_sec: float = 600.0
    rhel_default_connect_timeout_sec: int = 10
    rhel_min_connect_timeout_sec: int = 3
    rhel_max_connect_timeout_sec: int = 60
    rhel_cmd_extra_timeout_sec: int = 15
    rhel_min_cmd_timeout_sec: int = 5
    rhel_max_cmd_timeout_sec: int = 120
    rhel_max_batch_services: int = 10
    rhel_max_cert_files: int = 30
    rhel_max_check_paths: int = 15
    rhel_max_pkg_config_files: int = 50
    rhel_max_extra_allowed_paths: int = 20
    win_rdp_creds_cache_ttl_sec: float = 600.0
    win_rdp_default_timeout_sec: int = 60
    win_rdp_min_timeout_sec: int = 5
    win_rdp_max_timeout_sec: int = 60
    win_rdp_default_width: int = 1280
    win_rdp_default_height: int = 800
    win_rdp_min_width: int = 640
    win_rdp_max_width: int = 3840
    win_rdp_min_height: int = 480
    win_rdp_max_height: int = 2160
    win_rdp_default_auth_level: int = 2
    browser_default_timeout_ms: int = 15_000
    browser_min_timeout_ms: int = 3_000
    browser_max_timeout_ms: int = 60_000
    browser_wait_default_timeout_sec: float = 10.0
    browser_wait_min_timeout_sec: float = 1.0
    browser_wait_max_timeout_sec: float = 30.0
    browser_scroll_default_px: int = 600
    browser_scroll_min_px: int = 100
    browser_scroll_max_px: int = 3_000
    browser_snapshot_max_label_chars: int = 80
    browser_max_tracked_dialogs: int = 20
    mysql_creds_cache_ttl_sec: float = 600.0
    mysql_default_connect_timeout_sec: int = 10
    mysql_min_connect_timeout_sec: int = 3
    mysql_max_connect_timeout_sec: int = 60
    mysql_default_query_timeout_ms: int = 10_000
    mysql_min_query_timeout_ms: int = 1_000
    mysql_max_query_timeout_ms: int = 60_000
    mysql_processlist_max_rows: int = 50
    mysql_processlist_info_max_chars: int = 200
    mssql_creds_cache_ttl_sec: float = 600.0
    mssql_default_connect_timeout_sec: int = 10
    mssql_min_connect_timeout_sec: int = 3
    mssql_max_connect_timeout_sec: int = 60
    mssql_default_query_timeout_sec: int = 15
    mssql_min_query_timeout_sec: int = 3
    mssql_max_query_timeout_sec: int = 120
    mssql_default_lock_timeout_ms: int = 5_000
    mssql_min_lock_timeout_ms: int = 1_000
    mssql_max_lock_timeout_ms: int = 30_000
    mssql_active_requests_max_rows: int = 50
    mssql_active_requests_info_max_chars: int = 200
    mssql_missing_index_default_top: int = 20
    mssql_missing_index_max_top: int = 50
    mssql_backup_warn_days: int = 7
    mongodb_creds_cache_ttl_sec: float = 600.0
    mongodb_default_connect_timeout_sec: int = 10
    mongodb_min_connect_timeout_sec: int = 3
    mongodb_max_connect_timeout_sec: int = 60
    mongodb_default_query_timeout_ms: int = 10_000
    mongodb_min_query_timeout_ms: int = 1_000
    mongodb_max_query_timeout_ms: int = 60_000
    mongodb_find_default_limit: int = 50
    mongodb_find_max_limit: int = 500
    mongodb_find_max_skip: int = 100_000
    mongodb_schema_sample_default: int = 100
    mongodb_schema_sample_max: int = 500
    mongodb_max_pipeline_stages: int = 20
    mongodb_max_query_depth: int = 12
    mongodb_max_regex_length: int = 500
    mongodb_current_op_max_rows: int = 50
    mongodb_current_op_info_max_chars: int = 200
    mongodb_index_usage_default_top: int = 20
    mongodb_index_usage_max_top: int = 50
    mongodb_slow_query_default_top: int = 20
    mongodb_slow_query_max_top: int = 50
    mongodb_avg_doc_size_warn_bytes: int = 2 * 1024 * 1024
    mongodb_large_coll_min_docs: int = 10_000
    mongodb_max_indexes_warn: int = 10
    mongodb_wt_cache_warn_ratio: float = 0.80
    mongodb_wt_dirty_warn_ratio: float = 0.05
    mongodb_oplog_warn_hours: float = 24.0
    sqlite_creds_cache_ttl_sec: float = 600.0
    sqlite_default_query_timeout_sec: int = 15
    sqlite_min_query_timeout_sec: int = 1
    sqlite_max_query_timeout_sec: int = 120
    sqlite_default_busy_timeout_sec: int = 5
    sqlite_min_busy_timeout_sec: int = 1
    sqlite_max_busy_timeout_sec: int = 30
    sqlite_fk_check_max_violations: int = 50
    sqlite_quick_check_max_errors: int = 10
    sqlite_table_stats_default_top: int = 20
    sqlite_table_stats_max_top: int = 50
    sqlite_dbstat_max_bytes: int = 500 * 1024 * 1024
    sqlite_dbstat_min_warn_bytes: int = 1024 * 1024
    sqlite_overflow_warn_ratio: float = 0.15
    sqlite_intra_page_unused_warn_ratio: float = 0.30
    sqlite_low_cardinality_min_rows: int = 1000
    sqlite_low_cardinality_dup_ratio: float = 0.50
    github_job_log_max_download_bytes: int = 10 * 1024 * 1024
    github_job_log_default_tail_lines: int = 200
    github_job_log_max_tail_lines: int = 1000
    memory_max_entries_per_scope: int = 200
    memory_max_key_chars: int = 120
    memory_max_value_chars: int = 1000
    memory_default_top_k: int = 5
    memory_max_top_k: int = 20
    memory_max_retrieve_items: int = 50
    memory_max_file_bytes: int = 512 * 1024
    memory_max_tracked_files: int = 8
    memory_tracked_file_max_bytes: int = 2 * 1024 * 1024
    log_file_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 3


def load_constants() -> McpConstants:
    """載入系統中央常數；獨立執行無法匯入 pocket_agent 時自動降級為安全預設值。"""
    try:
        from pocket_agent.system import constants as sys_const

        return McpConstants(
            max_output_chars=sys_const.DEFAULT_TOOL_OUTPUT_CHARS,
            network_timeout_sec=sys_const.DEFAULT_NETWORK_TIMEOUT_SEC,
            max_redirects=sys_const.DEFAULT_MAX_REDIRECTS,
            max_response_bytes=sys_const.MAX_RESPONSE_BYTES,
            max_capture_bytes=sys_const.DEFAULT_PROCESS_BUFFER_BYTES,
            db_health_max_tables=sys_const.DB_HEALTH_MAX_TABLES,
            mysql_check_table_max_bytes=sys_const.MYSQL_CHECK_TABLE_MAX_BYTES,
            sqlite_quick_check_max_bytes=sys_const.SQLITE_QUICK_CHECK_MAX_BYTES,
            db_fragmentation_warn_ratio=sys_const.DB_FRAGMENTATION_WARN_RATIO,
            db_fragmentation_min_free_bytes=sys_const.DB_FRAGMENTATION_MIN_FREE_BYTES,
            db_autoinc_warn_ratio=sys_const.DB_AUTOINC_WARN_RATIO,
            netdiag_default_timeout_sec=sys_const.NETDIAG_DEFAULT_TIMEOUT_SEC,
            netdiag_min_timeout_sec=sys_const.NETDIAG_MIN_TIMEOUT_SEC,
            netdiag_max_timeout_sec=sys_const.NETDIAG_MAX_TIMEOUT_SEC,
            netdiag_max_samples=sys_const.NETDIAG_MAX_SAMPLES,
            netdiag_max_header_value_chars=sys_const.NETDIAG_MAX_HEADER_VALUE_CHARS,
            netdiag_dns_max_nameservers=sys_const.NETDIAG_DNS_MAX_NAMESERVERS,
            netdiag_dns_max_cname_hops=sys_const.NETDIAG_DNS_MAX_CNAME_HOPS,
            netdiag_default_allowed_ports=sys_const.NETDIAG_DEFAULT_ALLOWED_PORTS,
            netdiag_cert_expiry_warn_days=sys_const.NETDIAG_CERT_EXPIRY_WARN_DAYS,
            rhel_creds_cache_ttl_sec=sys_const.RHEL_CREDS_CACHE_TTL_SEC,
            rhel_default_connect_timeout_sec=sys_const.RHEL_DEFAULT_CONNECT_TIMEOUT_SEC,
            rhel_min_connect_timeout_sec=sys_const.RHEL_MIN_CONNECT_TIMEOUT_SEC,
            rhel_max_connect_timeout_sec=sys_const.RHEL_MAX_CONNECT_TIMEOUT_SEC,
            rhel_cmd_extra_timeout_sec=sys_const.RHEL_CMD_EXTRA_TIMEOUT_SEC,
            rhel_min_cmd_timeout_sec=sys_const.RHEL_MIN_CMD_TIMEOUT_SEC,
            rhel_max_cmd_timeout_sec=sys_const.RHEL_MAX_CMD_TIMEOUT_SEC,
            rhel_max_batch_services=sys_const.RHEL_MAX_BATCH_SERVICES,
            rhel_max_cert_files=sys_const.RHEL_MAX_CERT_FILES,
            rhel_max_check_paths=sys_const.RHEL_MAX_CHECK_PATHS,
            rhel_max_pkg_config_files=sys_const.RHEL_MAX_PKG_CONFIG_FILES,
            rhel_max_extra_allowed_paths=sys_const.RHEL_MAX_EXTRA_ALLOWED_PATHS,
            win_rdp_creds_cache_ttl_sec=sys_const.WIN_RDP_CREDS_CACHE_TTL_SEC,
            win_rdp_default_timeout_sec=sys_const.WIN_RDP_DEFAULT_TIMEOUT_SEC,
            win_rdp_min_timeout_sec=sys_const.WIN_RDP_MIN_TIMEOUT_SEC,
            win_rdp_max_timeout_sec=sys_const.WIN_RDP_MAX_TIMEOUT_SEC,
            win_rdp_default_width=sys_const.WIN_RDP_DEFAULT_WIDTH,
            win_rdp_default_height=sys_const.WIN_RDP_DEFAULT_HEIGHT,
            win_rdp_min_width=sys_const.WIN_RDP_MIN_WIDTH,
            win_rdp_max_width=sys_const.WIN_RDP_MAX_WIDTH,
            win_rdp_min_height=sys_const.WIN_RDP_MIN_HEIGHT,
            win_rdp_max_height=sys_const.WIN_RDP_MAX_HEIGHT,
            win_rdp_default_auth_level=sys_const.WIN_RDP_DEFAULT_AUTH_LEVEL,
            browser_default_timeout_ms=sys_const.BROWSER_DEFAULT_TIMEOUT_MS,
            browser_min_timeout_ms=sys_const.BROWSER_MIN_TIMEOUT_MS,
            browser_max_timeout_ms=sys_const.BROWSER_MAX_TIMEOUT_MS,
            browser_wait_default_timeout_sec=sys_const.BROWSER_WAIT_DEFAULT_TIMEOUT_SEC,
            browser_wait_min_timeout_sec=sys_const.BROWSER_WAIT_MIN_TIMEOUT_SEC,
            browser_wait_max_timeout_sec=sys_const.BROWSER_WAIT_MAX_TIMEOUT_SEC,
            browser_scroll_default_px=sys_const.BROWSER_SCROLL_DEFAULT_PX,
            browser_scroll_min_px=sys_const.BROWSER_SCROLL_MIN_PX,
            browser_scroll_max_px=sys_const.BROWSER_SCROLL_MAX_PX,
            browser_snapshot_max_label_chars=sys_const.BROWSER_SNAPSHOT_MAX_LABEL_CHARS,
            browser_max_tracked_dialogs=sys_const.BROWSER_MAX_TRACKED_DIALOGS,
            mysql_creds_cache_ttl_sec=sys_const.MYSQL_CREDS_CACHE_TTL_SEC,
            mysql_default_connect_timeout_sec=sys_const.MYSQL_DEFAULT_CONNECT_TIMEOUT_SEC,
            mysql_min_connect_timeout_sec=sys_const.MYSQL_MIN_CONNECT_TIMEOUT_SEC,
            mysql_max_connect_timeout_sec=sys_const.MYSQL_MAX_CONNECT_TIMEOUT_SEC,
            mysql_default_query_timeout_ms=sys_const.MYSQL_DEFAULT_QUERY_TIMEOUT_MS,
            mysql_min_query_timeout_ms=sys_const.MYSQL_MIN_QUERY_TIMEOUT_MS,
            mysql_max_query_timeout_ms=sys_const.MYSQL_MAX_QUERY_TIMEOUT_MS,
            mysql_processlist_max_rows=sys_const.MYSQL_PROCESSLIST_MAX_ROWS,
            mysql_processlist_info_max_chars=sys_const.MYSQL_PROCESSLIST_INFO_MAX_CHARS,
            mssql_creds_cache_ttl_sec=sys_const.MSSQL_CREDS_CACHE_TTL_SEC,
            mssql_default_connect_timeout_sec=sys_const.MSSQL_DEFAULT_CONNECT_TIMEOUT_SEC,
            mssql_min_connect_timeout_sec=sys_const.MSSQL_MIN_CONNECT_TIMEOUT_SEC,
            mssql_max_connect_timeout_sec=sys_const.MSSQL_MAX_CONNECT_TIMEOUT_SEC,
            mssql_default_query_timeout_sec=sys_const.MSSQL_DEFAULT_QUERY_TIMEOUT_SEC,
            mssql_min_query_timeout_sec=sys_const.MSSQL_MIN_QUERY_TIMEOUT_SEC,
            mssql_max_query_timeout_sec=sys_const.MSSQL_MAX_QUERY_TIMEOUT_SEC,
            mssql_default_lock_timeout_ms=sys_const.MSSQL_DEFAULT_LOCK_TIMEOUT_MS,
            mssql_min_lock_timeout_ms=sys_const.MSSQL_MIN_LOCK_TIMEOUT_MS,
            mssql_max_lock_timeout_ms=sys_const.MSSQL_MAX_LOCK_TIMEOUT_MS,
            mssql_active_requests_max_rows=sys_const.MSSQL_ACTIVE_REQUESTS_MAX_ROWS,
            mssql_active_requests_info_max_chars=sys_const.MSSQL_ACTIVE_REQUESTS_INFO_MAX_CHARS,
            mssql_missing_index_default_top=sys_const.MSSQL_MISSING_INDEX_DEFAULT_TOP,
            mssql_missing_index_max_top=sys_const.MSSQL_MISSING_INDEX_MAX_TOP,
            mssql_backup_warn_days=sys_const.MSSQL_BACKUP_WARN_DAYS,
            mongodb_creds_cache_ttl_sec=sys_const.MONGODB_CREDS_CACHE_TTL_SEC,
            mongodb_default_connect_timeout_sec=sys_const.MONGODB_DEFAULT_CONNECT_TIMEOUT_SEC,
            mongodb_min_connect_timeout_sec=sys_const.MONGODB_MIN_CONNECT_TIMEOUT_SEC,
            mongodb_max_connect_timeout_sec=sys_const.MONGODB_MAX_CONNECT_TIMEOUT_SEC,
            mongodb_default_query_timeout_ms=sys_const.MONGODB_DEFAULT_QUERY_TIMEOUT_MS,
            mongodb_min_query_timeout_ms=sys_const.MONGODB_MIN_QUERY_TIMEOUT_MS,
            mongodb_max_query_timeout_ms=sys_const.MONGODB_MAX_QUERY_TIMEOUT_MS,
            mongodb_find_default_limit=sys_const.MONGODB_FIND_DEFAULT_LIMIT,
            mongodb_find_max_limit=sys_const.MONGODB_FIND_MAX_LIMIT,
            mongodb_find_max_skip=sys_const.MONGODB_FIND_MAX_SKIP,
            mongodb_schema_sample_default=sys_const.MONGODB_SCHEMA_SAMPLE_DEFAULT,
            mongodb_schema_sample_max=sys_const.MONGODB_SCHEMA_SAMPLE_MAX,
            mongodb_max_pipeline_stages=sys_const.MONGODB_MAX_PIPELINE_STAGES,
            mongodb_max_query_depth=sys_const.MONGODB_MAX_QUERY_DEPTH,
            mongodb_max_regex_length=sys_const.MONGODB_MAX_REGEX_LENGTH,
            mongodb_current_op_max_rows=sys_const.MONGODB_CURRENT_OP_MAX_ROWS,
            mongodb_current_op_info_max_chars=sys_const.MONGODB_CURRENT_OP_INFO_MAX_CHARS,
            mongodb_index_usage_default_top=sys_const.MONGODB_INDEX_USAGE_DEFAULT_TOP,
            mongodb_index_usage_max_top=sys_const.MONGODB_INDEX_USAGE_MAX_TOP,
            mongodb_slow_query_default_top=sys_const.MONGODB_SLOW_QUERY_DEFAULT_TOP,
            mongodb_slow_query_max_top=sys_const.MONGODB_SLOW_QUERY_MAX_TOP,
            mongodb_avg_doc_size_warn_bytes=sys_const.MONGODB_AVG_DOC_SIZE_WARN_BYTES,
            mongodb_large_coll_min_docs=sys_const.MONGODB_LARGE_COLL_MIN_DOCS,
            mongodb_max_indexes_warn=sys_const.MONGODB_MAX_INDEXES_WARN,
            mongodb_wt_cache_warn_ratio=sys_const.MONGODB_WT_CACHE_WARN_RATIO,
            mongodb_wt_dirty_warn_ratio=sys_const.MONGODB_WT_DIRTY_WARN_RATIO,
            mongodb_oplog_warn_hours=sys_const.MONGODB_OPLOG_WARN_HOURS,
            sqlite_creds_cache_ttl_sec=sys_const.SQLITE_CREDS_CACHE_TTL_SEC,
            sqlite_default_query_timeout_sec=sys_const.SQLITE_DEFAULT_QUERY_TIMEOUT_SEC,
            sqlite_min_query_timeout_sec=sys_const.SQLITE_MIN_QUERY_TIMEOUT_SEC,
            sqlite_max_query_timeout_sec=sys_const.SQLITE_MAX_QUERY_TIMEOUT_SEC,
            sqlite_default_busy_timeout_sec=sys_const.SQLITE_DEFAULT_BUSY_TIMEOUT_SEC,
            sqlite_min_busy_timeout_sec=sys_const.SQLITE_MIN_BUSY_TIMEOUT_SEC,
            sqlite_max_busy_timeout_sec=sys_const.SQLITE_MAX_BUSY_TIMEOUT_SEC,
            sqlite_fk_check_max_violations=sys_const.SQLITE_FK_CHECK_MAX_VIOLATIONS,
            sqlite_quick_check_max_errors=sys_const.SQLITE_QUICK_CHECK_MAX_ERRORS,
            sqlite_table_stats_default_top=sys_const.SQLITE_TABLE_STATS_DEFAULT_TOP,
            sqlite_table_stats_max_top=sys_const.SQLITE_TABLE_STATS_MAX_TOP,
            sqlite_dbstat_max_bytes=sys_const.SQLITE_DBSTAT_MAX_BYTES,
            sqlite_dbstat_min_warn_bytes=sys_const.SQLITE_DBSTAT_MIN_WARN_BYTES,
            sqlite_overflow_warn_ratio=sys_const.SQLITE_OVERFLOW_WARN_RATIO,
            sqlite_intra_page_unused_warn_ratio=sys_const.SQLITE_INTRA_PAGE_UNUSED_WARN_RATIO,
            sqlite_low_cardinality_min_rows=sys_const.SQLITE_LOW_CARDINALITY_MIN_ROWS,
            sqlite_low_cardinality_dup_ratio=sys_const.SQLITE_LOW_CARDINALITY_DUP_RATIO,
            github_job_log_max_download_bytes=sys_const.GITHUB_JOB_LOG_MAX_DOWNLOAD_BYTES,
            github_job_log_default_tail_lines=sys_const.GITHUB_JOB_LOG_DEFAULT_TAIL_LINES,
            github_job_log_max_tail_lines=sys_const.GITHUB_JOB_LOG_MAX_TAIL_LINES,
            memory_max_entries_per_scope=sys_const.MEMORY_MAX_ENTRIES_PER_SCOPE,
            memory_max_key_chars=sys_const.MEMORY_MAX_KEY_CHARS,
            memory_max_value_chars=sys_const.MEMORY_MAX_VALUE_CHARS,
            memory_default_top_k=sys_const.MEMORY_DEFAULT_TOP_K,
            memory_max_top_k=sys_const.MEMORY_MAX_TOP_K,
            memory_max_retrieve_items=sys_const.MEMORY_MAX_RETRIEVE_ITEMS,
            memory_max_file_bytes=sys_const.MEMORY_MAX_FILE_BYTES,
            memory_max_tracked_files=sys_const.MEMORY_MAX_TRACKED_FILES,
            memory_tracked_file_max_bytes=sys_const.MEMORY_TRACKED_FILE_MAX_BYTES,
            log_file_max_bytes=sys_const.LOG_FILE_MAX_BYTES,
            log_backup_count=sys_const.LOG_BACKUP_COUNT,
        )
    except ImportError:
        return McpConstants()


CONSTANTS = load_constants()


def get_mcp_server_class() -> type[Any]:
    """取得官方 MCP 2.x MCPServer 類別；舊環境降級至 FastMCP。"""
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP

        return FastMCP


def is_standalone_mode() -> bool:
    """判斷是否以獨立 MCP 模式啟動（CLI 旗標 --standalone 或環境變數 MCP_STANDALONE=1/true）。"""
    if "--standalone" in sys.argv[1:]:
        return True
    raw = (os.getenv("MCP_STANDALONE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


_MCP_LOCALE_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def clear_mcp_locale_cache() -> None:
    """清除 MCP 多語系快取（供測試或語系切換時重載）。"""
    _MCP_LOCALE_CACHE.clear()


def _resolve_mcp_locale() -> str:
    try:
        from pocket_agent.system.i18n import get_locale

        locale = (get_locale() or "").strip()
        if locale:
            return locale
    except ImportError:
        pass
    return (os.getenv("POCKET_AGENT_LANG") or "").strip() or "zh_TW"


def _iter_mcp_locale_files(locales_override: str, lang: str) -> list[Path]:
    if locales_override:
        base_dir = Path(locales_override).expanduser()
        if not base_dir.is_dir():
            return []
        files: list[Path] = []
        direct = base_dir / f"{lang}.json"
        if direct.is_file():
            files.append(direct)
        for pattern in (f"*/locales/{lang}.json", f"*/{lang}.json"):
            files.extend(p for p in sorted(base_dir.glob(pattern)) if p.is_file())
        lang_dir = base_dir / lang
        if lang_dir.is_dir():
            files.extend(p for p in sorted(lang_dir.rglob("*.json")) if p.is_file())
        return files

    mcp_servers_root = Path(__file__).resolve().parent.parent
    return [p for p in sorted(mcp_servers_root.glob(f"*/locales/{lang}.json")) if p.is_file()]


def _load_mcp_locales(lang: str) -> dict[str, Any]:
    locales_override = (os.getenv("MCP_LOCALES_DIR") or "").strip()
    cache_key = (locales_override, lang)
    cached = _MCP_LOCALE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    merged: dict[str, Any] = {}
    for json_path in _iter_mcp_locale_files(locales_override, lang):
        try:
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(loaded, dict):
            merged.update(loaded)
    _MCP_LOCALE_CACHE[cache_key] = merged
    return merged


def _lookup_nested(data: dict[str, Any], key: str) -> str | None:
    cur: Any = data
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur if isinstance(cur, str) else None


def t(key: str, /, **kwargs: Any) -> str:
    """從各 MCP 伺服器專屬 locales/<lang>.json 讀取翻譯文字；整合模式同步遵循主程式語系。"""
    lang = _resolve_mcp_locale()
    template = _lookup_nested(_load_mcp_locales(lang), key)
    if template is None and lang != "zh_TW":
        template = _lookup_nested(_load_mcp_locales("zh_TW"), key)
    if template is None:
        return key
    if kwargs:
        try:
            return template.format(**kwargs)
        except (KeyError, ValueError, IndexError) as _:
            return template
    return template
