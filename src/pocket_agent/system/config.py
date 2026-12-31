import copy
import json
import logging
import math
import os
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional

from pocket_agent.system import paths
from pocket_agent.system.constants import (
    DEFAULT_ALLOWED_LOCAL_MCP_SERVERS,
    DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS,
    DEFAULT_AUTO_ROUTE_FINAL_REVIEW,
    DEFAULT_AUTO_ROUTE_MAX_REPLANS,
    DEFAULT_AUTO_ROUTE_MAX_REVIEWS,
    DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS,
    DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL,
    DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE,
    DEFAULT_CLI_TIMEOUT_SEC,
    DEFAULT_CODEX_WEBSOCKET_ENABLED,
    DEFAULT_COMPACT_TARGET_RATIO,
    DEFAULT_EDIT_POLICY,
    DEFAULT_GIT_SNAPSHOT_ENABLED,
    DEFAULT_HOUSEKEEPING_BACKUP_MAX_SIZE_MB,
    DEFAULT_HOUSEKEEPING_MAX_FILES,
    DEFAULT_HOUSEKEEPING_MAX_SIZE_MB,
    DEFAULT_HOUSEKEEPING_SESSION_TTL_DAYS,
    DEFAULT_HOUSEKEEPING_TTL_DAYS,
    DEFAULT_HTTP2_ENABLED,
    DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES,
    DEFAULT_LOCAL_JOB_MEMORY_MB,
    DEFAULT_LOCAL_JOB_UI_RESTRICTIONS,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_MAX_TRUNCATED_TURNS,
    DEFAULT_PROCESS_BUFFER_BYTES,
    DEFAULT_READ_FILE_LINES,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_REPO_MAP_BUDGET_TOKENS,
    DEFAULT_RESERVE_OUTPUT_TOKENS,
    DEFAULT_SAFETY_MARGIN_TOKENS,
    DEFAULT_SPILLOVER_HEAD_CHARS,
    DEFAULT_SPILLOVER_TAIL_CHARS,
    DEFAULT_SUBPROCESS_ENV_MODE,
    DEFAULT_TOOL_OUTPUT_CHARS,
    DEFAULT_TOOL_PROFILE,
    DEFAULT_UNTRUSTED_CONTENT_ESCALATE,
    MAX_STREAM_READ_TIMEOUT_SEC,
    MIN_STREAM_READ_TIMEOUT_SEC,
    OPTIONAL_SECRET_CONFIG_KEYS,
    SECRET_CONFIG_EXACT_LEAVES,
    SECRET_CONFIG_SUFFIXES,
    SECRET_PLACEHOLDER_ENCRYPTED,
    SECRET_PLACEHOLDER_KEYRING,
    SECRET_PLACEHOLDERS,
    SIWC_DEFAULT_AGENT_NAME,
    USER_DATA_DIR_NAME,
)


def is_secret_config_key(key: str) -> bool:
    """判斷設定鍵是否屬於敏感機密欄位（精確比對末段鍵名或安全後綴，避免誤判 token_url 等設定）。"""
    cleaned = str(key or "").strip().lower()
    if not cleaned or cleaned.startswith("oauth_storage."):
        return False
    leaf = cleaned.rsplit(".", 1)[-1]
    return leaf in SECRET_CONFIG_EXACT_LEAVES or leaf.endswith(SECRET_CONFIG_SUFFIXES)


log = logging.getLogger("pocket-agent")

CONFIG_PATH = Path.home() / USER_DATA_DIR_NAME / "config.json"


def _get_nested(d: dict, key: str) -> Any:
    parts = key.split(".")
    for part in parts:
        if isinstance(d, dict) and part in d:
            d = d[part]
        else:
            return None
    return d


def _set_nested(d: dict, key: str, value: Any) -> None:
    parts = key.split(".")
    for part in parts[:-1]:
        if part not in d or not isinstance(d[part], dict):
            d[part] = {}
        d = d[part]
    d[parts[-1]] = value


DEFAULT_CONFIG = {
    "active_provider": "openai",
    "active_model": "gpt-6-astra",
    "locale": "zh_TW",
    "auto_route": {
        "enabled": False,
        "max_replans": DEFAULT_AUTO_ROUTE_MAX_REPLANS,
        "planner_max_rounds": DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS,
        "executor_max_rounds": DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS,
        "max_reviews": DEFAULT_AUTO_ROUTE_MAX_REVIEWS,
        "review_interval": DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL,
        "final_review": DEFAULT_AUTO_ROUTE_FINAL_REVIEW,
        "subagent_role": DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE,
        "profiles": {},
    },
    "system": {
        "max_tool_rounds": DEFAULT_MAX_TOOL_ROUNDS,
        "reasoning_effort": DEFAULT_REASONING_EFFORT,
        "log_level": "WARNING",
        "use_sandbox": "none",
        "sandbox_image": "pocket-agent-sandbox:python314",
        "sandbox_access": "read-only",
        "sandbox_network": "none",
        "subprocess_env_mode": DEFAULT_SUBPROCESS_ENV_MODE,
        "subprocess_env_allowlist": [],
        "local_job_memory_mb": DEFAULT_LOCAL_JOB_MEMORY_MB,
        "local_job_active_processes": DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES,
        "local_job_ui_restrictions": DEFAULT_LOCAL_JOB_UI_RESTRICTIONS,
        "auto_learn": False,
        "tool_profile": DEFAULT_TOOL_PROFILE,
        "edit_policy": DEFAULT_EDIT_POLICY,
        "trusted_mcp_servers": list(DEFAULT_ALLOWED_LOCAL_MCP_SERVERS),
        "untrusted_content_escalate": DEFAULT_UNTRUSTED_CONTENT_ESCALATE,
        "max_truncated_turns": DEFAULT_MAX_TRUNCATED_TURNS,
        "git_snapshot_enabled": DEFAULT_GIT_SNAPSHOT_ENABLED,
        "context_window": None,
        "context_reserve_output": DEFAULT_RESERVE_OUTPUT_TOKENS,
        "context_safety_margin": DEFAULT_SAFETY_MARGIN_TOKENS,
        "context_compact_target_ratio": DEFAULT_COMPACT_TARGET_RATIO,
        "tool_output_chars": DEFAULT_TOOL_OUTPUT_CHARS,
        "process_buffer_bytes": DEFAULT_PROCESS_BUFFER_BYTES,
        "read_file_lines": DEFAULT_READ_FILE_LINES,
        "cli_timeout_sec": DEFAULT_CLI_TIMEOUT_SEC,
        "stream_idle_timeout_sec": None,
        "http2": DEFAULT_HTTP2_ENABLED,
        "codex_websocket": DEFAULT_CODEX_WEBSOCKET_ENABLED,
        "spillover_threshold_chars": None,
        "spillover_head_chars": DEFAULT_SPILLOVER_HEAD_CHARS,
        "spillover_tail_chars": DEFAULT_SPILLOVER_TAIL_CHARS,
        "repo_map_budget": DEFAULT_REPO_MAP_BUDGET_TOKENS,
        "housekeeping_enabled": True,
        "housekeeping_ttl_days": DEFAULT_HOUSEKEEPING_TTL_DAYS,
        "housekeeping_max_files": DEFAULT_HOUSEKEEPING_MAX_FILES,
        "housekeeping_max_size_mb": DEFAULT_HOUSEKEEPING_MAX_SIZE_MB,
        "housekeeping_backup_max_size_mb": DEFAULT_HOUSEKEEPING_BACKUP_MAX_SIZE_MB,
        "housekeeping_session_ttl_days": DEFAULT_HOUSEKEEPING_SESSION_TTL_DAYS,
        "auto_update": True,
        "update_repo": "",
        "update_branch": "main",
    },
    "providers": {
        "openai": {
            "auth_url": "https://auth.openai.com/oauth/authorize",
            "token_url": "https://auth.openai.com/oauth/token",
            "redirect_uri": "http://localhost:1455/auth/callback",
            "codex_base_url": "https://chatgpt.com/backend-api/codex",
            "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
            "originator": "pocket-agent",
            "add_organizations": True,
            "simplified_flow": True,
            "image_wrapper_model": "gpt-6-astra",
        },
        "openai_siwc": {
            "agent_name_hint": SIWC_DEFAULT_AGENT_NAME,
            "client_id": "",
            "host_id": "",
        },
        "github_copilot": {
            "api_version": "",
            "user_agent": "",
            "editor_version": "",
            "editor_plugin_version": "",
            "integration_id": "",
        },
        "openrouter": {
            "api_key": "",
            "base_url": "https://openrouter.ai/api/v1",
            "referer": "https://github.com/pocket-agent",
            "title": "Pocket Agent",
        },
        "ollama": {"base_url": "http://localhost:11434"},
        "ollama_cloud": {"api_key": "", "base_url": "https://ollama.com/v1"},
        "azure": {"endpoint": "", "api_key": "", "api_version": ""},
        "cerebras": {"api_key": "", "base_url": "https://api.cerebras.ai/v1"},
        "opencode": {"api_key": "", "base_url": "https://opencode.ai/inference/openai/v1"},
        "openai_compatible": {"base_url": "", "api_key": ""},
    },
}


def _deep_merge(base: dict, update: dict) -> dict:
    """遞迴合併字典，保留 update 中已有的值，補齊 base 中的預設值"""
    merged = copy.deepcopy(base)
    for k, v in update.items():
        if isinstance(v, dict) and k in merged and isinstance(merged[k], dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


class ConfigProvider(ABC):
    """設定檔供應器介面 (Strategy)"""

    @abstractmethod
    def get(self, key: str) -> Optional[Any]:
        pass


class EnvConfigProvider(ConfigProvider):
    """從環境變數讀取設定的供應器"""

    # 定義內部 key 到環境變數的映射表
    ENV_MAP = {
        "active_provider": "POCKET_AGENT_PROVIDER",
        "active_model": "OPENAI_MODEL",
        "providers.openai.api_key": "OPENAI_API_KEY",
        "providers.openai.base_url": "OPENAI_BASE_URL",
        "providers.ollama.base_url": "OLLAMA_BASE_URL",
        "providers.openrouter.api_key": "OPENROUTER_API_KEY",
        "providers.openrouter.base_url": "OPENROUTER_BASE_URL",
        "providers.github_copilot.api_version": "GITHUB_COPILOT_API_VERSION",
        "providers.github_copilot.user_agent": "GITHUB_COPILOT_USER_AGENT",
        "providers.github_copilot.editor_version": "GITHUB_COPILOT_EDITOR_VERSION",
        "providers.github_copilot.editor_plugin_version": "GITHUB_COPILOT_EDITOR_PLUGIN_VERSION",
        "providers.github_copilot.integration_id": "GITHUB_COPILOT_INTEGRATION_ID",
        "providers.azure.endpoint": "AZURE_OPENAI_ENDPOINT",
        "providers.azure.api_key": "AZURE_OPENAI_API_KEY",
        "providers.azure.api_version": "AZURE_OPENAI_API_VERSION",
        "providers.cerebras.api_key": "CEREBRAS_API_KEY",
        "providers.cerebras.base_url": "CEREBRAS_BASE_URL",
        "providers.opencode.api_key": "OPENCODE_API_KEY",
        "providers.opencode.base_url": "OPENCODE_BASE_URL",
        "providers.gemini.api_key": "GEMINI_API_KEY",
        "providers.groq.api_key": "GROQ_API_KEY",
        "providers.mistral.api_key": "MISTRAL_API_KEY",
        "providers.sambanova.api_key": "SAMBANOVA_API_KEY",
        "providers.openai_compatible.base_url": "OPENAI_COMPATIBLE_BASE_URL",
        "providers.openai_compatible.api_key": "OPENAI_COMPATIBLE_API_KEY",
        "system.max_tool_rounds": "MAX_TOOL_ROUNDS",
        "system.reasoning_effort": "POCKET_AGENT_REASONING_EFFORT",
        "system.log_level": "POCKET_AGENT_LOG_LEVEL",
        "providers.openai.client_id": "OPENAI_CLIENT_ID",
        "providers.openai.originator": "OPENAI_ORIGINATOR",
        "providers.openai.add_organizations": "OPENAI_ADD_ORGANIZATIONS",
        "providers.openai.simplified_flow": "OPENAI_CODEX_SIMPLIFIED_FLOW",
        "providers.openai.image_wrapper_model": "OPENAI_IMAGE_WRAPPER_MODEL",
        "auto_route.max_replans": "POCKET_AGENT_AUTO_ROUTE_MAX_REPLANS",
        "auto_route.planner_max_rounds": "POCKET_AGENT_PLANNER_MAX_ROUNDS",
        "auto_route.executor_max_rounds": "POCKET_AGENT_EXECUTOR_MAX_ROUNDS",
        "auto_route.max_reviews": "POCKET_AGENT_AUTO_ROUTE_MAX_REVIEWS",
        "auto_route.review_interval": "POCKET_AGENT_AUTO_ROUTE_REVIEW_INTERVAL",
        "auto_route.final_review": "POCKET_AGENT_AUTO_ROUTE_FINAL_REVIEW",
        "auto_route.subagent_role": "POCKET_AGENT_AUTO_ROUTE_SUBAGENT_ROLE",
        "system.use_sandbox": "USE_SANDBOX",
        "system.sandbox_image": "SANDBOX_IMAGE",
        "system.sandbox_access": "SANDBOX_ACCESS",
        "system.sandbox_network": "SANDBOX_NETWORK",
        "system.subprocess_env_mode": "POCKET_AGENT_SUBPROCESS_ENV_MODE",
        "system.local_job_memory_mb": "POCKET_AGENT_LOCAL_JOB_MEMORY_MB",
        "system.local_job_active_processes": "POCKET_AGENT_LOCAL_JOB_ACTIVE_PROCESSES",
        "system.local_job_ui_restrictions": "POCKET_AGENT_LOCAL_JOB_UI_RESTRICTIONS",
        "system.auto_learn": "POCKET_AGENT_AUTO_LEARN",
        "system.tool_profile": "POCKET_AGENT_TOOL_PROFILE",
        "system.edit_policy": "POCKET_AGENT_EDIT_POLICY",
        "system.trusted_mcp_servers": "POCKET_AGENT_TRUSTED_MCP_SERVERS",
        "system.untrusted_content_escalate": "POCKET_AGENT_UNTRUSTED_CONTENT_ESCALATE",
        "system.max_truncated_turns": "POCKET_AGENT_MAX_TRUNCATED_TURNS",
        "system.git_snapshot_enabled": "POCKET_AGENT_GIT_SNAPSHOT",
        "system.spillover_threshold_chars": "POCKET_AGENT_SPILLOVER_THRESHOLD",
        "system.spillover_head_chars": "POCKET_AGENT_SPILLOVER_HEAD",
        "system.spillover_tail_chars": "POCKET_AGENT_SPILLOVER_TAIL",
        "system.tool_output_chars": "POCKET_AGENT_TOOL_OUTPUT_CHARS",
        "system.process_buffer_bytes": "POCKET_AGENT_PROCESS_BUFFER_BYTES",
        "system.read_file_lines": "POCKET_AGENT_READ_FILE_LINES",
        "system.cli_timeout_sec": "POCKET_AGENT_CLI_TIMEOUT_SEC",
        "system.stream_idle_timeout_sec": "POCKET_AGENT_STREAM_IDLE_TIMEOUT_SEC",
        "system.http2": "POCKET_AGENT_HTTP2",
        "system.codex_websocket": "POCKET_AGENT_CODEX_WEBSOCKET",
        "system.repo_map_budget": "POCKET_AGENT_REPO_MAP_BUDGET",
        "system.housekeeping_enabled": "POCKET_AGENT_HOUSEKEEPING_ENABLED",
        "system.housekeeping_ttl_days": "POCKET_AGENT_HOUSEKEEPING_TTL_DAYS",
        "system.housekeeping_max_files": "POCKET_AGENT_HOUSEKEEPING_MAX_FILES",
        "system.housekeeping_max_size_mb": "POCKET_AGENT_HOUSEKEEPING_MAX_SIZE_MB",
        "system.housekeeping_backup_max_size_mb": "POCKET_AGENT_HOUSEKEEPING_BACKUP_MAX_SIZE_MB",
        "system.housekeeping_session_ttl_days": "POCKET_AGENT_HOUSEKEEPING_SESSION_TTL_DAYS",
        "system.auto_update": "POCKET_AGENT_AUTO_UPDATE",
        "system.update_repo": "POCKET_AGENT_UPDATE_REPO",
        "system.update_branch": "POCKET_AGENT_UPDATE_BRANCH",
    }

    def get(self, key: str) -> Optional[Any]:
        env_key = self.ENV_MAP.get(key)
        if env_key:
            return os.getenv(env_key)
        return None


class JsonConfigProvider(ConfigProvider):
    """從 JSON 檔案讀寫設定的供應器"""

    def __init__(self, path: Path, *, eager_load: bool = True):
        self.path = path
        self._data: Dict[str, Any] = {}
        self._loaded: bool = False
        if eager_load:
            self.load()

    def ensure_loaded(self) -> None:
        """確保設定檔已載入記憶體，避免模組匯入時提早觸發磁碟 I/O。"""
        if not self._loaded:
            self.load()

    def load(self) -> None:
        self._data = {}
        file_existed = self.path.exists()
        if file_existed:
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as e:
                log.error("載入設定檔失敗 %s: %s", self.path, e)

        # 深度合併預設值，補齊缺少的欄位
        self._data = _deep_merge(DEFAULT_CONFIG, self._data)
        self._loaded = True

        # 如果檔案不存在，則寫入完整的預設設定檔作為範本
        if not file_existed:
            self.save()

    def save(self) -> None:
        self.ensure_loaded()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            log.error("儲存設定檔失敗 %s: %s", self.path, e)

    def get(self, key: str) -> Optional[Any]:
        self.ensure_loaded()
        return _get_nested(self._data, key)

    def set(self, key: str, value: Any) -> None:
        self.ensure_loaded()
        _set_nested(self._data, key, value)


class AuthException(Exception):
    """加密庫已鎖定，需要主密碼解鎖時拋出的例外"""

    pass


class MissingKeyException(Exception):
    """找不到金鑰 (全新安裝或尚未設定) 時拋出的例外"""

    pass


class RequireMasterPasswordException(Exception):
    """金鑰需寫入加密庫，但尚未建立主密碼時拋出的例外"""

    pass


class KeyringConfigProvider(ConfigProvider):
    """從作業系統 Keyring 讀取敏感設定的供應器"""

    def __init__(self):
        self.service_name = "pocket-agent"

    @staticmethod
    def _is_secret_key(key: str) -> bool:
        return is_secret_config_key(key)

    @staticmethod
    def _is_fail_backend(keyring_mod: Any) -> bool:
        try:
            backend = keyring_mod.get_keyring()
            fail_cls = getattr(getattr(keyring_mod, "backends", None), "fail", None)
            fail_keyring = getattr(fail_cls, "Keyring", None)
            return bool(fail_keyring is not None and isinstance(backend, fail_keyring))
        except Exception:
            return False

    def get(self, key: str) -> Optional[Any]:
        if self._is_secret_key(key):
            try:
                import keyring
                from keyring.errors import NoKeyringError

                if self._is_fail_backend(keyring):
                    log.debug("系統 Keyring 為不可用後端，略過讀取 key=%s", key)
                    return None
                val = keyring.get_password(self.service_name, key)
                return val
            except NoKeyringError:
                log.debug("系統無可用 Keyring 後端，略過讀取 key=%s", key)
            except Exception as exc:
                log.warning("讀取系統 Keyring 失敗 (key=%s, type=%s): %s", key, type(exc).__name__, exc)
        return None

    def set(self, key: str, value: str) -> bool:
        if self._is_secret_key(key):
            try:
                import keyring

                if self._is_fail_backend(keyring):
                    log.debug("系統 Keyring 為不可用後端，改由加密庫寫入 key=%s", key)
                    return False
                keyring.set_password(self.service_name, key, value)
                return True
            except Exception as exc:
                log.warning("寫入系統 Keyring 失敗 (key=%s, type=%s): %s", key, type(exc).__name__, exc)
                return False
        return False

    def delete(self, key: str) -> bool:
        if self._is_secret_key(key):
            try:
                import keyring
                from keyring.errors import PasswordDeleteError

                if self._is_fail_backend(keyring):
                    return False
                keyring.delete_password(self.service_name, key)
                return True
            except PasswordDeleteError:
                log.debug("系統 Keyring 無此憑證可刪除 (key=%s)", key)
                return False
            except Exception as exc:
                log.warning("刪除系統 Keyring 失敗 (key=%s, type=%s): %s", key, type(exc).__name__, exc)
                return False
        return False


def _base64url_encode(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _base64url_decode(s: str) -> bytes:
    import base64

    padding = "=" * (4 - (len(s) % 4))
    return base64.urlsafe_b64decode(s + padding)


class EncryptedConfigProvider(ConfigProvider):
    """基於 JWE (AES-256-GCM + Argon2id) 的加密設定供應器 (Portable 模式)"""

    def __init__(self, path: Path):
        self.path = path
        self._cache = {}
        self._is_unlocked = False
        self._cek = None
        self._salt: Optional[bytes] = None
        self._kdf_params: tuple[int, int, int] = (2, 65536, 4)

    def _derive_key(self, password: str, salt: bytes, t: int, m: int, p: int) -> bytes:
        from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

        kdf = Argon2id(salt=salt, length=32, iterations=t, lanes=p, memory_cost=m)
        return kdf.derive(password.encode("utf-8"))

    def unlock(self, password: str) -> bool:
        if not self.path.exists():
            return False

        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            jwe_string = self.path.read_text(encoding="utf-8").strip()
            parts = jwe_string.split(".")
            if len(parts) != 5:
                return False

            header_b64, encrypted_key_b64, iv_b64, ciphertext_b64, tag_b64 = parts

            # 解析 Header
            header_json = _base64url_decode(header_b64).decode("utf-8")
            header = json.loads(header_json)

            if header.get("alg") != "dir" or header.get("enc") != "A256GCM":
                log.warning("不支援的 JWE 演算法")
                return False

            salt = _base64url_decode(header["salt"])
            t = int(header["t"])
            m = int(header["m"])
            p = int(header["p"])

            # 衍生 256-bit CEK
            cek = self._derive_key(password, salt, t, m, p)

            # 準備 GCM 參數
            iv = _base64url_decode(iv_b64)
            ciphertext = _base64url_decode(ciphertext_b64)
            tag = _base64url_decode(tag_b64)
            ciphertext_and_tag = ciphertext + tag
            aad = header_b64.encode("ascii")

            # GCM 解密 (含完整性驗證)
            aesgcm = AESGCM(cek)
            plaintext = aesgcm.decrypt(iv, ciphertext_and_tag, aad)

            self._cache = json.loads(plaintext.decode("utf-8"))
            self._cek = cek
            self._salt = salt
            self._kdf_params = (t, m, p)
            self._is_unlocked = True
            return True
        except Exception as e:
            log.warning("JWE 解鎖失敗或密文損壞: %s", e)
            return False

    def save_vault(self, password: Optional[str] = None) -> None:
        """將記憶體中的設定以 JWE 格式加密存檔 (供設定精靈使用)"""
        import os

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        iv = os.urandom(12)

        if password:
            t, m, p = 2, 65536, 4
            salt = os.urandom(16)
            self._cek = self._derive_key(password, salt, t, m, p)
            self._salt = salt
            self._kdf_params = (t, m, p)
        elif not self._cek or not self._salt:
            from pocket_agent.system.i18n import t

            raise RequireMasterPasswordException(t("config.master_password_required"))
        else:
            salt = self._salt
            t, m, p = self._kdf_params

        header = {
            "alg": "dir",
            "enc": "A256GCM",
            "kdf": "Argon2id",
            "salt": _base64url_encode(salt),
            "t": t,
            "m": m,
            "p": p,
        }
        header_json = json.dumps(header, separators=(",", ":"))
        header_b64 = _base64url_encode(header_json.encode("utf-8"))
        aad = header_b64.encode("ascii")

        plaintext = json.dumps(self._cache).encode("utf-8")

        aesgcm = AESGCM(self._cek)
        encrypted_data = aesgcm.encrypt(iv, plaintext, aad)

        ciphertext = encrypted_data[:-16]
        tag = encrypted_data[-16:]

        jwe = f"{header_b64}..{_base64url_encode(iv)}.{_base64url_encode(ciphertext)}.{_base64url_encode(tag)}"

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(jwe, encoding="utf-8")
        self._is_unlocked = True

    def get(self, key: str) -> Optional[Any]:
        if not self._is_unlocked:
            return None
        return self._cache.get(key)

    def set(self, key: str, value: str) -> None:
        """此方法僅在已解鎖狀態下能寫入記憶體，實際存檔需呼叫 save_vault"""
        self._cache[key] = value

    def delete(self, key: str) -> bool:
        """從已解鎖的加密庫移除指定鍵並存檔；未解鎖或鍵不存在時回傳 False。"""
        if not self._is_unlocked or key not in self._cache:
            return False
        self._cache.pop(key, None)
        self.save_vault()
        return True


class ConfigManager:
    """設定檔管理員 (Facade & Chain of Responsibility)"""

    def __init__(
        self,
        config_path: Path | None = None,
        secrets_path: Path | None = None,
        *,
        eager_load: bool = True,
    ):
        # 責任鏈順序：先找 Env，再找 Keyring，接著找加密庫，最後找 Json
        target_cfg = config_path if config_path is not None else paths.user_dir() / "config.json"
        target_secrets = secrets_path if secrets_path is not None else paths.user_dir() / "secrets.json"

        self.json_provider = JsonConfigProvider(target_cfg, eager_load=eager_load)
        self.keyring_provider = KeyringConfigProvider()
        self.encrypted_provider = EncryptedConfigProvider(target_secrets)

        self.providers: List[ConfigProvider] = [
            EnvConfigProvider(),
            self.keyring_provider,
            self.encrypted_provider,
            self.json_provider,
        ]

    def _try_migrate_plaintext_secret(self, key: str, secret_val: str) -> None:
        """將舊版明碼寫入 config.json 的機密遷移至安全儲存，確認寫入成功後才移除明碼。"""
        if self.keyring_provider.set(key, secret_val):
            self.json_provider.set(key, SECRET_PLACEHOLDER_KEYRING)
            self.json_provider.save()
            return
        if self.encrypted_provider._is_unlocked:
            try:
                self.encrypted_provider.set(key, secret_val)
                self.encrypted_provider.save_vault()
                self.json_provider.set(key, SECRET_PLACEHOLDER_ENCRYPTED)
                self.json_provider.save()
                return
            except Exception as exc:
                log.warning("遷移設定機密至加密庫失敗 (key=%s, type=%s): %s", key, type(exc).__name__, exc)
                return
        log.warning("偵測到明碼設定機密 (key=%s)，但安全儲存尚未就緒，暫時略過自動遷移。", key)

    def get(self, key: str, default: Any = None) -> Any:
        """依照責任鏈順序取得設定值"""
        val_found = None
        for provider in self.providers:
            val = provider.get(key)
            if val is not None and val != "":
                val_found = val
                break

        if val_found is None:
            val_found = default

        # 若需要機密欄位卻找不到，進行精準延遲載入判斷（選填機密僅在未設定時回傳預設值）
        if is_secret_config_key(key):
            json_val = self.json_provider.get(key)
            if (
                isinstance(json_val, str)
                and json_val != ""
                and json_val not in SECRET_PLACEHOLDERS
                and val_found == json_val
            ):
                self._try_migrate_plaintext_secret(key, json_val)

            if val_found == SECRET_PLACEHOLDER_ENCRYPTED and not self.encrypted_provider._is_unlocked:
                from pocket_agent.system.i18n import t

                raise AuthException(t("config.vault_locked_read", key=key))
            if key in OPTIONAL_SECRET_CONFIG_KEYS:
                if val_found in (None, ""):
                    return default
                if val_found in SECRET_PLACEHOLDERS:
                    from pocket_agent.system.i18n import t

                    raise MissingKeyException(t("config.missing_key", key=key))
            elif val_found in (None, "", SECRET_PLACEHOLDER_KEYRING, SECRET_PLACEHOLDER_ENCRYPTED):
                from pocket_agent.system.i18n import t

                raise MissingKeyException(t("config.missing_key", key=key))

        return val_found

    def set(self, key: str, value: Any) -> None:
        """寫入設定。若是敏感資訊，優先寫入 Keyring，若失敗則降級至 JWE 加密庫"""
        if is_secret_config_key(key):
            if value is None or str(value) == "":
                self.keyring_provider.delete(key)
                self.encrypted_provider.delete(key)
                self.json_provider.set(key, "")
                self.json_provider.save()
                return

            secret_str = str(value)
            if self.keyring_provider.set(key, secret_str):
                self.json_provider.set(key, SECRET_PLACEHOLDER_KEYRING)
            else:
                if not self.encrypted_provider._is_unlocked and self.encrypted_provider.path.exists():
                    from pocket_agent.system.i18n import t

                    raise AuthException(t("config.vault_locked_write", key=key))
                if not self.encrypted_provider._is_unlocked and not self.encrypted_provider._cek:
                    # 尚未建立過密碼，拋出例外請呼叫端提示使用者，然後再由呼叫端自行呼叫 save_vault(password)
                    from pocket_agent.system.i18n import t

                    self.json_provider.set(key, SECRET_PLACEHOLDER_ENCRYPTED)
                    self.encrypted_provider.set(key, secret_str)
                    self.json_provider.save()
                    raise RequireMasterPasswordException(t("config.master_password_setup_required"))
                self.encrypted_provider.set(key, secret_str)
                self.encrypted_provider.save_vault()
                self.json_provider.set(key, SECRET_PLACEHOLDER_ENCRYPTED)
        else:
            self.json_provider.set(key, value)

        self.json_provider.save()

    def get_secret(self, key: str, *, placeholder: str) -> Optional[str]:
        """依佔位符號類型讀取獨立機密（不寫入或讀取 config.json）。"""
        if placeholder == SECRET_PLACEHOLDER_KEYRING:
            val = self.keyring_provider.get(key)
            return str(val) if val else None
        if placeholder == SECRET_PLACEHOLDER_ENCRYPTED:
            if not self.encrypted_provider._is_unlocked:
                from pocket_agent.system.i18n import t

                raise AuthException(t("config.vault_locked_read", key=key))
            val = self.encrypted_provider.get(key)
            return str(val) if val else None
        return None

    def set_secret(self, key: str, value: str) -> str:
        """寫入獨立機密至 Keyring（失敗時降級 JWE 加密庫），絕不寫入 config.json。"""
        if self.keyring_provider.set(key, str(value)):
            return SECRET_PLACEHOLDER_KEYRING
        if not self.encrypted_provider._is_unlocked:
            from pocket_agent.system.i18n import t

            if self.encrypted_provider.path.exists():
                raise AuthException(t("config.vault_locked_write", key=key))
            raise RequireMasterPasswordException(t("config.master_password_setup_required"))
        self.encrypted_provider.set(key, str(value))
        self.encrypted_provider.save_vault()
        return SECRET_PLACEHOLDER_ENCRYPTED

    def delete_secret(self, key: str) -> bool:
        """從 Keyring 與已解鎖之加密庫移除獨立機密，絕不碰觸 config.json。"""
        deleted_kr = self.keyring_provider.delete(key)
        deleted_enc = self.encrypted_provider.delete(key)
        return deleted_kr or deleted_enc

    def reload(self) -> None:
        """重新載入 JSON 檔案"""
        self.json_provider.load()

    def to_dict(self) -> Dict[str, Any]:
        """回傳目前 JSON 設定檔之淺拷貝字典，避免外部直接存取私有欄位。"""
        self.json_provider.ensure_loaded()
        return dict(self.json_provider._data)

    def unlock(self, password: str) -> bool:
        """
        驗證並解鎖加密金鑰庫 (Portable 模式)。
        將密碼交由 EncryptedConfigProvider 進行 Argon2id 解密。
        """
        return self.encrypted_provider.unlock(password)


# 全域單例（延遲載入，避免匯入模組時即讀寫磁碟）
config = ConfigManager(eager_load=False)


def get_configured_stream_timeout_sec(config_mgr: ConfigManager | None = None) -> float | None:
    """讀取使用者設定的串流讀取／閒置逾時秒數；未設定或無效時回傳 None。"""
    mgr = config_mgr or config
    raw = mgr.get("system.stream_idle_timeout_sec")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
    try:
        val = float(raw)
    except TypeError, ValueError:
        return None
    if math.isnan(val) or math.isinf(val) or val <= 0:
        return None
    return max(MIN_STREAM_READ_TIMEOUT_SEC, min(MAX_STREAM_READ_TIMEOUT_SEC, val))


def resolve_stream_timeout_sec(default: float, *, config_mgr: ConfigManager | None = None) -> float:
    """回傳有效串流讀取逾時秒數（優先採用使用者設定，否則回退預設值）。"""
    configured = get_configured_stream_timeout_sec(config_mgr)
    if configured is not None:
        return configured
    return float(default)


def is_http2_enabled(config_mgr: ConfigManager | None = None) -> bool:
    """讀取是否啟用 LLM HTTP/2 連線；預設 False，嚴格解析布林值。"""
    mgr = config_mgr or config
    raw = mgr.get("system.http2", DEFAULT_HTTP2_ENABLED)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return False


def is_codex_websocket_enabled(config_mgr: ConfigManager | None = None) -> bool:
    """讀取是否啟用 Codex OAuth WebSocket 串流傳輸；預設 True，嚴格解析布林值。"""
    mgr = config_mgr or config
    raw = mgr.get("system.codex_websocket", DEFAULT_CODEX_WEBSOCKET_ENABLED)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off"):
            return False
    return DEFAULT_CODEX_WEBSOCKET_ENABLED


def get_active_isolated_sandbox_mode(
    *,
    config_mgr: ConfigManager | None = None,
    platform: str | None = None,
) -> str | None:
    """回傳目前實際生效的隔離沙盒模式（'win-low-il' / 'docker'），其餘回傳 None。"""
    mgr = config_mgr or config
    try:
        raw_mode = mgr.get("system.use_sandbox", "none")
    except Exception:
        return None
    mode = str(raw_mode or "").strip().lower()
    active_platform = sys.platform if platform is None else platform
    if mode == "docker":
        return "docker"
    if mode == "win-low-il" and active_platform == "win32":
        return "win-low-il"
    return None
