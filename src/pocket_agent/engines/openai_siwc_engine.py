import logging
import time
from typing import Any

from pocket_agent.engines.base import BaseEngine, QuotaInfo
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.system.constants import SIWC_RESOURCE
from pocket_agent.system.i18n import t
from pocket_agent.system.siwc import SiwcError

log = logging.getLogger("pocket-agent")


class OpenAISiwcEngine(OpenAIResponsesEngine):
    """Sign in with ChatGPT 的 Responses API 路徑（api.openai.com，使用 ChatGPT 方案額度）。"""

    supports_image_generation = False
    supports_codex_websocket = False

    _ERROR_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
        (("subscription_sharing_usage_limit_exceeded",), "quota.siwc_usage_limit"),
        (("subscription_sharing_user_not_eligible",), "quota.siwc_not_eligible"),
        (("subscription_sharing_unsupported_capability",), "quota.siwc_unsupported_capability"),
        (
            (
                "subscription_sharing_invalid_user",
                "subscription_sharing_route_not_supported",
                "chatpass_v2_",
            ),
            "quota.siwc_account_error",
        ),
    )

    def sanitize_input_items(self, input_items: list) -> list:
        """此路徑拒收 system 角色的訊息項目，改以 developer 送出。"""
        items = super().sanitize_input_items(input_items)
        return [
            {**item, "role": "developer"} if isinstance(item, dict) and item.get("role") == "system" else item
            for item in items
        ]

    def _build_request_kwargs(self, input_items: list, instructions: str, tools: list, reasoning: Any) -> dict:
        """不可使用頂層 tools；函式工具改以 additional_tools 輸入項目提供（不寫入對話歷史）。"""
        functions = [
            tool for tool in tools or [] if isinstance(tool, dict) and tool.get("type") in ("function", "custom")
        ]
        if functions:
            input_items = [{"type": "additional_tools", "role": "developer", "tools": functions}, *input_items]
        return {
            "model": self.model,
            "input": input_items,
            "instructions": instructions,
            "store": False,
            "stream": True,
            "reasoning": reasoning,
        }

    async def fetch_context_window(self) -> int | None:
        """從 api.openai.com/v1/models 探測 SIWC 模型視窗上限（若端點未提供則回傳 None）。"""
        api_key = getattr(self.client, "api_key", None)
        headers = {"Authorization": f"Bearer {api_key}"} if isinstance(api_key, str) and api_key.strip() else None
        try:
            resp = await self._http_get(f"{SIWC_RESOURCE}/models", headers=headers, timeout=5.0)
            if getattr(resp, "status_code", None) != 200:
                return None
            data = resp.json()
            items = data.get("models", data.get("data", [])) if isinstance(data, dict) else data
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                slug = item.get("slug") or item.get("id") or item.get("model") or ""
                if slug != self.model:
                    continue
                for field in ("context_window", "max_input_tokens", "max_context_tokens", "context_length"):
                    raw_val = item.get(field)
                    if isinstance(raw_val, int) and not isinstance(raw_val, bool) and raw_val > 0:
                        self._context_window_cache[self._cache_key()] = (raw_val, time.time() + 3600)
                        return raw_val
        except Exception as e:
            log.debug("查詢 SIWC context_window 失敗: %s", e)
        return None

    def _error_text(self, exc: Exception) -> str:
        error, message = self.extract_error_payload(exc)
        code = error.get("code") if isinstance(error, dict) else ""
        return f"{code} {message} {exc}"

    def is_non_retryable_error(self, exc: Exception) -> bool:
        if isinstance(exc, SiwcError):
            return True
        text = self._error_text(exc)
        if any(code in text for codes, _ in self._ERROR_HINTS for code in codes):
            return True
        return super().is_non_retryable_error(exc)

    def parse_api_error(self, exc: Exception) -> str | None:
        text = self._error_text(exc)
        for codes, i18n_key in self._ERROR_HINTS:
            if any(code in text for code in codes):
                return t(i18n_key)
        return self.parse_rate_limit_headers(exc)

    async def format_api_error_async(self, exc: Exception) -> str:
        return BaseEngine.format_api_error(self, exc)

    async def get_quota(self) -> QuotaInfo:
        return QuotaInfo(is_supported=False, message=t("quota.siwc_usage_hint"))
