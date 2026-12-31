import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Callable, Optional
from urllib.parse import urlparse

from openai import NOT_GIVEN

from pocket_agent.engines.base import (
    BaseEngine,
    EventImageGenerationDone,
    EventIncomplete,
    EventStreamProgress,
    EventText,
    EventThinking,
    EventToolCallDelta,
    EventToolCallDone,
    EventToolCallStart,
    EventUsage,
    QuotaInfo,
    usage_field,
)
from pocket_agent.engines.codex_ws import (
    CodexWebSocketAPIError,
    CodexWebSocketHandshakeError,
    build_codex_ws_url,
    open_codex_ws_stream,
)
from pocket_agent.system.config import is_codex_websocket_enabled
from pocket_agent.system.constants import (
    CODEX_WEBSOCKET_BETA_HEADER,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_API,
)
from pocket_agent.system.paths import get_active_session_id
from pocket_agent.tools.image import disable_model_param

log = logging.getLogger("pocket-agent")

_PLAN_DISPLAY_NAMES: dict[str, str] = {
    "free": "Free",
    "plus": "Plus",
    "pro": "Pro",
    "prolite": "Pro Lite",
    "pro_lite": "Pro Lite",
    "business": "Business",
    "team": "Team",
    "enterprise": "Enterprise",
    "edu": "Edu",
}


def _url_matches_domain(url_str: str, domain: str) -> bool:
    """解析 URL 的 hostname 並嚴格比對網域或其子網域，防範不完整 URL 子字串比對漏洞。"""
    host = (urlparse(url_str.strip()).hostname or "").lower()
    return host == domain or host.endswith(f".{domain}")


def format_plan_name(raw_plan: str | None) -> str | None:
    """將後端或 JWT 回傳的 plan_type 正規化為易讀的顯示名稱（例如 'business' -> 'Business'）。"""
    if raw_plan is None:
        return None
    text = str(raw_plan).strip()
    if not text:
        return None
    mapped = _PLAN_DISPLAY_NAMES.get(text.lower())
    if mapped:
        return mapped
    if text.islower():
        return text.replace("_", " ").title()
    return text


@dataclass
class OpenAIRateLimitDetails:
    """封裝從 OpenAI / Codex 錯誤回應、Header、JWT 或 Usage API 解析出的限流與額度資訊。"""

    is_usage_limit: bool = False
    plan_type: str | None = None
    resets_at: float | None = None
    resets_in_seconds: float | None = None
    window_lines: tuple[str, ...] = ()


class OpenAIErrorQuotaStrategy(ABC):
    """
    OpenAI / Codex 錯誤解析與額度查詢之抽象策略 (Strategy Pattern)。
    封裝不同認證與後端模式（Codex OAuth vs OpenAI API Key）的差異。
    """

    def __init__(self, client: Any, model: str):
        self.client = client
        self.model = model

    @staticmethod
    def _extract_headers(exc: Exception, error_dict: dict[str, Any] | None = None) -> dict[str, str]:
        header_map: dict[str, str] = {}
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if headers and hasattr(headers, "items"):
            for k, v in headers.items():
                header_map[str(k).lower()] = str(v)

        if isinstance(error_dict, dict):
            meta_headers = error_dict.get("headers")
            if not isinstance(meta_headers, dict) and isinstance(error_dict.get("metadata"), dict):
                meta_headers = error_dict["metadata"].get("headers")
            if isinstance(meta_headers, dict):
                for k, v in meta_headers.items():
                    header_map.setdefault(str(k).lower(), str(v))
        return header_map

    @staticmethod
    def _parse_timestamp_or_duration(raw: object) -> tuple[float | None, float | None]:
        """將原始值解析為 (resets_at, resets_in_seconds)。"""
        if raw is None or isinstance(raw, bool):
            return None, None
        try:
            val = float(raw)
            if val > 1_000_000_000_000:
                return val / 1000.0, None
            if val > 1_000_000_000:
                return val, None
            if val >= 0:
                return None, val
        except ValueError, TypeError:
            pass

        dur = BaseEngine.parse_duration_seconds(raw)
        if dur is not None:
            return None, dur
        return None, None

    @classmethod
    def _extract_window_reset(cls, window: object) -> tuple[float | None, float | None]:
        if not isinstance(window, dict):
            return None, None
        resets_at: float | None = None
        resets_in_seconds: float | None = None

        raw_at = window.get("resets_at") if window.get("resets_at") is not None else window.get("reset_at")
        if raw_at is not None:
            at_val, in_val = cls._parse_timestamp_or_duration(raw_at)
            resets_at = at_val
            if resets_in_seconds is None:
                resets_in_seconds = in_val

        raw_in = (
            window.get("resets_in_seconds")
            if window.get("resets_in_seconds") is not None
            else window.get("reset_after_seconds")
        )
        if raw_in is not None:
            _, in_val = cls._parse_timestamp_or_duration(raw_in)
            if in_val is not None:
                resets_in_seconds = in_val

        return resets_at, resets_in_seconds

    def _parse_common_details(self, exc: Exception) -> OpenAIRateLimitDetails:
        err_text = str(exc)
        error_dict, clean_msg = BaseEngine.extract_error_payload(exc)
        header_map = self._extract_headers(exc, error_dict)

        resets_at: float | None = None
        resets_in_seconds: float | None = None
        plan_raw: str | None = (
            header_map.get("x-codex-plan-type") or header_map.get("x-codex-plan") or header_map.get("openai-plan")
        )

        # 1. 檢查 HTTP Response Headers
        retry_after_ms = header_map.get("retry-after-ms")
        if retry_after_ms:
            try:
                resets_in_seconds = float(retry_after_ms) / 1000.0
            except ValueError:
                pass

        retry_after = header_map.get("retry-after")
        if retry_after and resets_in_seconds is None:
            _, in_sec = self._parse_timestamp_or_duration(retry_after)
            if in_sec is not None:
                resets_in_seconds = in_sec

        # 檢查 Codex primary / secondary window headers
        sec_used_raw = header_map.get("x-codex-secondary-used-percent")
        sec_exhausted = False
        if sec_used_raw:
            try:
                sec_exhausted = float(sec_used_raw) >= 100.0
            except ValueError:
                pass

        if sec_exhausted:
            win_reset_raw = (
                header_map.get("x-codex-secondary-reset-at")
                or header_map.get("x-codex-secondary-resets-at")
                or header_map.get("x-codex-secondary-reset-after-seconds")
            )
        else:
            win_reset_raw = (
                header_map.get("x-codex-primary-reset-at")
                or header_map.get("x-codex-primary-resets-at")
                or header_map.get("x-codex-primary-reset-after-seconds")
                or header_map.get("x-codex-secondary-reset-at")
                or header_map.get("x-codex-secondary-resets-at")
                or header_map.get("x-codex-secondary-reset-after-seconds")
            )

        reset_ts_raw = (
            header_map.get("x-ratelimit-reset")
            or header_map.get("x-codex-resets-at")
            or header_map.get("x-codex-reset-at")
            or win_reset_raw
            or header_map.get("x-ratelimit-reset-requests")
            or header_map.get("x-ratelimit-reset-tokens")
        )
        if reset_ts_raw:
            at_val, in_val = self._parse_timestamp_or_duration(reset_ts_raw)
            if at_val is not None:
                resets_at = at_val
            if in_val is not None and resets_in_seconds is None:
                resets_in_seconds = in_val

        # 2. 檢查結構化 Error Payload（相容 OpenAI SDK v3 已解包之 exc.body）
        is_usage_limit = False
        if isinstance(error_dict, dict):
            err_type = str(error_dict.get("type", "")).lower()
            err_code = str(error_dict.get("code", "")).lower()
            msg_lower = str(error_dict.get("message", clean_msg)).lower()

            if (
                "usage_limit" in err_type
                or "usage_limit" in err_code
                or "insufficient_quota" in err_type
                or "insufficient_quota" in err_code
                or "usage limit" in msg_lower
                or error_dict.get("limit_reached") is True
            ):
                is_usage_limit = True

            body_plan = error_dict.get("plan_type") or error_dict.get("plan")
            if body_plan:
                plan_raw = str(body_plan)

            at_val, in_val = self._extract_window_reset(error_dict)
            if resets_at is None and at_val is not None:
                resets_at = at_val
            if resets_in_seconds is None and in_val is not None:
                resets_in_seconds = in_val

            # 若 payload 內含 rate_limit (如 primary_window / secondary_window)
            rate_limit = error_dict.get("rate_limit")
            if isinstance(rate_limit, dict):
                if rate_limit.get("limit_reached") is True or rate_limit.get("allowed") is False:
                    is_usage_limit = True
                pri_win = rate_limit.get("primary_window")
                sec_win = rate_limit.get("secondary_window")
                target_win = (
                    sec_win
                    if isinstance(sec_win, dict) and float(sec_win.get("used_percent") or 0) >= 100.0
                    else (pri_win or sec_win)
                )
                w_at, w_in = self._extract_window_reset(target_win)
                if resets_at is None and w_at is not None:
                    resets_at = w_at
                if resets_in_seconds is None and w_in is not None:
                    resets_in_seconds = w_in
                window_lines = tuple(self._format_codex_window_lines(rate_limit))
            else:
                window_lines = ()
        else:
            window_lines = ()

        if not is_usage_limit and "usage limit has been reached" in err_text.lower():
            is_usage_limit = True

        return OpenAIRateLimitDetails(
            is_usage_limit=is_usage_limit,
            plan_type=format_plan_name(plan_raw),
            resets_at=resets_at,
            resets_in_seconds=resets_in_seconds,
            window_lines=window_lines,
        )

    @classmethod
    def _format_codex_window_lines(cls, rate_limit: Any) -> list[str]:
        """將 Codex rate_limit 視窗資料格式化為與 /quota 一致的明細清單。"""
        if not isinstance(rate_limit, dict):
            return []
        from pocket_agent.system.i18n import t

        extra_lines: list[str] = []
        window_defs = (
            ("primary_window", t("quota.codex_5h_window")),
            ("secondary_window", t("quota.codex_7d_window")),
        )
        prefix = t("quota.reset_hint_prefix")
        unknown_label = t("quota.unknown")
        for key, label in window_defs:
            win = rate_limit.get(key)
            if not isinstance(win, dict):
                continue
            used_pct = win.get("used_percent")
            w_at, w_in = cls._extract_window_reset(win)
            reset_hint = BaseEngine.format_reset_time_hint(resets_at=w_at, resets_in_seconds=w_in)
            clean_reset = reset_hint.replace(prefix, "") if reset_hint else unknown_label
            if used_pct is not None:
                extra_lines.append(t("quota.codex_window_line", label=label, used=used_pct, reset=clean_reset))
        return extra_lines

    @abstractmethod
    def parse_error_details(self, exc: Exception) -> OpenAIRateLimitDetails:
        """同步解析例外中的額度與重置時間資訊。"""

    async def enrich_error_details_async(self, details: OpenAIRateLimitDetails) -> OpenAIRateLimitDetails:
        """非同步補齊缺少的額度與重置時間資訊（預設不進行額外查詢）。"""
        return details

    def format_error_hint(self, details: OpenAIRateLimitDetails) -> str | None:
        from pocket_agent.system.i18n import t

        hint = BaseEngine.format_reset_time_hint(
            resets_at=details.resets_at,
            resets_in_seconds=details.resets_in_seconds,
        )
        lines: list[str] = []
        if details.is_usage_limit:
            plan_suffix = t("quota.plan_suffix", plan=details.plan_type) if details.plan_type else ""
            lines.append(t("quota.usage_limit_reached", plan_suffix=plan_suffix).strip())
        if details.window_lines:
            lines.append("\n".join(f"- {line}" for line in details.window_lines))
        if hint:
            lines.append(hint.strip())

        if lines:
            return "\n\n".join(lines)
        return None

    async def fetch_quota(self) -> QuotaInfo:
        from pocket_agent.system.i18n import t

        return QuotaInfo(is_supported=False, message=t("quota.unsupported"))


def _build_codex_headers(api_key: str) -> dict[str, str]:
    """組裝 Codex OAuth API 請求標頭。"""
    from pocket_agent.system.auth import _extract_account_id

    headers = {
        "Authorization": f"Bearer {api_key}",
        "originator": "pocket-agent",
    }
    account_id = _extract_account_id(api_key)
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


async def _codex_http_get(
    client: Any,
    url: str,
    api_key: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> Any:
    """複用既有 httpx.AsyncClient（或建立暫時連線）對 Codex 端點發送 GET 請求。"""
    import httpx

    from pocket_agent.system.auth import _SSL_VERIFY

    headers = _build_codex_headers(api_key)
    req_kwargs: dict[str, Any] = {"headers": headers}
    if params is not None:
        req_kwargs["params"] = params

    existing = getattr(client, "_client", None)
    if isinstance(httpx.AsyncClient, type) and isinstance(existing, httpx.AsyncClient) and not existing.is_closed:
        return await existing.get(url, timeout=timeout, **req_kwargs)
    async with httpx.AsyncClient(timeout=timeout, verify=_SSL_VERIFY) as http_client:
        return await http_client.get(url, **req_kwargs)


class CodexOAuthQuotaStrategy(OpenAIErrorQuotaStrategy):
    """
    針對 OpenAI Codex OAuth (ChatGPT Plus / Pro / Business / Team) 的錯誤解析與額度策略。
    支援從 Error Body、x-codex-* Headers、OAuth JWT Token 與 /backend-api/wham/usage 取得方案與重置時間。
    """

    # 短期快取避免頻繁打 /wham/usage 觸發 429
    _usage_cache: tuple[dict[str, Any], float] | None = None

    def _extract_jwt_plan_type(self) -> str | None:
        from pocket_agent.system.auth import _decode_jwt_payload, get_user_info

        api_key = getattr(self.client, "api_key", None)
        if isinstance(api_key, str) and api_key.count(".") >= 2:
            payload = _decode_jwt_payload(api_key)
            auth_claim = payload.get("https://api.openai.com/auth", {})
            if isinstance(auth_claim, dict):
                plan = auth_claim.get("chatgpt_plan_type")
                if plan:
                    return format_plan_name(str(plan))

        base_url = str(getattr(self.client, "base_url", ""))
        if _url_matches_domain(base_url, "chatgpt.com"):
            try:
                info = get_user_info(PROVIDER_OPENAI)
                plan = info.get("plan") if isinstance(info, dict) else None
                if plan:
                    return format_plan_name(str(plan))
            except Exception:
                pass
        return None

    def _resolve_wham_usage_url(self) -> str:
        base_url = str(getattr(self.client, "base_url", "")).rstrip("/")
        if "/backend-api" in base_url:
            prefix = base_url.split("/backend-api")[0]
            return f"{prefix}/backend-api/wham/usage"
        return "https://chatgpt.com/backend-api/wham/usage"

    async def _fetch_wham_usage_data(self, *, use_cache: bool = True) -> dict[str, Any] | None:
        if use_cache and self.__class__._usage_cache is not None:
            cached_data, expire_ts = self.__class__._usage_cache
            if time.time() < expire_ts:
                return cached_data

        api_key = getattr(self.client, "api_key", None)
        if not isinstance(api_key, str) or not api_key.strip():
            return None

        url = self._resolve_wham_usage_url()
        try:
            resp = await _codex_http_get(self.client, url, api_key, timeout=5.0)
            if resp.status_code != 200:
                return None
            data = resp.json()
            if isinstance(data, dict):
                self.__class__._usage_cache = (data, time.time() + 60.0)
                return data
        except Exception as e:
            log.debug("查詢 Codex /wham/usage 失敗: %s", e)
        return None

    def parse_error_details(self, exc: Exception) -> OpenAIRateLimitDetails:
        details = self._parse_common_details(exc)
        if details.is_usage_limit and not details.plan_type:
            details.plan_type = self._extract_jwt_plan_type()
        return details

    async def enrich_error_details_async(self, details: OpenAIRateLimitDetails) -> OpenAIRateLimitDetails:
        if not details.is_usage_limit:
            return details
        has_reset = details.resets_at is not None or details.resets_in_seconds is not None
        if details.plan_type and has_reset and details.window_lines:
            return details

        data = await self._fetch_wham_usage_data(use_cache=False)
        if not isinstance(data, dict):
            return details

        if not details.plan_type and data.get("plan_type"):
            details.plan_type = format_plan_name(str(data["plan_type"]))

        rate_limit = data.get("rate_limit")
        if isinstance(rate_limit, dict):
            if not details.window_lines:
                details.window_lines = tuple(self._format_codex_window_lines(rate_limit))
            if details.resets_at is None and details.resets_in_seconds is None:
                pri_win = rate_limit.get("primary_window")
                sec_win = rate_limit.get("secondary_window")
                target_win = (
                    sec_win
                    if isinstance(sec_win, dict) and float(sec_win.get("used_percent") or 0) >= 100.0
                    else (pri_win or sec_win)
                )
                w_at, w_in = self._extract_window_reset(target_win)
                details.resets_at = w_at
                details.resets_in_seconds = w_in

        return details

    async def fetch_quota(self) -> QuotaInfo:
        data = await self._fetch_wham_usage_data(use_cache=True)
        plan_display = self._extract_jwt_plan_type()
        if isinstance(data, dict) and data.get("plan_type"):
            plan_display = format_plan_name(str(data["plan_type"])) or plan_display

        from pocket_agent.system.i18n import t

        if not isinstance(data, dict):
            if plan_display:
                return QuotaInfo(
                    is_supported=True,
                    plan_type=plan_display,
                    extra_lines=[t("quota.codex_wham_unavailable")],
                )
            return QuotaInfo(is_supported=False, message=t("quota.codex_oauth_unavailable"))

        extra_lines = self._format_codex_window_lines(data.get("rate_limit"))

        return QuotaInfo(
            is_supported=True,
            plan_type=plan_display,
            extra_lines=extra_lines or None,
        )


class OpenAIApiQuotaStrategy(OpenAIErrorQuotaStrategy):
    """針對標準 OpenAI API (API Key 模式) 的錯誤解析與額度策略。"""

    def parse_error_details(self, exc: Exception) -> OpenAIRateLimitDetails:
        return self._parse_common_details(exc)

    async def fetch_quota(self) -> QuotaInfo:
        from pocket_agent.system.i18n import t

        return QuotaInfo(
            is_supported=False,
            message=t("quota.openai_api_usage_hint"),
        )


class OpenAIResponsesEngine(BaseEngine):
    supports_image_generation = True
    supports_reasoning_effort = True
    supports_prompt_cache_key = True
    supports_codex_websocket = True
    _PROGRESS_EVENT_TYPES: frozenset[str] = frozenset(
        {
            "codex.rate_limits",
            "codex.response.metadata",
            "response.metadata",
            "responsesapi.websocket_timing",
            "response.created",
            "response.in_progress",
            "response.reasoning_summary_part.added",
            "response.reasoning_summary_part.done",
            "response.reasoning_summary_text.done",
            "response.reasoning_text.done",
            "response.content_part.added",
        }
    )

    def __init__(self, client: Any, model: str, provider: str | None = None):
        super().__init__(client=client, model=model, provider=provider)
        self._quota_strategy: OpenAIErrorQuotaStrategy | None = None
        self._ws_fallback_to_http: bool = False

    async def fetch_context_window(self) -> int | None:
        """針對 Codex OAuth 後端非同步查詢 `/models` 取得模型視窗並寫入快取。"""
        base_url = str(getattr(self.client, "base_url", "")).rstrip("/")
        api_key = getattr(self.client, "api_key", None)
        if _url_matches_domain(base_url, "chatgpt.com") and isinstance(api_key, str) and api_key.strip():
            try:
                resp = await _codex_http_get(
                    self.client,
                    f"{base_url}/models",
                    api_key,
                    params={"client_version": "99.0.0"},
                    timeout=5.0,
                )

                if resp.status_code == 200:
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
                log.debug("查詢 Codex context_window 失敗: %s", e)
        return None

    @property
    def quota_strategy(self) -> OpenAIErrorQuotaStrategy:
        """依當前 provider 或 client 特徵動態選擇對應之 Strategy。"""
        if self._quota_strategy is None:
            provider = getattr(self, "provider_name", "") or ""
            base_url = str(getattr(self.client, "base_url", ""))
            api_key = getattr(self.client, "api_key", None)
            is_jwt = isinstance(api_key, str) and api_key.count(".") >= 2

            if provider == PROVIDER_OPENAI_API or (_url_matches_domain(base_url, "api.openai.com") and not is_jwt):
                self._quota_strategy = OpenAIApiQuotaStrategy(self.client, self.model)
            else:
                self._quota_strategy = CodexOAuthQuotaStrategy(self.client, self.model)
        return self._quota_strategy

    @staticmethod
    def _has_image_tool_with_model(tools: list) -> bool:
        if not isinstance(tools, list) or not tools:
            return False
        return any(isinstance(t, dict) and t.get("type") == "image_generation" and "model" in t for t in tools)

    @classmethod
    def _is_recoverable_image_tool_model_error(cls, exc: Exception, tools: list) -> bool:
        """僅在當輪含 image_generation.model 且 API 回報該參數不支援時回傳 True。"""
        if not cls._has_image_tool_with_model(tools):
            return False

        status_code = getattr(exc, "status_code", None)
        if status_code is not None and status_code != 400:
            return False

        body = getattr(exc, "body", None)
        err_obj = body.get("error", body) if isinstance(body, dict) else None
        if not isinstance(err_obj, dict):
            err_obj = {}

        code = str(getattr(exc, "code", None) or err_obj.get("code") or "").strip().lower()
        param = str(getattr(exc, "param", None) or err_obj.get("param") or "").strip().lower()
        msg = str(err_obj.get("message") or exc or "").strip().lower()

        if code == "model_not_found" or "does not exist" in msg:
            return False

        if "tools" in param and "model" in param:
            return True

        allowed_codes = {"", "unknown_parameter", "unsupported_parameter", "invalid_request_error"}
        if code in allowed_codes and "model" in msg and ("image_generation" in msg or "tools" in msg):
            return True

        return False

    @staticmethod
    def _strip_image_tool_model_param(tools: list) -> list:
        """回傳移除 image_generation 中 model 欄位後的淺拷貝清單，不改動原清單。"""
        cleaned: list = []
        for tool in tools:
            if isinstance(tool, dict) and tool.get("type") == "image_generation" and "model" in tool:
                cleaned.append({k: v for k, v in tool.items() if k != "model"})
            elif isinstance(tool, dict):
                cleaned.append(dict(tool))
            else:
                cleaned.append(tool)
        return cleaned

    def format_reasoning_param(self, reasoning_effort: str | None) -> Any:
        """將統一的推理強度轉換為 OpenAI Responses API 參數。

        auto 與 none 皆不送出 reasoning 參數（回傳 NOT_GIVEN）：
        - auto 讓模型／後端依預設決定；
        - none 避免對不支援 reasoning 參數的模型（如 gpt-4o）觸發 HTTP 400。
        """
        effort = (reasoning_effort or "auto").strip().lower()
        if effort in ("auto", "none", ""):
            return NOT_GIVEN
        return {"effort": effort, "summary": "auto"}

    def _build_request_kwargs(self, input_items: list, instructions: str, tools: list, reasoning: Any) -> dict:
        """組裝 responses.create 參數（子類別覆寫此處以符合不同後端契約）。"""
        return {
            "model": self.model,
            "input": input_items,
            "instructions": instructions,
            "tools": tools,
            "store": False,
            "stream": True,
            "reasoning": reasoning,
        }

    def _resolve_prompt_cache_key(self) -> str | None:
        if not self.supports_prompt_cache_key:
            return None
        sid = get_active_session_id()
        if isinstance(sid, str) and sid.strip():
            return sid.strip()[:64]
        return None

    def _build_stream_extra_headers(self) -> dict[str, str]:
        headers = {"Accept": "text/event-stream"}
        base_url = str(getattr(self.client, "base_url", "") or "")
        if _url_matches_domain(base_url, "chatgpt.com"):
            sid = get_active_session_id()
            if isinstance(sid, str) and sid.strip():
                headers["session_id"] = sid.strip()[:64]
        return headers

    def _prepare_stream_kwargs(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        reasoning: Any,
        req_timeout: Any | None,
    ) -> dict:
        kwargs = self._build_request_kwargs(input_items, instructions, tools, reasoning)
        cache_key = self._resolve_prompt_cache_key()
        if cache_key:
            kwargs["prompt_cache_key"] = cache_key
        kwargs["extra_headers"] = self._build_stream_extra_headers()
        if req_timeout is not None:
            kwargs["timeout"] = req_timeout
        return kwargs

    def _is_ws_fallback_active(self) -> bool:
        """檢查目前引擎或共用 client 是否已因握手失敗降級為 HTTP SSE。"""
        return self._ws_fallback_to_http is True or getattr(self.client, "_codex_ws_fallback_to_http", False) is True

    def _mark_ws_fallback_to_http(self) -> None:
        """標記本引擎與共用 client 已降級為 HTTP SSE，避免 Auto-Route 交棒後重複嘗試握手。"""
        self._ws_fallback_to_http = True
        if self.client is not None:
            try:
                setattr(self.client, "_codex_ws_fallback_to_http", True)
            except AttributeError, TypeError:
                pass

    def _should_use_codex_websocket(self) -> bool:
        """僅對啟用開關的真實 OpenAI SDK Codex OAuth (chatgpt.com) 連線啟用 WebSocket 傳輸。"""
        if not self.supports_codex_websocket or self._is_ws_fallback_active():
            return False
        if not is_codex_websocket_enabled():
            return False
        client_mod = type(self.client).__module__ if self.client is not None else ""
        if client_mod != "openai" and not client_mod.startswith("openai."):
            return False
        base_url = str(getattr(self.client, "base_url", "") or "")
        if not _url_matches_domain(base_url, "chatgpt.com"):
            return False
        api_key = getattr(self.client, "api_key", None)
        return isinstance(api_key, str) and bool(api_key.strip())

    def _build_ws_headers(self) -> dict[str, str]:
        """組裝 Codex WebSocket 握手標頭（保留帳號識別標頭並切換 responses_websockets beta）。"""
        headers: dict[str, str] = {}
        default_headers = getattr(self.client, "default_headers", None)
        if default_headers and hasattr(default_headers, "items"):
            for k, v in default_headers.items():
                key = str(k)
                if key.lower() in ("authorization", "accept", "openai-beta"):
                    continue
                if isinstance(v, str) and v.strip():
                    headers[key] = v
        if not any(k.lower() == "originator" for k in headers):
            headers["originator"] = "pocket-agent"
        api_key = str(getattr(self.client, "api_key", "") or "").strip()
        headers["Authorization"] = f"Bearer {api_key}"
        headers["OpenAI-Beta"] = CODEX_WEBSOCKET_BETA_HEADER
        sid = get_active_session_id()
        if isinstance(sid, str) and sid.strip():
            headers["session_id"] = sid.strip()[:64]
        return headers

    @staticmethod
    def _build_ws_payload(request_kwargs: dict[str, Any]) -> dict[str, Any]:
        """將 responses.create 參數轉為 WebSocket `response.create` JSON 荷載。"""
        payload: dict[str, Any] = {"type": "response.create"}
        for k, v in request_kwargs.items():
            if k in ("stream", "extra_headers", "timeout"):
                continue
            if v is None or type(v).__name__ in ("NotGiven", "Omit"):
                continue
            payload[k] = v
        return payload

    @staticmethod
    def _build_stream_failure_error(etype: str, event: Any) -> CodexWebSocketAPIError:
        """將串流失敗／錯誤事件轉為保留結構化欄位的 CodexWebSocketAPIError。"""
        raw_payload = getattr(event, "raw_payload", None)
        raw_dict = raw_payload if isinstance(raw_payload, dict) else None
        err_obj = getattr(event, "error", None) or getattr(event, "response", None)
        err_dict: dict[str, Any] = {}
        nested_in_response = False
        if isinstance(raw_dict, dict):
            nested = raw_dict.get("error")
            if isinstance(nested, dict):
                err_dict = nested
            elif isinstance(raw_dict.get("response"), dict) and isinstance(raw_dict["response"].get("error"), dict):
                err_dict = raw_dict["response"]["error"]
                nested_in_response = True
            else:
                err_dict = raw_dict

        raw_status = (
            (raw_dict or {}).get("status")
            or (raw_dict or {}).get("status_code")
            or err_dict.get("status_code")
            or err_dict.get("status")
            or getattr(err_obj, "status_code", None)
            or getattr(err_obj, "status", None)
        )
        status_code: int | None = None
        if isinstance(raw_status, int) and not isinstance(raw_status, bool):
            status_code = raw_status
        elif isinstance(raw_status, str) and raw_status.strip().isdigit():
            status_code = int(raw_status.strip())

        err_type = str(err_dict.get("type") or getattr(err_obj, "type", None) or "").strip()
        code = str(err_dict.get("code") or getattr(err_obj, "code", None) or "").strip() or None
        param = str(err_dict.get("param") or getattr(err_obj, "param", None) or "").strip() or None
        err_msg = str(err_dict.get("message") or getattr(err_obj, "message", None) or err_obj or etype)

        if status_code is None:
            type_low = err_type.lower()
            code_low = (code or "").lower()
            msg_low = err_msg.lower()
            if (
                any(k in type_low or k in code_low for k in ("usage_limit", "rate_limit", "insufficient_quota"))
                or "too_many_requests" in type_low
                or "too_many_requests" in code_low
                or "usage limit" in msg_low
                or "rate limit" in msg_low
                or err_dict.get("limit_reached") is True
            ):
                status_code = 429
            elif (
                "context_length_exceeded" in code_low
                or "context_length_exceeded" in type_low
                or any(k in msg_low for k in ("context length", "maximum context", "too large"))
                or type_low == "invalid_request_error"
                or code_low
                in (
                    "unknown_parameter",
                    "unsupported_parameter",
                    "invalid_value",
                    "unsupported_value",
                    "model_not_found",
                )
            ):
                status_code = 400
            elif type_low == "server_error" or code_low == "server_error":
                status_code = 500

        if nested_in_response:
            body: dict[str, Any] | None = {"error": err_dict}
        elif raw_dict is not None:
            body = raw_dict
        else:
            body = {"error": err_dict} if err_dict else None

        return CodexWebSocketAPIError(
            f"OpenAI 串流回應失敗 ({etype}): {err_msg}",
            status_code=status_code,
            code=code,
            param=param,
            body=body,
        )

    async def _open_responses_stream(
        self,
        request_kwargs: dict[str, Any],
        req_timeout: Any | None,
        effective_reasoning: Any,
    ) -> Any:
        """優先走 Codex WebSocket 串流，握手失敗時記錄警告並自動降級 HTTP SSE。"""
        if self._should_use_codex_websocket():
            base_url = str(getattr(self.client, "base_url", "") or "")
            ws_url = build_codex_ws_url(base_url)
            connect_timeout = 15.0
            cur_timeout = getattr(self.client, "timeout", None)
            raw_connect = getattr(req_timeout, "connect", None) or getattr(cur_timeout, "connect", None)
            if isinstance(raw_connect, (int, float)) and not isinstance(raw_connect, bool) and raw_connect > 0:
                connect_timeout = float(raw_connect)
            raw_read = getattr(req_timeout, "read", None)
            if isinstance(raw_read, (int, float)) and not isinstance(raw_read, bool) and raw_read > 0:
                read_timeout: float | None = float(raw_read)
            else:
                read_timeout = self.resolve_stream_idle_timeout(reasoning_param=effective_reasoning)
            try:
                return await open_codex_ws_stream(
                    ws_url=ws_url,
                    headers=self._build_ws_headers(),
                    payload=self._build_ws_payload(request_kwargs),
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                )
            except CodexWebSocketHandshakeError as ws_err:
                if ws_err.status_code in (402, 429):
                    parsed_body: dict[str, Any] | None = None
                    if ws_err.body_text:
                        try:
                            candidate = json.loads(ws_err.body_text)
                            if isinstance(candidate, dict):
                                parsed_body = candidate
                        except ValueError:
                            parsed_body = None
                    err_msg = ws_err.body_text or str(ws_err)
                    if isinstance(parsed_body, dict):
                        inner = parsed_body.get("error")
                        if isinstance(inner, dict) and inner.get("message"):
                            err_msg = str(inner["message"])
                        elif parsed_body.get("message"):
                            err_msg = str(parsed_body["message"])
                    resp_obj = SimpleNamespace(headers=ws_err.headers) if ws_err.headers else None
                    raise CodexWebSocketAPIError(
                        err_msg,
                        status_code=ws_err.status_code,
                        body=parsed_body,
                        response=resp_obj,
                    ) from ws_err
                self._mark_ws_fallback_to_http()
                log.warning("Codex WebSocket 握手失敗，自動降級為 HTTP SSE 連線：%s", ws_err)

        return await self.client.responses.create(**request_kwargs)

    async def stream_chat(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        reasoning_param: Any,
        cancel_check: Optional[Callable[[], bool]] = None,
        build_tools_callback: Optional[Callable[[], list]] = None,
    ) -> AsyncGenerator[Any, None]:

        # 供應商輸入防禦：確保傳入 Responses API 的 function_call 與 output 嚴格成對
        input_items = self.sanitize_input_items(input_items)
        effective_reasoning = NOT_GIVEN if reasoning_param is None else reasoning_param

        req_timeout = self._build_request_timeout(effective_reasoning)
        active_tools = tools
        image_fallback_used = False
        request_kwargs = self._prepare_stream_kwargs(
            input_items,
            instructions,
            active_tools,
            effective_reasoning,
            req_timeout,
        )

        try:
            stream = await self._open_responses_stream(request_kwargs, req_timeout, effective_reasoning)
        except Exception as e:
            if self._is_recoverable_image_tool_model_error(e, active_tools):
                image_fallback_used = True
                disable_model_param()
                active_tools = self._strip_image_tool_model_param(active_tools)
                retry_kwargs = self._prepare_stream_kwargs(
                    input_items,
                    instructions,
                    active_tools,
                    effective_reasoning,
                    req_timeout,
                )
                stream = await self._open_responses_stream(retry_kwargs, req_timeout, effective_reasoning)
            else:
                raise

        active_tool_calls: set[str] = set()
        usage_emitted = False
        cancelled = False
        completed_cleanly = False
        emitted_any = False

        while True:
            retry_stream = None
            try:
                async for event in stream:
                    if cancel_check and cancel_check():
                        cancelled = True
                        break

                    etype = getattr(event, "type", "")

                    if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                        delta = getattr(event, "delta", "")
                        if isinstance(delta, str) and delta:
                            emitted_any = True
                            yield EventThinking(delta)

                    elif etype == "response.output_text.delta":
                        emitted_any = True
                        yield EventText(getattr(event, "delta", ""))

                    elif etype == "response.output_item.added":
                        item = getattr(event, "item", None)
                        item_type = getattr(item, "type", "") if item else ""
                        if item_type == "function_call":
                            cid = item.call_id
                            active_tool_calls.add(cid)
                            emitted_any = True
                            yield EventToolCallStart(cid, item.name)
                        elif item_type == "reasoning":
                            emitted_any = True
                            yield EventStreamProgress("reasoning.added")

                    elif etype == "response.function_call_arguments.delta":
                        cid = getattr(event, "call_id", None)
                        delta = getattr(event, "delta", "")
                        if cid and cid in active_tool_calls:
                            emitted_any = True
                            yield EventToolCallDelta(cid, delta)

                    elif etype == "response.output_item.done":
                        item = getattr(event, "item", None)
                        item_type = getattr(item, "type", "") if item else ""
                        if item_type == "function_call":
                            cid = item.call_id
                            full_args = getattr(item, "arguments", "") or ""
                            if cid in active_tool_calls:
                                emitted_any = True
                                yield EventToolCallDone(cid, item.name, full_args)

                        elif item_type == "image_generation_call":
                            b64 = getattr(item, "result", None)
                            if b64:
                                emitted_any = True
                                yield EventImageGenerationDone(b64)
                        elif item_type == "reasoning":
                            emitted_any = True
                            yield EventStreamProgress("reasoning.done")

                    elif etype in self._PROGRESS_EVENT_TYPES:
                        emitted_any = True
                        yield EventStreamProgress(etype)

                    elif etype in ("response.failed", "error"):
                        fail_err = self._build_stream_failure_error(etype, event)
                        if (
                            not emitted_any
                            and not image_fallback_used
                            and self._is_recoverable_image_tool_model_error(fail_err, active_tools)
                        ):
                            image_fallback_used = True
                            disable_model_param()
                            active_tools = self._strip_image_tool_model_param(active_tools)
                            retry_kwargs = self._prepare_stream_kwargs(
                                input_items,
                                instructions,
                                active_tools,
                                effective_reasoning,
                                req_timeout,
                            )
                            retry_stream = await self._open_responses_stream(
                                retry_kwargs,
                                req_timeout,
                                effective_reasoning,
                            )
                            break
                        raise fail_err

                    elif etype == "response.incomplete":
                        resp_obj = getattr(event, "response", None)
                        reason = getattr(resp_obj, "incomplete_details", None) or "incomplete"
                        raise RuntimeError(f"OpenAI 串流回應未完成 (incomplete): {reason}")

                    elif etype in ("response.done", "response.completed"):
                        resp_obj = getattr(event, "response", None)
                        resp_status = getattr(resp_obj, "status", None)
                        if resp_status == "failed":
                            raise self._build_stream_failure_error(etype, event)
                        if resp_status == "incomplete":
                            reason = getattr(resp_obj, "incomplete_details", None) or "incomplete"
                            raise RuntimeError(f"OpenAI 串流回應未完成 (incomplete): {reason}")
                        completed_cleanly = True
                        if not usage_emitted:
                            usage = getattr(resp_obj, "usage", None)
                            if usage:
                                total_tokens = usage_field(usage, "total_tokens")
                                input_tokens = usage_field(usage, "input_tokens")
                                output_tokens = usage_field(usage, "output_tokens")
                                if total_tokens <= 0 and (input_tokens > 0 or output_tokens > 0):
                                    total_tokens = input_tokens + output_tokens
                                usage_emitted = True
                                yield EventUsage(total_tokens, input_tokens)
                else:
                    if not cancelled and not completed_cleanly:
                        yield EventIncomplete(reason="unexpected_eof")
                    break
            finally:
                if stream:
                    try:
                        await stream.close()
                    except Exception:
                        pass

            if retry_stream is not None:
                stream = retry_stream
                continue
            if cancelled or completed_cleanly:
                break

    def parse_api_error(self, exc: Exception) -> str | None:
        """透過對應的 OpenAI / Codex Strategy 解析限流與額度耗盡錯誤（含方案類型與重置時間）。"""
        try:
            details = self.quota_strategy.parse_error_details(exc)
            return self.quota_strategy.format_error_hint(details)
        except Exception:
            return None

    async def format_api_error_async(self, exc: Exception) -> str:
        """非同步格式化 API 錯誤：若例外本身缺少重置時間，允許透過 Strategy 進行非同步額度端點補齊。"""
        try:
            details = self.quota_strategy.parse_error_details(exc)
            details = await self.quota_strategy.enrich_error_details_async(details)
            hint = self.quota_strategy.format_error_hint(details)
            return self._build_api_error_message(exc, hint)
        except Exception:
            return self.format_api_error(exc)

    async def get_quota(self) -> QuotaInfo:
        """委派給當前策略（Codex OAuth 或 OpenAI API）查詢額度與重置時間。"""
        return await self.quota_strategy.fetch_quota()
