"""GitHub Copilot Device Flow 與短效服務 Token 管理。"""

import asyncio
import hashlib
import json
import logging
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
    GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
    GITHUB_COPILOT_TOKEN_REFRESH_MARGIN_SEC,
    GITHUB_COPILOT_TOKEN_URL,
    PROVIDER_GITHUB_COPILOT,
)
from pocket_agent.system.i18n import t

log = logging.getLogger("pocket-agent")

_TOKEN_CACHE: dict[str, Any] = {}
_TOKEN_CACHE_LOCK = threading.Lock()


def clear_copilot_cache() -> None:
    """清除短效 Token 與模型端點快取，供重新登入及登出共用。"""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE.clear()
    from pocket_agent.system.github_copilot_catalog import clear_copilot_model_endpoints

    clear_copilot_model_endpoints()


def copilot_request_headers() -> dict[str, str]:
    """回傳 Copilot API 請求標頭；API 版本由 config.json 設定。"""
    from pocket_agent.system.config import config

    api_version = config.get("providers.github_copilot.api_version")
    if not isinstance(api_version, str) or not api_version.strip():
        api_version = DEFAULT_GITHUB_COPILOT_API_VERSION
    return {
        "Accept": "application/json",
        "User-Agent": "PocketAgent",
        "X-GitHub-Api-Version": api_version.strip(),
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
        "User-Agent": "PocketAgent",
    }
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
        log.warning("GitHub Copilot device authorization request failed (%s)", type(exc).__name__)
        raise RuntimeError(t("auth.github_copilot_device_failed")) from exc

    if not isinstance(device, dict):
        raise RuntimeError(t("auth.github_copilot_device_failed"))
    device_code = device.get("device_code")
    user_code = device.get("user_code")
    verification_uri = device.get("verification_uri")
    if not all(isinstance(value, str) and value for value in (device_code, user_code, verification_uri)):
        raise RuntimeError(t("auth.github_copilot_device_failed"))

    parsed_uri = urlparse(verification_uri)
    if parsed_uri.scheme != "https" or parsed_uri.hostname != "github.com" or parsed_uri.path != "/login/device":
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
        try:
            response = httpx.post(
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
            response.raise_for_status()
            result = response.json()
        except Exception as exc:
            log.warning("GitHub Copilot device authorization poll failed (%s)", type(exc).__name__)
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


def get_copilot_api_credentials() -> tuple[str, str]:
    """使用已安全儲存的 GitHub Token 換取／快取短效 Copilot API Token。"""
    from pocket_agent.system.auth import _SSL_VERIFY, _load_token

    github_token_data = _load_token(PROVIDER_GITHUB_COPILOT)
    github_token = github_token_data.get("access_token") if github_token_data else None
    if not isinstance(github_token, str) or not github_token.strip():
        clear_copilot_cache()
        raise RuntimeError(t("auth.github_copilot_login_required"))
    github_token = github_token.strip()
    credential_fingerprint = hashlib.sha256(github_token.encode("utf-8")).hexdigest()

    with _TOKEN_CACHE_LOCK:
        if (
            _TOKEN_CACHE.get("credential_fingerprint") == credential_fingerprint
            and _TOKEN_CACHE.get("expires_at", 0) > time.time() + GITHUB_COPILOT_TOKEN_REFRESH_MARGIN_SEC
        ):
            return _TOKEN_CACHE["access_token"], _TOKEN_CACHE["base_url"]

        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {github_token}",
            "User-Agent": "PocketAgent",
        }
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
            status = getattr(response, "status_code", None)
            log.warning("GitHub Copilot token exchange failed (HTTP %s)", status or type(exc).__name__)
            raise RuntimeError(t("auth.github_copilot_token_failed")) from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("token"), str) or not payload["token"]:
            raise RuntimeError(t("auth.github_copilot_token_failed"))
        endpoints = payload.get("endpoints")
        api_url = endpoints.get("api") if isinstance(endpoints, dict) else None
        base_url = _validated_api_base_url(api_url)
        _TOKEN_CACHE.update(
            {
                "credential_fingerprint": credential_fingerprint,
                "access_token": payload["token"],
                "expires_at": _parse_expiry(payload.get("expires_at"), payload.get("refresh_in")),
                "base_url": base_url,
            }
        )
        return payload["token"], base_url


async def attach_copilot_token(request: httpx.Request) -> None:
    """於每次非同步 API 請求前確保 Copilot 短效 Token 有效並補齊請求中繼標頭。"""
    access_token, _base_url = await asyncio.to_thread(get_copilot_api_credentials)
    is_user_turn, contains_image = _request_is_vision(request)
    request.headers["Authorization"] = f"Bearer {access_token}"
    request.headers["Openai-Intent"] = "conversation-edits"
    request.headers["x-initiator"] = "user" if is_user_turn else "agent"
    if contains_image:
        request.headers["Copilot-Vision-Request"] = "true"
