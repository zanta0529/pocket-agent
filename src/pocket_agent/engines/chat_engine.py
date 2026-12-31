import inspect
import logging
import time
from typing import Any, AsyncGenerator, Callable, Optional
from urllib.parse import urlparse

from pocket_agent.engines.base import (
    BaseEngine,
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
from pocket_agent.engines.rate_limits import format_rate_limit_quota

log = logging.getLogger("pocket-agent")

_KNOWN_DELTA_FIELDS: frozenset[str] = frozenset(
    {"role", "content", "tool_calls", "refusal", "function_call", "reasoning", "reasoning_content"}
)
_UNHANDLED_DELTA_KEY_LIMIT = 4
_STREAM_ACCEPT_HEADER = "text/event-stream, application/json;q=0.9, */*;q=0.8"


class ThinkTagStreamParser:
    """串流 `<think>` / `</think>` 標籤狀態機（State Pattern），支援跨 chunk 部分匹配。"""

    def __init__(self) -> None:
        self.in_think_block = False
        self.buffer = ""

    def feed(self, delta: str) -> list[EventText | EventThinking]:
        events: list[EventText | EventThinking] = []
        self.buffer += delta
        while self.buffer:
            tag = "</think>" if self.in_think_block else "<think>"
            event_cls = EventThinking if self.in_think_block else EventText
            pos = self.buffer.find(tag)
            if pos != -1:
                if pos > 0:
                    events.append(event_cls(self.buffer[:pos]))
                self.in_think_block = not self.in_think_block
                self.buffer = self.buffer[pos + len(tag) :]
                continue

            partial_len = 0
            for i in range(len(tag) - 1, 0, -1):
                if self.buffer.endswith(tag[:i]):
                    partial_len = i
                    break
            if partial_len:
                if len(self.buffer) > partial_len:
                    events.append(event_cls(self.buffer[:-partial_len]))
                self.buffer = self.buffer[-partial_len:]
            else:
                events.append(event_cls(self.buffer))
                self.buffer = ""
            break
        return events

    def flush(self) -> list[EventText | EventThinking]:
        if not self.buffer:
            return []
        event_cls = EventThinking if self.in_think_block else EventText
        evt = event_cls(self.buffer)
        self.buffer = ""
        return [evt]


class StandardChatCompletionsEngine(BaseEngine):
    """
    Standard Engine that uses the standard OpenAI /v1/chat/completions API.
    Compatible with Gemini, Groq, Mistral, SambaNova, etc.
    It implements `<think>` tag parsing to support reasoning models via standard output.
    """

    supports_stream_usage: bool = False

    @staticmethod
    def format_chat_tools(tools: list) -> Any:
        """將扁平化的工具 Schema 轉換為 OpenAI chat.completions 巢狀格式。"""
        from openai import NOT_GIVEN

        if not tools:
            return NOT_GIVEN

        chat_tools = []
        for t in tools:
            if t.get("type") == "function" and "name" in t:
                chat_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": t.get("name"),
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters", {}),
                        },
                    }
                )
            else:
                chat_tools.append(t)
        return chat_tools

    @staticmethod
    def format_chat_messages(input_items: list) -> list:
        """將內部 Responses API 歷史格式轉換為標準 chat.completions messages 格式。"""
        messages = []
        for item in input_items:
            msg = dict(item)

            if isinstance(msg.get("content"), list):
                new_content = []
                for part in msg["content"]:
                    if part.get("type") == "input_text":
                        new_content.append({"type": "text", "text": part.get("text", "")})
                    elif part.get("type") == "input_image":
                        new_content.append({"type": "image_url", "image_url": {"url": part.get("image_url", "")}})
                    else:
                        new_content.append(part)
                msg["content"] = new_content

            item_type = msg.get("type")
            if item_type == "function_call":
                tool_call = {
                    "id": msg.get("call_id"),
                    "type": "function",
                    "function": {"name": msg.get("name"), "arguments": msg.get("arguments", "{}")},
                }
                # 同一輪中間文字（assistant）須與後續工具呼叫合併為單一 assistant 訊息，
                # 避免連續出現多個 assistant 角色或遺失工具呼叫前的中間說明文字。
                if messages and messages[-1].get("role") == "assistant":
                    if messages[-1].get("content") == "":
                        messages[-1]["content"] = None
                    messages[-1].setdefault("tool_calls", []).append(tool_call)
                else:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [tool_call],
                        }
                    )
            elif item_type == "function_call_output":
                messages.append({"role": "tool", "tool_call_id": msg.get("call_id"), "content": msg.get("output", "")})
            else:
                messages.append(
                    {
                        "role": msg.get("role", "user"),
                        "content": msg.get("content", ""),
                    }
                )

        return messages

    @staticmethod
    def _extract_reasoning_delta(delta: Any) -> str | None:
        """從串流 delta 提取推理文字，相容 reasoning_content 與 reasoning 欄位。"""
        for attr in ("reasoning_content", "reasoning"):
            val = getattr(delta, attr, None)
            if isinstance(val, str) and val:
                return val
        return None

    @staticmethod
    def _extract_unhandled_delta_keys(delta: Any) -> tuple[str, ...]:
        """擷取串流 delta 中非空且不在標準處理集合內的擴充欄位名稱（僅取鍵名，絕不記錄值）。"""
        candidates: dict[str, Any] = {}
        if isinstance(delta, dict):
            candidates.update(delta)
        else:
            model_extra = getattr(delta, "model_extra", None)
            if isinstance(model_extra, dict):
                candidates.update(model_extra)
            obj_dict = getattr(delta, "__dict__", None)
            if isinstance(obj_dict, dict):
                for key, val in obj_dict.items():
                    if not key.startswith("_") and key not in ("model_extra", "model_fields_set"):
                        candidates.setdefault(key, val)

        keys = sorted(
            key
            for key, val in candidates.items()
            if isinstance(key, str) and key and key not in _KNOWN_DELTA_FIELDS and val not in (None, "", [], {})
        )
        return tuple(keys[:_UNHANDLED_DELTA_KEY_LIMIT])

    @staticmethod
    def _block_field(obj: Any, key: str) -> Any:
        """從 dict 或物件型態的內容區塊安全讀取欄位。"""
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    @classmethod
    def _extract_content_events(
        cls,
        content: Any,
        think_parser: ThinkTagStreamParser,
    ) -> list[EventText | EventThinking]:
        """解析串流 delta.content（相容純字串與結構化 thinking/text 區塊清單）。"""
        if isinstance(content, str):
            return think_parser.feed(content) if content else []
        if not isinstance(content, list):
            return []

        events: list[EventText | EventThinking] = []
        for part in content:
            if isinstance(part, str):
                if part:
                    events.extend(think_parser.feed(part))
                continue

            part_type = cls._block_field(part, "type")
            if part_type == "thinking":
                thinking_val = cls._block_field(part, "thinking")
                if isinstance(thinking_val, str) and thinking_val:
                    events.append(EventThinking(thinking_val))
                elif isinstance(thinking_val, list):
                    for item in thinking_val:
                        if isinstance(item, str) and item:
                            events.append(EventThinking(item))
                        else:
                            nested_text = cls._block_field(item, "text")
                            if isinstance(nested_text, str) and nested_text:
                                events.append(EventThinking(nested_text))
                else:
                    fallback_text = cls._block_field(part, "text")
                    if isinstance(fallback_text, str) and fallback_text:
                        events.append(EventThinking(fallback_text))
            elif part_type == "text" or (part_type is None and cls._block_field(part, "text") is not None):
                text_val = cls._block_field(part, "text")
                if isinstance(text_val, str) and text_val:
                    events.extend(think_parser.feed(text_val))
        return events

    @staticmethod
    def _should_use_raw_response(completions: Any) -> bool:
        """僅在真實 OpenAI SDK 或明確提供非同步 with_raw_response.create 時啟用標頭攔截。"""
        raw_api = getattr(completions, "with_raw_response", None)
        raw_create = getattr(raw_api, "create", None)
        if raw_create is None:
            return False
        if inspect.iscoroutinefunction(raw_create):
            return True
        if inspect.iscoroutinefunction(getattr(raw_create, "__call__", None)):
            return True
        return type(completions).__module__.startswith("openai.")

    async def get_quota(self) -> QuotaInfo:
        """優先回傳最近一次對話回應標頭的即時限流快照。"""
        from pocket_agent.system.i18n import t

        snapshot = self.get_cached_rate_limit_snapshot()
        if snapshot is not None:
            return format_rate_limit_quota(snapshot)
        if self.supports_header_quota:
            return QuotaInfo(is_supported=False, message=t("quota.header_quota_pending"))
        return await super().get_quota()

    def _build_extra_body(self, reasoning_param: Any) -> dict[str, Any] | None:
        """供子類別覆寫以注入供應商專屬之 extra_body 參數。"""
        return None

    def parse_api_error(self, exc: Exception) -> str | None:
        """解析 HTTP 429 回應標頭中的 retry-after 與 x-ratelimit-reset* 重置提示。"""
        return self.parse_rate_limit_headers(exc)

    def _models_endpoint_url(self, default_base_url: str, *, suffix: str = "/models") -> str:
        """依 client.base_url 推算模型清單端點 URL，無有效位址時回退至預設端點。"""
        raw = str(getattr(self.client, "base_url", "") or "").strip().rstrip("/")
        parsed = urlparse(raw)
        base = raw if (parsed.scheme in ("http", "https") and parsed.netloc) else default_base_url.rstrip("/")
        return f"{base}{suffix}"

    async def _fetch_context_window_from_models(
        self,
        url: str,
        *,
        field_paths: tuple[tuple[str, ...], ...],
        use_auth: bool = True,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> int | None:
        """查詢 OpenAI 相容 /models 端點並依欄位路徑萃取目前模型的 context 視窗大小。"""
        headers: dict[str, str] = {}
        if use_auth:
            api_key = getattr(self.client, "api_key", None)
            if isinstance(api_key, str) and api_key.strip():
                headers["Authorization"] = f"Bearer {api_key.strip()}"
        if extra_headers:
            headers.update(extra_headers)

        try:
            if headers:
                resp = await self._http_get(url, headers=headers, timeout=timeout)
            else:
                resp = await self._http_get(url, timeout=timeout)
            if resp.status_code != 200:
                return None
            payload = resp.json()
            items = payload.get("data", payload.get("models", [])) if isinstance(payload, dict) else []
            if not isinstance(items, list):
                return None

            for item in items:
                if not isinstance(item, dict) or item.get("id") != self.model:
                    continue
                for path in field_paths:
                    cur: Any = item
                    for part in path:
                        if isinstance(cur, dict):
                            cur = cur.get(part)
                        else:
                            cur = None
                            break
                    if isinstance(cur, int) and not isinstance(cur, bool) and cur > 0:
                        key = self._cache_key()
                        self._context_window_cache[key] = (cur, time.time() + 3600)
                        return cur
        except Exception as e:
            log.debug("查詢 %s (%s) context_window 失敗: %s", self.provider_name or type(self).__name__, url, e)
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

        input_items = self.sanitize_input_items(input_items)
        messages = self.format_chat_messages(input_items)
        if instructions:
            messages.insert(0, {"role": "system", "content": instructions})

        chat_tools = self.format_chat_tools(tools)

        create_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": chat_tools,
            "stream": True,
            "extra_headers": {"Accept": _STREAM_ACCEPT_HEADER},
        }
        if self.supports_stream_usage:
            create_kwargs["stream_options"] = {"include_usage": True}
        extra_body = self._build_extra_body(reasoning_param)
        if extra_body:
            create_kwargs["extra_body"] = extra_body
        req_timeout = self._build_request_timeout(reasoning_param)
        if req_timeout is not None:
            create_kwargs["timeout"] = req_timeout

        try:
            completions = self.client.chat.completions
            if self._should_use_raw_response(completions):
                raw_resp = await completions.with_raw_response.create(**create_kwargs)
                self.record_rate_limit_headers(getattr(raw_resp, "headers", None))
                parsed_stream = raw_resp.parse()
                stream = await parsed_stream if inspect.isawaitable(parsed_stream) else parsed_stream
            else:
                stream = await completions.create(**create_kwargs)
        except Exception as e:
            resp_headers = getattr(getattr(e, "response", None), "headers", None)
            if resp_headers is not None:
                self.record_rate_limit_headers(resp_headers)
            log.info("Standard chat completion failed: %s", self.format_error_summary(e))
            raise

        tool_calls_buffer = {}
        think_parser = ThinkTagStreamParser()
        cancelled = False
        completed_cleanly = False
        incomplete_reason: str | None = None
        unhandled_delta_reported = False

        try:
            yield EventStreamProgress("stream.opened")
            async for chunk in stream:
                if cancel_check and cancel_check():
                    cancelled = True
                    break

                delta = chunk.choices[0].delta if chunk.choices else None
                finish_reason = chunk.choices[0].finish_reason if chunk.choices else None
                usage = getattr(chunk, "usage", None)

                if not delta and not finish_reason and not usage:
                    continue

                emitted_meaningful = False
                if delta and delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index
                        if idx not in tool_calls_buffer:
                            cid = tc.id or f"call_{idx}"
                            name = tc.function.name or ""
                            tool_calls_buffer[idx] = {"id": cid, "name": name, "args": []}
                            emitted_meaningful = True
                            yield EventToolCallStart(cid, name)

                        if tc.function and tc.function.arguments:
                            tool_calls_buffer[idx]["args"].append(tc.function.arguments)
                            emitted_meaningful = True
                            yield EventToolCallDelta(tool_calls_buffer[idx]["id"], tc.function.arguments)

                if finish_reason:
                    if finish_reason in ("stop", "tool_calls"):
                        completed_cleanly = True
                    else:
                        incomplete_reason = str(finish_reason)

                    if finish_reason == "tool_calls":
                        for idx, tc_data in tool_calls_buffer.items():
                            emitted_meaningful = True
                            yield EventToolCallDone(tc_data["id"], tc_data["name"], "".join(tc_data["args"]))
                    elif tool_calls_buffer:
                        log.warning(
                            "Chat completion tool call stream terminated with finish_reason=%r; "
                            "discarding %d incomplete tool call(s).",
                            finish_reason,
                            len(tool_calls_buffer),
                        )
                    tool_calls_buffer.clear()

                reasoning_delta = self._extract_reasoning_delta(delta) if delta else None
                if reasoning_delta:
                    emitted_meaningful = True
                    yield EventThinking(reasoning_delta)

                if delta and delta.content:
                    for evt in self._extract_content_events(delta.content, think_parser):
                        emitted_meaningful = True
                        yield evt

                if usage:
                    total_tokens = (
                        usage.get("total_tokens", 0) if isinstance(usage, dict) else getattr(usage, "total_tokens", 0)
                    )
                    if total_tokens > 0:
                        emitted_meaningful = True
                        yield EventUsage(total_tokens, usage_field(usage, "prompt_tokens"))

                if not emitted_meaningful and not finish_reason and delta is not None and not unhandled_delta_reported:
                    unhandled_keys = self._extract_unhandled_delta_keys(delta)
                    if unhandled_keys:
                        unhandled_delta_reported = True
                        keys_csv = ",".join(unhandled_keys)
                        log.debug(
                            "Chat completion delta contains unhandled non-empty field(s) for %s: %s",
                            self.model,
                            keys_csv,
                        )
                        yield EventStreamProgress(f"delta.unhandled:{keys_csv}")

            for evt in think_parser.flush():
                yield evt
            if not cancelled:
                if incomplete_reason is not None:
                    yield EventIncomplete(reason=incomplete_reason)
                elif not completed_cleanly:
                    yield EventIncomplete(reason="unexpected_eof")

        finally:
            if stream:
                try:
                    await stream.close()
                except Exception:
                    pass
