"""GitHub Copilot Device Flow 與短效服務 Token 管理。"""

import asyncio
import hashlib
import json
import logging
import secrets
import threading
import time
import webbrowser
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from pocket_agent.system.constants import (
    DEFAULT_GITHUB_COPILOT_API_VERSION,
    GITHUB_COPILOT_ACCESS_TOKEN_URL,
    GITHUB_COPILOT_BASE_URL,
    GITHUB_COPILOT_CLIENT_ID,
    GITHUB_COPILOT_DEFAULT_TOKEN_CACHE_SEC,
    GITHUB_COPILOT_DEVICE_CODE_DEFAULT_EXPIRES_SEC,
    GITHUB_COPILOT_DEVICE_CODE_DEFAULT_INTERVAL_SEC,
    GITHUB_COPILOT_DEVICE_CODE_SLOW_DOWN_SEC,
    GITHUB_COPILOT_DEVICE_CODE_URL,
    GITHUB_COPILOT_EDITOR_PLUGIN_VERSION,
    GITHUB_COPILOT_EDITOR_VERSION,
    GITHUB_COPILOT_INTEGRATION_ID,
    GITHUB_COPILOT_QUOTA_CACHE_TTL_SEC,
    GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
    GITHUB_COPILOT_TOKEN_REFRESH_MARGIN_SEC,
    GITHUB_COPILOT_TOKEN_URL,
    GITHUB_COPILOT_USER_AGENT,
    GITHUB_COPILOT_USER_URL,
    PROVIDER_GITHUB_COPILOT,
)
from pocket_agent.system.i18n import t

log = logging.getLogger("pocket-agent")

_TOKEN_CACHE: dict[str, Any] = {}
_TOKEN_CACHE_LOCK = threading.Lock()
_QUOTA_CACHE: dict[str, Any] = {}
_QUOTA_CACHE_LOCK = threading.Lock()
_MAX_KNOWN_TOKEN_HASHES = 8
_FINGERPRINT_SALT = secrets.token_bytes(16)
_FINGERPRINT_ITERATIONS = 100_000
_DIAGNOSTIC_HEADER_KEYS: tuple[str, ...] = (
    "server",
    "via",
    "x-github-request-id",
    "x-copilot-service-request-id",
)
_DIAGNOSTIC_HEADER_MAX_CHARS = 64


def format_copilot_http_error(exc: Exception, response: httpx.Response | None = None) -> str:
    """僅依白名單格式化 Copilot HTTP 錯誤狀態與非機密診斷標頭。"""
    resp = response if response is not None else getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    base = f"HTTP {status}" if isinstance(status, int) and not isinstance(status, bool) else type(exc).__name__
    headers = getattr(resp, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return base

    parts: list[str] = []
    for key in _DIAGNOSTIC_HEADER_KEYS:
        raw = headers.get(key)
        if not raw:
            continue
        cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in str(raw)).split())
        if not cleaned:
            continue
        if len(cleaned) > _DIAGNOSTIC_HEADER_MAX_CHARS:
            cleaned = cleaned[:_DIAGNOSTIC_HEADER_MAX_CHARS]
        parts.append(f"{key}={cleaned}")
    return f"{base} ({', '.join(parts)})" if parts else base


def clear_copilot_cache() -> None:
    """清除短效 Token 與額度快取。"""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE.clear()
    with _QUOTA_CACHE_LOCK:
        _QUOTA_CACHE.clear()


def _resolve_copilot_config_str(key: str, default: str) -> str:
    """讀取單行可列印的 Copilot 選填標頭設定，空值或含控制字元時回退預設常數。"""
    from pocket_agent.system.config import config

    raw = config.get(key)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned and all(ch.isprintable() for ch in cleaned):
            return cleaned
    return default


def copilot_internal_headers(github_token: str) -> dict[str, str]:
    """回傳 api.github.com/copilot_internal/* 精簡請求標頭（不含 IDE／API 版本標頭）。"""
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {github_token}",
        "User-Agent": _resolve_copilot_config_str("providers.github_copilot.user_agent", GITHUB_COPILOT_USER_AGENT),
    }


def copilot_request_headers() -> dict[str, str]:
    """回傳 Copilot API 請求標頭；標頭版本與識別欄位可由 config.json 選填覆寫。"""
    return {
        "Accept": "application/json",
        "User-Agent": _resolve_copilot_config_str("providers.github_copilot.user_agent", GITHUB_COPILOT_USER_AGENT),
        "Editor-Version": _resolve_copilot_config_str(
            "providers.github_copilot.editor_version", GITHUB_COPILOT_EDITOR_VERSION
        ),
        "Editor-Plugin-Version": _resolve_copilot_config_str(
            "providers.github_copilot.editor_plugin_version", GITHUB_COPILOT_EDITOR_PLUGIN_VERSION
        ),
        "Copilot-Integration-Id": _resolve_copilot_config_str(
            "providers.github_copilot.integration_id", GITHUB_COPILOT_INTEGRATION_ID
        ),
        "X-GitHub-Api-Version": _resolve_copilot_config_str(
            "providers.github_copilot.api_version", DEFAULT_GITHUB_COPILOT_API_VERSION
        ),
    }


def _request_is_vision(request: httpx.Request) -> tuple[bool, bool]:
    """從 API 請求本文辨識使用者／代理發起與影像內容，不記錄或輸出本文。"""
    try:
        payload = json.loads(request.content)
    except UnicodeDecodeError, json.JSONDecodeError, httpx.RequestNotRead:
        return True, False
    if not isinstance(payload, dict):
        return True, False

    items = payload.get("messages", payload.get("input", []))
    if not isinstance(items, list) or not items:
        return True, False
    last = items[-1]
    last_role = last.get("role") if isinstance(last, dict) else None
    is_user_turn = last_role == "user"
    contains_image = False
    for entry in items:
        content = entry.get("content") if isinstance(entry, dict) else None
        if not isinstance(content, list):
            continue
        if any(
            isinstance(item, dict) and item.get("type") in ("image", "image_url", "input_image") for item in content
        ):
            contains_image = True
            break
    return is_user_turn, contains_image


def _wait_for_poll(interval: float, cancel_event: threading.Event | None) -> None:
    if cancel_event is not None:
        if cancel_event.wait(timeout=interval):
            raise RuntimeError(t("auth.github_copilot_cancelled"))
    else:
        time.sleep(interval)


def request_github_access_token(
    *,
    console: Any = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """透過 GitHub OAuth Device Flow 取得 GitHub Token；不在此落盤憑證。"""
    from rich.console import Console

    from pocket_agent.system.auth import _SSL_VERIFY

    output = console or Console()
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": _resolve_copilot_config_str("providers.github_copilot.user_agent", GITHUB_COPILOT_USER_AGENT),
    }
    response: httpx.Response | None = None
    try:
        response = httpx.post(
            GITHUB_COPILOT_DEVICE_CODE_URL,
            json={"client_id": GITHUB_COPILOT_CLIENT_ID, "scope": "read:user"},
            headers=headers,
            timeout=GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
            verify=_SSL_VERIFY,
        )
        response.raise_for_status()
        device = response.json()
    except Exception as exc:
        log.warning(
            "GitHub Copilot device authorization request failed (%s)",
            format_copilot_http_error(exc, response),
        )
        raise RuntimeError(t("auth.github_copilot_device_failed")) from exc

    if not isinstance(device, dict):
        raise RuntimeError(t("auth.github_copilot_device_failed"))
    device_code = device.get("device_code")
    user_code = device.get("user_code")
    verification_uri = device.get("verification_uri")
    if not all(isinstance(value, str) and value for value in (device_code, user_code, verification_uri)):
        raise RuntimeError(t("auth.github_copilot_device_failed"))

    parsed_uri = urlparse(verification_uri)
    if (
        parsed_uri.scheme != "https"
        or parsed_uri.hostname != "github.com"
        or parsed_uri.path.rstrip("/") != "/login/device"
    ):
        raise RuntimeError(t("auth.github_copilot_device_failed"))

    output.print(
        t("auth.github_copilot_device_code", code=user_code, url=verification_uri),
        markup=False,
    )
    try:
        webbrowser.open(verification_uri)
    except Exception:
        pass

    try:
        interval = max(
            1.0,
            float(device.get("interval", GITHUB_COPILOT_DEVICE_CODE_DEFAULT_INTERVAL_SEC)),
        )
        expires_in = max(
            1.0,
            float(device.get("expires_in", GITHUB_COPILOT_DEVICE_CODE_DEFAULT_EXPIRES_SEC)),
        )
    except TypeError, ValueError:
        interval = GITHUB_COPILOT_DEVICE_CODE_DEFAULT_INTERVAL_SEC
        expires_in = GITHUB_COPILOT_DEVICE_CODE_DEFAULT_EXPIRES_SEC
    deadline = time.monotonic() + expires_in
    poll_headers = {**headers, "Content-Type": "application/json"}

    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError(t("auth.github_copilot_cancelled"))
        poll_response: httpx.Response | None = None
        try:
            poll_response = httpx.post(
                GITHUB_COPILOT_ACCESS_TOKEN_URL,
                json={
                    "client_id": GITHUB_COPILOT_CLIENT_ID,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                headers=poll_headers,
                timeout=GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
                verify=_SSL_VERIFY,
            )
            poll_response.raise_for_status()
            result = poll_response.json()
        except Exception as exc:
            log.warning(
                "GitHub Copilot device authorization poll failed (%s)",
                format_copilot_http_error(exc, poll_response),
            )
            raise RuntimeError(t("auth.github_copilot_poll_failed")) from exc

        if not isinstance(result, dict):
            raise RuntimeError(t("auth.github_copilot_poll_failed"))
        access_token = result.get("access_token")
        if isinstance(access_token, str) and access_token.strip():
            return access_token.strip()

        error = result.get("error")
        if error == "authorization_pending":
            _wait_for_poll(interval, cancel_event)
            continue
        if error == "slow_down":
            interval += GITHUB_COPILOT_DEVICE_CODE_SLOW_DOWN_SEC
            _wait_for_poll(interval, cancel_event)
            continue
        if error == "expired_token":
            raise RuntimeError(t("auth.github_copilot_device_expired"))
        raise RuntimeError(t("auth.github_copilot_poll_failed"))

    raise TimeoutError(t("auth.github_copilot_device_expired"))


def _parse_expiry(value: Any, refresh_in: Any) -> float:
    now = time.time()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > now:
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            if parsed > now:
                return parsed
        except ValueError:
            try:
                parsed = float(value)
                if parsed > now:
                    return parsed
            except ValueError:
                pass
    if isinstance(refresh_in, (int, float)) and not isinstance(refresh_in, bool) and refresh_in > 0:
        return now + float(refresh_in)
    return now + GITHUB_COPILOT_DEFAULT_TOKEN_CACHE_SEC


def _validated_api_base_url(value: Any) -> str:
    """限制 Token 服務回傳的 API 位址，避免將短效 Bearer Token 傳往任意主機。"""
    if not isinstance(value, str) or not value.strip():
        return GITHUB_COPILOT_BASE_URL
    try:
        parsed = urlparse(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError(t("auth.github_copilot_invalid_endpoint")) from exc
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not (host == "githubcopilot.com" or host.endswith(".githubcopilot.com"))
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(t("auth.github_copilot_invalid_endpoint"))
    return value.strip().rstrip("/")


def _credential_fingerprint(value: str) -> str:
    """以行程專屬隨機鹽與 PBKDF2-HMAC-SHA256 衍生記憶體快取指紋（不落盤）。"""
    return hashlib.pbkdf2_hmac(
        "sha256",
        value.encode("utf-8"),
        _FINGERPRINT_SALT,
        _FINGERPRINT_ITERATIONS,
    ).hex()


def load_github_copilot_token() -> tuple[str, str]:
    """讀取已安全儲存的 GitHub OAuth Token 與其記憶體快取指紋。"""
    from pocket_agent.system.auth import _load_token

    github_token_data = _load_token(PROVIDER_GITHUB_COPILOT)
    github_token = github_token_data.get("access_token") if github_token_data else None
    if not isinstance(github_token, str) or not github_token.strip():
        clear_copilot_cache()
        raise RuntimeError(t("auth.github_copilot_login_required"))
    github_token = github_token.strip()
    credential_fingerprint = _credential_fingerprint(github_token)
    return github_token, credential_fingerprint


def resolve_credential_identity(api_key: str) -> str:
    """將短效 Copilot Token 映射至穩定的帳號憑證指紋，避免換發後目錄快取失效。"""
    if not api_key:
        return ""
    token_hash = _credential_fingerprint(api_key)
    with _TOKEN_CACHE_LOCK:
        known_hashes = _TOKEN_CACHE.get("known_token_hashes")
        credential_fingerprint = _TOKEN_CACHE.get("credential_fingerprint")
        if (
            isinstance(known_hashes, list)
            and token_hash in known_hashes
            and isinstance(credential_fingerprint, str)
            and credential_fingerprint
        ):
            return credential_fingerprint
    return token_hash


def get_copilot_api_credentials() -> tuple[str, str]:
    """使用已安全儲存的 GitHub Token 換取／快取短效 Copilot API Token。"""
    from pocket_agent.system.auth import _SSL_VERIFY

    github_token, credential_fingerprint = load_github_copilot_token()

    with _TOKEN_CACHE_LOCK:
        if (
            _TOKEN_CACHE.get("credential_fingerprint") == credential_fingerprint
            and _TOKEN_CACHE.get("expires_at", 0) > time.time() + GITHUB_COPILOT_TOKEN_REFRESH_MARGIN_SEC
        ):
            return _TOKEN_CACHE["access_token"], _TOKEN_CACHE["base_url"]

        headers = copilot_internal_headers(github_token)
        response: httpx.Response | None = None
        try:
            response = httpx.get(
                GITHUB_COPILOT_TOKEN_URL,
                headers=headers,
                timeout=GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
                verify=_SSL_VERIFY,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            log.warning(
                "GitHub Copilot token exchange failed (%s)",
                format_copilot_http_error(exc, response),
            )
            raise RuntimeError(t("auth.github_copilot_token_failed")) from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("token"), str) or not payload["token"]:
            raise RuntimeError(t("auth.github_copilot_token_failed"))
        token = payload["token"]
        token_hash = _credential_fingerprint(token)
        endpoints = payload.get("endpoints")
        api_url = endpoints.get("api") if isinstance(endpoints, dict) else None
        base_url = _validated_api_base_url(api_url)
        if _TOKEN_CACHE.get("credential_fingerprint") == credential_fingerprint:
            prev_hashes = _TOKEN_CACHE.get("known_token_hashes")
            known_hashes = list(prev_hashes) if isinstance(prev_hashes, list) else []
            if token_hash in known_hashes:
                known_hashes.remove(token_hash)
            known_hashes.append(token_hash)
            if len(known_hashes) > _MAX_KNOWN_TOKEN_HASHES:
                known_hashes = known_hashes[-_MAX_KNOWN_TOKEN_HASHES:]
        else:
            known_hashes = [token_hash]
        _TOKEN_CACHE.update(
            {
                "credential_fingerprint": credential_fingerprint,
                "access_token": token,
                "expires_at": _parse_expiry(payload.get("expires_at"), payload.get("refresh_in")),
                "base_url": base_url,
                "known_token_hashes": known_hashes,
            }
        )
        return token, base_url


def fetch_copilot_user_quota(*, use_cache: bool = True) -> dict[str, Any]:
    """查詢並短期快取 GitHub Copilot 帳戶方案與配額資訊。"""
    from pocket_agent.system.auth import _SSL_VERIFY

    github_token, fingerprint = load_github_copilot_token()
    with _QUOTA_CACHE_LOCK:
        if (
            use_cache
            and _QUOTA_CACHE.get("credential_fingerprint") == fingerprint
            and _QUOTA_CACHE.get("expires_at", 0.0) > time.monotonic()
            and isinstance(_QUOTA_CACHE.get("payload"), dict)
        ):
            return dict(_QUOTA_CACHE["payload"])

        response = httpx.get(
            GITHUB_COPILOT_USER_URL,
            headers=copilot_internal_headers(github_token),
            timeout=GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
            verify=_SSL_VERIFY,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("GitHub Copilot returned an invalid quota payload")
        _QUOTA_CACHE.clear()
        _QUOTA_CACHE.update(
            {
                "credential_fingerprint": fingerprint,
                "expires_at": time.monotonic() + GITHUB_COPILOT_QUOTA_CACHE_TTL_SEC,
                "payload": dict(payload),
            }
        )
        return dict(payload)


async def attach_copilot_token(request: httpx.Request) -> None:
    """於每次非同步 API 請求前確保 Copilot 短效 Token 有效並補齊請求中繼標頭。"""
    access_token, _base_url = await asyncio.to_thread(get_copilot_api_credentials)
    is_user_turn, contains_image = _request_is_vision(request)
    request.headers["Authorization"] = f"Bearer {access_token}"
    request.headers["Openai-Intent"] = "conversation-edits"
    request.headers["x-initiator"] = "user" if is_user_turn else "agent"
    if contains_image:
        request.headers["Copilot-Vision-Request"] = "true"
