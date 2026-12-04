"""Mistral AI LLM Engine 轉接器實作。"""

from typing import Any

from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.system.constants import PROVIDER_MISTRAL
from pocket_agent.system.providers.mistral_provider import MISTRAL_BASE_URL


class MistralEngine(StandardChatCompletionsEngine):
    """Mistral AI Chat Completions 轉接器（支援推理強度參數與模型視窗自動探測）。"""

    provider_name = PROVIDER_MISTRAL
    supports_stream_usage = False
    supports_header_quota = True
    supports_reasoning_effort = True

    def format_reasoning_param(self, reasoning_effort: str | None) -> str | None:
        """將統一推理強度轉為 Mistral 相容等級；auto 不送出，避免非推理模型報錯。"""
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

    async def fetch_context_window(self) -> int | None:
        return await self._fetch_context_window_from_models(
            self._models_endpoint_url(MISTRAL_BASE_URL),
            field_paths=(("max_context_length",), ("context_length",)),
            use_auth=True,
        )
