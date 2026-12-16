"""MongoDB 唯讀連線與憑證管理轉接器（Adapter Pattern）。"""

import importlib
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

from mcp_servers._shared import (
    CONSTANTS,
    DEFAULT_REDACTION_POLICY,
    AuditLogger,
    ConnAuthError,
    CredentialCache,
    append_error_hint,
    clean_param,
    is_empty_or_null,
    t,
    tty_prompt_secret,
    tty_prompt_text,
    validate_host,
    validate_port,
)

_VALID_READ_PREFERENCES = frozenset(
    {
        "secondaryPreferred",
        "secondary",
        "primaryPreferred",
        "primary",
        "nearest",
    }
)
_USER_RE = re.compile(r"^[a-zA-Z0-9_.@$\-]+$")
_REPLICA_SET_RE = re.compile(r"^[a-zA-Z0-9_.\-]+$")
_AUTH_MECH_RE = re.compile(r"^[A-Z0-9\-]+$")
_DB_ILLEGAL_CHARS = set('/\\." $*<>:|?\x00')
_MONGODB_CONN_ERROR_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("authentication failed", "auth failed", "bad auth", "mechanism"), "mongodb_mcp.conn_hint_auth"),
    (
        (
            "serverselectiontimeouterror",
            "timed out",
            "timeout",
            "connection refused",
            "nodename nor servname",
            "name or service not known",
            "no servers available",
        ),
        "mongodb_mcp.conn_hint_network",
    ),
    (("ssl", "tls", "certificate"), "mongodb_mcp.conn_hint_tls"),
)


def load_pymongo_driver() -> Any:
    """延遲載入 pymongo 驅動。"""
    try:
        return importlib.import_module("pymongo")
    except ImportError as exc:
        raise RuntimeError(t("mongodb_mcp.driver_missing")) from exc


def _parse_int_env(name: str, default: int, min_val: int, max_val: int) -> int:
    raw = clean_param(os.getenv(name))
    if not raw:
        return default
    try:
        return max(min_val, min(int(raw), max_val))
    except ValueError:
        return default


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = clean_param(os.getenv(name)).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def validate_mongo_db_name(value: str, field_name: str = "MONGODB_DATABASE") -> str:
    """驗證 MongoDB 資料庫名稱格式。"""
    clean = value.strip()
    if not clean or clean.startswith("-") or any(ch in _DB_ILLEGAL_CHARS for ch in clean):
        raise ValueError(t("mongodb_mcp.invalid_database", field_name=field_name))
    return clean


def validate_mongo_user(value: str, field_name: str = "MONGODB_USER") -> str:
    """驗證 MongoDB 登入帳號格式（允許空值以外之合法字元，禁止控制字元）。"""
    clean = value.strip()
    if not clean or clean.startswith("-") or not _USER_RE.match(clean):
        raise ValueError(t("mongodb_mcp.invalid_user", field_name=field_name))
    return clean


def validate_mongo_hosts(raw: str, default_port: str = "27017") -> str:
    """驗證單主機或逗號分隔之多節點 MongoDB 主機清單（host / host:port / [ipv6]:port）。"""
    clean = raw.strip()
    if not clean:
        raise ValueError(t("mongodb_mcp.missing_host"))
    normalized: list[str] = []
    for item in clean.split(","):
        part = item.strip()
        if not part:
            raise ValueError(t("mongodb_mcp.invalid_host_entry", value=part))
        if part.startswith("["):
            end_bracket = part.find("]")
            if end_bracket == -1:
                raise ValueError(t("mongodb_mcp.invalid_host_entry", value=part))
            host_only = part[1:end_bracket]
            rest = part[end_bracket + 1 :]
            norm_host = validate_host(host_only, "MONGODB_HOST", bracket_ipv6=True)
            if rest:
                if not rest.startswith(":"):
                    raise ValueError(t("mongodb_mcp.invalid_host_entry", value=part))
                norm_port = validate_port(rest[1:], "MONGODB_PORT")
                normalized.append(f"{norm_host}:{norm_port}")
            else:
                normalized.append(f"{norm_host}:{default_port}" if default_port else norm_host)
        elif part.count(":") == 1:
            host_only, port_only = part.split(":", 1)
            norm_host = validate_host(host_only, "MONGODB_HOST")
            norm_port = validate_port(port_only, "MONGODB_PORT")
            normalized.append(f"{norm_host}:{norm_port}")
        else:
            norm_host = validate_host(part, "MONGODB_HOST", bracket_ipv6=True)
            normalized.append(norm_host)
    return ",".join(normalized)


def validate_mongo_uri(raw: str) -> str:
    """驗證 MongoDB URI 格式（僅允許 mongodb:// 或 mongodb+srv://，禁止控制字元與空白）。"""
    clean = raw.strip()
    if not clean or any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError(t("mongodb_mcp.invalid_uri"))
    parsed = urlsplit(clean)
    if parsed.scheme not in ("mongodb", "mongodb+srv") or not parsed.hostname:
        raise ValueError(t("mongodb_mcp.invalid_uri"))
    return clean


def _parse_read_preference() -> str:
    raw = clean_param(os.getenv("MONGODB_READ_PREFERENCE"))
    if not raw:
        return "secondaryPreferred"
    if raw not in _VALID_READ_PREFERENCES:
        raise ValueError(t("mongodb_mcp.invalid_read_preference", value=raw))
    return raw


def _parse_tls_kwargs() -> dict[str, Any]:
    raw_tls = clean_param(os.getenv("MONGODB_TLS")).lower()
    raw_ca = clean_param(os.getenv("MONGODB_TLS_CA"))
    allow_invalid = _parse_bool_env("MONGODB_TLS_ALLOW_INVALID_CERTS", False)
    kwargs: dict[str, Any] = {}
    if raw_tls:
        if raw_tls in ("1", "true", "yes", "on"):
            kwargs["tls"] = True
        elif raw_tls in ("0", "false", "no", "off"):
            kwargs["tls"] = False
        else:
            raise ValueError(t("mongodb_mcp.invalid_tls", value=raw_tls))
    if raw_ca:
        ca_path = Path(raw_ca).expanduser()
        if not ca_path.is_file():
            raise ValueError(t("mongodb_mcp.tls_ca_not_found", path=raw_ca))
        kwargs["tls"] = True
        kwargs["tlsCAFile"] = str(ca_path)
    if allow_invalid:
        kwargs["tlsAllowInvalidCertificates"] = True
    return kwargs


class MongoReadOnlyAdapter:
    """封裝 MongoDB 憑證快取、URI／分散欄位雙模式連線、TLS 與逾時保護（Adapter Pattern）。"""

    def __init__(
        self,
        *,
        cache: CredentialCache | None = None,
        audit: AuditLogger | None = None,
    ) -> None:
        self.cache = cache or CredentialCache(ttl_seconds=CONSTANTS.mongodb_creds_cache_ttl_sec)
        self.audit = audit or AuditLogger("mongodb")

    def clear_cache(self) -> None:
        self.cache.clear()

    def format_audit_target(
        self,
        host: str = "",
        port: str = "",
        user: str = "",
        db: str = "",
        uri: str = "",
    ) -> str:
        eff_uri = clean_param(uri) or self.cache.get_secret("MONGODB_URI") or clean_param(os.getenv("MONGODB_URI"))
        if eff_uri:
            try:
                parsed = urlsplit(eff_uri)
                db_seg = db.strip() or parsed.path.lstrip("/") or "*"
                host_part = parsed.hostname or "?"
                if parsed.port:
                    host_part = f"{host_part}:{parsed.port}"
                return DEFAULT_REDACTION_POLICY.redact(f"{parsed.scheme}://{host_part}/{db_seg}")
            except Exception:
                return "mongodb://[REDACTED]"
        h = host.strip() or self.cache.get("MONGODB_HOST") or clean_param(os.getenv("MONGODB_HOST")) or "?"
        p = port.strip() or self.cache.get("MONGODB_PORT") or clean_param(os.getenv("MONGODB_PORT")) or "27017"
        u = user.strip() or self.cache.get("MONGODB_USER") or clean_param(os.getenv("MONGODB_USER")) or "?"
        d = db.strip() or self.cache.get("MONGODB_DATABASE") or clean_param(os.getenv("MONGODB_DATABASE")) or "*"
        return DEFAULT_REDACTION_POLICY.redact(f"{u}@{h}:{p}/{d}")

    def resolve_connection_params(
        self,
        mongodb_host: str = "",
        mongodb_port: str = "",
        mongodb_user: str = "",
        mongodb_password: str = "",
        mongodb_database: str = "",
        mongodb_uri: str = "",
    ) -> dict[str, str]:
        """依「注入參數 → 記憶體快取 → 環境變數 → 終端機互動詢問」順序解析 MongoDB 連線參數。"""
        with self.cache.lock:
            allow_no_auth = _parse_bool_env("MONGODB_ALLOW_NO_AUTH", False)
            cached_uri = self.cache.get_secret("MONGODB_URI")
            env_uri = clean_param(os.getenv("MONGODB_URI"))
            uri = clean_param(mongodb_uri) or cached_uri or env_uri

            cached_db = self.cache.get("MONGODB_DATABASE")
            env_db = clean_param(os.getenv("MONGODB_DATABASE"))
            database = clean_param(mongodb_database) or cached_db or env_db
            if database:
                database = validate_mongo_db_name(database, "MONGODB_DATABASE")

            if uri:
                uri = validate_mongo_uri(uri)
                parsed = urlsplit(uri)
                uri_has_creds = bool(parsed.username)
                if not database and parsed.path and parsed.path.strip("/"):
                    db_from_uri = parsed.path.strip("/").split("/", 1)[0]
                    if db_from_uri:
                        database = validate_mongo_db_name(db_from_uri, "MONGODB_DATABASE")

                user = ""
                password = ""
                if not uri_has_creds and not allow_no_auth:
                    cached_user = self.cache.get("MONGODB_USER")
                    env_user = clean_param(os.getenv("MONGODB_USER"))
                    user = clean_param(mongodb_user) or cached_user or env_user
                    if not user:
                        user = clean_param(
                            tty_prompt_text(
                                t("mongodb_mcp.prompt_user", host=parsed.hostname or "URI"), hint="MONGODB_*"
                            )
                        )
                    if not user:
                        raise ValueError(t("mongodb_mcp.missing_user"))
                    user = validate_mongo_user(user, "MONGODB_USER")

                    password = mongodb_password if not is_empty_or_null(mongodb_password) else ""
                    if not password and cached_user == user:
                        password = self.cache.get_secret("MONGODB_PASSWORD")
                    if not password and (not env_user or env_user == user):
                        env_pw = os.getenv("MONGODB_PASSWORD")
                        if not is_empty_or_null(env_pw):
                            password = str(env_pw)
                    if not password:
                        password = tty_prompt_secret(
                            t("mongodb_mcp.prompt_password", user=user, host=parsed.hostname or "URI")
                        )
                    if not password:
                        raise ValueError(t("mongodb_mcp.missing_password"))

                self.cache.update({"MONGODB_DATABASE": database, "MONGODB_USER": user})
                self.cache.set_secret("MONGODB_URI", uri)
                if password:
                    self.cache.set_secret("MONGODB_PASSWORD", password)
                return {
                    "uri": uri,
                    "host": parsed.hostname or "",
                    "port": str(parsed.port or ""),
                    "user": user,
                    "password": password,
                    "database": database,
                }

            cached_host = self.cache.get("MONGODB_HOST")
            cached_port = self.cache.get("MONGODB_PORT")
            cached_user = self.cache.get("MONGODB_USER")

            env_host = clean_param(os.getenv("MONGODB_HOST"))
            env_port = clean_param(os.getenv("MONGODB_PORT"))
            env_user = clean_param(os.getenv("MONGODB_USER"))

            host = clean_param(mongodb_host) or cached_host or env_host
            port = clean_param(mongodb_port) or cached_port or env_port

            if not host:
                host = clean_param(tty_prompt_text(t("mongodb_mcp.prompt_host"), hint="MONGODB_*"))
            if not port and "," not in host:
                port = clean_param(tty_prompt_text(t("mongodb_mcp.prompt_port"), hint="MONGODB_*")) or "27017"

            if not host:
                raise ValueError(t("mongodb_mcp.missing_host"))

            port = validate_port(port or "27017", "MONGODB_PORT")
            host = validate_mongo_hosts(host, default_port=port)

            user = ""
            password = ""
            if not allow_no_auth:
                user = clean_param(mongodb_user) or cached_user or env_user
                if not user:
                    user = clean_param(tty_prompt_text(t("mongodb_mcp.prompt_user", host=host), hint="MONGODB_*"))
                if not user:
                    raise ValueError(t("mongodb_mcp.missing_user"))
                user = validate_mongo_user(user, "MONGODB_USER")

                norm_env_host = ""
                if env_host:
                    try:
                        norm_env_host = validate_mongo_hosts(env_host, default_port=port)
                    except ValueError:
                        norm_env_host = ""
                norm_env_port = ""
                if env_port:
                    try:
                        norm_env_port = validate_port(env_port, "MONGODB_PORT")
                    except ValueError:
                        norm_env_port = ""

                target_auth = (host, port, user)
                cached_auth = (cached_host, cached_port, cached_user)
                env_matches = (
                    (not norm_env_host or norm_env_host == host)
                    and (not norm_env_port or norm_env_port == port)
                    and (not env_user or env_user == user)
                )

                password = mongodb_password if not is_empty_or_null(mongodb_password) else ""
                if not password and target_auth == cached_auth:
                    password = self.cache.get_secret("MONGODB_PASSWORD")
                if not password and env_matches:
                    env_pw = os.getenv("MONGODB_PASSWORD")
                    if not is_empty_or_null(env_pw):
                        password = str(env_pw)
                if not password:
                    password = tty_prompt_secret(t("mongodb_mcp.prompt_password", user=user, host=host))
                if not password:
                    raise ValueError(t("mongodb_mcp.missing_password"))

            self.cache.update(
                {
                    "MONGODB_HOST": host,
                    "MONGODB_PORT": port,
                    "MONGODB_USER": user,
                    "MONGODB_DATABASE": database,
                }
            )
            if password:
                self.cache.set_secret("MONGODB_PASSWORD", password)
            return {
                "uri": "",
                "host": host,
                "port": port,
                "user": user,
                "password": password,
                "database": database,
            }

    @staticmethod
    def get_query_timeout_ms() -> int:
        return _parse_int_env(
            "MONGODB_QUERY_TIMEOUT_MS",
            CONSTANTS.mongodb_default_query_timeout_ms,
            CONSTANTS.mongodb_min_query_timeout_ms,
            CONSTANTS.mongodb_max_query_timeout_ms,
        )

    def _build_client_kwargs(
        self, params: dict[str, str], connect_timeout_ms: int, query_timeout_ms: int
    ) -> dict[str, Any]:
        read_pref = _parse_read_preference()
        tls_kwargs = _parse_tls_kwargs()
        kwargs: dict[str, Any] = {
            "connectTimeoutMS": connect_timeout_ms,
            "serverSelectionTimeoutMS": connect_timeout_ms,
            "socketTimeoutMS": max(connect_timeout_ms, query_timeout_ms),
            "readPreference": read_pref,
            "appname": "pocket-agent-readonly",
            **tls_kwargs,
        }
        auth_source = clean_param(os.getenv("MONGODB_AUTH_SOURCE"))
        if auth_source:
            kwargs["authSource"] = validate_mongo_db_name(auth_source, "MONGODB_AUTH_SOURCE")
        elif params["user"]:
            kwargs["authSource"] = "admin"

        auth_mech = clean_param(os.getenv("MONGODB_AUTH_MECHANISM")).upper()
        if auth_mech:
            if not _AUTH_MECH_RE.match(auth_mech):
                raise ValueError(t("mongodb_mcp.invalid_auth_mechanism", value=auth_mech))
            kwargs["authMechanism"] = auth_mech

        replica_set = clean_param(os.getenv("MONGODB_REPLICA_SET"))
        if replica_set:
            if not _REPLICA_SET_RE.match(replica_set):
                raise ValueError(t("mongodb_mcp.invalid_replica_set", value=replica_set))
            kwargs["replicaSet"] = replica_set

        if clean_param(os.getenv("MONGODB_DIRECT_CONNECTION")):
            kwargs["directConnection"] = _parse_bool_env("MONGODB_DIRECT_CONNECTION", False)

        if params["user"] and not (params["uri"] and urlsplit(params["uri"]).username):
            kwargs["username"] = params["user"]
            kwargs["password"] = params["password"]
        return kwargs

    def connect(
        self,
        mongodb_host: str = "",
        mongodb_port: str = "",
        mongodb_user: str = "",
        mongodb_password: str = "",
        mongodb_database: str = "",
        mongodb_uri: str = "",
    ) -> tuple[Any, str]:
        """建立唯讀隔離設定之 PyMongo MongoClient 並執行 ping 驗證。"""
        try:
            params = self.resolve_connection_params(
                mongodb_host,
                mongodb_port,
                mongodb_user,
                mongodb_password,
                mongodb_database,
                mongodb_uri,
            )
            connect_timeout_sec = _parse_int_env(
                "MONGODB_CONNECT_TIMEOUT",
                CONSTANTS.mongodb_default_connect_timeout_sec,
                CONSTANTS.mongodb_min_connect_timeout_sec,
                CONSTANTS.mongodb_max_connect_timeout_sec,
            )
            connect_timeout_ms = connect_timeout_sec * 1000
            query_timeout_ms = self.get_query_timeout_ms()
            client_kwargs = self._build_client_kwargs(params, connect_timeout_ms, query_timeout_ms)
        except ValueError as exc:
            self.clear_cache()
            raise ConnAuthError(f"[CONN_AUTH] {DEFAULT_REDACTION_POLICY.redact(str(exc))}") from exc

        pymongo_mod = load_pymongo_driver()
        client = None
        try:
            if params["uri"]:
                client = pymongo_mod.MongoClient(params["uri"], **client_kwargs)
            else:
                host_str = params["host"]
                if "," in host_str:
                    conn_target = f"mongodb://{host_str}/"
                    if params["user"]:
                        u_enc = quote_plus(params["user"])
                        p_enc = quote_plus(params["password"])
                        conn_target = f"mongodb://{u_enc}:{p_enc}@{host_str}/"
                        client_kwargs.pop("username", None)
                        client_kwargs.pop("password", None)
                    client = pymongo_mod.MongoClient(conn_target, **client_kwargs)
                else:
                    client = pymongo_mod.MongoClient(
                        host=host_str.strip("[]"),
                        port=int(params["port"]),
                        **client_kwargs,
                    )
            client.admin.command("ping")
            return client, params["database"]
        except Exception as exc:
            self.close_safely(client)
            self.clear_cache()
            safe_err = DEFAULT_REDACTION_POLICY.redact(str(exc))
            msg = append_error_hint(t("mongodb_mcp.conn_failed", error=safe_err), safe_err, _MONGODB_CONN_ERROR_HINTS)
            raise ConnAuthError(f"[CONN_AUTH] {msg}") from exc

    @staticmethod
    def close_safely(client: Any) -> None:
        """安全關閉 MongoClient，忽略收尾例外。"""
        if client is None:
            return
        try:
            client.close()
        except Exception:
            pass


MONGODB_ADAPTER = MongoReadOnlyAdapter()
