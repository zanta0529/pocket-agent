"""單元測試：驗證系統參數集中管理常數 (constants.py) 的完整性與各模組一致性。"""

from pocket_agent.core import compaction, context_budget, spillover
from pocket_agent.core.agent import DEFAULT_MAX_TOOL_ROUNDS
from pocket_agent.system import config, constants
from pocket_agent.tools import fs, repo_map, shell, web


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
    assert sys_cfg["tool_profile"] == constants.DEFAULT_TOOL_PROFILE
    assert sys_cfg["use_sandbox"] == "none"
    assert sys_cfg["sandbox_image"] == "pocket-agent-sandbox:python314"
    assert sys_cfg["sandbox_access"] == "read-only"
    assert sys_cfg["sandbox_network"] == "none"
    assert config.EnvConfigProvider.ENV_MAP["system.sandbox_image"] == "SANDBOX_IMAGE"
    assert config.EnvConfigProvider.ENV_MAP["system.sandbox_access"] == "SANDBOX_ACCESS"
    assert config.EnvConfigProvider.ENV_MAP["system.sandbox_network"] == "SANDBOX_NETWORK"
    assert sys_cfg["subprocess_env_mode"] == constants.DEFAULT_SUBPROCESS_ENV_MODE
    assert sys_cfg["subprocess_env_allowlist"] == []
    assert sys_cfg["local_job_memory_mb"] == constants.DEFAULT_LOCAL_JOB_MEMORY_MB
    assert sys_cfg["local_job_active_processes"] == constants.DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES
    assert sys_cfg["local_job_ui_restrictions"] is constants.DEFAULT_LOCAL_JOB_UI_RESTRICTIONS
    assert config.EnvConfigProvider.ENV_MAP["system.subprocess_env_mode"] == "POCKET_AGENT_SUBPROCESS_ENV_MODE"
    assert config.EnvConfigProvider.ENV_MAP["system.local_job_memory_mb"] == "POCKET_AGENT_LOCAL_JOB_MEMORY_MB"
    assert (
        config.EnvConfigProvider.ENV_MAP["system.local_job_active_processes"]
        == "POCKET_AGENT_LOCAL_JOB_ACTIVE_PROCESSES"
    )
    assert (
        config.EnvConfigProvider.ENV_MAP["system.local_job_ui_restrictions"] == "POCKET_AGENT_LOCAL_JOB_UI_RESTRICTIONS"
    )
    assert sys_cfg["edit_policy"] == constants.DEFAULT_EDIT_POLICY
    assert sys_cfg["trusted_mcp_servers"] == list(constants.DEFAULT_ALLOWED_LOCAL_MCP_SERVERS)
    assert sys_cfg["untrusted_content_escalate"] == constants.DEFAULT_UNTRUSTED_CONTENT_ESCALATE
    assert config.EnvConfigProvider.ENV_MAP["system.edit_policy"] == "POCKET_AGENT_EDIT_POLICY"
    assert config.EnvConfigProvider.ENV_MAP["system.trusted_mcp_servers"] == "POCKET_AGENT_TRUSTED_MCP_SERVERS"
    assert sys_cfg["max_truncated_turns"] == constants.DEFAULT_MAX_TRUNCATED_TURNS
    assert sys_cfg["git_snapshot_enabled"] == constants.DEFAULT_GIT_SNAPSHOT_ENABLED
    assert sys_cfg["stream_idle_timeout_sec"] is None
    assert config.EnvConfigProvider.ENV_MAP["system.stream_idle_timeout_sec"] == (
        "POCKET_AGENT_STREAM_IDLE_TIMEOUT_SEC"
    )
    assert sys_cfg["http2"] is constants.DEFAULT_HTTP2_ENABLED
    assert constants.DEFAULT_HTTP2_ENABLED is False
    assert config.EnvConfigProvider.ENV_MAP["system.http2"] == "POCKET_AGENT_HTTP2"
    assert sys_cfg["codex_websocket"] is constants.DEFAULT_CODEX_WEBSOCKET_ENABLED
    assert constants.DEFAULT_CODEX_WEBSOCKET_ENABLED is True
    assert config.EnvConfigProvider.ENV_MAP["system.codex_websocket"] == "POCKET_AGENT_CODEX_WEBSOCKET"
    assert constants.CODEX_WEBSOCKET_BETA_HEADER == "responses_websockets=2026-02-06"
    assert constants.CODEX_WEBSOCKET_PING_INTERVAL_SEC == 25.0
    assert constants.DEFAULT_SDK_MAX_RETRIES == 0
    assert constants.TCP_KEEPALIVE_IDLE_SEC == 30
    assert constants.TCP_KEEPALIVE_INTERVAL_SEC == 10
    assert constants.TCP_KEEPALIVE_COUNT == 6
    assert constants.DEFAULT_HIGH_REASONING_STREAM_TIMEOUT_SEC == 300.0
    assert constants.MIN_STREAM_READ_TIMEOUT_SEC == 15.0
    assert constants.MAX_STREAM_READ_TIMEOUT_SEC == 1800.0
    assert config.DEFAULT_CONFIG["auto_route"]["max_replans"] == constants.DEFAULT_AUTO_ROUTE_MAX_REPLANS
    assert config.DEFAULT_CONFIG["auto_route"]["planner_max_rounds"] == constants.DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS
    assert (
        config.DEFAULT_CONFIG["auto_route"]["executor_max_rounds"] == constants.DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS
    )
    assert config.DEFAULT_CONFIG["providers"]["openai_siwc"]["agent_name_hint"] == constants.SIWC_DEFAULT_AGENT_NAME
    assert constants.PROVIDER_OPENCODE == "opencode"
    assert "OPENCODE_API_KEY" in constants.SENSITIVE_ENV_EXACT_KEYS
    assert config.DEFAULT_CONFIG["providers"]["opencode"] == {
        "api_key": "",
        "base_url": "https://opencode.ai/inference/openai/v1",
    }
    assert config.EnvConfigProvider.ENV_MAP["providers.opencode.api_key"] == "OPENCODE_API_KEY"
    assert config.EnvConfigProvider.ENV_MAP["providers.opencode.base_url"] == "OPENCODE_BASE_URL"
    assert constants.PROVIDER_GITHUB_COPILOT == "github-copilot"
    assert constants.GITHUB_COPILOT_BASE_URL == "https://api.githubcopilot.com"
    assert constants.GITHUB_COPILOT_AUTO_MODEL == "auto"
    assert constants.GITHUB_COPILOT_AUTO_MAX_FALLBACKS == 2
    assert config.DEFAULT_CONFIG["providers"]["github_copilot"]["api_version"] == ""
    assert config.DEFAULT_CONFIG["providers"]["github_copilot"]["user_agent"] == ""
    assert config.DEFAULT_CONFIG["providers"]["github_copilot"]["editor_version"] == ""
    assert config.DEFAULT_CONFIG["providers"]["github_copilot"]["editor_plugin_version"] == ""
    assert config.DEFAULT_CONFIG["providers"]["github_copilot"]["integration_id"] == ""
    assert constants.DEFAULT_GITHUB_COPILOT_API_VERSION == "2026-08-01"
    assert config.EnvConfigProvider.ENV_MAP["providers.github_copilot.api_version"] == "GITHUB_COPILOT_API_VERSION"
    assert config.EnvConfigProvider.ENV_MAP["providers.github_copilot.user_agent"] == "GITHUB_COPILOT_USER_AGENT"
    assert config.EnvConfigProvider.ENV_MAP["providers.github_copilot.editor_version"] == (
        "GITHUB_COPILOT_EDITOR_VERSION"
    )
    assert config.EnvConfigProvider.ENV_MAP["providers.github_copilot.editor_plugin_version"] == (
        "GITHUB_COPILOT_EDITOR_PLUGIN_VERSION"
    )
    assert config.EnvConfigProvider.ENV_MAP["providers.github_copilot.integration_id"] == (
        "GITHUB_COPILOT_INTEGRATION_ID"
    )
    assert constants.GITHUB_COPILOT_DEVICE_CODE_URL == "https://github.com/login/device/code"
    assert constants.GITHUB_COPILOT_TOKEN_URL.endswith("/copilot_internal/v2/token")
    assert constants.GITHUB_COPILOT_USER_URL == "https://api.github.com/copilot_internal/user"
    assert constants.GITHUB_COPILOT_USER_AGENT == "PocketAgent"
    assert constants.GITHUB_COPILOT_EDITOR_VERSION == "vscode/1.99.0"
    assert constants.GITHUB_COPILOT_EDITOR_PLUGIN_VERSION == "copilot-chat/0.26.7"
    assert constants.GITHUB_COPILOT_INTEGRATION_ID == "vscode-chat"
    assert constants.GITHUB_COPILOT_MODEL_CACHE_TTL_SEC == 3600
    assert constants.GITHUB_COPILOT_QUOTA_CACHE_TTL_SEC == 60.0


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
    assert compaction.DEFAULT_COMPACTION_KEEP_MESSAGES == constants.DEFAULT_COMPACTION_KEEP_MESSAGES

    # tools/repo_map.py
    assert repo_map.DEFAULT_REPO_MAP_BUDGET == constants.DEFAULT_REPO_MAP_BUDGET_TOKENS

    # core/agent.py
    assert DEFAULT_MAX_TOOL_ROUNDS == constants.DEFAULT_MAX_TOOL_ROUNDS


def test_mcp_servers_output_chars_aligned():
    """驗證獨立 MCP 伺服器模組與 constants.py 維持對齊。"""
    from mcp_servers import (
        browser_mcp,
        mongodb_mcp,
        mssql_mcp,
        mysql_mcp,
        netdiag_mcp,
        rhel_mcp,
        sqlite_mcp,
        win_rdp_mcp,
    )
    from mcp_servers._shared import CONSTANTS

    assert CONSTANTS.max_output_chars == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert rhel_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert win_rdp_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert browser_mcp.MAX_TEXT == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert browser_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert CONSTANTS.browser_default_timeout_ms == constants.BROWSER_DEFAULT_TIMEOUT_MS
    assert CONSTANTS.browser_wait_default_timeout_sec == constants.BROWSER_WAIT_DEFAULT_TIMEOUT_SEC
    assert CONSTANTS.browser_scroll_default_px == constants.BROWSER_SCROLL_DEFAULT_PX
    assert CONSTANTS.mysql_creds_cache_ttl_sec == constants.MYSQL_CREDS_CACHE_TTL_SEC
    assert CONSTANTS.mysql_default_connect_timeout_sec == constants.MYSQL_DEFAULT_CONNECT_TIMEOUT_SEC
    assert CONSTANTS.mysql_default_query_timeout_ms == constants.MYSQL_DEFAULT_QUERY_TIMEOUT_MS
    assert CONSTANTS.mysql_processlist_max_rows == constants.MYSQL_PROCESSLIST_MAX_ROWS
    assert CONSTANTS.mssql_creds_cache_ttl_sec == constants.MSSQL_CREDS_CACHE_TTL_SEC
    assert CONSTANTS.mssql_default_connect_timeout_sec == constants.MSSQL_DEFAULT_CONNECT_TIMEOUT_SEC
    assert CONSTANTS.mssql_default_query_timeout_sec == constants.MSSQL_DEFAULT_QUERY_TIMEOUT_SEC
    assert CONSTANTS.mssql_default_lock_timeout_ms == constants.MSSQL_DEFAULT_LOCK_TIMEOUT_MS
    assert CONSTANTS.mssql_active_requests_max_rows == constants.MSSQL_ACTIVE_REQUESTS_MAX_ROWS
    assert sqlite_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert mysql_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert mssql_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert mongodb_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert CONSTANTS.mongodb_creds_cache_ttl_sec == constants.MONGODB_CREDS_CACHE_TTL_SEC
    assert CONSTANTS.mongodb_default_connect_timeout_sec == constants.MONGODB_DEFAULT_CONNECT_TIMEOUT_SEC
    assert CONSTANTS.mongodb_default_query_timeout_ms == constants.MONGODB_DEFAULT_QUERY_TIMEOUT_MS
    assert CONSTANTS.mongodb_find_default_limit == constants.MONGODB_FIND_DEFAULT_LIMIT
    assert CONSTANTS.mongodb_find_max_limit == constants.MONGODB_FIND_MAX_LIMIT
    assert CONSTANTS.mongodb_max_pipeline_stages == constants.MONGODB_MAX_PIPELINE_STAGES
    assert CONSTANTS.mongodb_max_query_depth == constants.MONGODB_MAX_QUERY_DEPTH
    assert CONSTANTS.mongodb_wt_cache_warn_ratio == constants.MONGODB_WT_CACHE_WARN_RATIO
    assert CONSTANTS.mongodb_oplog_warn_hours == constants.MONGODB_OPLOG_WARN_HOURS
    assert netdiag_mcp.MAX_OUTPUT_CHARS == constants.DEFAULT_TOOL_OUTPUT_CHARS
    assert CONSTANTS.netdiag_default_timeout_sec == constants.NETDIAG_DEFAULT_TIMEOUT_SEC
    assert CONSTANTS.netdiag_max_samples == constants.NETDIAG_MAX_SAMPLES
    assert CONSTANTS.netdiag_default_allowed_ports == constants.NETDIAG_DEFAULT_ALLOWED_PORTS
    assert CONSTANTS.db_health_max_tables == constants.DB_HEALTH_MAX_TABLES
    assert mysql_mcp.MYSQL_CHECK_TABLE_MAX_BYTES == constants.MYSQL_CHECK_TABLE_MAX_BYTES
    assert sqlite_mcp.SQLITE_QUICK_CHECK_MAX_BYTES == constants.SQLITE_QUICK_CHECK_MAX_BYTES
    assert CONSTANTS.db_fragmentation_warn_ratio == constants.DB_FRAGMENTATION_WARN_RATIO
    assert CONSTANTS.db_fragmentation_min_free_bytes == constants.DB_FRAGMENTATION_MIN_FREE_BYTES
    assert CONSTANTS.db_autoinc_warn_ratio == constants.DB_AUTOINC_WARN_RATIO
    assert CONSTANTS.memory_max_tracked_files == constants.MEMORY_MAX_TRACKED_FILES
    assert CONSTANTS.memory_tracked_file_max_bytes == constants.MEMORY_TRACKED_FILE_MAX_BYTES
    assert CONSTANTS.win_rdp_creds_cache_ttl_sec == constants.WIN_RDP_CREDS_CACHE_TTL_SEC
    assert CONSTANTS.win_rdp_default_timeout_sec == constants.WIN_RDP_DEFAULT_TIMEOUT_SEC
    assert CONSTANTS.win_rdp_min_timeout_sec == constants.WIN_RDP_MIN_TIMEOUT_SEC
    assert CONSTANTS.win_rdp_max_timeout_sec == constants.WIN_RDP_MAX_TIMEOUT_SEC
    assert CONSTANTS.win_rdp_default_width == constants.WIN_RDP_DEFAULT_WIDTH
    assert CONSTANTS.win_rdp_default_height == constants.WIN_RDP_DEFAULT_HEIGHT
    assert CONSTANTS.win_rdp_default_auth_level == constants.WIN_RDP_DEFAULT_AUTH_LEVEL
