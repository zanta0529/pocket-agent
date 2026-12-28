import asyncio
import logging
import re
import time
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Callable, Optional

from pocket_agent.system.config import get_configured_stream_timeout_sec
from pocket_agent.system.constants import (
    DEFAULT_HIGH_REASONING_STREAM_TIMEOUT_SEC,
    DEFAULT_STREAM_READ_TIMEOUT_SEC,
)

log = logging.getLogger("pocket-agent")

DEFAULT_RATE_LIMIT_RESET_HEADERS: tuple[str, ...] = (
    "retry-after-ms",
    "retry-after",
    "x-ratelimit-reset-requests",
    "x-ratelimit-reset-tokens",
    "x-ratelimit-reset-requests-minute",
    "x-ratelimit-reset-tokens-minute",
    "x-ratelimit-reset-requests-hour",
    "x-ratelimit-reset-tokens-hour",
    "x-ratelimit-reset-requests-day",
    "x-ratelimit-reset-tokens-day",
    "x-ratelimit-reset",
)

_CONTEXT_LIMIT_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"maximum context length(?:\s+is|\s*:)\s*([\d,]+)", re.IGNORECASE),
    re.compile(r"context[_\s]window(?:\s+(?:of|is)|\s*:)\s*([\d,]+)", re.IGNORECASE),
    re.compile(r"maximum (?:number of )?tokens(?: allowed)?[:\s(]+([\d,]+)", re.IGNORECASE),
    re.compile(r">\s*([\d,]+)\s*maximum", re.IGNORECASE),
    re.compile(r"limit of\s*([\d,]+)\s*tokens", re.IGNORECASE),
)

_REASONING_CAPABILITY_TTL = 3600.0
_REASONING_PARAM_RE = re.compile(
    r"(?:reasoning_effort|reasoning\.effort|reasoning\s+effort|reasoning\s+parameter"
    r"|['\"`]reasoning['\"`]|extra_body\.reasoning|enable_thinking|reasoning_budget|thinking_budget)",
    re.IGNORECASE,
)
_REASONING_MODEL_UNSUPPORTED_RE = re.compile(
    r"(?:does not support thinking|doesn't support thinking|thinking is not supported"
    r"|not a reasoning model|only supported for reasoning|does not support reasoning"
    r"|doesn't support reasoning|reasoning(?:_effort|\s+effort)?\s+is not supported"
    r"|unknown parameter|unrecognized request argument|extra_forbidden"
    r"|extra inputs are not permitted)",
    re.IGNORECASE,
)
_REASONING_VALUE_REJECTED_RE = re.compile(
    r"(?:invalid value|unsupported value|must be one of|allowed values|valid values"
    r"|supported values|expected one of|unable to disable|cannot disable"
    r"|cannot turn off|thinking cannot be disabled|budget cannot be 0)",
    re.IGNORECASE,
)
_REASONING_REJECTION_RE = re.compile(
    r"(?:unsupported|unknown|unrecognized|not supported|does not support|doesn't support"
    r"|invalid|must be one of|expected|not allowed|disallowed|extra_forbidden"
    r"|extra inputs are not permitted|cannot disable|unable to disable"
    r"|cannot turn off|only supported for)",
    re.IGNORECASE,
)


@dataclass
class ReasoningCapability:
    """單一 (provider, base_url, model) 的推理強度能力快取項目。"""

    supported: bool | None = None
    allowed_efforts: frozenset[str] | None = None
    rejected_efforts: frozenset[str] = frozenset()
    expire_ts: float = 0.0


@dataclass
class EventStreamProgress:
    """供應商回傳之非正文生命週期／推理進度事件（不寫入歷史、不計為實質輸出）。"""

    stage: str


@dataclass
class EventThinking:
    delta: str


@dataclass
class EventText:
    delta: str


@dataclass
class EventIncomplete:
    """供應商回報輸出未完成；已串流的文字仍可用於顯示。"""

    reason: str


@dataclass
class EventToolCallStart:
    call_id: str
    name: str


@dataclass
class EventToolCallDelta:
    call_id: str
    delta: str


@dataclass
class EventToolCallDone:
    call_id: str
    name: str
    full_args: str


@dataclass
class EventImageGenerationDone:
    b64: str


@dataclass
class EventUsage:
    total_tokens: int
    input_tokens: int = 0  # 本輪送出的 input tokens；供應商未回報時為 0


def usage_field(usage: Any, *names: str) -> int:
    """從 dict 或物件型態的 usage 取第一個存在且為正整數的欄位，否則回傳 0。"""
    for name in names:
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if isinstance(value, int) and value > 0:
            return value
    return 0


@dataclass
class QuotaInfo:
    is_supported: bool
    limit: Optional[float] = None
    remaining: Optional[float] = None
    used: Optional[float] = None
    message: Optional[str] = None

    # 擴充欄位（選填）
    daily_used: Optional[float] = None
    free_requests_limit: Optional[int] = None
    free_requests_remaining: Optional[int] = None
    free_requests_used: Optional[int] = None
    plan_type: Optional[str] = None
    extra_lines: Optional[list[str]] = None

    def get_display_lines(self) -> list[str]:
        """
        將額度資訊格式化為多行字串，供前端一致性呼叫與顯示。
        設計模式：開放給主程式統一呼叫的介面，將格式化邏輯封裝在此。
        """
        from pocket_agent.system.i18n import t

        if not self.is_supported:
            return [self.message or t("quota.unsupported")]

        lines = []
        if self.plan_type:
            lines.append(t("quota.plan_type", plan=self.plan_type))

        if self.limit is not None and self.remaining is not None and self.used is not None:
            lines.append(
                t(
                    "quota.api_balance",
                    used=self.used,
                    limit=self.limit,
                    remaining=self.remaining,
                )
            )

        if self.daily_used is not None:
            lines.append(t("quota.daily_used", daily_used=self.daily_used))

        if self.free_requests_limit is not None and self.free_requests_remaining is not None:
            used = (
                self.free_requests_used
                if self.free_requests_used is not None
                else (self.free_requests_limit - self.free_requests_remaining)
            )
            lines.append(
                t(
                    "quota.free_requests",
                    used=used,
                    limit=self.free_requests_limit,
                    remaining=self.free_requests_remaining,
                )
            )

        if self.extra_lines:
            lines.extend(self.extra_lines)

        return lines


class BaseEngine:
    # 能力旗標：是否支援內建的圖片生成工具（由各 Adapter 覆寫）
    supports_image_generation: bool = False
    # 能力旗標：是否透過 API 回應標頭回報即時限流額度（由各 Adapter 覆寫）
    supports_header_quota: bool = False
    # 能力旗標：是否支援傳遞 reasoning_effort 推理強度參數（由各 Adapter 覆寫）
    supports_reasoning_effort: bool = False
    # 串流事件閒置逾時秒數（避免僅收到心跳或空白片段而無限掛住；None 代表不額外限時）
    stream_idle_timeout_sec: float | None = DEFAULT_STREAM_READ_TIMEOUT_SEC

    # (provider, base_url, model) -> (window_tokens, expire_ts)
    _context_window_cache: dict[tuple[str, str, str], tuple[int, float]] = {}
    # (provider, base_url, model) -> RateLimitSnapshot
    _rate_limit_cache: dict[tuple[str, str, str], Any] = {}
    # (provider, base_url, model) -> ReasoningCapability
    _reasoning_capability_cache: dict[tuple[str, str, str], ReasoningCapability] = {}

    def __init__(self, client: Any, model: str, provider: str | None = None):
        self.client = client
        self.model = model
        if provider:
            self.provider_name = provider

    def _cache_key(self) -> tuple[str, str, str]:
        provider = getattr(self, "provider_name", type(self).__name__)
        base_url = str(getattr(self.client, "base_url", ""))
        return (provider, base_url, self.model)

    def context_window(self) -> int | None:
        """同步讀取快取之 context 視窗 tokens；過期或無快取時回傳 None（由預算模組使用保底值）。"""
        key = self._cache_key()
        if key in self._context_window_cache:
            tokens, expire_ts = self._context_window_cache[key]
            if time.time() < expire_ts:
                return tokens
        return None

    async def fetch_context_window(self) -> int | None:
        """非同步查詢供應商端點取得視窗大小並寫入快取。預設不支援。"""
        return None

    def is_context_overflow(self, exc: Exception) -> bool:
        """
        判斷例外是否為「上下文長度超載」。預設以 HTTP 400 搭配結構化錯誤碼與常見關鍵字判斷，
        子類別可覆寫以支援各供應商特有的錯誤格式。
        """
        if getattr(exc, "status_code", None) != 400:
            return False
        payload, clean_msg = self.extract_error_payload(exc)
        err_code = str(getattr(exc, "code", None) or (payload.get("code") if isinstance(payload, dict) else "") or "")
        err_msg = f"{err_code}\n{clean_msg}\n{exc}".lower()
        return any(
            key in err_msg
            for key in ("context_length_exceeded", "context length", "context window", "too large", "maximum context")
        )

    @classmethod
    def parse_context_window_from_error(cls, exc: Exception) -> int | None:
        """從上下文超載錯誤訊息中解析模型實際視窗上限；無有效數字時回傳 None。"""
        _, clean_msg = cls.extract_error_payload(exc)
        for text in (clean_msg, str(exc)):
            if not text:
                continue
            for pattern in _CONTEXT_LIMIT_ERROR_PATTERNS:
                match = pattern.search(text)
                if not match:
                    continue
                try:
                    val = int(match.group(1).replace(",", ""))
                except ValueError:
                    continue
                if 1_024 <= val <= 100_000_000:
                    return val
        return None

    def calibrate_context_window_from_error(self, exc: Exception) -> int | None:
        """遇上下文超載錯誤時，自動解析實際視窗上限並更新快取供後續回合使用。"""
        limit = self.parse_context_window_from_error(exc)
        if limit is None:
            return None
        self._context_window_cache[self._cache_key()] = (limit, time.time() + 3600)
        return limit

    def is_invalid_tool_call_error(self, exc: Exception) -> bool:
        """判斷例外是否為供應商回報的工具呼叫不成對或格式錯誤 (如 HTTP 400)。"""
        if getattr(exc, "status_code", None) != 400:
            return False
        _, clean_msg = self.extract_error_payload(exc)
        err_msg = f"{clean_msg}\n{exc}".lower()
        return "no tool output found" in err_msg or "tool_call_id" in err_msg or "function_call" in err_msg

    def sanitize_input_items(self, input_items: list) -> list:
        """供應商輸入檢查與清理。

        1. 保證 function_call 與 function_call_output 成對閉合。
        2. 清理各元素的多餘內部中繼欄位（例如 is_compaction, compacted_range 等），
           確保嚴格相容各大供應商 API 契約，避免 Unknown parameter 400 錯誤。
        """
        from pocket_agent.core.compaction import ensure_paired_tool_calls

        paired = ensure_paired_tool_calls(input_items)
        sanitized = []
        for item in paired:
            if not isinstance(item, dict):
                sanitized.append(item)
                continue
            item_type = item.get("type")
            if item_type == "function_call":
                sanitized.append(
                    {
                        "type": "function_call",
                        "call_id": item.get("call_id", ""),
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", "{}"),
                    }
                )
            elif item_type == "function_call_output":
                sanitized.append(
                    {
                        "type": "function_call_output",
                        "call_id": item.get("call_id", ""),
                        "output": item.get("output", ""),
                    }
                )
            else:
                msg: dict[str, Any] = {
                    "role": item.get("role", "user"),
                    "content": item.get("content", ""),
                }
                if "type" in item:
                    msg["type"] = item["type"]
                sanitized.append(msg)
        return sanitized

    def connection_error_hint(self, exc: Exception) -> str | None:
        """
        若例外為連線中斷／逾時類錯誤，回傳友善的補充說明；否則回傳 None。
        """
        if "Connection error" not in str(exc):
            return None
        return (
            "\n\n💡 **系統提示**：此錯誤通常發生在網路不穩定、或是模型產生的內容與"
            "工具呼叫（例如產生整份 PDF）過於龐大，導致 API 伺服器中斷連線或逾時。"
        )

    def record_rate_limit_headers(self, headers: Any) -> Any:
        """解析並快取最近一次回應標頭中的限流配額資訊。"""
        from pocket_agent.engines.rate_limits import parse_rate_limit_snapshot

        snapshot = parse_rate_limit_snapshot(headers)
        if snapshot is not None:
            self._rate_limit_cache[self._cache_key()] = snapshot
        return snapshot

    def get_cached_rate_limit_snapshot(self) -> Any:
        """取得目前 (provider, base_url, model) 對應的限流標頭快照。"""
        return self._rate_limit_cache.get(self._cache_key())

    async def get_quota(self) -> QuotaInfo:
        """
        查詢當前 Provider 的額度狀態。預設為不支援。
        """
        from pocket_agent.system.i18n import t

        return QuotaInfo(is_supported=False, message=t("quota.unsupported"))

    def format_reasoning_param(self, reasoning_effort: str | None) -> Any:
        """將統一的 reasoning_effort ('auto'|'high'|'medium'|'low'|'none') 轉為供應商專屬參數。"""
        return None

    def get_reasoning_capability(self) -> ReasoningCapability | None:
        """同步讀取目前模型的推理能力快取；過期或不存在時回傳 None。"""
        cap = self._reasoning_capability_cache.get(self._cache_key())
        if cap is not None and time.time() < cap.expire_ts:
            return cap
        return None

    def record_reasoning_capability(
        self,
        *,
        supported: bool | None = None,
        allowed_efforts: set[str] | frozenset[str] | None = None,
        rejected_effort: str | None = None,
        ttl: float = _REASONING_CAPABILITY_TTL,
    ) -> ReasoningCapability:
        """寫入或合併目前模型的推理能力快取，預設 TTL 為 1 小時。"""
        key = self._cache_key()
        existing = self.get_reasoning_capability()

        if supported is False:
            new_supported: bool | None = False
        elif supported is True:
            new_supported = False if (existing is not None and existing.supported is False) else True
        else:
            new_supported = existing.supported if existing is not None else None

        new_allowed = existing.allowed_efforts if existing is not None else None
        if allowed_efforts is not None:
            normalized_allowed = frozenset(
                item.strip().lower() for item in allowed_efforts if isinstance(item, str) and item.strip()
            )
            if normalized_allowed:
                new_allowed = new_allowed & normalized_allowed if new_allowed is not None else normalized_allowed

        rejected_set = set(existing.rejected_efforts) if existing is not None else set()
        if isinstance(rejected_effort, str):
            norm_rejected = rejected_effort.strip().lower()
            if norm_rejected and norm_rejected != "auto":
                rejected_set.add(norm_rejected)

        updated = ReasoningCapability(
            supported=new_supported,
            allowed_efforts=new_allowed,
            rejected_efforts=frozenset(rejected_set),
            expire_ts=time.time() + ttl,
        )
        self._reasoning_capability_cache[key] = updated
        return updated

    def is_reasoning_effort_supported(self, reasoning_effort: str | None) -> bool:
        """依引擎旗標與模型快取判斷指定推理強度是否可送出。"""
        effort = (reasoning_effort or "auto").strip().lower()
        if effort in ("", "auto"):
            return True
        if not self.supports_reasoning_effort:
            return False
        cap = self.get_reasoning_capability()
        if cap is None:
            return True
        if cap.supported is False:
            return False
        if effort in cap.rejected_efforts:
            return False
        if cap.allowed_efforts is not None and effort not in cap.allowed_efforts:
            return False
        return True

    def resolve_reasoning_param(self, reasoning_effort: str | None) -> Any:
        """依快取能力解析實際送出的推理參數；若已知不支援則自動略過。"""
        effort = (reasoning_effort or "auto").strip().lower()
        if effort not in ("", "auto") and not self.is_reasoning_effort_supported(effort):
            log.debug(
                "模型 %s（%s）已知不支援推理強度 %r，自動略過推理參數。",
                self.model,
                getattr(self, "provider_name", type(self).__name__),
                effort,
            )
            return self.format_reasoning_param("auto")
        return self.format_reasoning_param(reasoning_effort)

    def resolve_stream_idle_timeout(
        self,
        reasoning_effort: str | None = None,
        reasoning_param: Any = None,
    ) -> float | None:
        """解析本次請求的有效串流閒置逾時秒數（支援全域設定與高推理強度放寬）。"""
        base = self.stream_idle_timeout_sec
        if not isinstance(base, (int, float)) or isinstance(base, bool) or base <= 0:
            return None
        configured = get_configured_stream_timeout_sec()
        if configured is not None:
            return configured
        effective = float(base)
        effort = (reasoning_effort or self._extract_reasoning_effort(reasoning_param) or "").strip().lower()
        if effort == "high" and (reasoning_param is None or self.is_reasoning_param_active(reasoning_param)):
            effective = max(effective, DEFAULT_HIGH_REASONING_STREAM_TIMEOUT_SEC)
        return effective

    @staticmethod
    def _extract_reasoning_effort(reasoning_param: Any) -> str | None:
        if isinstance(reasoning_param, dict):
            raw = reasoning_param.get("effort")
            return raw.strip().lower() if isinstance(raw, str) and raw.strip() else None
        if isinstance(reasoning_param, str):
            return reasoning_param.strip().lower() or None
        return None

    def _build_request_timeout(self, reasoning_param: Any) -> Any | None:
        """為真實 OpenAI SDK Client 產生與本次閒置逾時同步的 per-request Timeout。"""
        client = getattr(self, "client", None)
        client_mod = type(client).__module__ if client is not None else ""
        if client is None or (client_mod != "openai" and not client_mod.startswith("openai.")):
            return None
        desired_read = self.resolve_stream_idle_timeout(reasoning_param=reasoning_param)
        if desired_read is None or desired_read <= 0:
            return None

        cur_timeout = getattr(client, "timeout", None)
        cur_read = getattr(cur_timeout, "read", None)
        if isinstance(cur_read, (int, float)) and abs(float(cur_read) - desired_read) <= 1e-6:
            return None
        cur_connect = getattr(cur_timeout, "connect", None)
        cur_total = getattr(cur_timeout, "timeout", None)
        connect_val = float(cur_connect) if isinstance(cur_connect, (int, float)) and cur_connect > 0 else 15.0
        total_val = float(cur_total) if isinstance(cur_total, (int, float)) and cur_total > 0 else 1800.0

        from openai import Timeout as OpenAITimeout

        return OpenAITimeout(timeout=max(total_val, desired_read), connect=connect_val, read=desired_read)

    @classmethod
    def is_transient_transport_error(cls, exc: Exception) -> bool:
        """判斷例外是否為暫時性傳輸／逾時／5xx 錯誤（重試時不應注入對話系統提示）。"""
        if isinstance(exc, (TimeoutError, ConnectionError)):
            return True
        status_code = getattr(exc, "status_code", None)
        if status_code in (408, 500, 502, 503, 504):
            return True
        try:
            import httpx

            if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
                return True
        except Exception:
            pass
        try:
            from openai import APIConnectionError, APITimeoutError, InternalServerError

            if isinstance(exc, (APITimeoutError, APIConnectionError, InternalServerError)):
                return True
        except Exception:
            pass
        return False

    def is_reasoning_param_active(self, reasoning_param: Any) -> bool:
        """判斷目前解析後的推理參數是否會實際隨請求送出。"""
        if reasoning_param is None or type(reasoning_param).__name__ in ("NotGiven", "Omit"):
            return False
        return bool(reasoning_param)

    def classify_reasoning_error(self, exc: Exception, effort: str | None = None) -> str | None:
        """分類推理強度相關 HTTP 400/422 錯誤：回傳 'model'、'effort' 或 None。"""
        if getattr(exc, "status_code", None) not in (400, 422):
            return None
        if self.is_context_overflow(exc) or self.is_invalid_tool_call_error(exc):
            return None

        err_data, clean_msg = self.extract_error_payload(exc)
        err_dict = err_data if isinstance(err_data, dict) else {}
        param = str(err_dict.get("param") or getattr(exc, "param", None) or "").strip().lower()
        code = str(err_dict.get("code") or getattr(exc, "code", None) or "").strip().lower()
        msg = f"{clean_msg}\n{exc}".lower()
        effort_norm = (effort or "auto").strip().lower()

        if code == "model_not_found" or "model_not_found" in msg or "model does not exist" in msg:
            return None

        if any(
            tok in msg for tok in ("does not support thinking", "doesn't support thinking", "thinking is not supported")
        ):
            return "model"

        thinking_disable_hits = effort_norm == "none" and (
            any(
                tok in msg
                for tok in (
                    "thinking cannot be disabled",
                    "cannot disable thinking",
                    "unable to disable thinking",
                    "cannot turn off thinking",
                    "reasoning is mandatory",
                    "reasoning cannot be disabled",
                )
            )
            or ("reasoning" in msg and "cannot be disabled" in msg)
        )
        if thinking_disable_hits:
            return "effort"

        param_hits = any(tok in param for tok in ("reasoning_effort", "reasoning"))
        msg_hits = bool(_REASONING_PARAM_RE.search(msg))
        if not (param_hits or msg_hits):
            return None

        allowed_codes = {
            "unknown_parameter",
            "unsupported_parameter",
            "unsupported_value",
            "invalid_value",
            "invalid_request_error",
            "3051",
            "validation_error",
        }
        if code not in allowed_codes and not _REASONING_REJECTION_RE.search(msg):
            return None

        is_value_rejected = code in ("unsupported_value", "invalid_value") or bool(
            _REASONING_VALUE_REJECTED_RE.search(msg)
        )
        if (
            code in ("unknown_parameter", "unsupported_parameter")
            or _REASONING_MODEL_UNSUPPORTED_RE.search(msg)
            or any(
                tok in msg
                for tok in (
                    "not supported with this model",
                    "not supported for this model",
                    "not supported by this model",
                )
            )
        ):
            if is_value_rejected and effort_norm not in ("", "auto"):
                return "effort"
            return "model"

        if effort_norm not in ("", "auto") and (
            is_value_rejected or f"'{effort_norm}'" in msg or f'"{effort_norm}"' in msg
        ):
            return "effort"

        if effort_norm == "none":
            return "effort"
        return "model"

    def is_unsupported_reasoning_error(self, exc: Exception, effort: str | None = None) -> bool:
        """判斷例外是否為推理強度參數不被支援或強度值被拒絕的錯誤。"""
        return self.classify_reasoning_error(exc, effort=effort) is not None

    def calibrate_reasoning_capability_from_error(self, exc: Exception, effort: str | None) -> str | None:
        """依據供應商 400/422 錯誤自動校準模型推理能力快取。"""
        kind = self.classify_reasoning_error(exc, effort=effort)
        if kind == "model":
            self.record_reasoning_capability(supported=False)
            return "model"
        if kind == "effort":
            self.record_reasoning_capability(rejected_effort=effort)
            return "effort"
        return None

    async def stream_chat(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        reasoning_param: Any,
        cancel_check: Optional[Callable[[], bool]] = None,
        build_tools_callback: Optional[Callable[[], list]] = None,
    ) -> AsyncGenerator[Any, None]:
        """
        Subclasses must yield the Event* dataclasses.
        """
        raise NotImplementedError

    @staticmethod
    def parse_duration_seconds(raw: object) -> float | None:
        """
        將秒數或時間長度字串（如 '90', '1h30m10s', '6m0s', '500ms'）解析為秒數。
        若傳入為 > 1_000_000_000 的數值（Unix epoch timestamp），回傳 None 交由 timestamp 邏輯處理。
        """
        import re

        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)):
            val = float(raw)
            return val if 0 <= val <= 1_000_000_000 else None

        text = str(raw).strip().lower()
        if not text:
            return None

        try:
            val = float(text)
            return val if 0 <= val <= 1_000_000_000 else None
        except ValueError:
            pass

        # 解析複合時間字串，例如 "1d2h", "1h30m15s", "6m0s", "500ms"
        matches = list(re.finditer(r"(\d+(?:\.\d+)?)\s*(ms|d|h|m|s)", text))
        if not matches:
            return None

        unit_multipliers = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
        total = 0.0
        for m in matches:
            amount = float(m.group(1))
            unit = m.group(2)
            total += amount * unit_multipliers[unit]
        return total

    @classmethod
    def extract_error_payload(cls, exc: Exception) -> tuple[dict[str, Any] | None, str]:
        """
        從 API 例外中提取結構化錯誤字典與乾淨的錯誤訊息。
        相容：
        1. OpenAI SDK v3 已預先解包之 `exc.body`（直接為內層 error dict）
        2. 傳統未解包之 `{"error": {...}}` 或 `{"detail": {...}}`
        3. `exc.response` 的 `.json()` / `.text` 原始 JSON
        4. 例外字串內嵌之 JSON 或 Python dict repr（優先 json.loads 再 fallback ast.literal_eval）
        """
        import ast
        import json
        import re

        err_msg = str(exc)
        merged: dict[str, Any] = {}

        def _absorb_dict(candidate: object) -> None:
            if not isinstance(candidate, dict):
                return
            for k, v in candidate.items():
                if k not in ("error", "detail") and v is not None and k not in merged:
                    merged[k] = v
            inner_err = candidate.get("error")
            if isinstance(inner_err, dict):
                for k, v in inner_err.items():
                    if v is not None:
                        merged[k] = v
            elif isinstance(inner_err, str) and inner_err.strip() and "message" not in merged:
                merged["message"] = inner_err.strip()

            inner_detail = candidate.get("detail")
            if isinstance(inner_detail, dict):
                _absorb_dict(inner_detail)
            elif isinstance(inner_detail, str) and inner_detail.strip() and "message" not in merged:
                merged["message"] = inner_detail.strip()

        try:
            body = getattr(exc, "body", None)
            if isinstance(body, dict):
                _absorb_dict(body)

            response = getattr(exc, "response", None)
            if response is not None:
                resp_json = None
                if hasattr(response, "json") and callable(response.json):
                    try:
                        resp_json = response.json()
                    except Exception:
                        resp_json = None
                if not isinstance(resp_json, dict):
                    resp_text = getattr(response, "text", None)
                    if isinstance(resp_text, str) and "{" in resp_text:
                        try:
                            resp_json = json.loads(resp_text)
                        except Exception:
                            resp_json = None
                if isinstance(resp_json, dict):
                    _absorb_dict(resp_json)

            if not merged:
                match = re.search(r"\{.*\}", err_msg, re.DOTALL)
                if match:
                    raw_block = match.group()
                    parsed = None
                    try:
                        parsed = json.loads(raw_block)
                    except Exception:
                        try:
                            parsed = ast.literal_eval(raw_block)
                        except Exception:
                            parsed = None
                    if isinstance(parsed, dict):
                        _absorb_dict(parsed)

            if merged:
                msg_candidate = merged.get("message")
                if isinstance(msg_candidate, str) and msg_candidate.strip():
                    err_msg = msg_candidate.strip()
                return merged, err_msg
        except Exception:
            pass

        return None, err_msg

    @staticmethod
    def _format_cause_chain(
        exc: Exception,
        *,
        max_depth: int = 3,
        max_part_chars: int = 200,
    ) -> str:
        """沿 __cause__（或未抑制之 __context__）展開精簡底層例外原因。"""
        parts: list[str] = []
        seen: set[int] = {id(exc)}
        prev_msg = " ".join(str(exc).split())
        cur: BaseException | None = exc

        for _ in range(max_depth):
            if cur is None:
                break
            next_exc = cur.__cause__
            if next_exc is None and not cur.__suppress_context__:
                next_exc = cur.__context__
            if not isinstance(next_exc, BaseException) or id(next_exc) in seen:
                break
            seen.add(id(next_exc))
            cur = next_exc

            clean_msg = " ".join(str(next_exc).split())
            if len(clean_msg) > max_part_chars:
                clean_msg = clean_msg[:max_part_chars] + "…"
            type_name = type(next_exc).__name__
            if clean_msg and clean_msg != prev_msg:
                parts.append(f"{type_name}: {clean_msg}")
            else:
                parts.append(type_name)
            prev_msg = clean_msg

        return " <- ".join(parts)

    def format_error_summary(self, exc: Exception) -> str:
        """回傳用於日誌與錯誤中止訊息的精簡例外摘要；子類別可覆寫補充協定細節。"""
        cause_chain = self._format_cause_chain(exc)
        if not cause_chain:
            return str(exc)
        base = " ".join(str(exc).split()) or type(exc).__name__
        return f"{base} (caused by {cause_chain})"

    @staticmethod
    def format_reset_time_hint(
        resets_at: float | int | None = None,
        resets_in_seconds: float | int | None = None,
    ) -> str | None:
        """將重置時間戳記或倒數秒數格式化為 human-readable 的提示字串。供各 Adapter 共用。"""
        import time
        from datetime import datetime, timezone

        now_ts = time.time()
        if resets_at is None and resets_in_seconds is not None:
            resets_at = now_ts + resets_in_seconds
        elif resets_in_seconds is None and resets_at is not None:
            resets_in_seconds = max(0.0, resets_at - now_ts)

        if resets_at is None:
            return None

        reset_dt = datetime.fromtimestamp(resets_at, tz=timezone.utc).astimezone()
        reset_time_str = reset_dt.strftime("%Y-%m-%d %H:%M:%S")

        secs = int(max(0.0, resets_in_seconds if resets_in_seconds is not None else (resets_at - now_ts)))
        hours, remainder = divmod(secs, 3600)
        minutes, seconds = divmod(remainder, 60)

        from pocket_agent.system.i18n import t

        if hours:
            countdown_str = t("quota.countdown_hms", hours=hours, minutes=minutes, seconds=seconds)
        elif minutes:
            countdown_str = t("quota.countdown_ms", minutes=minutes, seconds=seconds)
        else:
            countdown_str = t("quota.countdown_s", seconds=seconds)

        prefix = t("quota.reset_hint_prefix")
        if resets_at > now_ts:
            return t("quota.reset_hint_future", prefix=prefix, time=reset_time_str, countdown=countdown_str)
        return t("quota.reset_hint_past", prefix=prefix, time=reset_dt.strftime("%Y-%m-%d %H:%M:%S"))

    def parse_api_error(self, exc: Exception) -> str | None:
        """
        Parse API exception and return a human-readable hint string (e.g. reset time, remedy).
        """
        return None

    @classmethod
    def parse_rate_limit_headers(
        cls,
        exc: Exception,
        header_keys: tuple[str, ...] = DEFAULT_RATE_LIMIT_RESET_HEADERS,
    ) -> str | None:
        """從 HTTP 429 回應標頭解析 retry-after 與 x-ratelimit-reset*，回傳多語系重置提示。"""
        if getattr(exc, "status_code", None) != 429:
            return None

        try:
            response = getattr(exc, "response", None)
            headers = getattr(response, "headers", None)
            if not headers or not hasattr(headers, "items"):
                return None
            header_map = {str(k).lower(): str(v).strip() for k, v in headers.items()}

            for header_key in header_keys:
                raw = header_map.get(header_key)
                if not raw:
                    continue
                if header_key.endswith("-ms"):
                    try:
                        ms_val = float(raw)
                        if ms_val >= 0:
                            return cls.format_reset_time_hint(resets_in_seconds=ms_val / 1000.0)
                    except ValueError, TypeError:
                        continue
                dur = cls.parse_duration_seconds(raw)
                if dur is not None:
                    return cls.format_reset_time_hint(resets_in_seconds=dur)
                try:
                    val = float(raw)
                    if val > 1_000_000_000_000:
                        return cls.format_reset_time_hint(resets_at=val / 1000.0)
                    if val > 1_000_000_000:
                        return cls.format_reset_time_hint(resets_at=val)
                except ValueError, TypeError:
                    continue
        except Exception:
            return None
        return None

    def is_non_retryable_error(self, exc: Exception) -> bool:
        """
        判斷例外是否為不可重試的額度／計費類錯誤（預設為 HTTP 402／429）。
        若為 True，Agent 主流程會立即中止並透過 format_api_error 呈現友善訊息。
        子類別可覆寫以支援各供應商特有的錯誤。
        """
        return getattr(exc, "status_code", None) in (402, 429)

    def _build_api_error_message(self, exc: Exception, hint: str | None) -> str:
        status_code = getattr(exc, "status_code", "Unknown")
        _, err_msg = self.extract_error_payload(exc)

        if status_code == 429:
            msg = f"API 請求頻率限制 / 額度耗盡 (HTTP 429 Rate Limit Exceeded)\n\n伺服器回傳：{err_msg}"
        elif status_code == 402:
            msg = f"API 帳戶餘額不足 (HTTP 402 Payment Required)\n\n伺服器回傳：{err_msg}"
        else:
            msg = f"API 錯誤 (HTTP {status_code})\n\n伺服器回傳：{err_msg}"

        if hint:
            msg += hint if hint.startswith("\n") else f"\n\n{hint}"

        return msg

    def format_api_error(self, exc: Exception) -> str:
        """
        Strategy method to format the API error into a human-readable message.
        Implementations include the status code (e.g., 429, 402) and any specific hints.
        """
        hint = self.parse_api_error(exc)
        return self._build_api_error_message(exc, hint)

    async def format_api_error_async(self, exc: Exception) -> str:
        """
        非同步版本的 API 錯誤格式化方法。
        預設委派給同步的 format_api_error(exc)；子類別可覆寫以在例外缺乏重置時間時進行非同步補齊。
        """
        return self.format_api_error(exc)

    async def _http_get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> Any:
        """優先複用既有的 httpx.AsyncClient 連線池發送 GET 請求，否則建立暫時連線。"""
        import httpx

        existing = getattr(self.client, "_client", None)
        if isinstance(httpx.AsyncClient, type) and isinstance(existing, httpx.AsyncClient) and not existing.is_closed:
            return await existing.get(url, headers=headers, timeout=timeout)
        async with httpx.AsyncClient(timeout=timeout) as http_client:
            return await http_client.get(url, headers=headers)


async def iter_stream_with_idle_timeout(
    stream: AsyncGenerator[Any, None],
    idle_timeout_sec: float | None,
    *,
    max_progress_wait_sec: float | None = None,
) -> AsyncGenerator[Any, None]:
    """包裝引擎事件串流，防止長期僅收到 SSE 心跳或無實質事件時無限掛起。"""
    if idle_timeout_sec is None or idle_timeout_sec <= 0:
        async with aclosing(stream):
            async for event in stream:
                if isinstance(event, EventStreamProgress):
                    continue
                yield event
        return

    base_timeout = float(idle_timeout_sec)
    progress_cap = (
        float(max_progress_wait_sec)
        if (max_progress_wait_sec is not None and max_progress_wait_sec > 0)
        else base_timeout * 2.5
    )
    loop = asyncio.get_running_loop()
    last_stage: str | None = None
    progress_deadline: float | None = None

    async with aclosing(stream):
        aiter = stream.__aiter__()
        while True:
            wait_sec = base_timeout
            hit_progress_cap = False
            if progress_deadline is not None:
                remaining = progress_deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError(
                        f"LLM stream idle timeout: no meaningful event received within {progress_cap:.0f}s "
                        f"(last_event={last_stage or 'none'})"
                    )
                if remaining < wait_sec:
                    wait_sec = remaining
                    hit_progress_cap = True
            try:
                event = await asyncio.wait_for(aiter.__anext__(), timeout=wait_sec)
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError as exc:
                reported_sec = progress_cap if hit_progress_cap else base_timeout
                raise TimeoutError(
                    f"LLM stream idle timeout: no meaningful event received within {reported_sec:.0f}s "
                    f"(last_event={last_stage or 'none'})"
                ) from exc

            if isinstance(event, EventStreamProgress):
                last_stage = event.stage
                if progress_deadline is None:
                    progress_deadline = loop.time() + progress_cap
                continue

            last_stage = None
            progress_deadline = None
            yield event
