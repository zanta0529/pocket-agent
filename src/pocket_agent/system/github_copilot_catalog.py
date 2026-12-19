"""GitHub Copilot 帳戶模型目錄中繼資料的短期快取。"""

import hashlib
import threading
import time
from typing import Any

import httpx

from pocket_agent.system.constants import (
    GITHUB_COPILOT_MODEL_CACHE_TTL_SEC,
    GITHUB_COPILOT_REQUEST_TIMEOUT_SEC,
)

_MODEL_ENDPOINTS: dict[tuple[str, str, str], tuple[frozenset[str], float]] = {}
_MODEL_CATALOG: dict[tuple[str, str], tuple[list[dict[str, Any]], float]] = {}
_MODEL_ENDPOINTS_LOCK = threading.Lock()
_CATALOG_FETCH_LOCK = threading.Lock()


def _catalog_identity(base_url: str, api_key: str) -> tuple[str, str]:
    token_fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest() if api_key else ""
    return (base_url.rstrip("/"), token_fingerprint)


def _catalog_key(model: str, base_url: str, api_key: str) -> tuple[str, str, str]:
    base, token_fingerprint = _catalog_identity(base_url, api_key)
    return (base, token_fingerprint, model.strip().lower())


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
    """快取帳戶模型目錄回傳的端點能力，避免依模型名稱猜測已知模型的協定。"""
    expires_at = time.monotonic() + GITHUB_COPILOT_MODEL_CACHE_TTL_SEC
    identity = _catalog_identity(base_url, api_key)
    with _MODEL_ENDPOINTS_LOCK:
        for key in list(_MODEL_ENDPOINTS):
            if key[:2] == identity:
                _MODEL_ENDPOINTS.pop(key, None)
        for model in models:
            if not isinstance(model, dict):
                continue
            model_id = model.get("id")
            endpoints = model.get("supported_endpoints")
            if not isinstance(model_id, str) or not model_id.strip() or not isinstance(endpoints, list):
                continue
            normalized = frozenset(
                endpoint.strip().lower() for endpoint in endpoints if isinstance(endpoint, str) and endpoint.strip()
            )
            _MODEL_ENDPOINTS[_catalog_key(model_id, base_url, api_key)] = (normalized, expires_at)


def has_supported_copilot_http_endpoint(endpoints: list[Any]) -> bool:
    """檢查 Copilot 端點清單是否包含本專案可轉接的 HTTP API。"""
    return any(
        isinstance(endpoint, str)
        and not endpoint.lower().startswith("ws:")
        and (endpoint.lower().endswith("/responses") or endpoint.lower().endswith("/chat/completions"))
        for endpoint in endpoints
    )


def clear_copilot_model_endpoints() -> None:
    """清除登入者變更或登出後的模型能力快取。"""
    with _CATALOG_FETCH_LOCK:
        with _MODEL_ENDPOINTS_LOCK:
            _MODEL_ENDPOINTS.clear()
            _MODEL_CATALOG.clear()


def get_cached_copilot_model_endpoints(model: str, *, base_url: str, api_key: str) -> frozenset[str] | None:
    """依模型、Copilot API 主機與 Token 指紋讀取未過期的端點能力。"""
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
