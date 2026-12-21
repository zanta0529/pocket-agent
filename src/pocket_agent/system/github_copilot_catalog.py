"""GitHub Copilot 帳戶模型目錄中繼資料的短期快取。"""

import threading
import time
from typing import Any

import httpx

from pocket_agent.system.constants import (
    GITHUB_COPILOT_MODEL_CACHE_TTL_SEC,
    GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
)

_MODEL_ENDPOINTS: dict[tuple[str, str, str], tuple[frozenset[str], float]] = {}
_MODEL_CONTEXT_WINDOWS: dict[tuple[str, str, str], tuple[int, float]] = {}
_MODEL_CATALOG: dict[tuple[str, str], tuple[list[dict[str, Any]], float]] = {}
_MODEL_ENDPOINTS_LOCK = threading.Lock()
_CATALOG_FETCH_LOCK = threading.Lock()


def _catalog_identity(base_url: str, api_key: str) -> tuple[str, str]:
    from pocket_agent.system.github_copilot_auth import resolve_credential_identity

    return (base_url.rstrip("/"), resolve_credential_identity(api_key))


def _catalog_key(model: str, base_url: str, api_key: str) -> tuple[str, str, str]:
    base, token_fingerprint = _catalog_identity(base_url, api_key)
    return (base, token_fingerprint, model.strip().lower())


def _extract_model_context_window(model: dict[str, Any]) -> int | None:
    """從 Copilot 模型目錄項目提取正整數 context 視窗上限。"""
    candidates: list[Any] = []
    capabilities = model.get("capabilities")
    if isinstance(capabilities, dict):
        limits = capabilities.get("limits")
        if isinstance(limits, dict):
            candidates.extend(
                [
                    limits.get("max_context_window_tokens"),
                    limits.get("max_prompt_tokens"),
                ]
            )
    candidates.extend(
        [
            model.get("context_window"),
            model.get("max_context_window_tokens"),
            model.get("context_length"),
        ]
    )
    for raw in candidates:
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return None


def fetch_copilot_model_catalog() -> list[dict[str, Any]]:
    """取得並短期快取目前 Copilot 帳戶可用的模型與端點能力。"""
    from pocket_agent.system.auth import _SSL_VERIFY
    from pocket_agent.system.github_copilot_auth import (
        copilot_request_headers,
        get_copilot_api_credentials,
    )

    api_key, base_url = get_copilot_api_credentials()
    identity = _catalog_identity(base_url, api_key)
    with _MODEL_ENDPOINTS_LOCK:
        cached = _MODEL_CATALOG.get(identity)
        if cached and time.monotonic() < cached[1]:
            return [dict(model) for model in cached[0]]

    with _CATALOG_FETCH_LOCK:
        with _MODEL_ENDPOINTS_LOCK:
            cached = _MODEL_CATALOG.get(identity)
            if cached and time.monotonic() < cached[1]:
                return [dict(model) for model in cached[0]]

        response = httpx.get(
            f"{base_url}/models",
            headers={**copilot_request_headers(), "Authorization": f"Bearer {api_key}"},
            timeout=GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
            verify=_SSL_VERIFY,
        )
        response.raise_for_status()
        payload = response.json()
        raw_models = payload.get("data", payload.get("models", [])) if isinstance(payload, dict) else []
        if not isinstance(raw_models, list):
            raise ValueError("GitHub Copilot returned an invalid model catalog")
        models = [dict(model) for model in raw_models if isinstance(model, dict)]
        cache_copilot_model_endpoints(models, base_url=base_url, api_key=api_key)
        with _MODEL_ENDPOINTS_LOCK:
            _MODEL_CATALOG[identity] = (
                models,
                time.monotonic() + GITHUB_COPILOT_MODEL_CACHE_TTL_SEC,
            )
        return [dict(model) for model in models]


def cache_copilot_model_endpoints(models: list[dict[str, Any]], *, base_url: str, api_key: str) -> None:
    """快取帳戶模型目錄回傳的端點能力與視窗上限，避免依模型名稱猜測協定。"""
    expires_at = time.monotonic() + GITHUB_COPILOT_MODEL_CACHE_TTL_SEC
    identity = _catalog_identity(base_url, api_key)
    with _MODEL_ENDPOINTS_LOCK:
        for key in list(_MODEL_ENDPOINTS):
            if key[:2] == identity:
                _MODEL_ENDPOINTS.pop(key, None)
        for key in list(_MODEL_CONTEXT_WINDOWS):
            if key[:2] == identity:
                _MODEL_CONTEXT_WINDOWS.pop(key, None)
        for model in models:
            if not isinstance(model, dict):
                continue
            model_id = model.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                continue
            key = _catalog_key(model_id, base_url, api_key)
            endpoints = model.get("supported_endpoints")
            if isinstance(endpoints, list):
                normalized = frozenset(
                    endpoint.strip().lower() for endpoint in endpoints if isinstance(endpoint, str) and endpoint.strip()
                )
                _MODEL_ENDPOINTS[key] = (normalized, expires_at)
            context_window = _extract_model_context_window(model)
            if context_window is not None:
                _MODEL_CONTEXT_WINDOWS[key] = (context_window, expires_at)


def has_supported_copilot_http_endpoint(endpoints: list[Any]) -> bool:
    """檢查 Copilot 端點清單是否包含本專案可轉接的 HTTP API。"""
    return any(
        isinstance(endpoint, str)
        and not endpoint.lower().startswith("ws:")
        and (endpoint.lower().endswith("/responses") or endpoint.lower().endswith("/chat/completions"))
        for endpoint in endpoints
    )


def is_selectable_copilot_chat_model(model: dict[str, Any]) -> bool:
    """判斷 Copilot 模型目錄項目是否為可轉接的對話模型。"""
    model_id = model.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        return False
    capabilities = model.get("capabilities")
    if isinstance(capabilities, dict):
        cap_type = capabilities.get("type")
        if isinstance(cap_type, str) and cap_type.strip() and cap_type.strip().lower() != "chat":
            return False
    endpoints = model.get("supported_endpoints")
    if isinstance(endpoints, list) and endpoints and not has_supported_copilot_http_endpoint(endpoints):
        return False
    return True


def select_copilot_chat_models(models: list[dict[str, Any]]) -> list[str]:
    """優先回傳 model_picker_enabled 模型；若全為 False 則回退所有相容對話模型。"""
    eligible = [item for item in models if is_selectable_copilot_chat_model(item)]
    picker_enabled = [item["id"] for item in eligible if item.get("model_picker_enabled") is not False]
    if picker_enabled:
        return picker_enabled
    return [item["id"] for item in eligible]


def clear_copilot_model_endpoints() -> None:
    """清除登入者變更或登出後的模型能力快取。"""
    with _CATALOG_FETCH_LOCK:
        with _MODEL_ENDPOINTS_LOCK:
            _MODEL_ENDPOINTS.clear()
            _MODEL_CONTEXT_WINDOWS.clear()
            _MODEL_CATALOG.clear()


def clear_all_copilot_caches() -> None:
    """統一清除 Copilot 短效 Token、額度與模型目錄快取（單向依賴 auth）。"""
    from pocket_agent.system.github_copilot_auth import clear_copilot_cache

    clear_copilot_cache()
    clear_copilot_model_endpoints()


def get_cached_copilot_model_endpoints(model: str, *, base_url: str, api_key: str) -> frozenset[str] | None:
    """依模型、Copilot API 主機與憑證指紋讀取未過期的端點能力。"""
    key = _catalog_key(model, base_url, api_key)
    with _MODEL_ENDPOINTS_LOCK:
        cached = _MODEL_ENDPOINTS.get(key)
        if cached is None:
            return None
        endpoints, expires_at = cached
        if time.monotonic() >= expires_at:
            _MODEL_ENDPOINTS.pop(key, None)
            return None
        return endpoints


def get_cached_copilot_model_context_window(model: str, *, base_url: str, api_key: str) -> int | None:
    """依模型、Copilot API 主機與憑證指紋讀取未過期的 context 視窗上限。"""
    key = _catalog_key(model, base_url, api_key)
    with _MODEL_ENDPOINTS_LOCK:
        cached = _MODEL_CONTEXT_WINDOWS.get(key)
        if cached is None:
            return None
        window, expires_at = cached
        if time.monotonic() >= expires_at:
            _MODEL_CONTEXT_WINDOWS.pop(key, None)
            return None
        return window
