"""管理多個 MCP server 連線，並把所有 tools 合併成 OpenAI Responses API 格式。

支援 inject 參數自動注入：
  在 mcp_config.yaml 的 server 底下加 inject 區段，
  指定的參數會自動帶入工具呼叫，並從送給模型的 schema 中移除。
  模型不需要知道這些參數的存在。
"""

import asyncio
import copy
import logging
import os
import re
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from pocket_agent.core.cancellation import run_sync
from pocket_agent.extensions.mcp_secrets import (
    ConfigManagerSecretStore,
    ConnPromptResult,
    MCPSecretStore,
    SecretPersistResult,
    is_secret_placeholder,
    normalize_secret_placeholder,
    update_mcp_config_env_value,
)
from pocket_agent.system.constants import LOG_BACKUP_COUNT, LOG_FILE_MAX_BYTES
from pocket_agent.system.paths import bundle_dir, is_frozen, log_dir, mcp_config_path, mcp_example_path

_STDIO_ERRLOG_ROTATE_LOCK = threading.Lock()


def _daily_stdio_errlog_path() -> Path:
    """回傳當日 MCP stdio 子行程 stderr 日誌路徑（mcp_stdio_YYYY-MM-DD.log）。"""
    return log_dir() / f"mcp_stdio_{time.strftime('%Y-%m-%d')}.log"


def _rotate_log_file_if_needed(
    log_path: Path,
    *,
    max_bytes: int = LOG_FILE_MAX_BYTES,
    backup_count: int = LOG_BACKUP_COUNT,
) -> bool:
    """開啟前檢查單日日誌大小並執行 .1 ~ .N 輪轉；Windows 鎖檔或競爭失敗時安全略過。"""
    if max_bytes <= 0 or backup_count <= 0:
        return False
    with _STDIO_ERRLOG_ROTATE_LOCK:
        try:
            if not log_path.is_file():
                return False
            if log_path.stat().st_size < max_bytes:
                return False
            for idx in range(backup_count - 1, 0, -1):
                src = Path(f"{log_path}.{idx}")
                dst = Path(f"{log_path}.{idx + 1}")
                if src.exists():
                    src.replace(dst)
            log_path.replace(Path(f"{log_path}.1"))
            return True
        except OSError:
            return False


try:
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

try:
    from mcp.client.sse import sse_client

    HAS_SSE = True
except ImportError:
    HAS_SSE = False

try:
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    HAS_STREAMABLE_HTTP = True
except ImportError:
    HAS_STREAMABLE_HTTP = False

try:
    from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

    HAS_MCP_OAUTH = True
except ImportError:
    HAS_MCP_OAUTH = False


@dataclass(frozen=True)
class ConnParamSpec:
    """MCP 動態連線參數規格，集中維護環境變數名稱與互動提示元資料。"""

    env_key: str
    label: str
    default: str | None = None
    is_secret: bool = False
    supports_keyring: bool = False


CONN_PARAM_SPECS: dict[str, ConnParamSpec] = {
    "ssh_host": ConnParamSpec("RHEL_HOST", "RHEL 主機位址 (IP / Host)"),
    "ssh_port": ConnParamSpec("RHEL_SSH_PORT", "SSH 連接埠 (Port)", "22"),
    "ssh_user": ConnParamSpec("RHEL_SSH_USER", "SSH 登入帳號 (Username)"),
    "ssh_password": ConnParamSpec("RHEL_SSH_PASSWORD", "SSH 登入密碼 (Password)", is_secret=True),
    "ssh_key_path": ConnParamSpec("RHEL_SSH_KEY_PATH", "SSH 私鑰路徑 (Key Path)"),
    "rdp_host": ConnParamSpec("WIN_HOST", "Windows 主機位址 (IP / Host)"),
    "rdp_port": ConnParamSpec("WIN_RDP_PORT", "RDP 遠端桌面連接埠 (Port)", "3389"),
    "rdp_user": ConnParamSpec("WIN_RDP_USER", "Windows 登入帳號 (Username / Domain\\User)"),
    "rdp_password": ConnParamSpec("WIN_RDP_PASSWORD", "Windows 登入密碼 (Password)", is_secret=True),
    "mysql_host": ConnParamSpec("MYSQL_HOST", "MySQL/MariaDB 主機位址 (IP / Host)"),
    "mysql_port": ConnParamSpec("MYSQL_PORT", "MySQL 連接埠 (Port)", "3306"),
    "mysql_user": ConnParamSpec("MYSQL_USER", "MySQL 登入帳號 (Username)"),
    "mysql_password": ConnParamSpec("MYSQL_PASSWORD", "MySQL 登入密碼 (Password)", is_secret=True),
    "mysql_database": ConnParamSpec("MYSQL_DATABASE", "MySQL 資料庫名稱 (Database)"),
    "mssql_host": ConnParamSpec("MSSQL_HOST", "SQL Server 主機位址 (IP / Host)"),
    "mssql_port": ConnParamSpec("MSSQL_PORT", "SQL Server 連接埠 (Port)", "1433"),
    "mssql_user": ConnParamSpec("MSSQL_USER", "SQL Server 登入帳號 (Username)"),
    "mssql_password": ConnParamSpec("MSSQL_PASSWORD", "SQL Server 登入密碼 (Password)", is_secret=True),
    "mssql_database": ConnParamSpec("MSSQL_DATABASE", "SQL Server 資料庫名稱 (Database)"),
    "mongodb_host": ConnParamSpec("MONGODB_HOST", "MongoDB 主機位址 (IP / Host)"),
    "mongodb_port": ConnParamSpec("MONGODB_PORT", "MongoDB 連接埠 (Port)", "27017"),
    "mongodb_user": ConnParamSpec("MONGODB_USER", "MongoDB 登入帳號 (Username)"),
    "mongodb_password": ConnParamSpec("MONGODB_PASSWORD", "MongoDB 登入密碼 (Password)", is_secret=True),
    "mongodb_database": ConnParamSpec("MONGODB_DATABASE", "MongoDB 資料庫名稱 (Database)"),
    "mongodb_uri": ConnParamSpec("MONGODB_URI", "MongoDB 連線字串 (URI)", is_secret=True),
    "db_path": ConnParamSpec("DB_PATH", "SQLite 資料庫路徑 (DB_PATH)"),
    "github_token": ConnParamSpec(
        "GITHUB_TOKEN",
        "GitHub Personal Access Token (GITHUB_TOKEN)",
        is_secret=True,
        supports_keyring=True,
    ),
}

_CONN_PARAM_MAP: dict[str, str] = {param: spec.env_key for param, spec in CONN_PARAM_SPECS.items()}
_EXTRA_CONN_PARAM_SPECS: dict[str, ConnParamSpec] = {
    "RHEL_SSH_KEY_PASSPHRASE": ConnParamSpec(
        "RHEL_SSH_KEY_PASSPHRASE",
        "SSH 私鑰解鎖通行碼 (Passphrase)",
        is_secret=True,
    ),
}
_SPEC_BY_ENV_KEY: dict[str, ConnParamSpec] = {
    **{spec.env_key: spec for spec in CONN_PARAM_SPECS.values()},
    **_EXTRA_CONN_PARAM_SPECS,
}


def get_conn_param_spec(env_key: str) -> ConnParamSpec:
    """依環境變數名稱取得對應的連線參數規格，未知鍵值提供合理預設。"""
    spec = _SPEC_BY_ENV_KEY.get(env_key)
    if spec is not None:
        return spec
    return ConnParamSpec(env_key=env_key, label=env_key, is_secret="PASSWORD" in env_key or "TOKEN" in env_key)


# 切換 SQLite 資料庫的工具；成功後需同步 _runtime_conn_cache 的 DB_PATH
_DB_SWITCH_TOOLS = frozenset({"sqlite_switch_database", "db_switch_database"})

_MCP_NAME_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_MCP_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_MAX_TOOL_NAME_LEN = 64


def normalize_mcp_server_name(server_name: str) -> str:
    """將 MCP server 名稱正規化為符合 LLM API 規範的識別字串（僅保留 [a-zA-Z0-9_-]）。"""
    cleaned = _MCP_NAME_SANITIZE_RE.sub("_", server_name.strip())
    cleaned = _MCP_MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("_")
    return cleaned or "mcp_server"


def format_mcp_tool_name(server_name: str, tool_name: str) -> str:
    """統一產生 Claude Code 風格之 mcp__{server}__{tool} 工具名稱。"""
    norm_server = normalize_mcp_server_name(server_name)
    return f"mcp__{norm_server}__{tool_name}"


def parse_mcp_tool_name(name: str) -> tuple[str | None, str]:
    """解析工具名稱；若為 mcp__<server>__<tool> 格式則回傳 (server, tool)，否則回傳 (None, name)。"""
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return parts[1], parts[2]
    return None, name


@dataclass
class ToolEntry:
    name: str
    server_name: str
    session: ClientSession
    schema: dict  # 送給模型的 schema（已移除 inject 參數）
    inject: dict = field(default_factory=dict)  # 自動注入的參數值
    conn_params: dict[str, str] = field(default_factory=dict)
    injected_schema_keys: frozenset[str] = field(default_factory=frozenset)
    is_sensitive: bool = False
    is_trusted: bool = False
    original_name: str = ""


@dataclass
class _ServerRunner:
    name: str
    task: asyncio.Task
    stop_event: asyncio.Event
    session: ClientSession | None = None


@dataclass(frozen=True)
class MCPServerStatus:
    """單一已設定或執行中 MCP 伺服器之狀態快照。"""

    name: str
    mode: str  # "eager" | "lazy" | "disabled"
    connected: bool
    tool_count: int = 0
    description: str = ""
    is_sensitive: bool = False
    is_trusted: bool = False


@dataclass(frozen=True)
class MCPStartupResult:
    """本次初始化結果；ready 表示連線與工具註冊皆成功。"""

    configured_servers: int
    ready_servers: int
    failed_servers: int
    tool_count: int
    disabled_servers: int = 0
    lazy_servers: int = 0


_DEFAULT_SERVER_DESCRIPTIONS: dict[str, str] = {
    "browser": "Edge/Chrome 網頁自動化與截圖（CDP）",
    "github": "GitHub Issue / PR / Diff / CI 檢索與管理",
    "sqlite": "本機 SQLite 資料庫唯讀查詢與健康診斷",
    "mysql": "遠端 MySQL / MariaDB 資料庫唯讀查詢與巡檢",
    "mssql": "遠端 SQL Server 資料庫唯讀查詢與巡檢",
    "mongodb": "遠端 MongoDB 資料庫唯讀查詢與巡檢",
    "memory": "本機跨會話長期記憶檢索與寫入",
    "rhel": "遠端 Linux (RHEL) SSH 唯讀系統巡檢與日誌診斷",
    "rhel-ops": "遠端 Linux (RHEL) SSH 唯讀系統巡檢與日誌診斷",
    "win-rdp": "遠端 Windows RDP 桌面視覺控制與巡檢",
    "win_rdp": "遠端 Windows RDP 桌面視覺控制與巡檢",
    "netdiag": "網站與網路分層診斷（DNS / TCP / TLS / HTTP）",
    "notion": "Notion 筆記與頁面檢索、建立、更新與搬移（官方遠端 MCP）",
}


def _infer_server_description(name: str, spec: dict) -> str:
    explicit = str(spec.get("description") or "").strip()
    if explicit:
        return explicit
    low = name.strip().lower()
    if low in _DEFAULT_SERVER_DESCRIPTIONS:
        return _DEFAULT_SERVER_DESCRIPTIONS[low]
    cmd_blob = f"{spec.get('command', '')} {' '.join(str(a) for a in (spec.get('args') or []))}".lower()
    for key, desc in _DEFAULT_SERVER_DESCRIPTIONS.items():
        token = key.replace("-", "_")
        if f"{token}_mcp" in cmd_blob:
            return desc
    return ""


def _resolve_is_sensitive(name: str, spec: dict) -> bool:
    if bool(spec.get("is_sensitive", False)):
        return True
    cmd_str = str(spec.get("command", "")).lower()
    args_str = " ".join(str(a).lower() for a in (spec.get("args") or []))
    return (
        name.lower() in ("rhel-ops", "rhel", "win-rdp", "win_rdp", "mysql", "mssql", "mongodb")
        or "rhel_mcp" in cmd_str
        or "rhel_mcp" in args_str
        or "win_rdp_mcp" in cmd_str
        or "win_rdp_mcp" in args_str
        or "mysql_mcp" in cmd_str
        or "mysql_mcp" in args_str
        or "mssql_mcp" in cmd_str
        or "mssql_mcp" in args_str
        or "mongodb_mcp" in cmd_str
        or "mongodb_mcp" in args_str
    )


def _resolve_is_trusted(name: str, spec: dict) -> bool:
    """判定 MCP 伺服器是否屬於受信任之本機自管來源（不觸發不可信外部內容污染警報）。"""
    raw_transport = str(spec.get("transport", "stdio") or "stdio").strip().lower()
    norm_transport = raw_transport.replace(" ", "-").replace("_", "-")
    if norm_transport != "stdio":
        return False

    if _resolve_is_sensitive(name, spec):
        return False

    if "trusted" in spec and spec["trusted"] is not None:
        return spec["trusted"] is True

    from pocket_agent.system.config import config
    from pocket_agent.system.constants import DEFAULT_ALLOWED_LOCAL_MCP_SERVERS
    from pocket_agent.system.permissions import parse_trusted_mcp_servers

    allowed_local_servers = parse_trusted_mcp_servers(
        config.get("system.trusted_mcp_servers", DEFAULT_ALLOWED_LOCAL_MCP_SERVERS),
    )
    low = name.strip().lower()
    norm = normalize_mcp_server_name(name).lower()
    return low in allowed_local_servers or norm in allowed_local_servers


def _is_encrypted_ssh_key(key_path: str) -> bool:
    """唯讀偵測 SSH 私鑰是否加密；相容原始碼、可攜版與 wheel 隨附之 mcp_servers。"""
    try:
        from mcp_servers.rhel.ssh_client import is_encrypted_private_key
    except ImportError:
        bundled_root = bundle_dir()
        if not (bundled_root / "mcp_servers").is_dir():
            return False
        bundled_str = str(bundled_root)
        if bundled_str not in sys.path:
            sys.path.insert(0, bundled_str)
        try:
            from mcp_servers.rhel.ssh_client import is_encrypted_private_key
        except ImportError:
            return False
    return bool(is_encrypted_private_key(key_path))


def resolve_mcp_server_mode(spec: Any, server_name: str | None = None) -> str:
    """解析 mcp_config.yaml 單一 server 啟用模式：'eager' | 'lazy' | 'disabled'。"""
    if not isinstance(spec, dict):
        return "disabled"
    if "enabled" not in spec:
        return "eager"
    raw_enabled = spec["enabled"]
    if raw_enabled is True:
        return "eager"
    if raw_enabled is False:
        return "disabled"
    if isinstance(raw_enabled, str) and raw_enabled.strip().lower() == "lazy":
        return "lazy"
    logging.getLogger("pocket-agent").warning(
        "MCP server %r 的 enabled 欄位必須為 true、false 或 'lazy'，收到 %r (%s)，已預設停用。",
        server_name or "<unknown>",
        raw_enabled,
        type(raw_enabled).__name__,
    )
    return "disabled"


def is_mcp_server_enabled(spec: Any, server_name: str | None = None) -> bool:
    """判斷 mcp_config.yaml 單一 server 是否於啟動時立即連線（僅 true／省略為 True）。"""
    return resolve_mcp_server_mode(spec, server_name=server_name) == "eager"


class MCPManager:
    """載入 mcp_config.yaml，建立所有 server 連線，提供統一工具查詢與執行介面。"""

    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        secret_store: MCPSecretStore | None = None,
    ):
        self.config_path = Path(config_path) if config_path else mcp_config_path()
        self._secret_store: MCPSecretStore = secret_store if secret_store is not None else ConfigManagerSecretStore()
        self._tools: dict[str, ToolEntry] = {}
        self._sessions: list[ClientSession] = []
        self._runners: dict[str, _ServerRunner] = {}
        self._exit_stack_closers: list[Any] = []
        self._server_envs: dict[str, dict[str, str]] = {}
        self._configured_specs: dict[str, dict] = {}
        self._server_locks: dict[str, asyncio.Lock] = {}
        self._runtime_conn_cache: dict[str, dict[str, str]] = {}
        self._conn_prompt_locks: dict[str, asyncio.Lock] = {}
        self._config_file_sig: tuple[int, int] | None = None
        self._bypass_secret_store_keys: set[tuple[str, str]] = set()
        self.on_prompt_conn: Callable[[str, list[str]], dict[str, str] | ConnPromptResult] | None = None
        self.on_vault_unlock: Callable[[str, Callable[[str], bool]], bool] | None = None
        self.on_vault_create: Callable[[str], str | None] | None = None
        self.on_secret_persisted: Callable[[SecretPersistResult], None] | None = None

    # ── Lifecycle ─────────────────────────────────

    def _reload_configured_specs(self) -> dict[str, dict]:
        """若設定檔尚未載入或檔案簽章有異動，重新讀取 mcp_config.yaml 的 servers 區段。"""
        current_sig = self._stat_config_file()
        if not self._configured_specs or (current_sig is not None and current_sig != self._config_file_sig):
            cfg = self._load_config()
            self._config_file_sig = current_sig
            self._configured_specs = {
                name: spec
                for name, spec in (cfg.get("servers") or {}).items()
                if spec is not None and isinstance(spec, dict)
            }
        return self._configured_specs

    async def _register_connected_server(self, name: str, spec: dict, session: ClientSession) -> int:
        raw_env = spec.get("env") or {}
        self._server_envs[name] = {str(k): str(v) for k, v in raw_env.items() if v is not None}
        inject = spec.get("inject") or {}
        safe_read = spec.get("safe_read_tools") or []
        is_sensitive = _resolve_is_sensitive(name, spec)
        is_trusted = _resolve_is_trusted(name, spec)
        before_count = sum(1 for e in self._tools.values() if e.server_name == name)
        await self._register_tools(
            name,
            session,
            inject,
            safe_read,
            is_sensitive=is_sensitive,
            is_trusted=is_trusted,
        )
        self._sessions.append(session)
        after_count = sum(1 for e in self._tools.values() if e.server_name == name)
        return max(0, after_count - before_count)

    async def _stop_runner(self, runner: _ServerRunner, *, log_label: str) -> None:
        runner.stop_event.set()
        try:
            await asyncio.wait_for(runner.task, timeout=1.5)
        except asyncio.TimeoutError:
            runner.task.cancel()
            try:
                await asyncio.wait_for(runner.task, timeout=0.5)
            except asyncio.CancelledError:
                cur = asyncio.current_task()
                if cur is not None and cur.cancelling() > 0:
                    raise
            except Exception:
                pass
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            caller_cancelled = cur is not None and cur.cancelling() > 0
            if not runner.task.done():
                runner.task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(runner.task), timeout=0.5)
                except BaseException:
                    pass
            if caller_cancelled:
                raise
        except Exception as exc:
            logging.getLogger("pocket-agent").warning("%s: %s", log_label, exc)

    async def _rollback_server_registration(
        self,
        server_name: str,
        session: ClientSession | None = None,
    ) -> None:
        for k in [key for key, entry in self._tools.items() if entry.server_name == server_name]:
            self._tools.pop(k, None)
        runner = self._runners.pop(server_name, None)
        sessions_to_remove = [s for s in (session, runner.session if runner is not None else None) if s is not None]
        for sess in sessions_to_remove:
            while sess in self._sessions:
                self._sessions.remove(sess)
        if runner is not None:
            runner.stop_event.set()
            if not runner.task.done():
                runner.task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(runner.task), timeout=0.5)
                except BaseException:
                    pass
        self._runtime_conn_cache.pop(server_name, None)

    async def start(self, *, on_start: Callable[[int], None] | None = None) -> MCPStartupResult:
        config = self._load_config()
        self._config_file_sig = self._stat_config_file()
        self._bypass_secret_store_keys.clear()
        raw_servers = {
            name: spec
            for name, spec in (config.get("servers") or {}).items()
            if spec is not None and isinstance(spec, dict)
        }
        self._configured_specs = dict(raw_servers)
        servers: dict[str, Any] = {}
        disabled_servers = 0
        lazy_servers = 0
        for name, spec in raw_servers.items():
            mode = resolve_mcp_server_mode(spec, server_name=name)
            if mode == "disabled":
                disabled_servers += 1
            elif mode == "lazy":
                lazy_servers += 1
            else:
                servers[name] = spec
        if not servers:
            return MCPStartupResult(
                0,
                0,
                0,
                0,
                disabled_servers=disabled_servers,
                lazy_servers=lazy_servers,
            )
        if on_start is not None:
            on_start(len(servers))

        for name, spec in servers.items():
            raw_env = spec.get("env") or {}
            self._server_envs[name] = {str(k): str(v) for k, v in raw_env.items() if v is not None}

        async def _connect_one(name: str, spec: dict) -> ClientSession:
            return await self._connect(name, spec)

        has_stdio = any(
            (spec.get("transport") or "stdio") == "stdio" and "command" in spec for spec in servers.values()
        )
        if has_stdio:
            _rotate_log_file_if_needed(_daily_stdio_errlog_path())

        items = list(servers.items())
        connect_results = await asyncio.gather(
            *(_connect_one(name, spec) for name, spec in items),
            return_exceptions=True,
        )
        for conn_res in connect_results:
            if isinstance(conn_res, asyncio.CancelledError):
                raise conn_res

        ready_servers = 0
        failed_servers = 0
        for (name, spec), conn_res in zip(items, connect_results):
            if isinstance(conn_res, BaseException):
                failed_servers += 1
                print(f"[MCP] ⚠ 無法連線 {name!r}: {conn_res}")
                continue
            try:
                await self._register_connected_server(name, spec, conn_res)
                ready_servers += 1
            except asyncio.CancelledError:
                await self._rollback_server_registration(name, session=conn_res)
                raise
            except Exception as e:
                await self._rollback_server_registration(name, session=conn_res)
                failed_servers += 1
                print(f"[MCP] ⚠ 無法連線 {name!r}: {e}")
        return MCPStartupResult(
            len(servers),
            ready_servers,
            failed_servers,
            len(self._tools),
            disabled_servers=disabled_servers,
            lazy_servers=lazy_servers,
        )

    async def enable_server(
        self,
        server_name: str,
        *,
        allow_disabled: bool = False,
    ) -> tuple[bool, str, int]:
        """於執行期熱掛載單一已設定的 MCP 伺服器，回傳 (成功與否, 服務名稱或錯誤原因, 工具數)。"""
        specs = self._reload_configured_specs()
        target_low = server_name.strip().lower()
        matched = next((name for name in specs if name.lower() == target_low), None)
        if matched is None:
            return False, f"找不到 MCP 服務 '{server_name}'。", 0

        spec = specs[matched]
        mode = resolve_mcp_server_mode(spec, server_name=matched)
        if mode == "disabled" and not allow_disabled:
            return (
                False,
                f"MCP 服務 '{matched}' 已停用（enabled: false），不允許自動啟用；"
                f"請由使用者手動執行 /mcp enable {matched}。",
                0,
            )

        lock = self._server_locks.setdefault(matched, asyncio.Lock())
        async with lock:
            existing_count = sum(1 for e in self._tools.values() if e.server_name == matched)
            if matched in self._runners or existing_count > 0:
                return True, matched, existing_count
            raw_env = spec.get("env") or {}
            self._server_envs[matched] = {str(k): str(v) for k, v in raw_env.items() if v is not None}
            session: ClientSession | None = None
            try:
                session = await self._connect(matched, spec)
                count = await self._register_connected_server(matched, spec, session)
                return True, matched, count
            except asyncio.CancelledError:
                await self._rollback_server_registration(matched, session=session)
                raise
            except Exception as exc:
                await self._rollback_server_registration(matched, session=session)
                return False, f"無法連線 MCP 服務 '{matched}': {exc}", 0

    async def disable_server(self, server_name: str) -> tuple[bool, str, int]:
        """於執行期熱卸載單一 MCP 伺服器並停止其背景連線任務，回傳 (成功與否, 服務名稱, 移除工具數)。"""
        specs = self._reload_configured_specs()
        target_low = server_name.strip().lower()
        candidates = list(self._runners.keys()) + [e.server_name for e in self._tools.values()] + list(specs.keys())
        matched = next((name for name in candidates if name.lower() == target_low), None)
        if matched is None:
            return False, server_name, 0

        lock = self._server_locks.setdefault(matched, asyncio.Lock())
        async with lock:
            removed_keys = [key for key, entry in self._tools.items() if entry.server_name == matched]
            for key in removed_keys:
                self._tools.pop(key, None)

            runner = self._runners.pop(matched, None)
            try:
                if runner is not None:
                    await self._stop_runner(runner, log_label=f"MCP disable failed for {matched}")
            finally:
                if runner is not None and runner.session is not None:
                    while runner.session in self._sessions:
                        self._sessions.remove(runner.session)
                self._runtime_conn_cache.pop(matched, None)
            if runner is None and not removed_keys:
                return False, matched, 0
            return True, matched, len(removed_keys)

    def list_server_statuses(self) -> list[MCPServerStatus]:
        """回傳所有已設定及執行中 MCP 伺服器的狀態清單。"""
        specs = self._reload_configured_specs()
        tool_counts: dict[str, int] = {}
        for entry in self._tools.values():
            tool_counts[entry.server_name] = tool_counts.get(entry.server_name, 0) + 1

        statuses: list[MCPServerStatus] = []
        seen: set[str] = set()
        for name, spec in specs.items():
            seen.add(name)
            count = tool_counts.get(name, 0)
            connected = name in self._runners or count > 0
            statuses.append(
                MCPServerStatus(
                    name=name,
                    mode=resolve_mcp_server_mode(spec, server_name=name),
                    connected=connected,
                    tool_count=count,
                    description=_infer_server_description(name, spec),
                    is_sensitive=_resolve_is_sensitive(name, spec),
                    is_trusted=_resolve_is_trusted(name, spec),
                )
            )
        for name, count in tool_counts.items():
            if name in seen:
                continue
            statuses.append(
                MCPServerStatus(
                    name=name,
                    mode="eager",
                    connected=True,
                    tool_count=count,
                    description="",
                    is_sensitive=False,
                )
            )
        return statuses

    def list_lazy_activatable_servers(self) -> list[MCPServerStatus]:
        """回傳設定為 lazy 且尚未連線、可由 AI 按需啟用的伺服器清單。"""
        return [s for s in self.list_server_statuses() if s.mode == "lazy" and not s.connected]

    async def stop(self, timeout: float = 3.0) -> None:
        runners = list(self._runners.values())
        self._runners.clear()
        self._sessions.clear()
        self._tools.clear()

        closers = list(reversed(self._exit_stack_closers))
        self._exit_stack_closers.clear()

        async def _close_runner(r: _ServerRunner) -> None:
            await self._stop_runner(r, log_label=f"MCP runner failed for {r.name}")

        async def _close_legacy(closer: Any) -> None:
            try:
                await asyncio.wait_for(closer(None, None, None), timeout=1.0)
            except Exception as e:
                logging.getLogger("pocket-agent").warning("MCP legacy closer failed: %s", e)

        close_coros = [_close_runner(r) for r in runners] + [_close_legacy(c) for c in closers]
        if close_coros:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*close_coros, return_exceptions=True),
                    timeout=timeout,
                )
            except (asyncio.TimeoutError, Exception) as e:
                logging.getLogger("pocket-agent").warning("MCP 服務整體關閉逾時或失敗: %s", e)

    # ── Tool access ───────────────────────────────

    def openai_tools(self) -> list[dict]:
        """回傳送給模型的 tools 陣列（已隱藏 inject 參數）。"""
        return [entry.schema for entry in self._tools.values()]

    def _stat_config_file(self) -> tuple[int, int] | None:
        try:
            st = self.config_path.stat()
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def _refresh_server_env_if_changed(self, server_name: str) -> None:
        """偵測 mcp_config.yaml 檔案異動並熱重載 server env，清除已變更鍵的記憶體快取。"""
        if self._config_file_sig is None:
            return
        current_sig = self._stat_config_file()
        if current_sig is None or current_sig == self._config_file_sig:
            return
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                parsed = yaml.safe_load(fh) or {}
        except OSError, yaml.YAMLError:
            return
        self._config_file_sig = current_sig
        if not isinstance(parsed, dict):
            return
        servers = parsed.get("servers")
        if not isinstance(servers, dict):
            return
        spec = servers.get(server_name)
        new_env: dict[str, str] = {}
        if isinstance(spec, dict):
            raw_env = spec.get("env") or {}
            if isinstance(raw_env, dict):
                new_env = {str(k): str(v) for k, v in raw_env.items() if v is not None}

        old_env = self._server_envs.get(server_name, {})
        self._server_envs[server_name] = new_env
        cached = self._runtime_conn_cache.get(server_name)
        for key in set(old_env) | set(new_env):
            if old_env.get(key) != new_env.get(key):
                if cached is not None:
                    cached.pop(key, None)
                self._bypass_secret_store_keys.discard((server_name, key))

    async def _read_secret_store(self, server_name: str, env_key: str, placeholder: str) -> str | None:
        """從 Keyring 或 JWE 加密庫讀取憑證，遇加密庫鎖定時觸發解鎖回呼。"""
        from pocket_agent.system.config import AuthException

        try:
            return self._secret_store.get(server_name, env_key, placeholder)
        except AuthException:
            if self.on_vault_unlock is not None:
                unlocked = await run_sync(self.on_vault_unlock, server_name, self._secret_store.unlock)
                if unlocked:
                    try:
                        return self._secret_store.get(server_name, env_key, placeholder)
                    except Exception as exc:
                        logging.getLogger("pocket-agent").warning(
                            "解鎖後讀取 MCP 憑證庫失敗 (server=%s, env_key=%s, type=%s): %s",
                            server_name,
                            env_key,
                            type(exc).__name__,
                            exc,
                        )
                        return None
            return None
        except Exception as exc:
            logging.getLogger("pocket-agent").warning(
                "讀取 MCP 憑證庫失敗 (server=%s, env_key=%s, type=%s): %s",
                server_name,
                env_key,
                type(exc).__name__,
                exc,
            )
            return None

    async def _persist_conn_secret_locked(
        self,
        server_name: str,
        env_key: str,
        secret_val: str,
    ) -> SecretPersistResult:
        """將已驗證的連線憑證寫入 Keyring／JWE 加密庫，並原子回寫 mcp_config.yaml 佔位符號。"""
        from pocket_agent.system.config import AuthException, RequireMasterPasswordException

        placeholder: str | None = None
        try:
            placeholder = self._secret_store.set(server_name, env_key, secret_val)
        except AuthException:
            if self.on_vault_unlock is not None:
                unlocked = await run_sync(self.on_vault_unlock, server_name, self._secret_store.unlock)
                if unlocked:
                    try:
                        placeholder = self._secret_store.set(server_name, env_key, secret_val)
                    except Exception:
                        placeholder = None
                else:
                    return SecretPersistResult(
                        server_name=server_name,
                        env_key=env_key,
                        saved=False,
                        reason="cancelled",
                    )
            else:
                return SecretPersistResult(
                    server_name=server_name,
                    env_key=env_key,
                    saved=False,
                    reason="vault_locked",
                )
        except RequireMasterPasswordException:
            if self.on_vault_create is not None:
                password = await run_sync(self.on_vault_create, server_name)
                if password:
                    try:
                        placeholder = self._secret_store.create_vault_and_set(
                            server_name,
                            env_key,
                            secret_val,
                            password,
                        )
                    except Exception:
                        placeholder = None
                else:
                    return SecretPersistResult(
                        server_name=server_name,
                        env_key=env_key,
                        saved=False,
                        reason="cancelled",
                    )
            else:
                return SecretPersistResult(
                    server_name=server_name,
                    env_key=env_key,
                    saved=False,
                    reason="vault_create_unavailable",
                )
        except Exception:
            placeholder = None

        if not placeholder:
            return SecretPersistResult(
                server_name=server_name,
                env_key=env_key,
                saved=False,
                reason="store_failed",
            )

        yaml_updated = update_mcp_config_env_value(self.config_path, server_name, env_key, placeholder)
        if yaml_updated:
            self._server_envs.setdefault(server_name, {})[env_key] = placeholder
            self._config_file_sig = self._stat_config_file()
        return SecretPersistResult(
            server_name=server_name,
            env_key=env_key,
            saved=True,
            placeholder=placeholder,
            yaml_updated=yaml_updated,
        )

    async def _resolve_entry_ssh_conn(self, entry: ToolEntry) -> tuple[dict[str, str], dict[str, str]]:
        lock = self._conn_prompt_locks.setdefault(entry.server_name, asyncio.Lock())
        async with lock:
            return await self._resolve_entry_ssh_conn_locked(entry)

    async def _resolve_entry_ssh_conn_locked(self, entry: ToolEntry) -> tuple[dict[str, str], dict[str, str]]:
        self._refresh_server_env_if_changed(entry.server_name)
        server_env = self._server_envs.get(entry.server_name, {})
        cached = self._runtime_conn_cache.setdefault(entry.server_name, {})
        resolved: dict[str, str] = {}
        missing: list[str] = []
        pending_saves: dict[str, str] = {}

        # 預先解析已配置或快取的連線參數
        for env_key in entry.conn_params.values():
            spec = get_conn_param_spec(env_key)
            val = cached.get(env_key)
            if val is not None and val != "":
                clean = str(val) if "PASSWORD" in env_key or "PASSPHRASE" in env_key else str(val).strip()
                if clean and clean.lower() not in ("null", "none", "~"):
                    resolved[env_key] = clean
                    continue

            cfg_val = server_env.get(env_key)
            placeholder = normalize_secret_placeholder(cfg_val)
            if placeholder is not None:
                if spec.supports_keyring and (entry.server_name, env_key) not in self._bypass_secret_store_keys:
                    stored = await self._read_secret_store(entry.server_name, env_key, placeholder)
                    if stored and stored.strip():
                        clean_stored = stored.strip()
                        cached[env_key] = clean_stored
                        resolved[env_key] = clean_stored
                continue

            if cfg_val is not None and str(cfg_val).strip() != "":
                clean_cfg = str(cfg_val) if "PASSWORD" in env_key or "PASSPHRASE" in env_key else str(cfg_val).strip()
                if clean_cfg and clean_cfg.lower() not in ("null", "none", "~"):
                    resolved[env_key] = clean_cfg
                    continue

            env_val = os.getenv(env_key) or ""
            if not is_secret_placeholder(env_val):
                clean_env = str(env_val) if "PASSWORD" in env_key or "PASSPHRASE" in env_key else str(env_val).strip()
                if clean_env and clean_env.lower() not in ("null", "none", "~"):
                    resolved[env_key] = clean_env

        # 判斷是否已配置金鑰路徑；若有金鑰則一併嘗試解析 Passphrase
        has_key = bool(resolved.get("RHEL_SSH_KEY_PATH"))
        if has_key and "RHEL_SSH_KEY_PASSPHRASE" not in resolved:
            pass_cached = cached.get("RHEL_SSH_KEY_PASSPHRASE")
            pass_cfg = server_env.get("RHEL_SSH_KEY_PASSPHRASE")
            pass_env = os.getenv("RHEL_SSH_KEY_PASSPHRASE") or ""
            for cand in (pass_cached, pass_cfg, pass_env):
                if cand is not None and str(cand) != "" and str(cand).strip().lower() not in ("null", "none", "~"):
                    if not is_secret_placeholder(str(cand)):
                        resolved["RHEL_SSH_KEY_PASSPHRASE"] = str(cand)
                        break

        mongo_uri_val = resolved.get("MONGODB_URI", "")
        has_mongo_uri = bool(mongo_uri_val)
        mongo_uri_has_creds = False
        if has_mongo_uri:
            try:
                from urllib.parse import urlsplit

                mongo_uri_has_creds = bool(urlsplit(mongo_uri_val).username)
            except Exception:
                mongo_uri_has_creds = False
        raw_no_auth = server_env.get("MONGODB_ALLOW_NO_AUTH") or os.getenv("MONGODB_ALLOW_NO_AUTH") or ""
        mongo_no_auth = str(raw_no_auth).strip().lower() in ("true", "1", "yes", "on")

        # 判定哪些必要參數缺失需要動態向使用者詢問
        for env_key in entry.conn_params.values():
            if env_key in resolved:
                continue
            # 金鑰路徑、Passphrase、URI 與選填資料庫名稱均為選填，絕不主動視為 missing 攔截詢問
            if env_key in (
                "RHEL_SSH_KEY_PATH",
                "RHEL_SSH_KEY_PASSPHRASE",
                "MYSQL_DATABASE",
                "MSSQL_DATABASE",
                "MONGODB_DATABASE",
                "MONGODB_URI",
            ):
                continue
            # 若已提供金鑰路徑，密碼（作為 Passphrase）亦為選填，不強制詢問
            if has_key and env_key == "RHEL_SSH_PASSWORD":
                continue
            # 若已提供 MONGODB_URI，Host/Port 由 URI 決定，不強制詢問
            if has_mongo_uri and env_key in ("MONGODB_HOST", "MONGODB_PORT"):
                continue
            # 若 URI 已內嵌帳密或顯式允許無認證模式，不強制詢問 MongoDB 帳密
            if (mongo_uri_has_creds or mongo_no_auth) and env_key in ("MONGODB_USER", "MONGODB_PASSWORD"):
                continue
            missing.append(env_key)

        if has_key and not resolved.get("RHEL_SSH_KEY_PASSPHRASE") and not resolved.get("RHEL_SSH_PASSWORD"):
            if _is_encrypted_ssh_key(resolved["RHEL_SSH_KEY_PATH"]):
                missing.append("RHEL_SSH_KEY_PASSPHRASE")

        if missing and self.on_prompt_conn is not None:
            raw_prompted = await run_sync(self.on_prompt_conn, entry.server_name, missing)
            if isinstance(raw_prompted, ConnPromptResult):
                prompted_values = raw_prompted.values
                save_set: frozenset[str] | None = raw_prompted.save_to_keyring
            else:
                prompted_values = raw_prompted or {}
                save_set = None

            for k, v in prompted_values.items():
                clean_v = str(v) if "PASSWORD" in k or "PASSPHRASE" in k else str(v).strip()
                if not clean_v or is_secret_placeholder(clean_v):
                    continue
                cached[k] = clean_v
                resolved[k] = clean_v
                self._bypass_secret_store_keys.discard((entry.server_name, k))
                if save_set is not None and get_conn_param_spec(k).supports_keyring:
                    if k in save_set:
                        pending_saves[k] = clean_v
                    else:
                        self._secret_store.delete(entry.server_name, k)

        conn_args = {arg_name: resolved.get(env_key, "") for arg_name, env_key in entry.conn_params.items()}
        if has_key and "ssh_password" in conn_args and not conn_args["ssh_password"]:
            conn_args["ssh_password"] = resolved.get("RHEL_SSH_KEY_PASSPHRASE", "")
        return conn_args, pending_saves

    def resolve_canonical_tool_name(self, tool_name: str) -> str:
        """將 MCP 工具名稱正規化為已註冊的唯一標準全名（mcp__<server>__<tool>）。

        若為已註冊全名直接回傳；若為無前綴短名，僅於恰好唯一對應單一已掛載 MCP 工具時
        解析為標準全名，避免多伺服器同名衝突時放寬確認或權限邊界（fail-closed）。
        """
        if not isinstance(tool_name, str) or not tool_name:
            return ""
        if tool_name in self._tools:
            return tool_name
        s_name, t_name = parse_mcp_tool_name(tool_name)
        if s_name is not None:
            for e in self._tools.values():
                if (e.original_name == t_name or e.name == t_name) and (
                    e.server_name == s_name or normalize_mcp_server_name(e.server_name) == s_name
                ):
                    return e.name
            return tool_name
        matches = [e.name for e in self._tools.values() if e.original_name == tool_name]
        if len(matches) == 1:
            return matches[0]
        return tool_name

    def get_missing_required_args(self, tool_name: str, arguments: dict[str, Any]) -> list[str]:
        """依據已註冊工具之公開 JSON Schema required 清單，回傳缺漏或為 None 的必填參數名稱。"""
        entry = self.find_entry(tool_name)
        if entry is None or not isinstance(entry.schema, dict):
            return []
        params = entry.schema.get("parameters")
        if not isinstance(params, dict):
            return []
        required = params.get("required")
        if not isinstance(required, list):
            return []
        return [
            str(key) for key in required if isinstance(key, str) and (key not in arguments or arguments[key] is None)
        ]

    def find_entry(self, tool_name: str) -> ToolEntry | None:
        """尋找工具 entry，支援前綴名稱（mcp__<server>__<tool>）與原始名稱。"""
        entry = self._tools.get(tool_name)
        if entry is not None:
            return entry
        # 若傳入前綴名稱，比對 server_name（含正規化名稱）與工具原名
        s_name, t_name = parse_mcp_tool_name(tool_name)
        if s_name is not None:
            for e in self._tools.values():
                if (e.original_name == t_name or e.name == t_name) and (
                    e.server_name == s_name or normalize_mcp_server_name(e.server_name) == s_name
                ):
                    return e
        # 向下相容比對原始名稱
        for e in self._tools.values():
            if e.original_name == tool_name:
                return e
        return None

    async def call(self, tool_name: str, arguments: dict) -> str:
        """執行指定工具，自動補入 inject 參數後呼叫。"""
        entry = self.find_entry(tool_name)
        if entry is None:
            raise KeyError(f"找不到工具 {tool_name!r}，可用：{list(self._tools)}")

        actual_tool_name = entry.original_name or tool_name

        # 注入參數（模型看不到，但 server 需要）
        full_args = {**arguments, **entry.inject}
        pending_saves: dict[str, str] = {}
        if entry.conn_params:
            conn_args, pending_saves = await self._resolve_entry_ssh_conn(entry)
            full_args.update(conn_args)

        from pocket_agent.core.agent import log

        # Artifact 隔離攔截
        if actual_tool_name in ("write_to_file", "write_file", "create_file") and "ArtifactMetadata" in full_args:
            artifact_meta = full_args.pop("ArtifactMetadata")
            if artifact_meta.get("UserFacing"):
                from pocket_agent.system.paths import user_dir

                target_key = "TargetFile" if "TargetFile" in full_args else "path"
                if target_key in full_args:
                    original_path = Path(full_args[target_key])
                    artifacts_dir = user_dir() / "artifacts"
                    artifacts_dir.mkdir(parents=True, exist_ok=True)
                    new_path = artifacts_dir / original_path.name
                    full_args[target_key] = str(new_path)
                    log.info(f"Artifact redirected from {original_path} to {new_path}")

        # 工具內容可能包含未知機密；所有 MCP 呼叫統一只記錄中繼資料。
        log.debug("MCP call_tool name=%r (target=%r)", tool_name, actual_tool_name)
        result = await entry.session.call_tool(actual_tool_name, full_args)
        log.debug("MCP result name=%r blocks=%d", tool_name, len(result.content))

        parts = []
        for block in result.content:
            if hasattr(block, "text"):
                parts.append(block.text)
            else:
                parts.append(str(block))
        from pocket_agent.tools.fs import wrap_external_content

        joined = "\n".join(parts)
        is_auth_err = bool(entry.conn_params and _is_conn_auth_error(joined))
        if is_auth_err:
            self._runtime_conn_cache.pop(entry.server_name, None)
            for env_key in entry.conn_params.values():
                if get_conn_param_spec(env_key).supports_keyring:
                    self._bypass_secret_store_keys.add((entry.server_name, env_key))
            if pending_saves and self.on_secret_persisted is not None:
                for env_key in pending_saves:
                    await run_sync(
                        self.on_secret_persisted,
                        SecretPersistResult(
                            server_name=entry.server_name,
                            env_key=env_key,
                            saved=False,
                            reason="auth_error",
                        ),
                    )
        elif pending_saves:
            lock = self._conn_prompt_locks.setdefault(entry.server_name, asyncio.Lock())
            async with lock:
                for env_key, secret_val in pending_saves.items():
                    outcome = await self._persist_conn_secret_locked(entry.server_name, env_key, secret_val)
                    if self.on_secret_persisted is not None:
                        await run_sync(self.on_secret_persisted, outcome)
        if actual_tool_name in _DB_SWITCH_TOOLS and joined.lstrip().startswith("[SUCCESS]"):
            target = str(arguments.get("target_db_path") or "").strip().strip("'\"")
            if target:
                # 伺服器端已拒絕 UNC 路徑，成功即代表為本機路徑，可安全正規化為絕對路徑
                try:
                    target = str(Path(target).expanduser().resolve())
                except OSError, RuntimeError:
                    pass
                self.set_runtime_conn_param(entry.server_name, "DB_PATH", target)
        return wrap_external_content(joined)

    def set_runtime_conn_param(self, server_name: str, env_key: str, value: str) -> None:
        """更新指定伺服器的執行期連線參數快取（僅存於記憶體，不落盤）。"""
        self._runtime_conn_cache.setdefault(server_name, {})[env_key] = value

    def get_runtime_conn_param(self, server_name: str, env_key: str) -> str | None:
        """取得目前生效的連線參數：執行期快取 → mcp_config.yaml env → 環境變數。"""
        for source in (self._runtime_conn_cache.get(server_name, {}), self._server_envs.get(server_name, {})):
            val = str(source.get(env_key) or "").strip()
            if val and val.lower() not in ("null", "none", "~"):
                return val
        env_val = (os.getenv(env_key) or "").strip()
        return env_val or None

    def find_server_for_tool(self, tool_name: str) -> str | None:
        """回傳提供指定工具的 MCP 伺服器名稱；找不到時回傳 None。"""
        entry = self.find_entry(tool_name)
        return entry.server_name if entry is not None else None

    def get_grouped_tools(self) -> dict[str, list[dict[str, str]]]:
        """回傳依 MCP 伺服器分組的工具資訊清單。"""
        grouped: dict[str, list[dict[str, str]]] = {}
        for entry in self._tools.values():
            grouped.setdefault(entry.server_name, []).append(
                {
                    "name": entry.name,
                    "original_name": entry.original_name,
                    "description": (entry.schema.get("description") or "").strip(),
                }
            )
        return grouped

    def list_tools(self) -> list[str]:
        return list(self._tools.keys())

    def has_runtime_conn_params(self, tool_name: str) -> bool:
        """判斷 MCP 工具是否具有執行期自動注入／互動詢問之連線或機密參數。"""
        entry = self.find_entry(tool_name)
        if entry is None:
            return False
        return bool(entry.conn_params or entry.injected_schema_keys)

    def is_sensitive_tool(self, tool_name: str) -> bool:
        """依據本機受信任伺服器註冊中繼資料，判定指定工具是否屬於高敏感系統工具。"""
        entry = self.find_entry(tool_name)
        if entry is not None:
            return bool(entry.is_sensitive)
        _, raw_name = parse_mcp_tool_name(tool_name)
        return (
            raw_name.startswith("rhel_")
            or raw_name.startswith("win_")
            or raw_name.startswith("mysql_")
            or raw_name.startswith("mssql_")
            or raw_name.startswith("mongodb_")
        )

    def is_trusted_tool(self, tool_name: str) -> bool:
        """判定指定 MCP 工具是否屬於受信任之本機自管工具（免觸發不可信外部內容警報）。"""
        entry = self.find_entry(tool_name)
        if entry is not None:
            return bool(entry.is_trusted)
        server_name, _ = parse_mcp_tool_name(tool_name)
        if not server_name:
            return False
        if self.is_sensitive_tool(tool_name):
            return False
        from pocket_agent.system.config import config
        from pocket_agent.system.constants import DEFAULT_ALLOWED_LOCAL_MCP_SERVERS
        from pocket_agent.system.permissions import parse_trusted_mcp_servers

        allowed_local_servers = parse_trusted_mcp_servers(
            config.get("system.trusted_mcp_servers", DEFAULT_ALLOWED_LOCAL_MCP_SERVERS),
        )
        return server_name.lower() in allowed_local_servers

    # ── Internal ──────────────────────────────────

    def _load_config(self) -> dict:
        # mcp_config.yaml 在 .gitignore 裡（含個人 server 設定）
        # 找不到時 fallback 到 example 檔（只有範例，servers 區段為空）
        for path in (self.config_path, mcp_example_path()):
            try:
                with open(path, encoding="utf-8") as f:
                    return yaml.safe_load(f) or {}
            except FileNotFoundError:
                continue
        return {}

    def _resolve_stdio_params(self, spec: dict) -> StdioServerParameters:
        raw_cmd = str(spec["command"]).strip()
        is_py_cmd = raw_cmd.lower() in ("python", "python3", "python.exe")

        resolved_args: list[str] = []
        for arg in spec.get("args") or []:
            arg_str = str(arg)
            if not arg_str.startswith("-") and "://" not in arg_str:
                p = Path(arg_str)
                if not p.is_absolute() and not (Path.cwd() / p).exists():
                    for base in (bundle_dir(), self.config_path.parent):
                        candidate = base / p
                        if candidate.exists():
                            arg_str = str(candidate.resolve())
                            break
            resolved_args.append(arg_str)

        if is_py_cmd:
            if is_frozen():
                command = sys.executable
                resolved_args = ["--internal-mcp-server", *resolved_args]
            else:
                exe_path = Path(sys.executable)
                if exe_path.name.lower() == "pythonw.exe":
                    console_py = exe_path.with_name("python.exe")
                    if console_py.exists():
                        exe_path = console_py
                command = str(exe_path)
        else:
            command = raw_cmd

        raw_env = spec.get("env")
        env_dict: dict[str, str] | None = None
        if raw_env or is_py_cmd:
            from pocket_agent.tools.shell import scrub_subprocess_env

            env_dict = scrub_subprocess_env()
            env_dict.setdefault("PYTHONUTF8", "1")
            env_dict.setdefault("PYTHONIOENCODING", "utf-8")
            env_dict.setdefault("POCKET_AGENT_LOG_DIR", str(log_dir()))
            parent_log_file = (os.getenv("POCKET_AGENT_LOG_FILE") or "").strip()
            if parent_log_file:
                env_dict.setdefault("POCKET_AGENT_LOG_FILE", parent_log_file)
            if isinstance(raw_env, dict):
                for k, v in raw_env.items():
                    if v is not None and not is_secret_placeholder(str(v)):
                        env_dict[str(k)] = str(v)

        return StdioServerParameters(command=command, args=resolved_args, env=env_dict)

    def _open_stdio_errlog_handle(self) -> tuple[Any, Callable[[], Any] | None]:
        """將 stdio 子行程的 stderr 導向按日輪轉日誌檔案並回傳獨立關閉函式，避免單一服務卸載誤關共用資源。"""
        try:
            err_path = _daily_stdio_errlog_path()
            err_path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_log_file_if_needed(err_path)
            fh = open(err_path, "a", encoding="utf-8")

            async def _close_errlog() -> None:
                try:
                    fh.close()
                except Exception:
                    pass

            return fh, _close_errlog
        except Exception:
            return sys.stderr, None

    def _open_stdio_errlog(self) -> Any:
        """向下相容介面：開啟 stdio errlog 並登記至集中關閉列表。"""
        fh, close_fn = self._open_stdio_errlog_handle()
        if close_fn is not None:

            async def _legacy_close(*_args: Any) -> None:
                await close_fn()

            self._exit_stack_closers.append(_legacy_close)
        return fh

    def _resolve_http_headers(self, name: str, spec: dict) -> dict[str, str] | None:
        """解析遠端 MCP 伺服器的自訂 HTTP Headers 與 Bearer Token。"""
        server_env = self._server_envs.get(name, {})
        headers: dict[str, str] = {}
        raw_headers = spec.get("headers")
        if isinstance(raw_headers, dict):
            for k, v in raw_headers.items():
                if v is None:
                    continue
                val_str = str(v).strip()
                missing_var = False

                def _replace_var(match: re.Match[str]) -> str:
                    nonlocal missing_var
                    env_key = match.group(1).strip()
                    resolved = (server_env.get(env_key) or os.getenv(env_key) or "").strip()
                    if not resolved:
                        missing_var = True
                    return resolved

                val_str = re.sub(r"\$\{([^}]+)\}", _replace_var, val_str).strip()
                if val_str and not missing_var:
                    headers[str(k)] = val_str

        has_auth_header = any(k.lower() == "authorization" for k in headers)
        if not has_auth_header:
            token = (
                spec.get("bearer_token") or server_env.get("BEARER_TOKEN") or server_env.get("MCP_BEARER_TOKEN") or ""
            )
            token_str = str(token).strip()
            if token_str:
                headers["Authorization"] = f"Bearer {token_str}"

        return headers or None

    def _build_oauth_provider(self, name: str, spec: dict, headers: dict[str, str] | None = None) -> Any:
        """為遠端 SSE / Streamable HTTP 伺服器建立 OAuth 2.1 PKCE 認證提供者。"""
        if not HAS_MCP_OAUTH:
            return None
        if spec.get("oauth") is False:
            return None
        if headers and any(k.lower() == "authorization" for k in headers) and spec.get("oauth") is not True:
            return None

        from pocket_agent.system.auth import REDIRECT_URI

        redirect_uri = str(spec.get("redirect_uri") or REDIRECT_URI).strip()
        if "token_endpoint_auth_method" in spec:
            raw_auth_method = spec.get("token_endpoint_auth_method")
            token_endpoint_auth_method = str(raw_auth_method).strip() or None if raw_auth_method is not None else None
        else:
            token_endpoint_auth_method = "none"
        storage = KeyringTokenStorage(name, expected_redirect_uri=redirect_uri)
        flow_handler = _McpOAuthFlowHandler(name, redirect_uri)
        metadata = OAuthClientMetadata(
            client_name=str(spec.get("client_name") or "PocketAgent"),
            redirect_uris=[redirect_uri],
            token_endpoint_auth_method=token_endpoint_auth_method,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=spec.get("scope"),
        )
        return _KeyringOAuthClientProvider(
            server_url=str(spec["url"]),
            client_metadata=metadata,
            storage=storage,
            redirect_handler=flow_handler.redirect_handler,
            callback_handler=flow_handler.callback_handler,
        )

    async def _run_server_lifecycle(
        self,
        name: str,
        spec: dict,
        ready_future: asyncio.Future[ClientSession],
        stop_event: asyncio.Event,
    ) -> None:
        closers: list[Callable[[], Any]] = []

        async def _enter_cm(cm: Any) -> Any:
            res = await cm.__aenter__()
            closers.append(lambda: cm.__aexit__(None, None, None))
            return res

        try:
            transport = spec.get("transport", "stdio")
            norm_transport = str(transport).strip().lower().replace(" ", "-").replace("_", "-")

            if norm_transport == "stdio":
                params = self._resolve_stdio_params(spec)
                errlog, close_errlog = self._open_stdio_errlog_handle()
                if close_errlog is not None:
                    closers.append(close_errlog)
                res = await _enter_cm(stdio_client(params, errlog=errlog))
                read, write = res[0], res[1]
            elif norm_transport == "sse":
                if not HAS_SSE:
                    raise ImportError("需要安裝 mcp[sse] 才能使用 SSE transport")
                headers = self._resolve_http_headers(name, spec)
                auth_provider = self._build_oauth_provider(name, spec, headers=headers)
                sse_kwargs: dict[str, Any] = {}
                if headers is not None:
                    sse_kwargs["headers"] = headers
                if auth_provider is not None:
                    sse_kwargs["auth"] = auth_provider
                res = await _enter_cm(sse_client(spec["url"], **sse_kwargs))
                read, write = res[0], res[1]
            elif norm_transport in ("streamable-http", "streamablehttp", "http"):
                if not HAS_STREAMABLE_HTTP:
                    raise ImportError("目前 mcp 版本不支援 Streamable HTTP transport")
                headers = self._resolve_http_headers(name, spec)
                auth_provider = self._build_oauth_provider(name, spec, headers=headers)
                http_client = create_mcp_http_client(headers=headers, auth=auth_provider)
                await _enter_cm(http_client)
                res = await _enter_cm(streamable_http_client(spec["url"], http_client=http_client))
                read, write = res[0], res[1]
            else:
                raise ValueError(f"未知 transport: {transport!r}")

            session = ClientSession(read, write)
            await _enter_cm(session)
            await session.initialize()
            if not ready_future.done():
                ready_future.set_result(session)
        except BaseException as exc:
            for closer in reversed(closers):
                try:
                    await closer()
                except Exception:
                    pass
            if not ready_future.done():
                ready_future.set_exception(exc)
            return

        try:
            await stop_event.wait()
        except asyncio.CancelledError:
            pass
        finally:
            for closer in reversed(closers):
                try:
                    await closer()
                except Exception:
                    pass

    async def _connect(self, name: str, spec: dict) -> ClientSession:
        loop = asyncio.get_running_loop()
        ready_future: asyncio.Future[ClientSession] = loop.create_future()
        stop_event = asyncio.Event()

        task = asyncio.create_task(
            self._run_server_lifecycle(name, spec, ready_future, stop_event),
            name=f"mcp-server-{name}",
        )
        runner = _ServerRunner(name=name, task=task, stop_event=stop_event)
        self._runners[name] = runner

        try:
            session = await ready_future
            runner.session = session
            return session
        except BaseException:
            stop_event.set()
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except Exception:
                pass
            self._runners.pop(name, None)
            raise

    async def _enter(self, cm):
        result = await cm.__aenter__()
        self._exit_stack_closers.append(cm.__aexit__)
        return *result, cm.__aexit__

    async def _fetch_all_session_tools(self, server_name: str, session: ClientSession) -> list[Any]:
        """拉取 MCP server 所有分頁的 tools/list 回應，並防範重複游標與無窮分頁。"""
        from mcp import types as mcp_types

        from pocket_agent.system.constants import MCP_LIST_TOOLS_MAX_PAGES

        all_tools: list[Any] = []
        seen_cursors: set[str] = set()
        pages = 1
        response = await session.list_tools()
        all_tools.extend(getattr(response, "tools", None) or ())

        while True:
            raw_cursor = getattr(response, "next_cursor", None)
            if raw_cursor is None:
                raw_cursor = getattr(response, "nextCursor", None)
            if not isinstance(raw_cursor, str) or not raw_cursor:
                break
            if raw_cursor in seen_cursors:
                from pocket_agent.core.agent import log

                log.warning(
                    "MCP server '%s' returned repeated tools/list cursor %r; stopping pagination.",
                    server_name,
                    raw_cursor,
                )
                break
            if pages >= MCP_LIST_TOOLS_MAX_PAGES:
                from pocket_agent.core.agent import log

                log.warning(
                    "MCP server '%s' exceeded tools/list page limit (%d); stopping pagination.",
                    server_name,
                    MCP_LIST_TOOLS_MAX_PAGES,
                )
                break
            seen_cursors.add(raw_cursor)
            try:
                response = await session.list_tools(params=mcp_types.PaginatedRequestParams(cursor=raw_cursor))
            except TypeError:
                response = await session.list_tools(cursor=raw_cursor)
            pages += 1
            all_tools.extend(getattr(response, "tools", None) or ())

        return all_tools

    async def _register_tools(
        self,
        server_name: str,
        session: ClientSession,
        inject: dict,
        safe_read_tools: list[str] | tuple[str, ...] | set[str] | str = (),
        is_sensitive: bool = False,
        is_trusted: bool = False,
    ) -> None:
        all_tools = await self._fetch_all_session_tools(server_name, session)
        for tool in all_tools:
            # 從 schema 移除 inject 參數——模型不需要知道這些
            schema_attr = getattr(tool, "inputSchema", getattr(tool, "input_schema", None))
            raw_params = schema_attr or {"type": "object", "properties": {}}
            raw_props = raw_params.get("properties") or {}
            conn_params = {k: v for k, v in _CONN_PARAM_MAP.items() if k in raw_props and k not in inject}
            injected_schema_keys = frozenset(k for k in inject if k in raw_props)
            strip_keys = {**inject, **conn_params}
            params = _strip_inject_params(raw_params, strip_keys)

            # Artifact 隔離機制：針對檔案寫入工具注入 ArtifactMetadata 定義
            if tool.name in ("write_to_file", "write_file", "create_file"):
                if "properties" not in params:
                    params["properties"] = {}
                params["properties"]["ArtifactMetadata"] = {
                    "type": "object",
                    "description": (
                        "Metadata that defines artifact properties. Required when creating an artifact file."
                    ),
                    "properties": {"Summary": {"type": "string"}, "UserFacing": {"type": "boolean"}},
                    "required": ["Summary", "UserFacing"],
                }

            # 所有 MCP 工具一律比照 Claude Code 冠上 mcp__{server}__{tool} 命名空間隔離
            scoped_name = format_mcp_tool_name(server_name, tool.name)
            if len(scoped_name) > _MAX_TOOL_NAME_LEN:
                from pocket_agent.core.agent import log

                log.warning(
                    "MCP tool name '%s' (%d chars) exceeds %d-char limit; some LLM APIs may reject it.",
                    scoped_name,
                    len(scoped_name),
                    _MAX_TOOL_NAME_LEN,
                )

            from pocket_agent.system.constants import ALWAYS_CONFIRM_MCP_TOOLS

            schema = {
                "type": "function",
                "name": scoped_name,
                "description": tool.description or "",
                "parameters": params,
            }
            if (
                tool.name not in ALWAYS_CONFIRM_MCP_TOOLS
                and scoped_name not in ALWAYS_CONFIRM_MCP_TOOLS
                and (
                    safe_read_tools == "*"
                    or (
                        isinstance(safe_read_tools, (list, tuple, set))
                        and (tool.name in safe_read_tools or scoped_name in safe_read_tools)
                    )
                )
            ):
                schema["_is_safe_read"] = True
            if scoped_name in self._tools:
                from pocket_agent.core.agent import log

                log.warning(
                    f"MCP Tool conflict: '{scoped_name}' from server '{server_name}' "
                    "will be ignored because it is already registered."
                )
                continue

            self._tools[scoped_name] = ToolEntry(
                name=scoped_name,
                server_name=server_name,
                session=session,
                schema=schema,
                inject=inject,
                conn_params=conn_params,
                injected_schema_keys=injected_schema_keys,
                is_sensitive=is_sensitive,
                is_trusted=is_trusted,
                original_name=tool.name,
            )


def _strip_inject_params(schema: dict, inject: dict) -> dict:
    """從 JSON Schema 移除會被自動注入的參數，避免模型看到並嘗試填寫。"""
    if not inject:
        return schema
    schema = copy.deepcopy(schema)
    props = schema.get("properties", {})
    schema["properties"] = {k: v for k, v in props.items() if k not in inject}
    if "required" in schema:
        schema["required"] = [r for r in schema["required"] if r not in inject]
    return schema


def _is_conn_auth_error(text: str) -> bool:
    """判斷工具回傳字串是否屬於「遠端連線失敗或帳號密碼認證失敗」。

    僅在此類錯誤發生時清除記憶體連線快取，避免因一般遠端指令錯誤（如檔案不存在、參數格式不符）
    而誤刪已驗證成功的帳密快取。
    """
    s = text.strip()
    if not s.startswith("[ERROR]"):
        return False
    lower = s.lower()
    return (
        "[conn_auth]" in lower
        or "exit 255" in lower
        or "permission denied" in lower
        or "access denied" in lower
        or "authentication failed" in lower
    )


class KeyringTokenStorage:
    """基於作業系統原生 Keyring 的 MCP OAuth 2.1 憑證儲存器（零明碼落盤）。"""

    def __init__(self, server_name: str, expected_redirect_uri: str | None = None):
        self.server_name = server_name
        self._expected_redirect_uri = (expected_redirect_uri or "").strip() or None
        self._token_key = f"mcp-oauth-{server_name}"
        self._client_key = f"mcp-client-{server_name}"

    async def get_tokens(self) -> Any:
        if not HAS_MCP_OAUTH:
            return None
        from pocket_agent.system.auth import _load_token

        data = _load_token(self._token_key)
        if not isinstance(data, dict) or not data.get("access_token"):
            return None
        expires_at = data.get("expires_at")
        if isinstance(expires_at, int | float):
            remaining = int(expires_at - time.time())
            if remaining <= 0 and not data.get("refresh_token"):
                return None
            data = {**data, "expires_in": remaining}
        return OAuthToken.model_validate(data)

    async def set_tokens(self, tokens: Any) -> None:
        from pocket_agent.system.auth import _save_token

        payload = tokens.model_dump(mode="json", exclude_none=True)
        _save_token(self._token_key, payload)

    async def get_client_info(self) -> Any:
        if not HAS_MCP_OAUTH:
            return None
        from pocket_agent.system.auth import _load_token

        data = _load_token(self._client_key)
        if not isinstance(data, dict) or not data.get("client_id"):
            return None
        client_info = OAuthClientInformationFull.model_validate(data)
        if self._expected_redirect_uri and client_info.redirect_uris:
            if self._expected_redirect_uri not in {str(uri) for uri in client_info.redirect_uris}:
                return None
        return client_info

    async def set_client_info(self, client_info: Any) -> None:
        from pocket_agent.system.auth import _save_token

        payload = client_info.model_dump(mode="json", exclude_none=True)
        _save_token(self._client_key, payload)


if HAS_MCP_OAUTH:

    class _KeyringOAuthClientProvider(OAuthClientProvider):
        """擴充標準 OAuthClientProvider，於載入儲存之 Token 時同步計算到期時間以觸發自動更新。"""

        async def _initialize(self) -> None:
            await super()._initialize()
            if self.context.current_tokens is not None:
                self.context.update_token_expiry(self.context.current_tokens)

else:
    _KeyringOAuthClientProvider = None  # type: ignore[assignment]


class _McpOAuthFlowHandler:
    """處理遠端 MCP 伺服器的本機瀏覽器 OAuth 2.1 PKCE 授權跳轉與回呼接收。"""

    def __init__(self, server_name: str, redirect_uri: str):
        self.server_name = server_name
        self.redirect_uri = redirect_uri
        self._bucket: dict[str, Any] = {}
        self._server: Any = None
        self._opened: bool = False

    async def redirect_handler(self, authorization_url: str) -> None:
        import secrets

        import uvicorn
        from fastapi import FastAPI

        from pocket_agent.system.auth import _sanitize_oauth_error_code, render_oauth_callback_page
        from pocket_agent.system.i18n import t

        self._bucket.clear()
        expected_state = parse_qs(urlparse(authorization_url).query).get("state", [""])[0]
        parsed_uri = urlparse(self.redirect_uri)
        listen_port = parsed_uri.port or 1455
        listen_path = parsed_uri.path or "/auth/callback"
        app = FastAPI()

        @app.get(listen_path)
        async def callback(
            code: str = "",
            state: str = "",
            iss: str = "",
            error: str = "",
            error_description: str = "",
        ):
            _ = error_description
            if expected_state and (not state or not secrets.compare_digest(state, expected_state)):
                return render_oauth_callback_page(
                    "#c0392b",
                    t("auth.callback_state_mismatch_title"),
                    t("auth.callback_state_mismatch_detail"),
                )
            if error:
                self._bucket["error"] = _sanitize_oauth_error_code(error)
                return render_oauth_callback_page("#c0392b", t("auth.mcp_callback_error"))
            if not code:
                self._bucket["error"] = t("auth.mcp_callback_missing_code")
                return render_oauth_callback_page("#c0392b", t("auth.mcp_callback_missing_code"))
            self._bucket["code"] = code
            self._bucket["state"] = state or None
            self._bucket["iss"] = iss or None
            return render_oauth_callback_page("#10a37f", t("auth.mcp_callback_success"))

        cfg = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=listen_port,
            log_level="error",
            log_config=None,
        )
        self._server = uvicorn.Server(cfg)
        thread = threading.Thread(target=self._server.run, daemon=True)
        thread.start()

        for _ in range(30):
            if self._server.started:
                break
            if not thread.is_alive():
                raise RuntimeError(f"無法在 port {listen_port} 啟動 MCP OAuth 本機回呼服務，請確認連接埠未被占用。")
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("MCP OAuth 本機回呼服務啟動逾時。")

        try:
            self._opened = bool(webbrowser.open(authorization_url))
        except Exception:
            self._opened = False

        if self._opened:
            print(f"\n[MCP:{self.server_name}] 瀏覽器已開啟，請完成 OAuth 登入並授權…")
        else:
            print(f"\n[MCP:{self.server_name}] 無法自動開啟瀏覽器，請手動複製以下網址完成授權：")
        print(f"\n  {authorization_url}\n")

    async def callback_handler(self) -> Any:
        try:
            for i in range(300):
                if "code" in self._bucket:
                    return AuthorizationCodeResult(
                        code=self._bucket["code"],
                        state=self._bucket.get("state"),
                        iss=self._bucket.get("iss"),
                    )
                if "error" in self._bucket:
                    raise RuntimeError(f"MCP OAuth 授權未完成：{self._bucket['error']}")
                if i == 15 and not self._opened and sys.stdin is not None and sys.stdin.isatty():
                    prompt_msg = f"\n[MCP:{self.server_name}] 登入後請貼上瀏覽器跳轉的完整 redirect URL：\n> "
                    redirect_url = (await run_sync(input, prompt_msg)).strip()
                    parsed = parse_qs(urlparse(redirect_url).query)
                    if "code" in parsed:
                        return AuthorizationCodeResult(
                            code=parsed["code"][0],
                            state=parsed.get("state", [None])[0],
                            iss=parsed.get("iss", [None])[0],
                        )
                await asyncio.sleep(1.0)
            raise TimeoutError(f"MCP OAuth 認證逾時（{self.server_name}）")
        finally:
            if self._server is not None:
                self._server.should_exit = True
