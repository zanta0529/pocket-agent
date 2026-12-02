"""Google Gemini OpenAI 相容端點 LLM Engine 轉接器實作。"""

from typing import Any

from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.system.constants import PROVIDER_GEMINI


class GeminiEngine(StandardChatCompletionsEngine):
    """Google Gemini OpenAI 相容 Chat Completions 轉接器（支援推理強度參數與串流用量）。"""

    provider_name = PROVIDER_GEMINI
    supports_stream_usage = True
    supports_reasoning_effort = True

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
