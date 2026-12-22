"""Microsoft SQL Server (MSSQL) 唯讀連線轉接器（Adapter Pattern）。"""

import importlib
import os
import re
from typing import Any

from mcp_servers._shared import (
    CONSTANTS,
    DEFAULT_REDACTION_POLICY,
    AuditLogger,
    ConnAuthError,
    CredentialCache,
    ReadOnlyDatabaseAdapter,
    append_error_hint,
    clean_param,
    format_network_db_audit_target,
    parse_clamped_int_env,
    resolve_network_db_connection_params,
    t,
    tty_prompt_secret,
    tty_prompt_text,
)

_USER_RE = re.compile(r"^[a-zA-Z0-9_.@$\-\\]+$")
_DRIVER_RE = re.compile(r"^[a-zA-Z0-9_.\- ]+$")
_MSSQL_CONN_ERROR_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("im002", "data source name not found", "找不到資料來源名稱", "libodbc"), "mssql_mcp.conn_hint_driver"),
    (("18456", "login failed", "authentication failed", "使用者登入失敗"), "mssql_mcp.conn_hint_auth"),
    (
        ("10061", "tcp provider", "network address", "timed out", "timeout", "connection refused", "連線被拒"),
        "mssql_mcp.conn_hint_network",
    ),
    (("4060", "cannot open database"), "mssql_mcp.conn_hint_database"),
    (("certificate", "ssl", "tls", "trustservercertificate"), "mssql_mcp.conn_hint_tls"),
)


def load_mssql_driver() -> tuple[str, Any]:
    """延遲載入 SQL Server 驅動（優先使用 pymssql，次選 pyodbc）。"""
    for mod_name, driver_type in (("pymssql", "pymssql"), ("pyodbc", "pyodbc")):
        try:
            mod = importlib.import_module(mod_name)
            return driver_type, mod
        except ImportError:
            continue
    raise RuntimeError(t("mssql_mcp.driver_missing"))


def _resolve_odbc_driver(pyodbc_mod: Any) -> str:
    custom = clean_param(os.getenv("MSSQL_DRIVER"))
    if custom:
        if not _DRIVER_RE.match(custom):
            raise ValueError(t("mssql_mcp.invalid_driver_name"))
        return custom
    preferred = (
        "ODBC Driver 18 for SQL Server",
        "ODBC Driver 17 for SQL Server",
        "SQL Server Native Client 11.0",
        "SQL Server",
    )
    try:
        installed = set(pyodbc_mod.drivers())
        for candidate in preferred:
            if candidate in installed:
                return candidate
    except Exception:
        pass
    return preferred[0]


def _escape_odbc_value(val: str) -> str:
    """為 ODBC 連線字串屬性值加上大括號跳脫，避免分號注入。"""
    return "{" + val.replace("}", "}}") + "}"


def adapt_placeholders(sql: str, conn: Any) -> str:
    """根據底層連線驅動轉換參數佔位符（pyodbc 使用 ?，忽略單引號字串常值內之 %s）。"""
    mod_name = type(conn).__module__.lower()
    if "pyodbc" not in mod_name:
        return sql

    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        if sql[i] == "'":
            out.append("'")
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 1
                        out.append(sql[i])
                        i += 1
                        continue
                    i += 1
                    break
                i += 1
            continue
        if sql[i : i + 2] == "%s":
            out.append("?")
            i += 2
            continue
        out.append(sql[i])
        i += 1
    return "".join(out)


class MssqlReadOnlyAdapter(ReadOnlyDatabaseAdapter):
    """封裝 MSSQL 憑證快取、雙驅動唯讀隔離、查詢與鎖等待逾時及快速中止。"""

    def __init__(
        self,
        *,
        cache: CredentialCache | None = None,
        audit: AuditLogger | None = None,
    ) -> None:
        self.cache = cache or CredentialCache(ttl_seconds=CONSTANTS.mssql_creds_cache_ttl_sec)
        self.audit = audit or AuditLogger("mssql")

    def clear_cache(self) -> None:
        self.cache.clear()

    def format_audit_target(
        self,
        host: str = "",
        port: str = "",
        user: str = "",
        db: str = "",
    ) -> str:
        return format_network_db_audit_target(
            self.cache,
            env_prefix="MSSQL",
            default_port="1433",
            host=host,
            port=port,
            user=user,
            db=db,
        )

    def resolve_connection_params(
        self,
        mssql_host: str = "",
        mssql_port: str = "",
        mssql_user: str = "",
        mssql_password: str = "",
        mssql_database: str = "",
    ) -> tuple[str, str, str, str, str]:
        """依「注入參數 → 記憶體快取 → 環境變數 → 終端機互動詢問」順序取得 SQL Server 連線參數。"""
        return resolve_network_db_connection_params(
            self.cache,
            env_prefix="MSSQL",
            default_port="1433",
            prompt_host_key="mssql_mcp.prompt_host",
            prompt_port_key="mssql_mcp.prompt_port",
            prompt_user_key="mssql_mcp.prompt_user",
            prompt_password_key="mssql_mcp.prompt_password",
            missing_host_key="mssql_mcp.missing_host",
            missing_user_key="mssql_mcp.missing_user",
            missing_password_key="mssql_mcp.missing_password",
            host=mssql_host,
            port=mssql_port,
            user=mssql_user,
            password=mssql_password,
            database=mssql_database,
            allow_host_backslash=True,
            user_pattern=_USER_RE,
            prompt_text_fn=tty_prompt_text,
            prompt_secret_fn=tty_prompt_secret,
        )

    @staticmethod
    def _apply_session_guards(cursor: Any, lock_timeout_ms: int) -> None:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;")
        try:
            cursor.execute(f"SET LOCK_TIMEOUT {lock_timeout_ms};")
        except Exception:
            pass

    def connect(
        self,
        mssql_host: str = "",
        mssql_port: str = "",
        mssql_user: str = "",
        mssql_password: str = "",
        mssql_database: str = "",
    ) -> Any:
        """建立遠端 SQL Server 連線並強制設定為唯讀交易隔離與鎖等待上限。"""
        try:
            host, port, user, password, database = self.resolve_connection_params(
                mssql_host, mssql_port, mssql_user, mssql_password, mssql_database
            )
        except ValueError as exc:
            self.clear_cache()
            raise ConnAuthError(f"[CONN_AUTH] {DEFAULT_REDACTION_POLICY.redact(str(exc))}") from exc

        driver_type, driver_mod = load_mssql_driver()
        connect_timeout = parse_clamped_int_env(
            "MSSQL_CONNECT_TIMEOUT",
            CONSTANTS.mssql_default_connect_timeout_sec,
            CONSTANTS.mssql_min_connect_timeout_sec,
            CONSTANTS.mssql_max_connect_timeout_sec,
        )
        query_timeout = parse_clamped_int_env(
            "MSSQL_QUERY_TIMEOUT_SEC",
            CONSTANTS.mssql_default_query_timeout_sec,
            CONSTANTS.mssql_min_query_timeout_sec,
            CONSTANTS.mssql_max_query_timeout_sec,
        )
        lock_timeout_ms = parse_clamped_int_env(
            "MSSQL_LOCK_TIMEOUT_MS",
            CONSTANTS.mssql_default_lock_timeout_ms,
            CONSTANTS.mssql_min_lock_timeout_ms,
            CONSTANTS.mssql_max_lock_timeout_ms,
        )
        db_kwarg = {"database": database} if database else {}

        conn = None
        try:
            if driver_type == "pymssql":
                conn = driver_mod.connect(
                    server=host,
                    port=int(port),
                    user=user,
                    password=password,
                    login_timeout=connect_timeout,
                    timeout=query_timeout,
                    autocommit=False,
                    **db_kwarg,
                )
            else:
                odbc_driver = _resolve_odbc_driver(driver_mod)
                encrypt_env = (clean_param(os.getenv("MSSQL_ENCRYPT")) or "yes").lower()
                encrypt_val = "no" if encrypt_env in ("no", "false", "0") else "yes"
                trust_env = (clean_param(os.getenv("MSSQL_TRUST_SERVER_CERTIFICATE")) or "yes").lower()
                trust_val = "no" if trust_env in ("no", "false", "0") else "yes"
                db_part = f"DATABASE={_escape_odbc_value(database)};" if database else ""
                conn_str = (
                    f"DRIVER={_escape_odbc_value(odbc_driver)};"
                    f"SERVER=tcp:{host},{port};"
                    f"{db_part}"
                    f"UID={_escape_odbc_value(user)};"
                    f"PWD={_escape_odbc_value(password)};"
                    "ApplicationIntent=ReadOnly;"
                    f"Encrypt={encrypt_val};"
                    f"TrustServerCertificate={trust_val};"
                )
                conn = driver_mod.connect(conn_str, timeout=connect_timeout, autocommit=False)
                conn.timeout = query_timeout

            cursor = conn.cursor()
            try:
                self._apply_session_guards(cursor, lock_timeout_ms)
            finally:
                cursor.close()
            return conn
        except Exception as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            self.clear_cache()
            safe_err = DEFAULT_REDACTION_POLICY.redact(str(exc))
            msg = append_error_hint(t("mssql_mcp.conn_failed", error=safe_err), safe_err, _MSSQL_CONN_ERROR_HINTS)
            raise ConnAuthError(f"[CONN_AUTH] {msg}") from exc

    def abort_connection(self, conn: Any, cursor: Any = None) -> None:
        """截斷大查詢或讀取異常時先嘗試取消游標並直接關閉連線，避免排空剩餘 TDS 封包。"""
        if cursor is not None:
            cancel_fn = getattr(cursor, "cancel", None)
            if callable(cancel_fn):
                try:
                    cancel_fn()
                except Exception:
                    pass
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


MSSQL_ADAPTER = MssqlReadOnlyAdapter()
