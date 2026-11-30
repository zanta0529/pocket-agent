"""單元測試：驗證系統參數集中管理常數 (constants.py) 的完整性與各模組一致性。"""

from pocket_agent.core import compaction, context_budget, spillover
from pocket_agent.core.agent import DEFAULT_MAX_TOOL_ROUNDS
from pocket_agent.system import config, constants
from pocket_agent.tools import fs, repo_map, shell, web


def test_constants_values_and_types():
    """驗證 constants.py 中的基礎數值與型別符合設計意圖。"""
    assert constants.DEFAULT_TOOL_OUTPUT_CHARS == 12000
    assert constants.DEFAULT_PROCESS_BUFFER_BYTES == 1024 * 1024
    assert constants.MAX_READ_FILE_BYTES == 10 * 1024 * 1024
    assert constants.MAX_FILE_SEARCH_SIZE_BYTES == 5 * 1024 * 1024
    assert constants.MAX_RESPONSE_BYTES == 2 * 1024 * 1024
    assert constants.DEFAULT_READ_FILE_LINES == 500
    assert constants.DEFAULT_SEARCH_MAX_RESULTS == 100
    assert constants.DEFAULT_NETWORK_TIMEOUT_SEC == 15.0
    assert constants.DEFAULT_MAX_REDIRECTS == 5
    assert constants.DEFAULT_WEB_CONTENT_MAX_CHARS == 15000
    assert constants.DEFAULT_CONTEXT_WINDOW == 128_000
    assert constants.DEFAULT_COMPACT_RATIO == 0.7
    assert constants.DEFAULT_COMPACT_TARGET_RATIO == 0.6
    assert constants.DEFAULT_TOOL_OUTPUT_RATIO == 0.08
    assert constants.CHARS_PER_TOKEN_ESTIMATE == 3
    assert constants.DEFAULT_KEEP_RECENT_OUTPUTS == 2
    assert constants.DEFAULT_SPILLOVER_HEAD_CHARS == 1500
    assert constants.DEFAULT_SPILLOVER_TAIL_CHARS == 1500
    assert constants.DEFAULT_COMPACTION_KEEP_MESSAGES == 6
    assert constants.DEFAULT_REPO_MAP_BUDGET_TOKENS == 1024
    assert constants.REPO_MAP_MAX_SCAN_FILES == 2_000
    assert constants.DEFAULT_CLI_TIMEOUT_SEC == 60
    assert constants.MAX_CLI_TIMEOUT_SEC == 600
    assert constants.DEFAULT_MAX_PARALLEL_SUBAGENTS == 3
    assert constants.DEFAULT_MAX_BACKGROUND_SUBAGENTS == 3
    assert constants.DEFAULT_MAX_BACKGROUND_JOB_HISTORY == 20
    assert constants.DEFAULT_BG_CHECK_MAX_WAIT_SEC == 30
    assert constants.DEFAULT_BG_JOB_TASK_PREVIEW_CHARS == 36

    # AI 模型供應商識別常數
    assert constants.PROVIDER_CEREBRAS == "cerebras"
    assert constants.PROVIDER_GEMINI == "gemini"
    assert constants.PROVIDER_GEMINI_OAUTH == "gemini_oauth"
    assert constants.PROVIDER_GROQ == "groq"
    assert constants.PROVIDER_MISTRAL == "mistral"
    assert constants.PROVIDER_OLLAMA == "ollama"
    assert constants.PROVIDER_OLLAMACLOUD == "ollamacloud"
    assert constants.PROVIDER_OPENAI == "openai"
    assert constants.PROVIDER_OPENAI_API == "openai-api"
    assert constants.PROVIDER_OPENROUTER == "openrouter"
    assert constants.PROVIDER_SAMBANOVA == "sambanova"

    # 憑證佔位符號常數
    assert constants.SECRET_PLACEHOLDER_KEYRING == "USE_KEYRING"
    assert constants.SECRET_PLACEHOLDER_ENCRYPTED == "USE_ENCRYPTED"
    assert constants.SECRET_PLACEHOLDERS == ("USE_KEYRING", "USE_ENCRYPTED")


def test_system_constants_container():
    """驗證 SystemConstants 容器類別預設值正確裝載。"""
    c = constants.SystemConstants()
    assert c.tool_output_chars == 12000
    assert c.process_buffer_bytes == 1024 * 1024
    assert c.read_file_lines == 500
    assert c.network_timeout_sec == 15.0


def test_default_config_maps_to_constants():
    """驗證 config.py 的 DEFAULT_CONFIG 正確引用 constants.py 的常數。"""
    sys_cfg = config.DEFAULT_CONFIG["system"]
    assert sys_cfg["tool_output_chars"] == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert sys_cfg["process_buffer_bytes"] == constants.DEFAULT_PROCESS_BUFFER_BYTES
    assert sys_cfg["read_file_lines"] == constants.DEFAULT_READ_FILE_LINES
    assert sys_cfg["cli_timeout_sec"] == constants.DEFAULT_CLI_TIMEOUT_SEC
    assert sys_cfg["spillover_head_chars"] == constants.DEFAULT_SPILLOVER_HEAD_CHARS
    assert sys_cfg["spillover_tail_chars"] == constants.DEFAULT_SPILLOVER_TAIL_CHARS
    assert sys_cfg["repo_map_budget"] == constants.DEFAULT_REPO_MAP_BUDGET_TOKENS
    assert sys_cfg["max_tool_rounds"] == constants.DEFAULT_MAX_TOOL_ROUNDS


def test_module_aliases_backward_compatibility():
    """驗證各業務與工具模組的舊變數別名正確對齊 constants.py。"""
    # tools/shell.py
    assert shell.MAX_OUTPUT == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert shell.MAX_OUTPUT_BYTES == constants.DEFAULT_PROCESS_BUFFER_BYTES

    # tools/fs.py
    assert fs.MAX_READ_LINES == constants.DEFAULT_READ_FILE_LINES
    assert fs.MAX_READ_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert fs.SEARCH_MAX_RESULTS == constants.DEFAULT_SEARCH_MAX_RESULTS

    # tools/web.py
    assert web.MAX_REDIRECTS == constants.DEFAULT_MAX_REDIRECTS
    assert web.MAX_RESPONSE_BYTES == constants.MAX_RESPONSE_BYTES

    # core/context_budget.py
    assert context_budget.DEFAULT_CONTEXT_WINDOW == constants.DEFAULT_CONTEXT_WINDOW
    assert context_budget.COMPACT_RATIO == constants.DEFAULT_COMPACT_RATIO
    assert context_budget.COMPACT_TARGET_RATIO == constants.DEFAULT_COMPACT_TARGET_RATIO
    assert context_budget.TOOL_OUTPUT_RATIO == constants.DEFAULT_TOOL_OUTPUT_RATIO
    assert context_budget.CHARS_PER_TOKEN == constants.CHARS_PER_TOKEN_ESTIMATE
    assert context_budget.KEEP_RECENT_OUTPUTS == constants.DEFAULT_KEEP_RECENT_OUTPUTS
    assert context_budget.DEFAULT_RESERVE_OUTPUT == constants.DEFAULT_RESERVE_OUTPUT_TOKENS
    assert context_budget.DEFAULT_SAFETY_MARGIN == constants.DEFAULT_SAFETY_MARGIN_TOKENS

    # core/spillover.py
    assert spillover.DEFAULT_HEAD_CHARS == constants.DEFAULT_SPILLOVER_HEAD_CHARS
    assert spillover.DEFAULT_TAIL_CHARS == constants.DEFAULT_SPILLOVER_TAIL_CHARS

    # core/compaction.py
    assert compaction.DEFAULT_COMPACTION_KEEP_MESSAGES == 6

    # tools/repo_map.py
    assert repo_map.DEFAULT_REPO_MAP_BUDGET == constants.DEFAULT_REPO_MAP_BUDGET_TOKENS

    # core/agent.py
    assert DEFAULT_MAX_TOOL_ROUNDS == constants.DEFAULT_MAX_TOOL_ROUNDS


def test_mcp_servers_output_chars_aligned():
    """驗證獨立 MCP 伺服器模組亦同步採用 12,000 字元上限與資料庫健康檢查安全閾值。"""
    from mcp_servers import browser_mcp, mssql_mcp, mysql_mcp, netdiag_mcp, rhel_mcp, sqlite_mcp, win_rdp_mcp
    from mcp_servers._shared import CONSTANTS

    assert CONSTANTS.max_output_chars == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert rhel_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert win_rdp_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert browser_mcp.MAX_TEXT == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert browser_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert CONSTANTS.browser_default_timeout_ms == constants.BROWSER_DEFAULT_TIMEOUT_MS == 15_000
    assert CONSTANTS.browser_wait_default_timeout_sec == constants.BROWSER_WAIT_DEFAULT_TIMEOUT_SEC == 10.0
    assert CONSTANTS.browser_scroll_default_px == constants.BROWSER_SCROLL_DEFAULT_PX == 600
    assert CONSTANTS.mysql_creds_cache_ttl_sec == constants.MYSQL_CREDS_CACHE_TTL_SEC == 600.0
    assert CONSTANTS.mysql_default_connect_timeout_sec == constants.MYSQL_DEFAULT_CONNECT_TIMEOUT_SEC == 10
    assert CONSTANTS.mysql_default_query_timeout_ms == constants.MYSQL_DEFAULT_QUERY_TIMEOUT_MS == 10_000
    assert CONSTANTS.mysql_processlist_max_rows == constants.MYSQL_PROCESSLIST_MAX_ROWS == 50
    assert CONSTANTS.mssql_creds_cache_ttl_sec == constants.MSSQL_CREDS_CACHE_TTL_SEC == 600.0
    assert CONSTANTS.mssql_default_connect_timeout_sec == constants.MSSQL_DEFAULT_CONNECT_TIMEOUT_SEC == 10
    assert CONSTANTS.mssql_default_query_timeout_sec == constants.MSSQL_DEFAULT_QUERY_TIMEOUT_SEC == 15
    assert CONSTANTS.mssql_default_lock_timeout_ms == constants.MSSQL_DEFAULT_LOCK_TIMEOUT_MS == 5_000
    assert CONSTANTS.mssql_active_requests_max_rows == constants.MSSQL_ACTIVE_REQUESTS_MAX_ROWS == 50
    assert sqlite_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert mysql_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert mssql_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert netdiag_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert CONSTANTS.netdiag_default_timeout_sec == constants.NETDIAG_DEFAULT_TIMEOUT_SEC == 10.0
    assert CONSTANTS.netdiag_max_samples == constants.NETDIAG_MAX_SAMPLES == 3
    assert CONSTANTS.netdiag_default_allowed_ports == constants.NETDIAG_DEFAULT_ALLOWED_PORTS == (80, 443, 8080, 8443)
    assert CONSTANTS.db_health_max_tables == constants.DB_HEALTH_MAX_TABLES == 500
    assert mysql_mcp.MYSQL_CHECK_TABLE_MAX_BYTES == constants.MYSQL_CHECK_TABLE_MAX_BYTES == 2 * 1024**3
    assert sqlite_mcp.SQLITE_QUICK_CHECK_MAX_BYTES == constants.SQLITE_QUICK_CHECK_MAX_BYTES == 500 * 1024**2
    assert CONSTANTS.db_fragmentation_warn_ratio == constants.DB_FRAGMENTATION_WARN_RATIO == 0.20
    assert CONSTANTS.db_fragmentation_min_free_bytes == constants.DB_FRAGMENTATION_MIN_FREE_BYTES == 10 * 1024**2
    assert CONSTANTS.db_autoinc_warn_ratio == constants.DB_AUTOINC_WARN_RATIO == 0.75
