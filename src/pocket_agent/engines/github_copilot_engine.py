"""GitHub Copilot Chat / Responses API routing adapter."""

import asyncio
import logging
import re
import time
from typing import Any, AsyncGenerator, Callable, Optional

from pocket_agent.engines.base import QuotaInfo
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.system.constants import PROVIDER_GITHUB_COPILOT
from pocket_agent.system.github_copilot_auth import (
    fetch_copilot_user_quota,
    get_copilot_api_credentials,
)
from pocket_agent.system.github_copilot_catalog import (
    fetch_copilot_model_catalog,
    get_cached_copilot_model_context_window,
    get_cached_copilot_model_endpoints,
)
from pocket_agent.system.i18n import t

log = logging.getLogger("pocket-agent")

_GPT_MODEL_VERSION = re.compile(r"^gpt-(\d+)(?:[.-]|$)")
_COPILOT_PLAN_NAMES: dict[str, str] = {
    "individual": "Individual",
    "individual_pro": "Pro",
    "pro": "Pro",
    "pro_plus": "Pro+",
    "business": "Business",
    "enterprise": "Enterprise",
    "free": "Free",
    "free_limited_copilot": "Free",
}


def _supports_http_endpoint(endpoints: frozenset[str], suffix: str) -> bool:
    return any(
        not endpoint.startswith("ws:") and (endpoint == suffix or endpoint.endswith(suffix)) for endpoint in endpoints
    )


def _format_copilot_plan(raw_plan: Any) -> str | None:
    if not isinstance(raw_plan, str) or not raw_plan.strip():
        return None
    cleaned = raw_plan.strip()
    mapped = _COPILOT_PLAN_NAMES.get(cleaned.lower())
    if mapped:
        return mapped
    return cleaned.replace("_", " ").title() if cleaned.islower() else cleaned


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _format_quota_number(value: int | float) -> str:
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        return f"{int(value):,}"
    return f"{value:,.1f}"


def _format_quota_snapshot_line(label: str, snapshot: dict[str, Any]) -> str | None:
    if snapshot.get("unlimited") is True:
        return t("quota.copilot_quota_unlimited", label=label)

    entitlement = snapshot.get("entitlement")
    remaining = snapshot.get("remaining")
    if not _is_number(remaining):
        remaining = snapshot.get("quota_remaining")
    percent_remaining = snapshot.get("percent_remaining")

    if _is_number(entitlement) and _is_number(remaining):
        limit_val = float(entitlement)
        rem_val = max(0.0, float(remaining))
        used_val = max(0.0, limit_val - rem_val)
        pct_val = (
            float(percent_remaining)
            if _is_number(percent_remaining)
            else ((rem_val / limit_val * 100.0) if limit_val > 0 else 0.0)
        )
        return t(
            "quota.copilot_quota_line",
            label=label,
            remaining=_format_quota_number(rem_val),
            limit=_format_quota_number(limit_val),
            used=_format_quota_number(used_val),
            pct=f"{pct_val:.1f}",
        )

    if _is_number(percent_remaining):
        return t("quota.copilot_quota_pct_only", label=label, pct=f"{float(percent_remaining):.1f}")
    return None


def should_use_responses_api(model: str, *, base_url: str = "", api_key: str = "") -> bool:
    """優先依 Copilot 模型目錄選擇端點；中繼資料缺漏或同時支援時才採名稱後備規則。"""
    endpoints = (
        get_cached_copilot_model_endpoints(model, base_url=base_url, api_key=api_key) if base_url or api_key else None
    )
    if endpoints is not None:
        supports_responses = _supports_http_endpoint(endpoints, "/responses")
        supports_chat = _supports_http_endpoint(endpoints, "/chat/completions")
        if supports_responses != supports_chat:
            return supports_responses

    normalized = str(model or "").strip().lower()
    if normalized.startswith("gpt-5-mini"):
        return False
    match = _GPT_MODEL_VERSION.match(normalized)
    return bool(match and int(match.group(1)) >= 5)


class GitHubCopilotEngine(StandardChatCompletionsEngine):
    """依模型路由 Copilot Chat 與 Responses API，重用既有串流轉接器。"""

    provider_name = PROVIDER_GITHUB_COPILOT
    supports_image_generation = False
    supports_stream_usage = True
    supports_reasoning_effort = True

    def __init__(self, client: Any, model: str, provider: str | None = None):
        super().__init__(client=client, model=model, provider=provider or PROVIDER_GITHUB_COPILOT)
        base_url = str(getattr(client, "base_url", ""))
        api_key = str(getattr(client, "api_key", "") or "")
        self._use_responses_api = should_use_responses_api(self.model, base_url=base_url, api_key=api_key)
        self.supports_reasoning_effort = self._use_responses_api
        self._responses_engine: OpenAIResponsesEngine | None = (
            OpenAIResponsesEngine(self.client, self.model, provider=PROVIDER_GITHUB_COPILOT)
            if self._use_responses_api
            else None
        )

    def _uses_responses_api(self) -> bool:
        return self._use_responses_api

    def format_reasoning_param(self, reasoning_effort: str | None) -> Any:
        if not self._uses_responses_api() or self._responses_engine is None:
            return None
        return self._responses_engine.format_reasoning_param(reasoning_effort)

    async def fetch_context_window(self) -> int | None:
        """從 Copilot 模型目錄快取（必要時重新查詢）讀取目前模型的視窗上限。"""
        base_url = str(getattr(self.client, "base_url", "") or "")
        api_key = str(getattr(self.client, "api_key", "") or "")
        window = (
            get_cached_copilot_model_context_window(self.model, base_url=base_url, api_key=api_key)
            if base_url or api_key
            else None
        )
        if window is None:
            try:
                await asyncio.to_thread(fetch_copilot_model_catalog)
            except Exception as exc:
                log.debug("GitHub Copilot context window lookup failed (%s)", type(exc).__name__)
            else:
                try:
                    cred_key, cred_base = await asyncio.to_thread(get_copilot_api_credentials)
                except Exception:
                    cred_key, cred_base = api_key, base_url
                window = get_cached_copilot_model_context_window(
                    self.model,
                    base_url=cred_base or base_url,
                    api_key=cred_key or api_key,
                )
        if isinstance(window, int) and not isinstance(window, bool) and window > 0:
            self._context_window_cache[self._cache_key()] = (window, time.time() + 3600)
            return window
        return None

    async def get_quota(self) -> QuotaInfo:
        """查詢 GitHub Copilot 帳戶方案與每月配額快照。"""
        try:
            payload = await asyncio.to_thread(fetch_copilot_user_quota, use_cache=True)
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {status}" if status else type(exc).__name__
            log.debug("GitHub Copilot quota lookup failed (%s)", reason)
            return QuotaInfo(is_supported=False, message=t("quota.copilot_unavailable"))

        plan_type = _format_copilot_plan(payload.get("copilot_plan"))
        extra_lines: list[str] = []
        metric_defs = (
            ("premium_interactions", "quota.copilot_metric_premium"),
            ("chat", "quota.copilot_metric_chat"),
            ("completions", "quota.copilot_metric_completions"),
        )

        snapshots = payload.get("quota_snapshots")
        if isinstance(snapshots, dict):
            for key, label_key in metric_defs:
                snap = snapshots.get(key)
                if not isinstance(snap, dict):
                    continue
                line = _format_quota_snapshot_line(t(label_key), snap)
                if line:
                    extra_lines.append(line)
        else:
            monthly_quotas = payload.get("monthly_quotas")
            limited_quotas = payload.get("limited_user_quotas")
            if isinstance(monthly_quotas, dict) and isinstance(limited_quotas, dict):
                for key, label_key in (
                    ("chat", "quota.copilot_metric_chat"),
                    ("completions", "quota.copilot_metric_completions"),
                ):
                    limit_raw = monthly_quotas.get(key)
                    rem_raw = limited_quotas.get(key)
                    if _is_number(limit_raw) and _is_number(rem_raw):
                        line = _format_quota_snapshot_line(
                            t(label_key),
                            {"entitlement": limit_raw, "remaining": rem_raw},
                        )
                        if line:
                            extra_lines.append(line)

        reset_date = (
            payload.get("quota_reset_date")
            or payload.get("quota_reset_date_utc")
            or payload.get("limited_user_reset_date")
        )
        if isinstance(reset_date, str) and reset_date.strip():
            extra_lines.append(t("quota.copilot_reset_date", date=reset_date.strip()))

        if not plan_type and not extra_lines:
            return QuotaInfo(is_supported=False, message=t("quota.copilot_unavailable"))
        return QuotaInfo(is_supported=True, plan_type=plan_type, extra_lines=extra_lines or None)

    async def stream_chat(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        reasoning_param: Any,
        cancel_check: Optional[Callable[[], bool]] = None,
        build_tools_callback: Optional[Callable[[], list]] = None,
    ) -> AsyncGenerator[Any, None]:
        if not self._uses_responses_api() or self._responses_engine is None:
            async for event in super().stream_chat(
                input_items,
                instructions,
                tools,
                reasoning_param,
                cancel_check=cancel_check,
                build_tools_callback=build_tools_callback,
            ):
                yield event
            return

        async for event in self._responses_engine.stream_chat(
            input_items,
            instructions,
            tools,
            reasoning_param,
            cancel_check=cancel_check,
            build_tools_callback=build_tools_callback,
        ):
            yield event
