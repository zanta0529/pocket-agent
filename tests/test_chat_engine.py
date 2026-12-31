import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pocket_agent.engines.azure_engine import AzureEngine
from pocket_agent.engines.base import (
    EventIncomplete,
    EventStreamProgress,
    EventText,
    EventThinking,
    EventToolCallDelta,
    EventToolCallDone,
    EventToolCallStart,
    EventUsage,
    iter_stream_with_idle_timeout,
)
from pocket_agent.engines.cerebras_engine import CerebrasEngine
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.factory import EngineFactory
from pocket_agent.engines.groq_engine import GroqEngine
from pocket_agent.engines.mistral_engine import MistralEngine
from pocket_agent.engines.ollama_engine import OllamaChatEngine
from pocket_agent.engines.sambanova_engine import SambaNovaEngine
from pocket_agent.system.config import EnvConfigProvider
from pocket_agent.system.constants import (
    PROVIDER_AZURE,
    PROVIDER_CEREBRAS,
    PROVIDER_GROQ,
    PROVIDER_MISTRAL,
    PROVIDER_OLLAMACLOUD,
    PROVIDER_SAMBANOVA,
)


def _make_chunk(tool_calls=None, finish_reason=None, content=None):
    delta = SimpleNamespace(
        tool_calls=tool_calls,
        content=content,
        reasoning_content=None,
    )
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=None)


def _make_tc_delta(index: int, call_id: str | None = None, name: str | None = None, arguments: str | None = None):
    return SimpleNamespace(
        index=index,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


class _AsyncChunkStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for c in self._chunks:
            yield c

    async def close(self):
        self.closed = True


@pytest.mark.parametrize("bad_finish_reason", ["length", "content_filter", "stop", "unknown_reason", None])
def test_chat_engine_does_not_emit_tool_call_done_on_non_tool_calls_finish_reason(bad_finish_reason):
    """驗證非 tool_calls 結束原因時，即使 JSON 合法也不發出 EventToolCallDone。"""

    async def _run():
        chunks = [
            _make_chunk(
                tool_calls=[_make_tc_delta(0, call_id="call_1", name="read_file", arguments='{"path": "secret.txt"}')]
            ),
        ]
        if bad_finish_reason is not None:
            chunks.append(_make_chunk(finish_reason=bad_finish_reason, content="部分文字"))
        if bad_finish_reason == "length":
            chunks.append(SimpleNamespace(choices=[], usage={"total_tokens": 30, "prompt_tokens": 20}))

        fake_stream = _AsyncChunkStream(chunks)
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_stream)

        engine = StandardChatCompletionsEngine(client=mock_client, model="gemini-pro")
        events = []
        async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None):
            events.append(ev)

        assert any(isinstance(e, EventToolCallStart) for e in events)
        assert any(isinstance(e, EventToolCallDelta) for e in events)
        assert not any(isinstance(e, EventToolCallDone) for e in events)
        if bad_finish_reason == "length":
            assert "".join(e.delta for e in events if isinstance(e, EventText)) == "部分文字"
            assert events[-2:] == [EventUsage(total_tokens=30, input_tokens=20), EventIncomplete(reason="length")]
        elif bad_finish_reason == "stop":
            assert not any(isinstance(e, EventIncomplete) for e in events)
        elif bad_finish_reason is None:
            assert [e for e in events if isinstance(e, EventIncomplete)] == [EventIncomplete(reason="unexpected_eof")]
        else:
            assert [e for e in events if isinstance(e, EventIncomplete)] == [EventIncomplete(reason=bad_finish_reason)]
        assert fake_stream.closed is True

    asyncio.run(_run())


@pytest.mark.parametrize("finish_reason", ["length", "stop"])
def test_compact_command_only_commits_a_complete_chat_summary(finish_reason):
    from copy import deepcopy
    from unittest.mock import PropertyMock

    from openai import NOT_GIVEN

    from pocket_agent.core.agent import Agent
    from pocket_agent.core.context_budget import ContextUsage
    from pocket_agent.frontend.cli.commands.core import CommandContext
    from pocket_agent.frontend.cli.commands.session import CompactCommand
    from pocket_agent.system.i18n import t

    async def _run():
        summary = "已完成規劃。"
        stream = _AsyncChunkStream([_make_chunk(content=summary), _make_chunk(finish_reason=finish_reason)])
        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=stream)
        engine = StandardChatCompletionsEngine(client=client, model="gemini-pro")
        agent = Agent(client=client, mcp=MagicMock(), model="gemini-pro", is_subagent=True)
        history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"第 {i} 則：" + "背景與需求。" * 400}
            for i in range(16)
        ]
        snapshot = deepcopy(history)
        usage = ContextUsage(used_tokens=2048, window=8192, source="test", is_estimate=False)
        agent.history = history
        agent.context_usage = usage
        renderer = MagicMock()
        ctx = CommandContext(agent=agent, state=MagicMock(), reader=MagicMock(), renderer=renderer, tools=[])

        with patch.object(Agent, "engine", new_callable=PropertyMock, return_value=engine):
            result = await CompactCommand().execute(ctx, "")

        assert result.action == "handled"
        client.chat.completions.create.assert_awaited_once()
        assert client.chat.completions.create.await_args.kwargs["tools"] is NOT_GIVEN
        assert stream.closed
        message, color = renderer.message.call_args.args
        if finish_reason == "length":
            assert agent.history is history
            assert agent.history == snapshot
            assert agent.context_usage is usage
            assert agent.context_usage.used_tokens == 2048
            assert (message, color) == (t("session_cmd.compact_incomplete"), "yellow")
            assert all(call.args[1] != "green" for call in renderer.message.call_args_list)
        else:
            assert agent.history is not history
            summary_item = agent.history[0]
            assert summary_item["is_compaction"] is True
            assert summary in summary_item["content"]
            assert summary_item["compacted_range"] == [0, 12]
            assert agent.history[1:] == snapshot[-4:]
            assert agent.context_usage is None
            assert color == "green"

    asyncio.run(_run())


def test_chat_engine_emits_tool_call_done_for_multiple_tools_only_on_tool_calls_finish():
    """驗證 finish_reason == 'tool_calls' 時，能正常對多個工具呼叫發出 EventToolCallDone。"""

    async def _run():
        chunks = [
            _make_chunk(
                tool_calls=[
                    _make_tc_delta(0, call_id="call_a", name="read_file", arguments='{"path": '),
                    _make_tc_delta(1, call_id="call_b", name="list_dir", arguments='{"path": "."}'),
                ]
            ),
            _make_chunk(
                tool_calls=[
                    _make_tc_delta(0, arguments='"a.txt"}'),
                ]
            ),
            _make_chunk(finish_reason="tool_calls"),
        ]
        fake_stream = _AsyncChunkStream(chunks)
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_stream)

        engine = StandardChatCompletionsEngine(client=mock_client, model="gemini-pro")
        done_events = [
            ev
            async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
            if isinstance(ev, EventToolCallDone)
        ]

        assert len(done_events) == 2
        assert done_events[0].call_id == "call_a"
        assert done_events[0].full_args == '{"path": "a.txt"}'
        assert done_events[1].call_id == "call_b"
        assert done_events[1].full_args == '{"path": "."}'
        assert fake_stream.closed is True

    asyncio.run(_run())


def test_format_chat_messages_merges_intermediate_assistant_text_with_tool_calls():
    """同一輪中間文字應與後續 function_call 合併為單一 assistant 訊息，不致失去上下文。"""
    engine = StandardChatCompletionsEngine(client=MagicMock(), model="gemini-pro")
    input_items = [
        {"role": "user", "content": "check file"},
        {"role": "assistant", "content": "已載入 skill，先讀取檔案。"},
        {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": '{"path": "a.md"}'},
        {"type": "function_call", "call_id": "c2", "name": "read_file", "arguments": '{"path": "b.md"}'},
        {"type": "function_call_output", "call_id": "c1", "output": "content a"},
        {"type": "function_call_output", "call_id": "c2", "output": "content b"},
    ]

    messages = engine.format_chat_messages(input_items)

    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "tool"]
    assistant_msg = messages[1]
    assert assistant_msg["content"] == "已載入 skill，先讀取檔案。"
    assert [tc["id"] for tc in assistant_msg["tool_calls"]] == ["c1", "c2"]

    fc_only = [{"type": "function_call", "call_id": "c3", "name": "list_dir", "arguments": '{"path": "."}'}]
    assert engine.format_chat_messages(fc_only) == [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c3",
                    "type": "function",
                    "function": {"name": "list_dir", "arguments": '{"path": "."}'},
                }
            ],
        }
    ]


def test_chat_engine_streams_reasoning_and_reasoning_content_deltas():
    """驗證 StandardChatCompletionsEngine 可提取 delta.reasoning 與 delta.reasoning_content 為 EventThinking。"""

    async def _run():
        c1 = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(tool_calls=None, content=None, reasoning_content="step 1 "),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        c2 = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(tool_calls=None, content=None, reasoning="step 2"),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        c3 = _make_chunk(content="final answer", finish_reason="stop")

        fake_stream = _AsyncChunkStream([c1, c2, c3])
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_stream)

        engine = StandardChatCompletionsEngine(client=mock_client, model="test-model")
        events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]

        thinking = [ev.delta for ev in events if isinstance(ev, EventThinking)]
        texts = [ev.delta for ev in events if isinstance(ev, EventText)]
        assert thinking == ["step 1 ", "step 2"]
        assert texts == ["final answer"]
        assert fake_stream.closed is True

    asyncio.run(_run())


def test_env_map_includes_all_api_key_providers():
    assert EnvConfigProvider.ENV_MAP["providers.gemini.api_key"] == "GEMINI_API_KEY"
    assert EnvConfigProvider.ENV_MAP["providers.groq.api_key"] == "GROQ_API_KEY"
    assert EnvConfigProvider.ENV_MAP["providers.mistral.api_key"] == "MISTRAL_API_KEY"
    assert EnvConfigProvider.ENV_MAP["providers.sambanova.api_key"] == "SAMBANOVA_API_KEY"


@pytest.mark.parametrize(
    ("provider", "model", "expected_cls", "expected_stream_usage"),
    [
        (PROVIDER_GROQ, "llama-3.3-70b-versatile", GroqEngine, True),
        (PROVIDER_AZURE, "o4-mini", AzureEngine, True),
        (PROVIDER_MISTRAL, "mistral-large-latest", MistralEngine, False),
        (PROVIDER_SAMBANOVA, "Meta-Llama-3.3-70B-Instruct", SambaNovaEngine, True),
        (PROVIDER_CEREBRAS, "gpt-oss-120b", CerebrasEngine, False),
        (PROVIDER_OLLAMACLOUD, "llama3", OllamaChatEngine, False),
    ],
)
def test_engine_factory_creates_chat_engines_with_provider_name(
    provider: str, model: str, expected_cls, expected_stream_usage: bool
):
    engine = EngineFactory.create(provider, MagicMock(), model)
    assert isinstance(engine, expected_cls)
    assert engine.provider_name == provider
    assert engine.supports_stream_usage is expected_stream_usage


@pytest.mark.parametrize(
    ("status_code", "headers", "expected_substrings"),
    [
        (429, {"Retry-After": "45"}, ("45",)),
        (429, {"Retry-After-Ms": "2500"}, ("2",)),
        (429, {"X-RateLimit-Reset-Requests": "7.66s"}, ("7",)),
        (429, {"X-RateLimit-Reset-Tokens": "2m59s"}, ("2", "59")),
        (429, {"X-RateLimit-Reset-Tokens-Minute": "1m30s"}, ("1", "30")),
        (429, {"X-RateLimit-Reset": "1800000000"}, ()),
        (429, {"X-RateLimit-Reset": "1800000000000"}, ()),
        (400, {"Retry-After": "45"}, None),
    ],
)
def test_shared_parse_rate_limit_headers(status_code: int, headers: dict, expected_substrings: tuple[str, ...] | None):
    engine = StandardChatCompletionsEngine(client=MagicMock(), model="test-model")
    exc = SimpleNamespace(status_code=status_code, response=SimpleNamespace(headers=headers))
    hint = engine.parse_api_error(exc)
    if expected_substrings is None:
        assert hint is None
    else:
        assert hint is not None
        for sub in expected_substrings:
            assert sub in hint


@pytest.mark.parametrize(
    ("engine_cls", "model", "base_url", "api_key", "expected_url", "expected_headers", "payload", "expected_ctx"),
    [
        (
            CerebrasEngine,
            "gpt-oss-120b",
            "https://api.cerebras.ai/v1",
            "csk-test",
            "https://api.cerebras.ai/public/v1/models",
            None,
            {
                "data": [
                    {"id": "qwen-3.8-27b", "limits": {"max_context_length": 65536}},
                    {"id": "gpt-oss-120b", "limits": {"max_context_length": 131072}},
                ]
            },
            131072,
        ),
        (
            GroqEngine,
            "openai/gpt-oss-120b",
            "https://api.groq.com/openai/v1",
            "gsk-test",
            "https://api.groq.com/openai/v1/models",
            {"Authorization": "Bearer gsk-test"},
            {"data": [{"id": "openai/gpt-oss-120b", "context_window": 131072}]},
            131072,
        ),
        (
            MistralEngine,
            "mistral-large-latest",
            "https://api.mistral.ai/v1",
            "msk-test",
            "https://api.mistral.ai/v1/models",
            {"Authorization": "Bearer msk-test"},
            {"data": [{"id": "mistral-large-latest", "max_context_length": 262144}]},
            262144,
        ),
    ],
)
def test_cloud_engines_fetch_context_window_and_cache(
    engine_cls, model, base_url, api_key, expected_url, expected_headers, payload, expected_ctx
):
    async def _run():
        mock_client = MagicMock()
        mock_client.api_key = api_key
        mock_client.base_url = base_url
        engine = engine_cls(client=mock_client, model=model)
        cache_key = engine._cache_key()
        engine_cls._context_window_cache.pop(cache_key, None)
        try:
            ok_resp = SimpleNamespace(status_code=200, json=lambda: payload)
            with patch.object(engine, "_http_get", new=AsyncMock(return_value=ok_resp)) as mock_get:
                ctx = await engine.fetch_context_window()
            assert ctx == expected_ctx
            assert engine.context_window() == expected_ctx
            if expected_headers is None:
                mock_get.assert_awaited_once_with(expected_url, timeout=10.0)
            else:
                mock_get.assert_awaited_once_with(expected_url, headers=expected_headers, timeout=10.0)

            engine_cls._context_window_cache.pop(cache_key, None)
            missing_resp = SimpleNamespace(status_code=200, json=lambda: {"data": []})
            with patch.object(engine, "_http_get", new=AsyncMock(return_value=missing_resp)):
                assert await engine.fetch_context_window() is None

            with patch.object(engine, "_http_get", new=AsyncMock(side_effect=RuntimeError("timeout"))):
                assert await engine.fetch_context_window() is None
        finally:
            engine_cls._context_window_cache.pop(cache_key, None)

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("engine_cls", "model", "none_extra", "level", "expected_extra"),
    [
        (
            CerebrasEngine,
            "gpt-oss-120b",
            {"reasoning_effort": "none"},
            "high",
            {"reasoning_effort": "high", "reasoning_format": "parsed"},
        ),
        (
            GroqEngine,
            "openai/gpt-oss-120b",
            {"reasoning_effort": "none"},
            "high",
            {"reasoning_effort": "high", "reasoning_format": "parsed"},
        ),
        (AzureEngine, "o4-mini", None, "medium", {"reasoning_effort": "medium"}),
        (SambaNovaEngine, "GLM-5.3", None, "high", {"reasoning_effort": "high"}),
        (OllamaChatEngine, "gpt-oss:20b", {"reasoning_effort": "none"}, "high", {"reasoning_effort": "high"}),
        (MistralEngine, "mistral-large-latest", {"reasoning_effort": "none"}, "high", {"reasoning_effort": "high"}),
    ],
)
def test_cloud_engines_reasoning_params_and_stream_options(engine_cls, model, none_extra, level, expected_extra):
    async def _run():
        usage_chunk = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(tool_calls=None, content="ok"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(total_tokens=150, prompt_tokens=120),
        )
        fake_stream = _AsyncChunkStream([usage_chunk])
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_stream)

        engine = engine_cls(client=mock_client, model=model)
        assert engine.format_reasoning_param("auto") is None
        assert engine._build_extra_body(None) is None
        assert engine._build_extra_body(engine.format_reasoning_param("none")) == none_extra
        param = engine.format_reasoning_param(level)
        assert param == level
        assert engine._build_extra_body(param) == expected_extra

        events = [
            ev
            async for ev in engine.stream_chat(
                input_items=[{"role": "user", "content": "hi"}],
                instructions="sys",
                tools=[],
                reasoning_param=param,
            )
        ]
        call_kwargs = mock_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["extra_body"] == expected_extra
        if engine.supports_stream_usage:
            assert call_kwargs["stream_options"] == {"include_usage": True}
        else:
            assert "stream_options" not in call_kwargs
        assert any(isinstance(e, EventUsage) and e.total_tokens == 150 and e.input_tokens == 120 for e in events)
        assert fake_stream.closed is True

    asyncio.run(_run())


def test_chat_engine_streams_structured_thinking_and_text_content_blocks():
    """驗證 MistralEngine / StandardChatCompletionsEngine 可解析結構化 thinking/text 區塊清單。"""

    async def _run():
        chunks = [
            _make_chunk(
                content=[
                    {"type": "thinking", "thinking": [{"type": "text", "text": "step 1 "}]},
                    SimpleNamespace(type="thinking", thinking=[SimpleNamespace(type="text", text="step 2")]),
                ]
            ),
            _make_chunk(
                content=[
                    {"type": "text", "text": "hello "},
                    SimpleNamespace(type="text", text="<think>inner</think>world"),
                    {"type": "unknown_block", "data": "ignored"},
                ],
                finish_reason="stop",
            ),
        ]
        fake_stream = _AsyncChunkStream(chunks)
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_stream)

        engine = MistralEngine(client=mock_client, model="mistral-large-latest")
        events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]

        thinking = [ev.delta for ev in events if isinstance(ev, EventThinking)]
        texts = [ev.delta for ev in events if isinstance(ev, EventText)]
        assert thinking == ["step 1 ", "step 2", "inner"]
        assert texts == ["hello ", "world"]
        assert fake_stream.closed is True

    asyncio.run(_run())


@pytest.mark.parametrize("with_usage_tail", [False, True])
def test_chat_engine_emits_unexpected_eof_without_terminal_finish_reason(with_usage_tail: bool):
    """串流送出部分文字後自然結束（即使含僅有 usage 的尾包），應發出單次 unexpected_eof。"""

    async def _run():
        chunks = [_make_chunk(content="半截回覆內容")]
        if with_usage_tail:
            chunks.append(SimpleNamespace(choices=[], usage={"total_tokens": 25, "prompt_tokens": 15}))
        fake_stream = _AsyncChunkStream(chunks)
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_stream)

        engine = StandardChatCompletionsEngine(client=mock_client, model="gemini-pro")
        events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]

        incomplete = [e for e in events if isinstance(e, EventIncomplete)]
        assert incomplete == [EventIncomplete(reason="unexpected_eof")]
        assert "".join(e.delta for e in events if isinstance(e, EventText)) == "半截回覆內容"
        assert fake_stream.closed is True

    asyncio.run(_run())


def test_chat_engine_stop_without_usage_completes_and_cancel_does_not_emit_eof():
    """明確 stop（無 usage）不得發出 EventIncomplete；取消亦不得改報 unexpected_eof。"""

    async def _run():
        ok_stream = _AsyncChunkStream([_make_chunk(content="完整內容", finish_reason="stop")])
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=ok_stream)
        engine = StandardChatCompletionsEngine(client=mock_client, model="gemini-pro")
        ok_events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]
        assert not any(isinstance(e, EventIncomplete) for e in ok_events)

        cancel_stream = _AsyncChunkStream([_make_chunk(content="取消前片段"), _make_chunk(content="後續片段")])
        mock_client.chat.completions.create = AsyncMock(return_value=cancel_stream)
        cancelled = False

        def _cancel_check() -> bool:
            return cancelled

        cancel_events = []
        async for ev in engine.stream_chat(
            input_items=[],
            instructions="",
            tools=[],
            reasoning_param=None,
            cancel_check=_cancel_check,
        ):
            cancel_events.append(ev)
            if isinstance(ev, EventText):
                cancelled = True

        assert not any(isinstance(e, EventIncomplete) for e in cancel_events)
        assert cancel_stream.closed is True

    asyncio.run(_run())


def test_chat_engine_idle_timeout_reports_stream_opened_stage():
    """串流建立後卡住無任何實質事件時，逾時錯誤應回報 last_event=stream.opened 並關閉串流。"""

    class _HangingStream:
        def __init__(self) -> None:
            self.closed = False

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            await asyncio.sleep(5.0)
            if False:
                yield None

        async def close(self) -> None:
            self.closed = True

    async def _run() -> None:
        fake_stream = _HangingStream()
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_stream)

        engine = StandardChatCompletionsEngine(client=mock_client, model="test-model")
        wrapped = iter_stream_with_idle_timeout(
            engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None),
            0.05,
        )
        with pytest.raises(TimeoutError, match=r"last_event=stream\.opened"):
            async for _ in wrapped:
                pass
        assert fake_stream.closed is True

    asyncio.run(_run())


def test_chat_engine_reports_unhandled_delta_keys_once_and_filters_progress():
    """未知非空 delta 擴充欄位每輪僅上報一次鍵名、不外洩值，且經 idle timeout 過濾後不污染輸出。"""

    class _UnhandledThenHangStream:
        def __init__(self, chunks) -> None:
            self._chunks = list(chunks)
            self.closed = False

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for c in self._chunks:
                yield c
            await asyncio.sleep(5.0)

        async def close(self) -> None:
            self.closed = True

    def _extra_chunk():
        delta = SimpleNamespace(
            tool_calls=None,
            content=None,
            model_extra={"reasoning_details": [{"text": "secret"}], "custom_meta": 1},
        )
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None)

    async def _run() -> None:
        finite_stream = _AsyncChunkStream(
            [_extra_chunk(), _extra_chunk(), _make_chunk(content="ok", finish_reason="stop")]
        )
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=finite_stream)

        engine = StandardChatCompletionsEngine(client=mock_client, model="test-model")
        direct_events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]
        progress = [ev.stage for ev in direct_events if isinstance(ev, EventStreamProgress)]
        assert progress == ["stream.opened", "delta.unhandled:custom_meta,reasoning_details"]
        assert all("secret" not in stage for stage in progress)

        filtered_stream = _AsyncChunkStream(
            [_extra_chunk(), _extra_chunk(), _make_chunk(content="ok", finish_reason="stop")]
        )
        mock_client.chat.completions.create = AsyncMock(return_value=filtered_stream)
        filtered_events = [
            ev
            async for ev in iter_stream_with_idle_timeout(
                engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None),
                1.0,
            )
        ]
        assert filtered_events == [EventText("ok")]

        hanging_stream = _UnhandledThenHangStream([_extra_chunk(), _extra_chunk()])
        mock_client.chat.completions.create = AsyncMock(return_value=hanging_stream)
        wrapped = iter_stream_with_idle_timeout(
            engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None),
            0.05,
        )
        with pytest.raises(TimeoutError, match=r"last_event=delta\.unhandled:custom_meta,reasoning_details"):
            async for _ in wrapped:
                pass
        assert hanging_stream.closed is True

    asyncio.run(_run())


def test_extract_error_payload_and_summary_for_openrouter_upstream_metadata():
    """OpenRouterEngine 應解包 metadata.provider_name 與 metadata.raw，且不外洩至 BaseEngine。"""
    from pocket_agent.engines.base import BaseEngine
    from pocket_agent.engines.openrouter_engine import OpenRouterEngine

    engine = OpenRouterEngine(client=MagicMock(), model="nvidia/nemotron-3-ultra-550b-a55b:free")

    # 1. metadata.raw 為 JSON 字串（含巢狀 error.message / param / code）
    exc_json_raw = Exception("Error code: 400 - Provider returned error")
    exc_json_raw.status_code = 400
    exc_json_raw.code = "400"
    exc_json_raw.body = {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {
            "provider_name": "NVIDIA",
            "raw": (
                '{"error": {"message": "Unknown parameter: stream_options", '
                '"param": "stream_options", "code": "unknown_parameter"}}'
            ),
        },
    }
    parsed, clean = engine.extract_error_payload(exc_json_raw)
    assert isinstance(parsed, dict)
    assert parsed["param"] == "stream_options"
    assert parsed["code"] == "unknown_parameter"
    assert clean == "Provider returned error [NVIDIA]: Unknown parameter: stream_options"
    summary = engine.format_error_summary(exc_json_raw)
    assert summary == "Error code: 400 - Provider returned error [NVIDIA]: Unknown parameter: stream_options"

    # 隔離對照：BaseEngine 與 StandardChatCompletionsEngine 不應解包 OpenRouter metadata.raw
    for other_engine in (
        BaseEngine(client=MagicMock(), model="generic-model"),
        StandardChatCompletionsEngine(client=MagicMock(), model="generic-model"),
    ):
        assert other_engine.extract_error_payload(exc_json_raw)[1] == "Provider returned error"
        assert other_engine.format_error_summary(exc_json_raw) == str(exc_json_raw)

    # 2. metadata.raw 為純文字
    exc_text_raw = Exception("Error code: 400 - Provider returned error")
    exc_text_raw.status_code = 400
    exc_text_raw.body = {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {"provider_name": "DeepInfra", "raw": "Backend overloaded"},
    }
    assert engine.format_error_summary(exc_text_raw) == (
        "Error code: 400 - Provider returned error [DeepInfra]: Backend overloaded"
    )

    # 3. metadata.raw 為 dict 與僅含 metadata.reasons
    exc_dict_raw = Exception("Error code: 400 - Provider returned error")
    exc_dict_raw.status_code = 400
    exc_dict_raw.body = {
        "message": "Provider returned error",
        "metadata": {"provider_name": "Google", "raw": {"error": {"message": "Bad schema"}}},
    }
    assert "Google" in engine.format_error_summary(exc_dict_raw)
    assert "Bad schema" in engine.format_error_summary(exc_dict_raw)

    exc_reasons = Exception("Error code: 400 - Provider returned error")
    exc_reasons.status_code = 400
    exc_reasons.body = {
        "message": "Provider returned error",
        "metadata": {"provider_name": "OpenRouter", "reasons": ["no_endpoints", "data_policy"]},
    }
    assert "no_endpoints, data_policy" in engine.format_error_summary(exc_reasons)

    # 4. 一般無 metadata 錯誤維持原樣
    plain_exc = Exception("Error code: 400 - Bad request payload")
    plain_exc.status_code = 400
    plain_exc.body = {"message": "Bad request payload"}
    assert engine.extract_error_payload(plain_exc)[1] == "Bad request payload"
    assert engine.format_error_summary(plain_exc) == "Error code: 400 - Bad request payload"

    # 5. 包裝於 metadata.raw 的 context overflow 與 tool call 錯誤仍可正確偵測
    ctx_exc = Exception("Error code: 400 - Provider returned error")
    ctx_exc.status_code = 400
    ctx_exc.body = {
        "message": "Provider returned error",
        "metadata": {"provider_name": "NVIDIA", "raw": "maximum context length exceeded"},
    }
    assert engine.is_context_overflow(ctx_exc) is True

    tc_exc = Exception("Error code: 400 - Provider returned error")
    tc_exc.status_code = 400
    tc_exc.body = {
        "message": "Provider returned error",
        "metadata": {"provider_name": "NVIDIA", "raw": "Invalid tool_call_id mapping"},
    }
    assert engine.is_invalid_tool_call_error(tc_exc) is True


def test_openrouter_stream_chat_logs_upstream_error_detail(caplog):
    """OpenRouterEngine.stream_chat 遭遇 400 時，日誌應包含上游供應商與 metadata.raw 細節。"""
    import logging

    from pocket_agent.engines.openrouter_engine import OpenRouterEngine

    async def _run():
        err = Exception("Error code: 400 - Provider returned error")
        err.status_code = 400
        err.body = {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "provider_name": "NVIDIA",
                "raw": '{"error": {"message": "invalid tool schema"}}',
            },
        }
        client = MagicMock()
        client.base_url = "https://openrouter.ai/api/v1"
        client.chat.completions.with_raw_response.create = AsyncMock(side_effect=err)
        engine = OpenRouterEngine(client=client, model="nvidia/nemotron-3-ultra-550b-a55b:free")

        with caplog.at_level(logging.INFO, logger="pocket-agent"):
            with pytest.raises(Exception, match="Provider returned error"):
                async for _ in engine.stream_chat(
                    input_items=[{"role": "user", "content": "hi"}],
                    instructions="",
                    tools=[],
                    reasoning_param=None,
                ):
                    pass

        assert "NVIDIA" in caplog.text
        assert "invalid tool schema" in caplog.text

    asyncio.run(_run())


def test_turn_loop_abort_message_includes_format_error_summary():
    """turn_loop 連續錯誤熔斷時，回傳的最後一次錯誤應顯示上游供應商與 metadata.raw 細節。"""
    from pocket_agent.core.agent import Agent
    from pocket_agent.core.routing import LoopRunOptions
    from pocket_agent.engines.openrouter_engine import OpenRouterEngine

    async def _run():
        err = Exception("Error code: 400 - Provider returned error")
        err.status_code = 400
        err.body = {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "provider_name": "NVIDIA",
                "raw": "unsupported field foo",
            },
        }

        class _FailingOpenRouter(OpenRouterEngine):
            async def stream_chat(self, *args, **kwargs):
                raise err
                yield  # pragma: no cover

        engine = _FailingOpenRouter(
            client=MagicMock(base_url="https://openrouter.ai/api/v1"),
            model="nvidia/nemotron-3-ultra-550b-a55b:free",
        )
        agent = Agent.__new__(Agent)
        agent.model = engine.model
        agent.provider = "openrouter"
        agent.reasoning_effort = "auto"
        agent.max_tool_rounds = 3
        agent.max_stream_retries = 1
        agent.stream_retry_base_sec = 0.0
        agent.history = []
        agent.workspace_dirs = []
        agent.allowed_tools = None
        agent.cancel_requested = False
        agent.total_tokens = 0
        agent.last_images = []
        agent._is_subagent = False
        agent._last_loop_hit_round_limit = False
        agent._turn_committed_steps = False
        agent._turn_aborted_by_budget = False
        agent._phase_signal = None
        agent._safe_read_tools = set()
        agent._auto_route_config = None
        agent.is_sensitive_session = False
        agent.scratch_note_paths = []
        agent.web_research_soft_limit = 6
        agent.web_research_hard_limit = 12
        agent.activity = SimpleNamespace(
            record_file_change=lambda *a, **kw: None,
            record_tool_result=lambda *a, **kw: None,
        )
        agent.on_stream = None
        agent._emit = lambda *a, **kw: None
        agent._build_tools = lambda **kw: []
        agent.get_engine_for_model = lambda model_name=None: engine
        fake_budget = SimpleNamespace(
            effective_input_budget=100_000,
            compact_threshold=80_000,
            compact_and_estimate=lambda *a, **kw: (0, 100),
            estimate_items=lambda *a, **kw: 100,
            snapshot=lambda *a, **kw: SimpleNamespace(used_tokens=100, window=100_000),
        )
        agent._budget = fake_budget
        agent._resolve_budget = lambda engine_override=None: fake_budget
        agent._instructions = lambda *a, **kw: "sys"
        agent._stopped_reply = lambda text="": text

        _, reply = await agent._run_loop(
            options=LoopRunOptions(working_items=[{"role": "user", "content": "hi"}], commit_to_history=False)
        )
        assert "NVIDIA" in reply
        assert "unsupported field foo" in reply

    asyncio.run(_run())


def test_chat_engine_sends_sse_accept_header():
    """Accept 標頭應優先要求 text/event-stream，並保留 application/json 與 */* 以避免嚴格協商端點回 406。"""

    async def _run():
        stream = _AsyncChunkStream([_make_chunk(content="ok", finish_reason="stop")])
        create_mock = AsyncMock(return_value=stream)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock)))
        engine = StandardChatCompletionsEngine(client=client, model="test-model")

        events = [ev async for ev in engine.stream_chat([{"role": "user", "content": "hi"}], "sys", [], None)]

        assert any(isinstance(ev, EventText) and ev.delta == "ok" for ev in events)
        call_kwargs = create_mock.call_args.kwargs
        assert call_kwargs["extra_headers"] == {"Accept": "text/event-stream, application/json;q=0.9, */*;q=0.8"}
        assert "prompt_cache_key" not in call_kwargs

    asyncio.run(_run())


def test_chat_engine_raw_response_sends_sse_accept_header():
    async def _run():
        stream = _AsyncChunkStream([_make_chunk(content="ok", finish_reason="stop")])
        raw_resp = SimpleNamespace(headers={}, parse=lambda: stream)
        raw_create_mock = AsyncMock(return_value=raw_resp)
        completions = SimpleNamespace(
            create=AsyncMock(),
            with_raw_response=SimpleNamespace(create=raw_create_mock),
        )
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        engine = GroqEngine(client=client, model="llama-3.3-70b-versatile")

        events = [ev async for ev in engine.stream_chat([{"role": "user", "content": "hi"}], "sys", [], None)]

        assert any(isinstance(ev, EventText) and ev.delta == "ok" for ev in events)
        call_kwargs = raw_create_mock.call_args.kwargs
        assert call_kwargs["extra_headers"] == {"Accept": "text/event-stream, application/json;q=0.9, */*;q=0.8"}
        assert "prompt_cache_key" not in call_kwargs
        completions.create.assert_not_called()

    asyncio.run(_run())
