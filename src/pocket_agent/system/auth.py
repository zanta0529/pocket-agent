"""OAuth 2.0 PKCE — 支援 OpenAI (ChatGPT Plus/Pro) 登入。"""

import base64
import hashlib
import html
import json
import logging
import re
import secrets
import sys
import threading
import time
import webbrowser
from abc import ABC, abstractmethod
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import certifi
import httpx
import keyring

# ── SSL：優先用 OS 系統憑證庫 ──
try:
    import truststore

    truststore.inject_into_ssl()
    _SSL_VERIFY = True  # truststore 已接管，用預設即可
except ImportError:
    import sys

    if sys.platform == "win32":
        raise RuntimeError("Windows 環境下必須安裝 truststore 以確保企業憑證安全。請在環境中安裝 truststore。")
    _SSL_VERIFY = certifi.where()  # fallback：Mozilla CA bundle

from pocket_agent.system.config import (
    AuthException,
    RequireMasterPasswordException,
    config,
)

# ── OAuth 設定 ────────────────────────────────────
from pocket_agent.system.constants import (
    DEFAULT_GEMINI_AUTH_URL,
    DEFAULT_GEMINI_TOKEN_URL,
    DEFAULT_OPENAI_AUTH_URL,
    DEFAULT_OPENAI_TOKEN_URL,
    OAUTH_TOKEN_URLS,
    PROVIDER_GEMINI_OAUTH,
    PROVIDER_GITHUB_COPILOT,
    PROVIDER_OPENAI_SIWC,
    SECRET_PLACEHOLDER_ENCRYPTED,
    SECRET_PLACEHOLDER_KEYRING,
)
from pocket_agent.system.i18n import t


def _normalize_oauth_provider(provider: str) -> str:
    """正規化 OAuth provider 名稱，將歷史別名統一對應至標準常數。"""
    p = (provider or "").strip().lower()
    if p == "gemini-oauth":
        return PROVIDER_GEMINI_OAUTH
    return p


DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

OPENAI_AUTH_URL = config.get("providers.openai.auth_url", DEFAULT_OPENAI_AUTH_URL)
OPENAI_TOKEN_URL = config.get("providers.openai.token_url", DEFAULT_OPENAI_TOKEN_URL)
REDIRECT_URI = config.get("providers.openai.redirect_uri", "http://localhost:1455/auth/callback")
OPENAI_SCOPE = config.get("providers.openai.scope", "openid profile email offline_access")

CODEX_BASE_URL = config.get("providers.openai.codex_base_url", "https://chatgpt.com/backend-api/codex")

ORIGINATOR = config.get("providers.openai.originator") or "pocket-agent"
ADD_ORGANIZATIONS = str(config.get("providers.openai.add_organizations", "1")).strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
USE_SIMPLIFIED_FLOW = str(config.get("providers.openai.simplified_flow", "1")).strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

log = logging.getLogger("pocket-agent")

KEYCHAIN_SERVICE = "pocket-agent"
CONFIG_PATH = Path.home() / ".pocket-agent" / "config.json"
TOKEN_FILE = Path.home() / ".pocket-agent" / "token.json"


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _decode_jwt_payload(token: str) -> dict:
    try:
        part = token.split(".")[1]
        part += "=" * (4 - len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def _extract_account_id(access_token: str) -> str | None:
    payload = _decode_jwt_payload(access_token)
    auth = payload.get("https://api.openai.com/auth", {})
    return auth.get("chatgpt_account_id")


_SAFE_OAUTH_CODE_RE = re.compile(r"^[a-zA-Z0-9_.\-:]{1,64}$")
_SAFE_REQUEST_ID_RE = re.compile(r"^[a-zA-Z0-9_.\-:/]{1,64}$")


def render_oauth_callback_page(color: str, title: str, detail: str = "") -> object:
    """渲染經過 HTML 跳脫的安全 OAuth 回呼結果頁（供 auth 與 mcp 共用）。"""
    from fastapi.responses import HTMLResponse

    safe_color = html.escape(color, quote=True)
    safe_title = html.escape(title, quote=True)
    detail_html = (
        f"<p style='font-size:0.95rem;color:#555;margin-top:0.75rem'>{html.escape(detail, quote=True)}</p>"
        if detail
        else ""
    )
    body = (
        "<div style='font-family:sans-serif;text-align:center;padding-top:20vh'>"
        f"<h1 style='color:{safe_color}'>{safe_title}</h1>"
        f"{detail_html}"
        "</div>"
    )
    return HTMLResponse(body)


def _sanitize_oauth_error_code(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if _SAFE_OAUTH_CODE_RE.match(cleaned):
        return cleaned
    return "oauth_error"


def _format_oauth_token_error(response: httpx.Response) -> str:
    """依允許清單格式化 Token 交換 HTTP 錯誤，絕不回傳原始回應本文。"""
    status = getattr(response, "status_code", 0)
    parts: list[str] = []
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err_code = str(payload.get("error") or "").strip()
            if _SAFE_OAUTH_CODE_RE.match(err_code):
                parts.append(f"error={err_code}")
    except Exception:
        pass

    headers = getattr(response, "headers", None) or {}
    for hdr in ("x-request-id", "request-id", "x-amzn-requestid"):
        req_id = str(headers.get(hdr) or "").strip()
        if _SAFE_REQUEST_ID_RE.match(req_id):
            parts.append(f"request_id={req_id}")
            break

    detail = f": {', '.join(parts)}" if parts else ""
    return t("auth.token_exchange_failed", status=status, detail=detail)


@dataclass(frozen=True)
class TokenDeleteOutcome:
    """OAuth 憑證刪除結果，區分是否存在、是否完全清除與失敗原因。"""

    existed: bool
    deleted: bool
    failed_reason: str = ""


class _OAuthTokenBackend(ABC):
    """OAuth 憑證儲存後端策略介面（Strategy）。"""

    @abstractmethod
    def save(self, key: str, data: str) -> bool:
        """寫入序列化後的憑證資料，成功回傳 True。"""

    @abstractmethod
    def load(self, key: str) -> str | None:
        """讀取序列化後的憑證資料。"""

    @abstractmethod
    def delete(self, key: str) -> TokenDeleteOutcome:
        """刪除憑證並回傳可驗證結果。"""


class _ChunkedKeyringTokenBackend(_OAuthTokenBackend):
    """OS Keyring 切塊儲存後端（相容 Windows CredWrite 長度限制）。"""

    @staticmethod
    def is_fail_backend() -> bool:
        try:
            backend = keyring.get_keyring()
            fail_cls = getattr(getattr(keyring, "backends", None), "fail", None)
            fail_keyring = getattr(fail_cls, "Keyring", None)
            return bool(fail_keyring is not None and isinstance(backend, fail_keyring))
        except Exception:
            return False

    def save(self, key: str, data: str) -> bool:
        if self.is_fail_backend():
            return False

        chunk_size = 1024  # Windows Keyring (CredWrite) 限制，避免 WinError 1783
        old_meta = None
        try:
            old_meta_raw = keyring.get_password(KEYCHAIN_SERVICE, f"{key}-meta")
            if old_meta_raw:
                old_meta = json.loads(old_meta_raw)
        except Exception:
            pass

        try:
            if len(data) > chunk_size:
                chunks = [data[i : i + chunk_size] for i in range(0, len(data), chunk_size)]
                slot = f"s{int(time.time() * 1000)}"
                written_chunk_keys: list[str] = []
                try:
                    for i, chunk in enumerate(chunks):
                        chunk_key = f"{key}-{slot}-{i}"
                        keyring.set_password(KEYCHAIN_SERVICE, chunk_key, chunk)
                        written_chunk_keys.append(chunk_key)
                    new_meta = {"chunks": len(chunks), "prefix": f"{key}-{slot}"}
                    keyring.set_password(KEYCHAIN_SERVICE, f"{key}-meta", json.dumps(new_meta))
                except Exception:
                    for ck in written_chunk_keys:
                        try:
                            keyring.delete_password(KEYCHAIN_SERVICE, ck)
                        except Exception:
                            pass
                    raise

                if old_meta:
                    old_prefix = old_meta.get("prefix", key)
                    for i in range(old_meta.get("chunks", 0)):
                        try:
                            keyring.delete_password(KEYCHAIN_SERVICE, f"{old_prefix}-{i}")
                        except Exception:
                            pass
                try:
                    keyring.delete_password(KEYCHAIN_SERVICE, key)
                except Exception:
                    pass
            else:
                keyring.set_password(KEYCHAIN_SERVICE, key, data)
                if old_meta:
                    old_prefix = old_meta.get("prefix", key)
                    for i in range(old_meta.get("chunks", 0)):
                        try:
                            keyring.delete_password(KEYCHAIN_SERVICE, f"{old_prefix}-{i}")
                        except Exception:
                            pass
                    try:
                        keyring.delete_password(KEYCHAIN_SERVICE, f"{key}-meta")
                    except Exception:
                        pass
            return True
        except Exception as exc:
            log.warning("Keyring 寫入 OAuth 憑證失敗 (type=%s)", type(exc).__name__)
            return False

    def load(self, key: str) -> str | None:
        if self.is_fail_backend():
            return None
        try:
            meta_raw = keyring.get_password(KEYCHAIN_SERVICE, f"{key}-meta")
            if meta_raw:
                meta = json.loads(meta_raw)
                prefix = meta.get("prefix", key)
                chunks: list[str] = []
                for i in range(meta.get("chunks", 0)):
                    chunk = keyring.get_password(KEYCHAIN_SERVICE, f"{prefix}-{i}")
                    if chunk is None:
                        return None
                    chunks.append(chunk)
                return "".join(chunks)

            raw = keyring.get_password(KEYCHAIN_SERVICE, key)
            return raw if raw else None
        except Exception:
            return None

    def delete(self, key: str) -> TokenDeleteOutcome:
        if self.is_fail_backend():
            return TokenDeleteOutcome(existed=False, deleted=False)

        from keyring.errors import PasswordDeleteError

        existed = False
        failures: list[str] = []

        try:
            keyring.delete_password(KEYCHAIN_SERVICE, key)
            existed = True
        except PasswordDeleteError:
            pass
        except Exception as exc:
            existed = True
            failures.append(f"{key}:{type(exc).__name__}")

        meta_raw = None
        try:
            meta_raw = keyring.get_password(KEYCHAIN_SERVICE, f"{key}-meta")
        except Exception as exc:
            failures.append(f"{key}-meta:{type(exc).__name__}")

        if meta_raw:
            existed = True
            chunk_failed = False
            try:
                meta = json.loads(meta_raw)
                prefix = meta.get("prefix", key)
                chunk_count = int(meta.get("chunks", 0))
            except Exception as exc:
                chunk_failed = True
                chunk_count = 0
                failures.append(f"{key}-meta-parse:{type(exc).__name__}")

            for i in range(chunk_count):
                chunk_key = f"{prefix}-{i}"
                try:
                    keyring.delete_password(KEYCHAIN_SERVICE, chunk_key)
                except PasswordDeleteError:
                    pass
                except Exception as exc:
                    chunk_failed = True
                    failures.append(f"{chunk_key}:{type(exc).__name__}")

            # 僅當所有切塊確認移除或不存在時才刪除 meta 索引，失敗時保留以便重試
            if not chunk_failed:
                try:
                    keyring.delete_password(KEYCHAIN_SERVICE, f"{key}-meta")
                except PasswordDeleteError:
                    pass
                except Exception as exc:
                    failures.append(f"{key}-meta:{type(exc).__name__}")

        return TokenDeleteOutcome(
            existed=existed,
            deleted=existed and not failures,
            failed_reason=", ".join(failures),
        )


class _EncryptedVaultTokenBackend(_OAuthTokenBackend):
    """主密碼保護之 JWE 加密庫後端（Keyring 不可用時之唯二安全備援）。"""

    @staticmethod
    def _vault_key(key: str) -> str:
        return f"oauth.{key}"

    def save(self, key: str, data: str) -> bool:
        ep = config.encrypted_provider
        if not ep._is_unlocked:
            if ep.path.exists():
                raise AuthException(t("auth.vault_locked_oauth"))
            ep.set(self._vault_key(key), data)
            raise RequireMasterPasswordException(t("config.master_password_setup_required"))
        ep.set(self._vault_key(key), data)
        ep.save_vault()
        return True

    def load(self, key: str, *, expected_in_vault: bool = False) -> str | None:
        ep = config.encrypted_provider
        if ep._is_unlocked:
            val = ep.get(self._vault_key(key))
            return str(val) if val else None
        if expected_in_vault and ep.path.exists():
            raise AuthException(t("auth.vault_locked_oauth"))
        return None

    def delete(self, key: str, *, expected_in_vault: bool = False) -> TokenDeleteOutcome:
        ep = config.encrypted_provider
        if ep._is_unlocked:
            deleted = ep.delete(self._vault_key(key))
            return TokenDeleteOutcome(existed=deleted, deleted=deleted)
        if expected_in_vault and ep.path.exists():
            return TokenDeleteOutcome(existed=True, deleted=False, failed_reason=t("auth.logout_vault_locked"))
        return TokenDeleteOutcome(existed=False, deleted=False)


class _OAuthTokenStore:
    """統一協調 Keyring 與 JWE 加密庫之 OAuth 憑證儲存與登出清理。"""

    def __init__(self) -> None:
        self.keyring_backend = _ChunkedKeyringTokenBackend()
        self.vault_backend = _EncryptedVaultTokenBackend()

    @staticmethod
    def _storage_config_key(key: str) -> str:
        return f"oauth_storage.{key}"

    def _get_storage_marker(self, key: str) -> str | None:
        try:
            val = config.json_provider.get(self._storage_config_key(key))
            return str(val) if val else None
        except Exception:
            return None

    def _set_storage_marker(self, key: str, marker: str | None) -> None:
        try:
            cfg_key = self._storage_config_key(key)
            if marker:
                config.json_provider.set(cfg_key, marker)
            else:
                oauth_map = config.json_provider.get("oauth_storage")
                if isinstance(oauth_map, dict) and key in oauth_map:
                    oauth_map.pop(key, None)
            config.json_provider.save()
        except Exception:
            pass

    def _expects_vault(self, key: str) -> bool:
        marker = self._get_storage_marker(key)
        if marker == SECRET_PLACEHOLDER_ENCRYPTED:
            return True
        if marker is None and self.keyring_backend.is_fail_backend() and config.encrypted_provider.path.exists():
            return True
        return False

    def save_raw(self, key: str, data: str) -> None:
        if self.keyring_backend.save(key, data):
            self._set_storage_marker(key, SECRET_PLACEHOLDER_KEYRING)
            if config.encrypted_provider._is_unlocked:
                self.vault_backend.delete(key)
            return

        try:
            saved = self.vault_backend.save(key, data)
        except AuthException, RequireMasterPasswordException:
            raise
        except Exception as exc:
            raise RuntimeError(t("auth.keyring_and_vault_failed")) from exc

        if not saved:
            raise RuntimeError(t("auth.keyring_and_vault_failed"))
        self._set_storage_marker(key, SECRET_PLACEHOLDER_ENCRYPTED)

    def load_raw(self, key: str) -> str | None:
        raw = self.keyring_backend.load(key)
        if raw:
            return raw
        return self.vault_backend.load(key, expected_in_vault=self._expects_vault(key))

    def delete_keys(self, keys: list[str]) -> tuple[bool, list[str]]:
        any_existed = False
        failures: list[str] = []
        for key in keys:
            kr_res = self.keyring_backend.delete(key)
            vault_res = self.vault_backend.delete(key, expected_in_vault=self._expects_vault(key))
            if kr_res.existed or vault_res.existed:
                any_existed = True
            key_failed = False
            if kr_res.failed_reason:
                key_failed = True
                failures.append(kr_res.failed_reason)
            if vault_res.failed_reason:
                key_failed = True
                failures.append(vault_res.failed_reason)
            if not key_failed:
                self._set_storage_marker(key, None)
        return any_existed, failures


_token_store = _OAuthTokenStore()


def _save_token(provider: str, token: dict) -> None:
    if "expires_in" in token and "expires_at" not in token:
        token["expires_at"] = time.time() + token["expires_in"]
    data = json.dumps(token)
    norm = _normalize_oauth_provider(provider)
    key = f"{norm}-token"
    _token_store.save_raw(key, data)
    _cleanup_legacy_token_entries([key])


def _load_token_by_key(key: str) -> dict | None:
    raw = _token_store.load_raw(key)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _cleanup_legacy_token_entries(keys_to_clear: list[str]) -> tuple[bool, str]:
    """清理舊版明碼 token.json：先安全遷移其餘有效項目，再刪除原檔，絕不回寫明碼。"""
    if not TOKEN_FILE.exists():
        return False, ""
    try:
        tokens = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return True, t("auth.logout_legacy_file_warning", path=TOKEN_FILE)

    if not isinstance(tokens, dict):
        return True, t("auth.logout_legacy_file_warning", path=TOKEN_FILE)

    existed = any(k in tokens for k in keys_to_clear)
    for k in keys_to_clear:
        tokens.pop(k, None)

    for other_key, other_tok in tokens.items():
        if not isinstance(other_tok, dict):
            continue
        other_provider = other_key[:-6] if other_key.endswith("-token") else other_key
        try:
            _token_store.save_raw(f"{_normalize_oauth_provider(other_provider)}-token", json.dumps(other_tok))
        except Exception:
            return existed or True, t("auth.logout_legacy_file_warning", path=TOKEN_FILE)

    try:
        TOKEN_FILE.unlink(missing_ok=True)
    except OSError:
        return existed or True, t("auth.logout_legacy_file_warning", path=TOKEN_FILE)
    return existed, ""


def _load_token(provider: str) -> dict | None:
    norm = _normalize_oauth_provider(provider)
    token = _load_token_by_key(f"{norm}-token")
    if token is None and norm == PROVIDER_GEMINI_OAUTH:
        # 向下相容歷史拼字鍵名
        token = _load_token_by_key("gemini-oauth-token")
    return token


def _is_expired(token: dict) -> bool:
    return token.get("expires_at", 0) < time.time() + 60


def _try_refresh(provider: str, token: dict, client_id: str, client_secret: str = "") -> dict | None:
    refresh = token.get("refresh_token")
    if not refresh:
        return None

    token_url = OPENAI_TOKEN_URL if provider == "openai" else OAUTH_TOKEN_URLS.get(provider, OPENAI_TOKEN_URL)

    data = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh,
    }
    if client_secret:
        data["client_secret"] = client_secret

    try:
        resp = httpx.post(token_url, data=data, timeout=10, verify=_SSL_VERIFY)
        if resp.status_code == 200:
            new_token = {**token, **resp.json()}
            new_token.pop("expires_at", None)
            _save_token(provider, new_token)
            return new_token
    except AuthException, RequireMasterPasswordException:
        raise
    except Exception:
        pass
    return None


def _browser_oauth(provider: str, client_id: str, client_secret: str = "", on_auth_url=None, cancel_event=None) -> dict:
    verifier, challenge = _pkce_pair()
    expected_state = secrets.token_urlsafe(16)
    norm_provider = _normalize_oauth_provider(provider)

    if norm_provider == PROVIDER_GEMINI_OAUTH:
        auth_url_base = config.get("providers.gemini.auth_url", DEFAULT_GEMINI_AUTH_URL)
        token_url = config.get("providers.gemini.token_url", DEFAULT_GEMINI_TOKEN_URL)
        scope = config.get("providers.gemini.scope", "https://www.googleapis.com/auth/generative-language")
    else:
        auth_url_base = OPENAI_AUTH_URL
        token_url = OPENAI_TOKEN_URL
        scope = OPENAI_SCOPE

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": scope,
        "state": expected_state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }

    if norm_provider != PROVIDER_GEMINI_OAUTH:
        params["originator"] = ORIGINATOR
        if ADD_ORGANIZATIONS:
            params["id_token_add_organizations"] = "true"
        if USE_SIMPLIFIED_FLOW:
            params["codex_cli_simplified_flow"] = "true"

    import uvicorn
    from fastapi import FastAPI

    auth_url = auth_url_base + "?" + urlencode(params)
    bucket: dict = {}
    app = FastAPI()

    parsed_uri = urlparse(REDIRECT_URI)
    listen_port = parsed_uri.port or 1455
    listen_path = parsed_uri.path or "/auth/callback"

    @app.get(listen_path)
    async def callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
        _ = error_description
        if not state or not secrets.compare_digest(state, expected_state):
            return render_oauth_callback_page(
                "#c0392b",
                t("auth.callback_state_mismatch_title"),
                t("auth.callback_state_mismatch_detail"),
            )

        if error:
            safe_err = _sanitize_oauth_error_code(error)
            log.error("OAuth 授權回呼收到錯誤回應，已中止本次登入流程。")
            bucket["error"] = safe_err
            return render_oauth_callback_page(
                "#c0392b",
                t("auth.callback_error_title"),
                t("auth.callback_error_detail"),
            )

        if not code:
            return render_oauth_callback_page("#c0392b", t("auth.callback_missing_code"))

        bucket["code"] = code
        return render_oauth_callback_page("#10a37f", t("auth.callback_success"))

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=listen_port, log_level="error", log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(30):
        if server.started:
            break
        if not thread.is_alive():
            raise RuntimeError(t("auth.local_server_failed", port=listen_port))
        time.sleep(0.1)
    else:
        raise RuntimeError(t("auth.local_server_timeout"))

    try:
        opened = webbrowser.open(auth_url)
    except Exception:
        opened = False

    if on_auth_url is not None:
        try:
            on_auth_url(auth_url, opened)
        except Exception:
            pass

    if opened:
        print(f"\n{t('auth.browser_opened')}")
    else:
        print(f"\n{t('auth.browser_open_failed')}")
    print(f"\n  {auth_url}\n")
    print(t("auth.wait_for_callback"))

    for i in range(300):
        if "code" in bucket:
            server.should_exit = True
            break
        if "error" in bucket:
            server.should_exit = True
            raise RuntimeError(t("auth.oauth_denied", code=bucket["error"]))
        if cancel_event is not None and cancel_event.is_set():
            server.should_exit = True
            raise RuntimeError(t("auth.login_cancelled"))
        if i == 15 and not opened and sys.stdin is not None and cancel_event is None:
            redirect_url = input(f"\n{t('auth.paste_redirect')}\n> ").strip()
            parsed = parse_qs(urlparse(redirect_url).query)
            if "code" in parsed or "error" in parsed:
                got_state = parsed.get("state", [""])[0]
                if not got_state or not secrets.compare_digest(got_state, expected_state):
                    server.should_exit = True
                    raise RuntimeError(t("auth.state_mismatch_error"))
                if "error" in parsed:
                    server.should_exit = True
                    raise RuntimeError(t("auth.oauth_denied", code=_sanitize_oauth_error_code(parsed["error"][0])))
                bucket["code"] = parsed["code"][0]
                server.should_exit = True
                break
        if cancel_event is not None:
            if cancel_event.wait(timeout=1.0):
                server.should_exit = True
                raise RuntimeError(t("auth.login_cancelled"))
        else:
            time.sleep(1)
    else:
        server.should_exit = True
        raise TimeoutError(t("auth.oauth_timeout"))

    if "code" not in bucket:
        raise RuntimeError(bucket.get("error") or t("auth.callback_missing_code"))

    token_data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": bucket["code"],
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    }
    if client_secret:
        token_data["client_secret"] = client_secret

    resp = httpx.post(token_url, data=token_data, timeout=10, verify=_SSL_VERIFY)
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise RuntimeError(_format_oauth_token_error(e.response)) from e
    return resp.json()


def get_access_token(provider: str = "openai", on_auth_url=None, cancel_event=None) -> str:
    if cancel_event is None:
        from pocket_agent.core.cancellation import current_scope

        scope = current_scope.get()
        if scope is not None:
            cancel_event = scope.cancelled

    norm_provider = _normalize_oauth_provider(provider)
    if norm_provider == PROVIDER_OPENAI_SIWC:
        from pocket_agent.system import siwc

        return siwc.get_access_token(on_auth_url=on_auth_url, cancel_event=cancel_event)
    if norm_provider == PROVIDER_GEMINI_OAUTH:
        client_id = config.get("providers.gemini.client_id")
        client_secret = config.get("providers.gemini.client_secret", "")
        if not client_id:
            raise ValueError(t("auth.gemini_missing_client_id"))
    else:
        client_id = config.get("openai_client_id") or DEFAULT_CLIENT_ID
        client_secret = ""

    token = _load_token(norm_provider)

    if token and not _is_expired(token):
        return token["access_token"]

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError(t("auth.login_cancelled"))

    if token:
        refreshed = _try_refresh(norm_provider, token, client_id, client_secret)
        if refreshed:
            return refreshed["access_token"]

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError(t("auth.login_cancelled"))

    token = _browser_oauth(norm_provider, client_id, client_secret, on_auth_url, cancel_event)
    _save_token(norm_provider, token)
    display_label = "GEMINI-OAUTH" if norm_provider == PROVIDER_GEMINI_OAUTH else "OPENAI"
    print(f"{t('auth.login_success', provider=display_label)}\n")
    return token["access_token"]


def get_provider_client(provider: str = None, model: str = None):
    """建立 OpenAI 相容的 client，根據 provider 透過 Provider Strategy 切換 Base URL 與 Auth。"""
    from dotenv import load_dotenv

    from pocket_agent.system.config import config
    from pocket_agent.system.paths import env_path
    from pocket_agent.system.providers import get_provider_strategy

    # 在此讀取 .env 以確保 os.getenv 能拿到最新的環境變數，配合 ConfigManager
    load_dotenv(env_path(), override=True)

    if not provider:
        provider = config.get("active_provider", "openai")

    strategy = get_provider_strategy(provider)
    return strategy.get_client()


def fetch_available_models(provider: str = "openai") -> list[str]:
    """取得可用模型列表。"""
    from dotenv import load_dotenv

    from pocket_agent.system.paths import env_path
    from pocket_agent.system.providers import get_provider_strategy

    load_dotenv(env_path(), override=True)

    strategy = get_provider_strategy(provider)
    return strategy.fetch_models()


def logout(provider: str | None = None) -> None:
    """清除本機 OAuth 憑證；未指定 provider 時依目前啟用之供應商決定登出目標。"""
    if provider is None:
        active = _normalize_oauth_provider(str(config.get("active_provider") or "openai"))
        oauth_providers = {PROVIDER_GEMINI_OAUTH, PROVIDER_GITHUB_COPILOT, PROVIDER_OPENAI_SIWC}
        norm_provider = active if active in oauth_providers else "openai"
    else:
        norm_provider = _normalize_oauth_provider(provider)
    keys_to_clear = [f"{norm_provider}-token"]
    if norm_provider == PROVIDER_GEMINI_OAUTH:
        keys_to_clear.append("gemini-oauth-token")
    if norm_provider == PROVIDER_OPENAI_SIWC:
        from pocket_agent.system import siwc

        siwc.revoke()

    any_existed, failures = _token_store.delete_keys(keys_to_clear)
    legacy_existed, legacy_failure = _cleanup_legacy_token_entries(keys_to_clear)
    if legacy_existed:
        any_existed = True
    if legacy_failure:
        failures.append(legacy_failure)
    if norm_provider == PROVIDER_GITHUB_COPILOT:
        from pocket_agent.system.github_copilot_catalog import clear_all_copilot_caches

        clear_all_copilot_caches()

    if failures:
        print(t("auth.logout_incomplete", detail="; ".join(failures)))
    elif any_existed:
        print(t("auth.logout_success"))
    else:
        print(t("auth.logout_none"))


def has_valid_token(provider: str = "openai") -> bool:
    token = _load_token(provider)
    if _normalize_oauth_provider(provider) == PROVIDER_GITHUB_COPILOT:
        return bool(token and token.get("access_token"))
    return bool(token and not _is_expired(token))


def get_user_info(provider: str = "openai") -> dict:
    token = _load_token(provider)
    if not token:
        return {}

    payload = _decode_jwt_payload(token.get("access_token", ""))
    auth = payload.get("https://api.openai.com/auth", {})
    profile = payload.get("https://api.openai.com/profile", {})
    return {
        "email": profile.get("email", ""),
        "plan": auth.get("chatgpt_plan_type", ""),
    }


def get_model() -> str:
    from pocket_agent.system.config import config

    return config.get("active_model", "gpt-6-astra")


def load_config() -> dict:
    from pocket_agent.system.config import config

    return config.to_dict()


def save_config(cfg: dict) -> None:
    from pocket_agent.system.config import config

    config.json_provider._data = cfg
    config.json_provider.save()
