"""Google Gemini OpenAI 相容端點 LLM Engine 轉接器實作。"""

import logging
import time
from typing import Any
from urllib.parse import quote

from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.system.constants import PROVIDER_GEMINI, PROVIDER_GEMINI_OAUTH

log = logging.getLogger("pocket-agent")


class GeminiEngine(StandardChatCompletionsEngine):
    """Google Gemini OpenAI 相容 Chat Completions 轉接器（支援推理強度參數、串流用量與動態視窗查詢）。"""

    provider_name = PROVIDER_GEMINI
    supports_stream_usage = True
    supports_reasoning_effort = True

    async def fetch_context_window(self) -> int | None:
        """查詢 Gemini 原生模型端點取得 `inputTokenLimit` 並寫入快取。"""
        api_key = getattr(self.client, "api_key", None)
        if not isinstance(api_key, str) or not api_key.strip():
            return None

        model_id = str(self.model or "").strip().removeprefix("models/")
        if not model_id:
            return None

        headers: dict[str, str] = {}
        if getattr(self, "provider_name", "") == PROVIDER_GEMINI_OAUTH:
            headers["Authorization"] = f"Bearer {api_key}"
        else:
            headers["x-goog-api-key"] = api_key

        default_headers = getattr(self.client, "default_headers", None)
        if isinstance(default_headers, dict) and default_headers.get("x-goog-user-project"):
            headers["x-goog-user-project"] = str(default_headers["x-goog-user-project"])

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model_id, safe='')}"
        try:
            resp = await self._http_get(url, headers=headers, timeout=10.0)
            if resp.status_code != 200:
                return None
            limit = resp.json().get("inputTokenLimit")
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                self._context_window_cache[self._cache_key()] = (limit, time.time() + 3600)
                return limit
        except Exception as e:
            log.debug("查詢 Gemini inputTokenLimit 失敗: %s", e)
        return None

    def format_reasoning_param(self, reasoning_effort: str | None) -> str | None:
        """將統一推理強度轉為 Gemini 相容參數；auto 不送出，避免非推理模型報錯。"""
        effort = (reasoning_effort or "auto").strip().lower()
        if effort in ("low", "medium", "high", "none"):
            return effort
        return None

    def _build_extra_body(self, reasoning_param: Any) -> dict[str, Any] | None:
        if not isinstance(reasoning_param, str) or not reasoning_param.strip():
            return None
        effort = reasoning_param.strip().lower()
        if effort in ("low", "medium", "high", "none"):
            return {"reasoning_effort": effort}
        return None
