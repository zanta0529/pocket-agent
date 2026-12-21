"""OpenCode Console / Go LLM Engine 轉接器實作。"""

from typing import Any

from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.system.constants import PROVIDER_OPENCODE
from pocket_agent.system.i18n import t
from pocket_agent.system.providers.opencode_provider import OPENCODE_BASE_URL, resolve_opencode_models_url


class OpenCodeEngine(StandardChatCompletionsEngine):
    """OpenCode Chat Completions 轉接器（支援串流用量、推理參數、視窗探測與免費方案 403 提示）。"""

    provider_name = PROVIDER_OPENCODE
    supports_stream_usage = True
    supports_header_quota = True
    supports_reasoning_effort = True

    def format_reasoning_param(self, reasoning_effort: str | None) -> str | None:
        """將統一推理強度轉為 OpenCode 相容等級；auto 不送出以避免非推理模型報錯。"""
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
        raw_url = str(getattr(self.client, "base_url", "") or "").strip() or OPENCODE_BASE_URL
        return await self._fetch_context_window_from_models(
            resolve_opencode_models_url(raw_url),
            field_paths=(
                ("context_window",),
                ("context_length",),
                ("max_context_length",),
                ("limit", "context"),
            ),
            use_auth=True,
        )

    def _is_free_tier_error(self, exc: Exception) -> bool:
        """判斷例外是否為 OpenCode 免費模型外部呼叫限制（HTTP 403 FreeTierError）。"""
        error, message = self.extract_error_payload(exc)
        status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        err_type = str(error.get("type") or "").strip().lower() if isinstance(error, dict) else ""
        text = f"{err_type} {message} {exc}".lower()
        return err_type == "freetiererror" or (
            status == 403 and ("freetiererror" in text or "free tier" in text or "within opencode" in text)
        )

    def is_non_retryable_error(self, exc: Exception) -> bool:
        """遇 OpenCode 免費模型 403 限制時立即中止，避免無意義自動重試。"""
        if super().is_non_retryable_error(exc):
            return True
        return self._is_free_tier_error(exc)

    def parse_api_error(self, exc: Exception) -> str | None:
        """辨識 OpenCode 免費模型外部呼叫限制（HTTP 403 FreeTierError），其餘沿用基底限流解析。"""
        if self._is_free_tier_error(exc):
            return t("quota.opencode_free_tier_restricted")
        return super().parse_api_error(exc)
