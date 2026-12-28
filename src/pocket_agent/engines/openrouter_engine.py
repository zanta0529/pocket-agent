import json
import logging
import re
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

    @staticmethod
    def _extract_upstream_raw_detail(
        error_dict: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str | None, str | None]:
        """從 OpenRouter 錯誤的 metadata.raw / provider_name 解包上游錯誤細節。"""
        metadata = error_dict.get("metadata")
        if not isinstance(metadata, dict):
            return None, None, None

        raw_provider = metadata.get("provider_name")
        provider_name = raw_provider.strip() if isinstance(raw_provider, str) and raw_provider.strip() else None

        def _extract_from_dict(obj: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
            inner_err = obj.get("error")
            inner_dict = inner_err if isinstance(inner_err, dict) else obj
            for candidate in (
                inner_dict.get("message"),
                inner_dict.get("detail"),
                obj.get("message"),
                obj.get("detail"),
                inner_err if isinstance(inner_err, str) else None,
            ):
                if isinstance(candidate, str) and candidate.strip():
                    return inner_dict, candidate.strip()
            return inner_dict, None

        upstream_dict: dict[str, Any] | None = None
        raw_text: str | None = None
        raw = metadata.get("raw")

        if isinstance(raw, dict):
            upstream_dict, raw_text = _extract_from_dict(raw)
            if not raw_text:
                raw_text = json.dumps(raw, ensure_ascii=False)
        elif isinstance(raw, str) and raw.strip():
            raw_stripped = raw.strip()
            parsed: Any = None
            if "{" in raw_stripped:
                try:
                    parsed = json.loads(raw_stripped)
                except Exception:
                    match = re.search(r"\{.*\}", raw_stripped, re.DOTALL)
                    if match:
                        try:
                            parsed = json.loads(match.group())
                        except Exception:
                            parsed = None
            if isinstance(parsed, dict):
                upstream_dict, raw_text = _extract_from_dict(parsed)
                if not raw_text:
                    raw_text = raw_stripped
            else:
                raw_text = raw_stripped
        else:
            reasons = metadata.get("reasons")
            if isinstance(reasons, list):
                cleaned_reasons = [str(r).strip() for r in reasons if isinstance(r, str) and r.strip()]
                if cleaned_reasons:
                    raw_text = ", ".join(cleaned_reasons)
            if not raw_text:
                for key in ("detail", "message"):
                    val = metadata.get(key)
                    if isinstance(val, str) and val.strip():
                        raw_text = val.strip()
                        break

        return upstream_dict, provider_name, raw_text

    @classmethod
    def extract_error_payload(cls, exc: Exception) -> tuple[dict[str, Any] | None, str]:
        """擴充基底錯誤解析，展開 OpenRouter metadata.provider_name 與 metadata.raw。"""
        merged, err_msg = super().extract_error_payload(exc)
        if not isinstance(merged, dict):
            return merged, err_msg

        upstream_dict, provider_name, raw_text = cls._extract_upstream_raw_detail(merged)
        if isinstance(upstream_dict, dict):
            up_param = upstream_dict.get("param")
            if not merged.get("param") and isinstance(up_param, str) and up_param.strip():
                merged["param"] = up_param.strip()
            up_code = upstream_dict.get("code")
            if up_code is not None and str(up_code).strip():
                cur_code = str(merged.get("code") or "").strip()
                if not cur_code or cur_code.isdigit():
                    merged["code"] = str(up_code).strip()

        if raw_text and raw_text not in err_msg:
            if provider_name and provider_name.lower() not in err_msg.lower():
                err_msg = f"{err_msg} [{provider_name}]: {raw_text}" if err_msg else f"[{provider_name}] {raw_text}"
            else:
                err_msg = f"{err_msg}: {raw_text}" if err_msg else raw_text
        elif provider_name and provider_name.lower() not in err_msg.lower():
            err_msg = f"{err_msg} [{provider_name}]" if err_msg else f"[{provider_name}]"

        return merged, err_msg

    def format_error_summary(self, exc: Exception) -> str:
        """回傳包含 HTTP 狀態碼與 OpenRouter 上游供應商細節的精簡錯誤摘要。"""
        error_dict, clean_msg = self.extract_error_payload(exc)
        raw_str = str(exc)
        if isinstance(error_dict, dict) and clean_msg and clean_msg not in raw_str:
            status_code = getattr(exc, "status_code", None)
            if status_code is not None and str(status_code) not in clean_msg:
                return f"Error code: {status_code} - {clean_msg}"
            return clean_msg
        return super().format_error_summary(exc)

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
