"""GitHub Copilot Chat / Responses API routing adapter."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Callable, Optional

from pocket_agent.engines.base import EventStreamProgress, QuotaInfo
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.system.constants import (
    GITHUB_COPILOT_AUTO_MAX_FALLBACKS,
    GITHUB_COPILOT_AUTO_MODEL,
    PROVIDER_GITHUB_COPILOT,
)
from pocket_agent.system.github_copilot_auth import (
    fetch_copilot_user_quota,
    format_copilot_http_error,
    get_copilot_api_credentials,
)
from pocket_agent.system.github_copilot_catalog import (
    cache_copilot_model_endpoints,
    fetch_copilot_model_catalog,
    get_cached_copilot_auto_candidates,
    get_cached_copilot_default_model,
    get_cached_copilot_model_context_window,
    get_cached_copilot_model_endpoints,
    is_copilot_auto_model_unsupported,
    mark_copilot_auto_model_unsupported,
    select_copilot_chat_models,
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


def _is_snapshot_exhausted(snapshot: dict[str, Any]) -> bool:
    if snapshot.get("unlimited") is True:
        return False
    entitlement = snapshot.get("entitlement")
    remaining = snapshot.get("remaining")
    if not _is_number(remaining):
        remaining = snapshot.get("quota_remaining")
    return _is_number(entitlement) and float(entitlement) > 0 and _is_number(remaining) and float(remaining) <= 0


@dataclass(frozen=True)
class _CopilotQuotaSummary:
    """GitHub Copilot 配額解析結果（區分額度明細與重置日期以利 Markdown 排版）。"""

    quota_info: QuotaInfo
    chat_exhausted: bool
    metric_lines: tuple[str, ...] = ()
    reset_line: str | None = None


def _parse_copilot_quota_payload(payload: dict[str, Any]) -> _CopilotQuotaSummary:
    """解析 GitHub Copilot 配額回應並保留結構化的指標與重置日期欄位。"""
    plan_type = _format_copilot_plan(payload.get("copilot_plan"))
    metric_lines: list[str] = []
    chat_exhausted = False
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
            if key == "chat" and _is_snapshot_exhausted(snap):
                chat_exhausted = True
            line = _format_quota_snapshot_line(t(label_key), snap)
            if line:
                metric_lines.append(line)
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
                    snap = {"entitlement": limit_raw, "remaining": rem_raw}
                    if key == "chat" and _is_snapshot_exhausted(snap):
                        chat_exhausted = True
                    line = _format_quota_snapshot_line(t(label_key), snap)
                    if line:
                        metric_lines.append(line)

    reset_date = (
        payload.get("quota_reset_date") or payload.get("quota_reset_date_utc") or payload.get("limited_user_reset_date")
    )
    reset_line = (
        t("quota.copilot_reset_date", date=reset_date.strip())
        if isinstance(reset_date, str) and reset_date.strip()
        else None
    )
    extra_lines = [*metric_lines, *([reset_line] if reset_line else [])]

    if not plan_type and not extra_lines:
        return _CopilotQuotaSummary(
            quota_info=QuotaInfo(is_supported=False, message=t("quota.copilot_unavailable")),
            chat_exhausted=False,
        )
    return _CopilotQuotaSummary(
        quota_info=QuotaInfo(is_supported=True, plan_type=plan_type, extra_lines=extra_lines or None),
        chat_exhausted=chat_exhausted,
        metric_lines=tuple(metric_lines),
        reset_line=reset_line,
    )


_MODEL_NOT_SUPPORTED_MARKERS: tuple[str, ...] = (
    "model_not_supported",
    "requested model is not supported",
    "model is not supported",
    "not supported for this endpoint",
)
_QUOTA_ERROR_MARKERS: tuple[str, ...] = (
    "exceeded your monthly quota",
    "quota exceeded",
    "insufficient_quota",
    "rate_limit_exceeded",
    "usage limit",
    "monthly quota",
    "no quota",
)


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
        self._is_auto_model = str(model or "").strip().lower() == GITHUB_COPILOT_AUTO_MODEL
        self._resolved_model: str | None = None
        if self._is_auto_model:
            cached_default = (
                get_cached_copilot_default_model(base_url=base_url, api_key=api_key) if base_url or api_key else None
            )
            if cached_default:
                self._apply_model_route(cached_default, base_url=base_url, api_key=api_key)
            else:
                self._use_responses_api = False
                self.supports_reasoning_effort = False
                self._responses_engine: OpenAIResponsesEngine | None = None
        else:
            self._apply_model_route(self.model, base_url=base_url, api_key=api_key)

    def _apply_model_route(self, resolved_model: str, *, base_url: str, api_key: str) -> None:
        """將已解析的實際模型 ID 套用至端點路由與 Responses 協作者。"""
        self.model = resolved_model
        self._resolved_model = resolved_model
        self._use_responses_api = should_use_responses_api(resolved_model, base_url=base_url, api_key=api_key)
        self.supports_reasoning_effort = self._use_responses_api
        self._responses_engine = (
            OpenAIResponsesEngine(self.client, resolved_model, provider=PROVIDER_GITHUB_COPILOT)
            if self._use_responses_api
            else None
        )
        if self._responses_engine is not None:
            self._responses_engine.supports_prompt_cache_key = False
            self._responses_engine.supports_codex_websocket = False

    async def _ensure_resolved_model(self) -> str:
        """當 model='auto' 且尚無快取時，延遲向模型目錄解析帳戶預設模型。"""
        if not self._is_auto_model or self._resolved_model:
            return self.model
        base_url = str(getattr(self.client, "base_url", "") or "")
        api_key = str(getattr(self.client, "api_key", "") or "")
        try:
            items = await asyncio.to_thread(fetch_copilot_model_catalog)
        except Exception as exc:
            log.debug("GitHub Copilot auto model resolution failed (%s)", format_copilot_http_error(exc))
            raise RuntimeError(t("auth.github_copilot_auto_model_unavailable")) from exc
        selected = select_copilot_chat_models(items)
        if not selected:
            raise RuntimeError(t("auth.github_copilot_auto_model_unavailable"))
        try:
            cred_key, cred_base = await asyncio.to_thread(get_copilot_api_credentials)
        except Exception:
            cred_key, cred_base = api_key, base_url
        effective_base = cred_base or base_url
        effective_key = cred_key or api_key
        if effective_base or effective_key:
            cache_copilot_model_endpoints(items, base_url=effective_base, api_key=effective_key)
        candidates = (
            [
                model_id
                for model_id in selected
                if not is_copilot_auto_model_unsupported(
                    model_id,
                    base_url=effective_base,
                    api_key=effective_key,
                )
            ]
            if (effective_base or effective_key)
            else selected
        )
        if not candidates:
            raise RuntimeError(t("auth.github_copilot_auto_model_unavailable"))
        self._apply_model_route(
            candidates[0],
            base_url=effective_base,
            api_key=effective_key,
        )
        return self.model

    def _error_text(self, exc: Exception) -> str:
        payload, err_msg = self.extract_error_payload(exc)
        parts = [str(exc), err_msg]
        if isinstance(payload, dict):
            for key in ("code", "type", "message"):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    parts.append(value)
        return " ".join(parts).lower()

    def _is_model_not_supported_error(self, exc: Exception) -> bool:
        if getattr(exc, "status_code", None) != 400:
            return False
        text = self._error_text(exc)
        return any(marker in text for marker in _MODEL_NOT_SUPPORTED_MARKERS)

    def _is_quota_error(self, exc: Exception) -> bool:
        if getattr(exc, "status_code", None) in (402, 429):
            return True
        text = self._error_text(exc)
        return any(marker in text for marker in _QUOTA_ERROR_MARKERS)

    def is_non_retryable_error(self, exc: Exception) -> bool:
        """額度耗盡、權限拒絕 (403) 或模型不支援 (400) 時立即中止，避免無意義重試。"""
        if super().is_non_retryable_error(exc):
            return True
        if getattr(exc, "status_code", None) == 403:
            return True
        return self._is_quota_error(exc) or self._is_model_not_supported_error(exc)

    def parse_api_error(self, exc: Exception) -> str | None:
        if self._is_model_not_supported_error(exc):
            return t("quota.copilot_model_not_supported", model=self.model)
        if getattr(exc, "status_code", None) == 403:
            return t("quota.copilot_access_denied")
        return super().parse_api_error(exc)

    async def format_api_error_async(self, exc: Exception) -> str:
        """為 Copilot 額度、權限與模型錯誤補充帳戶配額快照與友善提示。"""
        hint = self.parse_api_error(exc)
        sections: list[str] = [hint] if hint else []
        status_code = getattr(exc, "status_code", None)
        should_enrich = self._is_quota_error(exc) or self._is_model_not_supported_error(exc) or status_code == 403
        if should_enrich:
            try:
                payload = await asyncio.to_thread(fetch_copilot_user_quota, use_cache=True)
            except Exception as quota_exc:
                log.debug("GitHub Copilot error quota enrichment failed (%s)", format_copilot_http_error(quota_exc))
            else:
                summary = _parse_copilot_quota_payload(payload)
                if summary.quota_info.is_supported:
                    if summary.chat_exhausted or self._is_quota_error(exc):
                        plan_type = summary.quota_info.plan_type
                        plan_suffix = t("quota.plan_suffix", plan=plan_type) if plan_type else ""
                        sections.append(t("quota.usage_limit_reached", plan_suffix=plan_suffix).strip())
                    if summary.metric_lines:
                        sections.append("\n".join(f"- {line}" for line in summary.metric_lines))
                    if summary.reset_line:
                        sections.append(f"⏳ {summary.reset_line}")
        combined_hint = "\n\n".join(sections) if sections else None
        return self._build_api_error_message(exc, combined_hint)

    def _uses_responses_api(self) -> bool:
        return self._use_responses_api

    def format_reasoning_param(self, reasoning_effort: str | None) -> Any:
        if not self._uses_responses_api() or self._responses_engine is None:
            return None
        return self._responses_engine.format_reasoning_param(reasoning_effort)

    async def fetch_context_window(self) -> int | None:
        """從 Copilot 模型目錄快取（必要時重新查詢）讀取目前模型的視窗上限。"""
        if self._is_auto_model and self._resolved_model is None:
            try:
                await self._ensure_resolved_model()
            except Exception:
                return None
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

    async def get_quota(self, *, use_cache: bool = True) -> QuotaInfo:
        """查詢 GitHub Copilot 帳戶方案與每月配額快照。"""
        try:
            payload = await asyncio.to_thread(fetch_copilot_user_quota, use_cache=use_cache)
        except Exception as exc:
            log.debug("GitHub Copilot quota lookup failed (%s)", format_copilot_http_error(exc))
            return QuotaInfo(is_supported=False, message=t("quota.copilot_unavailable"))

        return _parse_copilot_quota_payload(payload).quota_info

    async def _stream_once(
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

    async def stream_chat(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        reasoning_param: Any,
        cancel_check: Optional[Callable[[], bool]] = None,
        build_tools_callback: Optional[Callable[[], list]] = None,
    ) -> AsyncGenerator[Any, None]:
        if self._is_auto_model and self._resolved_model is None:
            await self._ensure_resolved_model()

        tried_models: set[str] = {self.model.strip().lower()}
        fallbacks_used = 0
        while True:
            emitted_output = False
            try:
                async for event in self._stream_once(
                    input_items,
                    instructions,
                    tools,
                    reasoning_param,
                    cancel_check=cancel_check,
                    build_tools_callback=build_tools_callback,
                ):
                    if not isinstance(event, EventStreamProgress):
                        emitted_output = True
                    yield event
                return
            except Exception as exc:
                if (
                    not self._is_auto_model
                    or emitted_output
                    or not self._is_model_not_supported_error(exc)
                    or fallbacks_used >= GITHUB_COPILOT_AUTO_MAX_FALLBACKS
                ):
                    raise

                base_url = str(getattr(self.client, "base_url", "") or "")
                api_key = str(getattr(self.client, "api_key", "") or "")
                if base_url or api_key:
                    mark_copilot_auto_model_unsupported(self.model, base_url=base_url, api_key=api_key)
                candidates = (
                    get_cached_copilot_auto_candidates(base_url=base_url, api_key=api_key)
                    if (base_url or api_key)
                    else []
                )
                next_model = next((m for m in candidates if m.strip().lower() not in tried_models), None)
                if not next_model:
                    raise
                log.debug(
                    "GitHub Copilot auto model %s unsupported; falling back to %s",
                    self.model,
                    next_model,
                )
                tried_models.add(next_model.strip().lower())
                fallbacks_used += 1
                self._apply_model_route(next_model, base_url=base_url, api_key=api_key)
