import asyncio
import json
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import keyring
import pytest

from pocket_agent.core.cancellation import CancellationScope, current_scope
from pocket_agent.system import auth
from pocket_agent.system.auth import _try_refresh, get_access_token
from pocket_agent.system.config import (
    AuthException,
    ConfigManager,
    EncryptedConfigProvider,
    JsonConfigProvider,
    KeyringConfigProvider,
    RequireMasterPasswordException,
)
from pocket_agent.system.constants import (
    DEFAULT_GEMINI_TOKEN_URL,
    OAUTH_TOKEN_URLS,
)


def _make_fake_uvicorn_server(captured: dict):
    class _FakeServer:
        def __init__(self, cfg):
            captured["app"] = cfg.app
            self.started = True
            self.should_exit = False

        def run(self):
            return None

    return _FakeServer


def test_oauth_token_urls_legacy_alias():
    """驗證 OAUTH_TOKEN_URLS 保留舊鍵 'gemini-oauth' 向下相容。"""
    assert OAUTH_TOKEN_URLS["gemini-oauth"] == DEFAULT_GEMINI_TOKEN_URL


def test_try_refresh_success():
    """驗證 Token 過期時 _try_refresh 成功刷新流程"""
    fake_token = {"access_token": "old_acc", "refresh_token": "valid_refresh", "expires_at": 1000}
    mock_resp = Mock(status_code=200)
    mock_resp.json.return_value = {"access_token": "new_acc", "expires_in": 3600}

    with (
        patch("httpx.post", return_value=mock_resp) as mock_post,
        patch("pocket_agent.system.auth._save_token") as mock_save,
    ):
        result = _try_refresh("openai", fake_token, "client_id_123")
        assert result is not None
        assert result["access_token"] == "new_acc"
        mock_post.assert_called_once()
        mock_save.assert_called_once_with("openai", result)


def test_try_refresh_network_or_http_error():
    """驗證刷新失敗時回傳 None 且不拋出未捕捉異常"""
    fake_token = {"access_token": "old_acc", "refresh_token": "bad_refresh"}
    mock_resp = Mock(status_code=400)

    with patch("httpx.post", return_value=mock_resp):
        result = _try_refresh("openai", fake_token, "client_id_123")
        assert result is None


def test_get_access_token_expired_refreshes_successfully():
    """驗證過期 Token 會自動觸發 _try_refresh 並回傳新 Token，不觸發瀏覽器流程"""
    expired_token = {"access_token": "old_acc", "refresh_token": "valid_refresh", "expires_at": 0}

    with (
        patch("pocket_agent.system.auth._load_token", return_value=expired_token),
        patch("pocket_agent.system.auth._try_refresh", return_value={"access_token": "refreshed_acc"}),
        patch("pocket_agent.system.auth._browser_oauth") as mock_browser,
    ):
        token = get_access_token(provider="openai")
        assert token == "refreshed_acc"
        mock_browser.assert_not_called()


def _isolated_auth_config(tmp_path: Path) -> ConfigManager:
    mgr = ConfigManager.__new__(ConfigManager)
    mgr.json_provider = JsonConfigProvider(tmp_path / "config.json")
    mgr.keyring_provider = KeyringConfigProvider()
    mgr.encrypted_provider = EncryptedConfigProvider(tmp_path / "secrets.json")
    mgr.providers = [mgr.keyring_provider, mgr.encrypted_provider, mgr.json_provider]
    return mgr


def test_oauth_callback_state_first_xss_escaping_and_manual_paste_error(monkeypatch):
    """驗證 OAuth 回呼先驗 state、HTML 跳脫不反射原始錯誤，且手動貼回 state 不符拋明確錯誤。"""
    captured_app: dict = {}

    def _run_callback(path: str):
        from fastapi.testclient import TestClient

        client = TestClient(captured_app["app"])
        return client.get(path)

    # 1. 回呼先檢查 state：即使帶 error，不符 state 不得中止登入且不反射 XSS
    monkeypatch.setattr(auth.secrets, "token_urlsafe", lambda _n=16: "expected-state-xyz")
    monkeypatch.setattr(auth.webbrowser, "open", lambda _u: False)
    monkeypatch.setattr(auth.sys, "stdin", object())
    monkeypatch.setattr("uvicorn.Server", _make_fake_uvicorn_server(captured_app))

    sleep_calls = 0

    def _sleep_and_probe_bad_state(_sec):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 1:
            bad_resp = _run_callback("/auth/callback?error=%3Cscript%3Ealert(1)%3C/script%3E&state=wrong-state")
            assert bad_resp.status_code == 200
            assert "<script>" not in bad_resp.text

    def _drive_manual_mismatch(_prompt):
        ok_err_resp = _run_callback("/auth/callback?error=%3Cscript%3Ealert(2)%3C/script%3E&state=expected-state-xyz")
        assert ok_err_resp.status_code == 200
        assert "<script>" not in ok_err_resp.text
        return "http://localhost:1455/auth/callback?code=abc&state=wrong-state"

    monkeypatch.setattr(auth.time, "sleep", _sleep_and_probe_bad_state)
    with patch("builtins.input", side_effect=_drive_manual_mismatch):
        # 第 0 輪送出 wrong-state error 不應中止登入；第 15 輪手動貼回 state 不符應拋 RuntimeError
        with pytest.raises(RuntimeError) as exc_info:
            auth._browser_oauth("openai", "cid")
        assert not isinstance(exc_info.value, KeyError)
        assert sleep_calls == 15


def test_format_oauth_token_error_allowlist_strips_raw_body():
    """Token 交換 HTTP 錯誤僅保留狀態碼、白名單 error 代碼與 request id，絕不洩漏原始本文。"""
    req = httpx.Request("POST", "https://auth.example/token")
    resp = httpx.Response(
        400,
        json={"error": "invalid_grant", "error_description": "secret_upstream_trace=tok_leak_999"},
        headers={"x-request-id": "req-abc-123"},
        request=req,
    )
    msg = auth._format_oauth_token_error(resp)
    assert "400" in msg
    assert "invalid_grant" in msg
    assert "req-abc-123" in msg
    assert "tok_leak_999" not in msg


def test_oauth_token_jwe_fallback_and_locked_errors(tmp_path, monkeypatch):
    """Keyring 不可用時 OAuth Token 必須降級 JWE 加密庫，鎖定／未建庫須拋明確例外且絕不落明碼。"""
    cfg = _isolated_auth_config(tmp_path)
    monkeypatch.setattr(auth, "config", cfg)
    monkeypatch.setattr(auth, "TOKEN_FILE", tmp_path / "token.json")
    monkeypatch.setattr(auth._ChunkedKeyringTokenBackend, "is_fail_backend", staticmethod(lambda: True))

    # 1. 未建立加密庫時拋 RequireMasterPasswordException，且不寫入明碼 token.json
    with pytest.raises(RequireMasterPasswordException):
        auth._save_token("openai", {"access_token": "tok_jwe_1", "expires_in": 3600})
    assert not (tmp_path / "token.json").exists()

    # 建立並保存加密庫
    cfg.encrypted_provider.save_vault("master-pw")
    assert auth._load_token("openai")["access_token"] == "tok_jwe_1"

    # 2. 重啟模擬加密庫鎖定：讀取與寫入皆應拋出 AuthException
    cfg_locked = _isolated_auth_config(tmp_path)
    monkeypatch.setattr(auth, "config", cfg_locked)
    with pytest.raises(AuthException):
        auth._load_token("openai")
    with pytest.raises(AuthException):
        auth._save_token("openai", {"access_token": "tok_jwe_2"})

    # 解鎖後可正常讀取
    assert cfg_locked.unlock("master-pw") is True
    assert auth._load_token("openai")["access_token"] == "tok_jwe_1"


def test_logout_preserves_meta_on_chunk_failure_and_migrates_legacy_token_file(tmp_path, monkeypatch, capsys):
    """登出遇切塊刪除失敗須保留 meta 並誠實警告；舊 token.json 須遷移其餘項目並刪除，絕不回寫明碼。"""
    cfg = _isolated_auth_config(tmp_path)
    monkeypatch.setattr(auth, "config", cfg)
    legacy_file = tmp_path / "token.json"
    monkeypatch.setattr(auth, "TOKEN_FILE", legacy_file)

    # 1. 模擬長 token 切塊儲存，且刪除 chunk-0 時失敗
    long_token = {"access_token": "A" * 1500, "expires_in": 3600}
    auth._save_token("openai", long_token)
    meta_raw = keyring.get_password(auth.KEYCHAIN_SERVICE, "openai-token-meta")
    assert meta_raw is not None
    prefix = json.loads(meta_raw)["prefix"]

    real_delete = keyring.delete_password

    def flaky_delete(service: str, username: str) -> None:
        if username == f"{prefix}-0":
            raise RuntimeError("keyring locked")
        real_delete(service, username)

    monkeypatch.setattr(keyring, "delete_password", flaky_delete)
    auth.logout("openai")
    out_incomplete = capsys.readouterr().out
    assert "未完全清除" in out_incomplete
    assert keyring.get_password(auth.KEYCHAIN_SERVICE, "openai-token-meta") is not None

    # 2. 恢復刪除能力並放入含多筆憑證的舊版 token.json
    monkeypatch.setattr(keyring, "delete_password", real_delete)
    legacy_file.write_text(
        json.dumps(
            {
                "openai-token": {"access_token": "legacy_openai"},
                "gemini_oauth-token": {"access_token": "legacy_gemini"},
            }
        ),
        encoding="utf-8",
    )
    auth.logout("openai")
    out_ok = capsys.readouterr().out
    assert "已登出" in out_ok
    assert not legacy_file.exists()
    assert auth._load_token("gemini_oauth")["access_token"] == "legacy_gemini"


def test_mcp_oauth_callback_validates_state_and_escapes_error(monkeypatch):
    """驗證 MCP OAuth 回呼 handler 先檢查 state 且錯誤頁不反射原始 error 字串。"""
    from fastapi.testclient import TestClient

    from pocket_agent.extensions.mcp import _McpOAuthFlowHandler

    captured: dict = {}
    monkeypatch.setattr("uvicorn.Server", _make_fake_uvicorn_server(captured))
    monkeypatch.setattr("pocket_agent.extensions.mcp.webbrowser.open", lambda _u: True)

    handler = _McpOAuthFlowHandler("demo", "http://127.0.0.1:1455/auth/callback")
    asyncio.run(handler.redirect_handler("https://auth.example/authorize?state=mcp-state-1"))

    client = TestClient(captured["app"])
    bad = client.get("/auth/callback?error=%3Cscript%3E1%3C/script%3E&state=bad")
    assert "<script>" not in bad.text
    assert "error" not in handler._bucket

    good_err = client.get("/auth/callback?error=%3Cscript%3E1%3C/script%3E&state=mcp-state-1")
    assert "<script>" not in good_err.text
    assert handler._bucket.get("error") == "oauth_error"


@pytest.mark.parametrize("new_is_chunked", [True, False])
def test_auth_save_failure_keeps_old_token(tmp_path, monkeypatch, new_is_chunked):
    """驗證新 Token（切塊或短版）寫入失敗時，既有的有效 Token（短版或切塊）完好無缺且可正常載入。"""
    monkeypatch.setattr(auth, "config", _isolated_auth_config(tmp_path))
    store: dict[str, str] = {}

    def fake_get_password(service, key):
        return store.get(f"{service}:{key}")

    def fake_set_password(service, key, value):
        store[f"{service}:{key}"] = value

    def fake_delete_password(service, key):
        store.pop(f"{service}:{key}", None)

    monkeypatch.setattr(auth.keyring, "get_password", fake_get_password)
    monkeypatch.setattr(auth.keyring, "set_password", fake_set_password)
    monkeypatch.setattr(auth.keyring, "delete_password", fake_delete_password)

    if new_is_chunked:
        old_token = {"access_token": "original_valid_access_token", "expires_in": 3600}
        new_token = {"access_token": "new_long_token_" * 150, "expires_in": 3600}
    else:
        old_token = {"access_token": "long_token_chunked_" * 150, "expires_in": 3600}
        new_token = {"access_token": "short", "expires_in": 3600}

    auth._save_token("openai", old_token)
    assert auth._load_token("openai")["access_token"] == old_token["access_token"]

    def failing_set_password(service, key, value):
        if not new_is_chunked or "-1" in key:
            raise RuntimeError("Keyring quota exceeded")
        fake_set_password(service, key, value)

    monkeypatch.setattr(auth.keyring, "set_password", failing_set_password)
    with pytest.raises(RequireMasterPasswordException):
        auth._save_token("openai", new_token)

    monkeypatch.setattr(auth.keyring, "set_password", fake_set_password)
    loaded = auth._load_token("openai")
    assert loaded is not None
    assert loaded["access_token"] == old_token["access_token"]


def test_get_access_token_respects_active_cancellation_scope():
    """CR-001：處於已取消之 CancellationScope 時，get_access_token 應立即中斷，不啟動瀏覽器 OAuth。"""
    scope = CancellationScope()
    scope.cancel()
    token = current_scope.set(scope)
    try:
        with (
            patch("pocket_agent.system.auth._load_token", return_value=None),
            patch("pocket_agent.system.auth._browser_oauth") as mock_browser,
        ):
            with pytest.raises(RuntimeError, match="登入已取消"):
                get_access_token(provider="openai")
            mock_browser.assert_not_called()
    finally:
        current_scope.reset(token)
