"""全域 pytest 測試隔離設定：防止測試期間寫入真實使用者家目錄 (~/.pocket-agent)。"""

import atexit
import os
import tempfile
from pathlib import Path

import pytest

_SESSION_USER_TMP: tempfile.TemporaryDirectory[str] | None = tempfile.TemporaryDirectory(
    prefix="pocket_agent_pytest_",
    ignore_cleanup_errors=True,
)
_COLLECT_USER_DIR = Path(_SESSION_USER_TMP.name) / ".pocket-agent"
_COLLECT_USER_DIR.mkdir(parents=True, exist_ok=True)
_SET_COLLECTION_USER_DIR_ENV = "POCKET_AGENT_USER_DIR" not in os.environ
if _SET_COLLECTION_USER_DIR_ENV:
    os.environ["POCKET_AGENT_USER_DIR"] = str(_COLLECT_USER_DIR)


def _cleanup_collection_isolation() -> None:
    """清理測試收集期建立之暫存目錄並還原環境變數。"""
    global _SESSION_USER_TMP, _SET_COLLECTION_USER_DIR_ENV
    if _SET_COLLECTION_USER_DIR_ENV:
        os.environ.pop("POCKET_AGENT_USER_DIR", None)
        _SET_COLLECTION_USER_DIR_ENV = False
    if _SESSION_USER_TMP is not None:
        _SESSION_USER_TMP.cleanup()
        _SESSION_USER_TMP = None


atexit.register(_cleanup_collection_isolation)


def pytest_unconfigure(config: pytest.Config) -> None:
    """測試工作階段結束後清理 session 暫存目錄與環境變數。"""
    _ = config
    _cleanup_collection_isolation()


@pytest.fixture(autouse=True)
def _isolate_pocket_user_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """將測試期間的 user_dir() 與 config 單例導向獨立暫存目錄，不更動 Path.home() 或測試本身的 tmp_path。"""
    fake_user_dir = tmp_path_factory.mktemp("pocket_agent_user") / ".pocket-agent"
    fake_user_dir.mkdir(parents=True, exist_ok=True)

    def _fake_user_dir() -> Path:
        fake_user_dir.mkdir(parents=True, exist_ok=True)
        return fake_user_dir

    from pocket_agent.system import config as config_mod
    from pocket_agent.system import paths

    monkeypatch.setattr("pocket_agent.system.paths.user_dir", _fake_user_dir)
    monkeypatch.setattr("pocket_agent.system.housekeeping.user_dir", _fake_user_dir)
    monkeypatch.setattr("pocket_agent.extensions.hooks.HOOKS_PATH", fake_user_dir / "hooks.json")
    monkeypatch.setattr("pocket_agent.system.permissions.ALLOWLIST_PATH", fake_user_dir / "allowlist.json")
    monkeypatch.setattr("pocket_agent.system.permissions.PERMISSIONS_PATH", fake_user_dir / "permissions.json")
    monkeypatch.setattr("pocket_agent.tools.repo_map.default_repo_map.build_repo_map", lambda *_a, **_kw: "")
    monkeypatch.setattr("pocket_agent.core.agent.collect_git_snapshot", lambda *_a, **_kw: "")
    monkeypatch.setattr("pocket_agent.core.agent.skills_index_prompt", lambda *_a, **_kw: "")

    fake_cfg_path = fake_user_dir / "config.json"
    fake_secrets_path = fake_user_dir / "secrets.json"
    iso_json = config_mod.JsonConfigProvider(fake_cfg_path, eager_load=False)
    iso_enc = config_mod.EncryptedConfigProvider(fake_secrets_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", fake_cfg_path)
    monkeypatch.setattr(config_mod.config, "json_provider", iso_json)
    monkeypatch.setattr(config_mod.config, "encrypted_provider", iso_enc)
    monkeypatch.setattr(
        config_mod.config,
        "providers",
        [
            config_mod.EnvConfigProvider(),
            config_mod.config.keyring_provider,
            iso_enc,
            iso_json,
        ],
    )

    monkeypatch.setattr("pocket_agent.core.sessions.SESSIONS_DIR", None)
    monkeypatch.setattr("pocket_agent.core.sessions.SESSION_SALT_PATH", None)
    monkeypatch.setattr("pocket_agent.core.sessions._CACHED_V2_HMAC_KEY", None)
    monkeypatch.setattr("pocket_agent.core.sessions._CACHED_HMAC_KEY", None)
    monkeypatch.setattr("pocket_agent.core.sessions._CACHED_LEGACY_HMAC_KEY", None)
    paths.set_active_session_id(None)
    try:
        yield fake_user_dir
    finally:
        paths.set_active_session_id(None)


@pytest.fixture(autouse=True)
def _isolate_i18n_locale(monkeypatch: pytest.MonkeyPatch):
    """確保所有測試預設使用 zh_TW，不受本機真實 ~/.pocket-agent/config.json 影響。"""
    from pocket_agent.system import i18n

    i18n.clear_cache()
    i18n.set_locale(i18n.DEFAULT_LOCALE)
    monkeypatch.delenv("POCKET_AGENT_LANG", raising=False)
    yield
    i18n.clear_cache()
    i18n.set_locale(i18n.DEFAULT_LOCALE)
    monkeypatch.delenv("POCKET_AGENT_LANG", raising=False)


class _InMemoryKeyring:
    """純記憶體 Keyring 測試替身，防止測試讀寫或刪除作業系統真實憑證庫。"""

    priority = 1

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service_name: str, username: str) -> str | None:
        return self._store.get((service_name, username))

    def set_password(self, service_name: str, username: str, password: str) -> None:
        self._store[(service_name, username)] = password

    def delete_password(self, service_name: str, username: str) -> None:
        from keyring.errors import PasswordDeleteError

        if (service_name, username) not in self._store:
            raise PasswordDeleteError(service_name)
        self._store.pop((service_name, username), None)


@pytest.fixture(autouse=True)
def _isolate_system_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    """全域隔離系統 Keyring，避免測試覆寫或刪除使用者真實儲存的憑證。"""
    import keyring.backend
    import keyring.core

    class _Backend(_InMemoryKeyring, keyring.backend.KeyringBackend):
        pass

    monkeypatch.setattr(keyring.core, "_keyring_backend", _Backend())
