import logging
from typing import Any

from pocket_agent.engines.base import QuotaInfo
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine

log = logging.getLogger("pocket-agent")


class OpenRouterEngine(StandardChatCompletionsEngine):
    """OpenRouter uses the standard chat.completions API.
    Inherits `<think>` tag parsing and tool-call streaming from StandardChatCompletionsEngine."""

    provider_name = "openrouter"
    supports_stream_usage = True
    supports_reasoning_effort = True

    def format_reasoning_param(self, reasoning_effort: str | None) -> Any:
        """將統一的推理強度轉換為 OpenRouter unified reasoning 參數。"""
        effort = (reasoning_effort or "auto").strip().lower()
        if effort in ("auto", ""):
            return None
        if effort == "none":
            return {"enabled": False}
        return {"effort": effort}

    def _build_extra_body(self, reasoning_param: Any) -> dict[str, Any] | None:
        if isinstance(reasoning_param, dict) and reasoning_param:
            return {"reasoning": reasoning_param}
        return None

    async def fetch_context_window(self) -> int | None:
        import time

        try:
            api_key = getattr(self.client, "api_key", None)
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            resp = await self._http_get("https://openrouter.ai/api/v1/models", headers=headers, timeout=10.0)
            if resp.status_code != 200:
                return None
            data = resp.json().get("data", [])
            for m in data:
                if m.get("id") == self.model:
                    supported_params = m.get("supported_parameters")
                    if isinstance(supported_params, list) and supported_params:
                        params = {p.strip().lower() for p in supported_params if isinstance(p, str) and p.strip()}
                        if params:
                            has_reasoning = bool(params & {"reasoning", "include_reasoning", "reasoning_effort"})
                            self.record_reasoning_capability(supported=has_reasoning)
                    ctx = m.get("context_length")
                    if isinstance(ctx, int) and ctx > 0:
                        key = self._cache_key()
                        self._context_window_cache[key] = (ctx, time.time() + 3600)
                        return ctx
        except Exception as e:
            log.debug("查詢 OpenRouter context_length 失敗: %s", e)
        return None

    async def get_quota(self) -> QuotaInfo:
        from pocket_agent.system.i18n import t

        try:
            api_key = self.client.api_key
        except AttributeError:
            return QuotaInfo(is_supported=False, message=t("quota.missing_api_key"))

        try:
            response = await self._http_get(
                "https://openrouter.ai/api/v1/key",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10.0,
            )
            response.raise_for_status()
            data = response.json().get("data", {})

            limit = data.get("limit")
            remaining = data.get("limit_remaining")

            used = None
            if limit is not None and remaining is not None:
                used = limit - remaining

            daily_used = data.get("usage_daily")

            free_limit = None
            free_remaining = None
            free_used = None

            free_reqs = data.get("free_model_daily_requests")
            if isinstance(free_reqs, dict):
                free_limit = free_reqs.get("limit")
                free_remaining = free_reqs.get("remaining")
                free_used = free_reqs.get("used")

            return QuotaInfo(
                is_supported=True,
                limit=limit,
                remaining=remaining,
                used=used,
                daily_used=daily_used,
                free_requests_limit=free_limit,
                free_requests_remaining=free_remaining,
                free_requests_used=free_used,
            )
        except Exception as e:
            log.error(f"Failed to fetch OpenRouter quota: {e}")
            return QuotaInfo(is_supported=False, message=t("quota.openrouter_fetch_failed", error=e))

    def parse_api_error(self, exc: Exception) -> str | None:
        """Parse OpenRouter APIStatusError for reset time or remedy hint."""
        try:
            status_code = getattr(exc, "status_code", None)
            error_data, _ = self.extract_error_payload(exc)
            if not isinstance(error_data, dict):
                return None

            metadata = error_data.get("metadata", {})
            if not isinstance(metadata, dict):
                return None

            if status_code == 402:
                remedy = metadata.get("remedy_hint")
                if remedy:
                    return f"\n\n💡 **建議做法**：{remedy}"
                return None

            if status_code != 429:
                return None

            headers = metadata.get("headers", {})
            if not isinstance(headers, dict):
                return None

            reset_ms = headers.get("X-RateLimit-Reset")
            if not reset_ms:
                return None

            reset_ts = int(reset_ms) / 1000.0
            return self.format_reset_time_hint(resets_at=reset_ts)
        except Exception:
            return None
