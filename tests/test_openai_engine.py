import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from pocket_agent.engines.base import (
    BaseEngine,
    EventIncomplete,
    EventStreamProgress,
    EventText,
    EventThinking,
    EventUsage,
)
from pocket_agent.engines.factory import EngineFactory
from pocket_agent.engines.openai_engine import (
    CodexOAuthQuotaStrategy,
    OpenAIApiQuotaStrategy,
    OpenAIResponsesEngine,
)
from pocket_agent.system.constants import PROVIDER_OPENAI, PROVIDER_OPENAI_API


def _make_fake_jwt(plan_type: str = "business", account_id: str = "acc_123") -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload_dict = {
        "https://api.openai.com/auth": {
            "chatgpt_plan_type": plan_type,
            "chatgpt_account_id": account_id,
        }
    }
    payload = base64.urlsafe_b64encode(json.dumps(payload_dict).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


def test_base_engine_format_reset_time_hint():
    # 1. 傳入未來 120 秒
    hint_sec = BaseEngine.format_reset_time_hint(resets_in_seconds=120)
    assert hint_sec is not None
    assert "重置時間" in hint_sec
    assert "2 分" in hint_sec

    # 2. 傳入未來 epoch 時間戳記
    future_ts = time.time() + 3700
    hint_ts = BaseEngine.format_reset_time_hint(resets_at=future_ts)
    assert hint_ts is not None
    assert "1 小時" in hint_ts

    # 3. 傳入無效值返回 None
    assert BaseEngine.format_reset_time_hint() is None


@pytest.mark.parametrize(
    ("exc_msg", "headers", "body", "expected_parse_parts", "expected_fmt_parts"),
    [
        (
            "Error code: 429 - The usage limit has been reached",
            {"retry-after": "90"},
            None,
            ("API 用量已達上限", "重置時間", "1 分 30 秒"),
            (
                "HTTP 429 Rate Limit Exceeded",
                "伺服器回傳：Error code: 429 - The usage limit has been reached",
                "API 用量已達上限",
                "重置時間",
            ),
        ),
        (
            "The usage limit has been reached",
            "FUTURE_CODEX_RESET",
            None,
            ("API 用量已達上限", "重置時間"),
            (),
        ),
        (
            "Error code: 429 - Rate limit reached",
            None,
            {"error": {"type": "usage_limit_reached", "plan_type": "Plus", "resets_in_seconds": 300}},
            ("方案：Plus", "5 分"),
            (),
        ),
        (
            "Error code: 429 - The usage limit has been reached",
            None,
            "FUTURE_SDK_V3_BODY",
            ("方案：Business", "1 小時 1 分"),
            (
                "伺服器回傳：The usage limit has been reached",
                "💳 **API 用量已達上限** (方案：Business)",
                "⏳ **重置時間**：",
                "1 小時 1 分",
            ),
        ),
    ],
)
def test_openai_engine_parse_api_error_429_variants(
    exc_msg: str, headers, body, expected_parse_parts: tuple[str, ...], expected_fmt_parts: tuple[str, ...]
):
    engine = OpenAIResponsesEngine(client=Mock(), model="gpt-5-codex")
    fake_exc = Exception(exc_msg)
    fake_exc.status_code = 429
    if headers == "FUTURE_CODEX_RESET":
        fake_exc.response = SimpleNamespace(headers={"x-codex-resets-at": str(time.time() + 600)})
    elif headers is not None:
        fake_exc.response = SimpleNamespace(headers=headers)

    if body == "FUTURE_SDK_V3_BODY":
        future_ts = time.time() + 3665
        fake_exc.body = {
            "type": "usage_limit_reached",
            "message": "The usage limit has been reached",
            "plan_type": "business",
            "resets_at": future_ts,
            "resets_in_seconds": 3665,
        }
    elif body is not None:
        fake_exc.body = body

    res = engine.parse_api_error(fake_exc)
    assert res is not None
    for part in expected_parse_parts:
        assert part in res
    if headers == "FUTURE_CODEX_RESET":
        assert "9 分" in res or "10 分" in res

    if expected_fmt_parts:
        formatted = engine.format_api_error(fake_exc)
        for part in expected_fmt_parts:
            assert part in formatted


def test_openai_engine_codex_sliding_window_headers_and_jwt_plan_fallback():
    """測試 AC-2：從 OAuth JWT 提取方案類型，並解析 x-codex-primary/secondary 視窗標頭與複合時間字串。"""
    jwt_token = _make_fake_jwt(plan_type="business")
    fake_client = SimpleNamespace(
        api_key=jwt_token,
        base_url="https://chatgpt.com/backend-api/codex",
    )
    engine = OpenAIResponsesEngine(client=fake_client, model="gpt-5-codex", provider="openai")

    future_ts = time.time() + 7200
    fake_response = SimpleNamespace(
        headers={
            "x-codex-primary-used-percent": "45",
            "x-codex-primary-reset-at": str(future_ts - 3600),
            "x-codex-secondary-used-percent": "100",
            "x-codex-secondary-reset-at": str(future_ts),
        }
    )
    fake_exc = Exception("Error code: 429 - The usage limit has been reached")
    fake_exc.status_code = 429
    fake_exc.response = fake_response

    formatted = engine.format_api_error(fake_exc)
    assert "💳 **API 用量已達上限** (方案：Business)" in formatted
    assert "1 小時 59 分" in formatted or "2 小時 0 分" in formatted

    # 測試標準 OpenAI API 複合時間字串標頭 (例如 "1h30m0s")
    assert BaseEngine.parse_duration_seconds("1h30m0s") == 5400.0
    assert BaseEngine.parse_duration_seconds("6m0s") == 360.0
    assert BaseEngine.parse_duration_seconds("500ms") == 0.5


def test_codex_oauth_wham_usage_async_enrichment_and_get_quota():
    """測試 AC-3：當 429 例外本身缺少重置時間時，非同步透過 /wham/usage 補齊，並支援 get_quota() 額度查詢。"""
    CodexOAuthQuotaStrategy._usage_cache = None
    jwt_token = _make_fake_jwt(plan_type="business")
    fake_client = SimpleNamespace(
        api_key=jwt_token,
        base_url="https://chatgpt.com/backend-api/codex",
    )
    engine = OpenAIResponsesEngine(client=fake_client, model="gpt-5-codex", provider="openai")

    future_ts = time.time() + 1800
    wham_payload = {
        "plan_type": "business",
        "rate_limit": {
            "allowed": False,
            "limit_reached": True,
            "primary_window": {
                "used_percent": 100,
                "limit_window_seconds": 18000,
                "reset_after_seconds": 1800,
                "reset_at": future_ts,
            },
            "secondary_window": {
                "used_percent": 32,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 300000,
                "reset_at": future_ts + 300000,
            },
        },
    }

    fake_resp = Mock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = wham_payload

    mock_http_instance = AsyncMock()
    mock_http_instance.get.return_value = fake_resp
    mock_http_ctx = AsyncMock()
    mock_http_ctx.__aenter__.return_value = mock_http_instance

    fake_exc = Exception("Error code: 429 - The usage limit has been reached")
    fake_exc.status_code = 429

    with patch("httpx.AsyncClient", return_value=mock_http_ctx):
        formatted = asyncio.run(engine.format_api_error_async(fake_exc))
        assert "💳 **API 用量已達上限** (方案：Business)" in formatted
        assert "- Codex 5 小時視窗: 已用 100%" in formatted
        assert "- Codex 7 天週額度視窗: 已用 32%" in formatted
        assert "⏳ **重置時間**：" in formatted
        assert "30 分" in formatted

        quota = asyncio.run(engine.get_quota())
        assert quota.is_supported is True
        assert quota.plan_type == "Business"
        lines = "\n".join(quota.get_display_lines())
        assert "目前訂閱方案: Business" in lines
        assert "Codex 5 小時視窗: 已用 100%" in lines
        assert "Codex 7 天週額度視窗: 已用 32%" in lines


def test_openai_strategy_selection_and_factory_mapping():
    """測試 AC-4：Strategy 依 provider/client 正確分派，且 EngineFactory 支援 openai 與 openai-api。"""
    codex_client = SimpleNamespace(
        api_key=_make_fake_jwt("pro"),
        base_url="https://chatgpt.com/backend-api/codex",
    )
    api_client = SimpleNamespace(
        api_key="sk-proj-123456",
        base_url="https://api.openai.com/v1",
    )

    eng_codex = EngineFactory.create(PROVIDER_OPENAI, codex_client, "gpt-5-codex")
    eng_api = EngineFactory.create(PROVIDER_OPENAI_API, api_client, "gpt-4o")

    assert isinstance(eng_codex, OpenAIResponsesEngine)
    assert isinstance(eng_codex.quota_strategy, CodexOAuthQuotaStrategy)
    assert isinstance(eng_api, OpenAIResponsesEngine)
    assert isinstance(eng_api.quota_strategy, OpenAIApiQuotaStrategy)

    # 驗證嚴格 hostname 比對，防止惡意路徑或偽造後綴網域觸發不完整 URL 子字串比對漏洞
    spoof_path_client = SimpleNamespace(
        api_key="sk-proj-123456",
        base_url="https://evil.example.com/api.openai.com/v1",
    )
    spoof_suffix_client = SimpleNamespace(
        api_key="sk-proj-123456",
        base_url="https://api.openai.com.evil.example.com/v1",
    )
    eng_spoof_path = OpenAIResponsesEngine(client=spoof_path_client, model="gpt-4o", provider=PROVIDER_OPENAI)
    eng_spoof_suffix = OpenAIResponsesEngine(client=spoof_suffix_client, model="gpt-4o", provider=PROVIDER_OPENAI)
    assert isinstance(eng_spoof_path.quota_strategy, CodexOAuthQuotaStrategy)
    assert isinstance(eng_spoof_suffix.quota_strategy, CodexOAuthQuotaStrategy)


def test_openai_engine_fallback_preserves_empty_tools_and_does_not_call_callback():
    """驗證當輪 tools=[] 時，即使發生 model 相關錯誤也不重試、不呼叫 callback。"""

    async def _run():
        fake_exc = Exception("Unknown parameter: 'tools[0].model'")
        fake_exc.status_code = 400
        fake_exc.code = "unknown_parameter"
        fake_exc.param = "tools[0].model"

        mock_client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=fake_exc)))
        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-5-codex")
        callback_spy = Mock(return_value=[{"type": "function", "name": "run_command"}])

        with pytest.raises(Exception, match="Unknown parameter"):
            async for _ in engine.stream_chat(
                input_items=[{"role": "user", "content": "總結"}],
                instructions="請總結",
                tools=[],
                reasoning_param=None,
                build_tools_callback=callback_spy,
            ):
                pass

        assert mock_client.responses.create.call_count == 1
        callback_spy.assert_not_called()

    asyncio.run(_run())


def test_openai_engine_fallback_strips_only_image_model_field_without_mutating_caller_tools(monkeypatch):
    """驗證 image_generation model 參數錯誤僅移除該欄位，且無關錯誤不重試。"""
    from pocket_agent.tools import image as image_mod

    async def _run():
        monkeypatch.setattr(image_mod, "_model_param_ok", True)

        img_param_exc = Exception("Unknown parameter: 'tools[1].model'.")
        img_param_exc.status_code = 400
        img_param_exc.code = "unknown_parameter"
        img_param_exc.param = "tools[1].model"

        class _EmptyStream:
            def __aiter__(self):
                async def _g():
                    if False:
                        yield None

                return _g()

            async def close(self):
                pass

        mock_client = SimpleNamespace(
            responses=SimpleNamespace(create=AsyncMock(side_effect=[img_param_exc, _EmptyStream()]))
        )
        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-5-codex")

        caller_tools = [
            {"type": "function", "name": "read_file"},
            {
                "type": "image_generation",
                "output_format": "png",
                "size": "auto",
                "quality": "auto",
                "model": "gpt-image-2",
            },
        ]
        callback_spy = Mock(
            return_value=[
                {"type": "function", "name": "read_file"},
                {"type": "function", "name": "run_command"},
            ]
        )

        async for _ in engine.stream_chat(
            input_items=[{"role": "user", "content": "畫一張圖"}],
            instructions="test",
            tools=caller_tools,
            reasoning_param=None,
            build_tools_callback=callback_spy,
        ):
            pass

        assert mock_client.responses.create.call_count == 2
        callback_spy.assert_not_called()
        assert image_mod._model_param_ok is False

        # 驗證呼叫端原始清單未被就地修改
        assert caller_tools[1].get("model") == "gpt-image-2"

        # 驗證第二次請求僅移除 image_generation 的 model 欄位，未引入 run_command
        second_call_tools = mock_client.responses.create.call_args_list[1].kwargs["tools"]
        assert second_call_tools == [
            {"type": "function", "name": "read_file"},
            {"type": "image_generation", "output_format": "png", "size": "auto", "quality": "auto"},
        ]

        # 非相關錯誤（例如 model_not_found）即使帶有 image_generation 工具也不得重試
        not_found_exc = Exception("The model 'gpt-99' does not exist")
        not_found_exc.status_code = 400
        not_found_exc.code = "model_not_found"
        mock_client2 = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=not_found_exc)))
        engine2 = OpenAIResponsesEngine(client=mock_client2, model="gpt-99")

        with pytest.raises(Exception, match="does not exist"):
            async for _ in engine2.stream_chat(
                input_items=[{"role": "user", "content": "hi"}],
                instructions="test",
                tools=caller_tools,
                reasoning_param=None,
            ):
                pass
        assert mock_client2.responses.create.call_count == 1

    asyncio.run(_run())


class _ResponsesFakeStream:
    def __init__(self, events):
        self._events = list(events)
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for ev in self._events:
            yield ev

    async def close(self):
        self.closed = True


@pytest.mark.parametrize("with_usage_only_tail", [False, True])
def test_openai_responses_emits_unexpected_eof_without_terminal_event(with_usage_only_tail: bool):
    """Responses 串流送出部分文字後未送 response.completed/done 即結束，應只送出一次 unexpected_eof。"""

    async def _run():
        raw_events = [SimpleNamespace(type="response.output_text.delta", delta="半截摘要")]
        if with_usage_only_tail:
            raw_events.append(
                SimpleNamespace(
                    type="response.usage",
                    response=SimpleNamespace(usage={"total_tokens": 12, "input_tokens": 8, "output_tokens": 4}),
                )
            )
        fake_stream = _ResponsesFakeStream(raw_events)
        mock_client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=fake_stream)))
        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-5-codex")

        events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]
        assert [e for e in events if isinstance(e, EventIncomplete)] == [EventIncomplete(reason="unexpected_eof")]
        assert [e for e in events if isinstance(e, EventText)] == [EventText("半截摘要")]
        assert fake_stream.closed is True

    asyncio.run(_run())


@pytest.mark.parametrize("terminal_type", ["response.completed", "response.done"])
def test_openai_responses_terminal_without_usage_completes_cleanly(terminal_type: str):
    """response.completed / response.done 不附帶 usage 也視為正常完成，不發 unexpected_eof。"""

    async def _run():
        raw_events = [
            SimpleNamespace(type="response.output_text.delta", delta="完整摘要"),
            SimpleNamespace(type=terminal_type, response=SimpleNamespace(usage=None)),
        ]
        fake_stream = _ResponsesFakeStream(raw_events)
        mock_client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=fake_stream)))
        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-5-codex")

        events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]
        assert not any(isinstance(e, EventIncomplete) for e in events)
        assert not any(isinstance(e, EventUsage) for e in events)
        assert [e for e in events if isinstance(e, EventText)] == [EventText("完整摘要")]

    asyncio.run(_run())


@pytest.mark.parametrize("fail_type", ["response.failed", "error", "response.incomplete"])
def test_openai_responses_failure_events_raise_without_eof(fail_type: str):
    """既有的失敗與未完成協定事件仍走例外路徑，不改報 unexpected_eof。"""

    async def _run():
        raw_events = [
            SimpleNamespace(type="response.output_text.delta", delta="部分文字"),
            SimpleNamespace(
                type=fail_type,
                error=SimpleNamespace(message="boom"),
                response=SimpleNamespace(incomplete_details="max_output_tokens"),
            ),
        ]
        fake_stream = _ResponsesFakeStream(raw_events)
        mock_client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=fake_stream)))
        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-5-codex")

        collected = []
        with pytest.raises(RuntimeError):
            async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None):
                collected.append(ev)

        assert not any(isinstance(e, EventIncomplete) for e in collected)
        assert fake_stream.closed is True

    asyncio.run(_run())


def test_openai_responses_cancel_and_partial_tool_call_on_eof():
    """取消時不發 unexpected_eof；半截工具呼叫中斷時不發出 EventToolCallDone。"""

    async def _run():
        # 1. Cancel mid-stream
        cancel_stream = _ResponsesFakeStream(
            [
                SimpleNamespace(type="response.output_text.delta", delta="片段"),
                SimpleNamespace(type="response.output_text.delta", delta="第二段"),
            ]
        )
        mock_client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=cancel_stream)))
        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-5-codex")
        cancelled = False
        cancel_events = []
        async for ev in engine.stream_chat(
            input_items=[],
            instructions="",
            tools=[],
            reasoning_param=None,
            cancel_check=lambda: cancelled,
        ):
            cancel_events.append(ev)
            if isinstance(ev, EventText):
                cancelled = True
        assert not any(isinstance(e, EventIncomplete) for e in cancel_events)

        # 2. Half-sent tool call followed by EOF
        partial_tc_stream = _ResponsesFakeStream(
            [
                SimpleNamespace(
                    type="response.output_item.added",
                    item=SimpleNamespace(type="function_call", call_id="c1", name="read_file", arguments=""),
                ),
                SimpleNamespace(type="response.function_call_arguments.delta", call_id="c1", delta='{"path": '),
            ]
        )
        mock_client2 = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=partial_tc_stream)))
        engine2 = OpenAIResponsesEngine(client=mock_client2, model="gpt-5-codex")
        tc_events = [
            ev async for ev in engine2.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]
        assert [e for e in tc_events if isinstance(e, EventIncomplete)] == [EventIncomplete(reason="unexpected_eof")]
        assert not any(type(e).__name__ == "EventToolCallDone" for e in tc_events)

    asyncio.run(_run())


def test_openai_responses_emits_reasoning_text_and_progress_events():
    """Responses API 應轉發 reasoning_text.delta 並將生命週期／推理項目事件轉為 EventStreamProgress。"""

    async def _run():
        raw_events = [
            SimpleNamespace(type="response.created"),
            SimpleNamespace(type="response.in_progress"),
            SimpleNamespace(type="response.output_item.added", item=SimpleNamespace(type="reasoning")),
            SimpleNamespace(type="response.reasoning_summary_part.added"),
            SimpleNamespace(type="response.reasoning_text.delta", delta="原生推理"),
            SimpleNamespace(type="response.output_item.done", item=SimpleNamespace(type="reasoning")),
            SimpleNamespace(type="response.output_text.delta", delta="正文"),
            SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None)),
        ]
        fake_stream = _ResponsesFakeStream(raw_events)
        mock_client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=fake_stream)))
        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-6.3-astra")

        events = [
            ev async for ev in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None)
        ]
        assert [e.stage for e in events if isinstance(e, EventStreamProgress)] == [
            "response.created",
            "response.in_progress",
            "reasoning.added",
            "response.reasoning_summary_part.added",
            "reasoning.done",
        ]
        assert [e for e in events if isinstance(e, EventThinking)] == [EventThinking("原生推理")]
        assert [e for e in events if isinstance(e, EventText)] == [EventText("正文")]

    asyncio.run(_run())


def test_openai_resolve_stream_idle_timeout_and_request_timeout():
    """high 推理強度應放寬至 300s，並僅對真實 AsyncOpenAI Client 同步調整 per-request timeout。"""
    from openai import NOT_GIVEN, AsyncOpenAI
    from openai import Timeout as OpenAITimeout

    mock_client = SimpleNamespace(base_url="https://api.openai.com/v1")
    engine_mock = OpenAIResponsesEngine(client=mock_client, model="gpt-6.3-astra")

    with patch("pocket_agent.engines.base.get_configured_stream_timeout_sec", return_value=None):
        assert engine_mock.resolve_stream_idle_timeout("high", {"effort": "high", "summary": "auto"}) == 300.0
        assert engine_mock.resolve_stream_idle_timeout("medium", {"effort": "medium", "summary": "auto"}) == 120.0
        assert engine_mock.resolve_stream_idle_timeout("high", NOT_GIVEN) == 120.0
        assert engine_mock._build_request_timeout({"effort": "high", "summary": "auto"}) is None

    with patch("pocket_agent.engines.base.get_configured_stream_timeout_sec", return_value=480.0):
        assert engine_mock.resolve_stream_idle_timeout("high", {"effort": "high", "summary": "auto"}) == 480.0

    real_client = AsyncOpenAI(
        api_key="sk-test",
        timeout=OpenAITimeout(timeout=1800.0, connect=15.0, read=120.0),
    )
    try:
        engine_real = OpenAIResponsesEngine(client=real_client, model="gpt-6.3-astra")
        with patch("pocket_agent.engines.base.get_configured_stream_timeout_sec", return_value=None):
            high_timeout = engine_real._build_request_timeout({"effort": "high", "summary": "auto"})
            assert isinstance(high_timeout, OpenAITimeout)
            assert high_timeout.read == 300.0
            assert high_timeout.connect == 15.0
            assert engine_real._build_request_timeout({"effort": "medium", "summary": "auto"}) is None
    finally:
        asyncio.run(real_client.close())


def test_openai_responses_stream_accept_header_and_prompt_cache_key():
    """驗證 SSE Accept 標頭、prompt_cache_key 與 Codex session_id 標頭注入規則。"""
    from pocket_agent.engines.github_copilot_engine import GitHubCopilotEngine
    from pocket_agent.engines.openai_siwc_engine import OpenAISiwcEngine
    from pocket_agent.system.paths import session_scope

    async def _call(engine):
        fake_stream = _ResponsesFakeStream(
            [SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None))]
        )
        engine.client.responses.create = AsyncMock(return_value=fake_stream)
        async for _ in engine.stream_chat(input_items=[], instructions="", tools=[], reasoning_param=None):
            pass
        return engine.client.responses.create.call_args.kwargs

    def _mock_client(base_url: str):
        return SimpleNamespace(base_url=base_url, responses=SimpleNamespace(create=AsyncMock()))

    async def _run():
        # 1. 無 session_scope 時不送 prompt_cache_key / session_id
        eng_no_sess = OpenAIResponsesEngine(
            client=_mock_client("https://chatgpt.com/backend-api/codex"),
            model="gpt-6.3-astra",
        )
        kw_no_sess = await _call(eng_no_sess)
        assert kw_no_sess["extra_headers"] == {"Accept": "text/event-stream"}
        assert "prompt_cache_key" not in kw_no_sess

        with session_scope("20261228-test-sess"):
            # 2. Codex OAuth
            eng_codex = OpenAIResponsesEngine(
                client=_mock_client("https://chatgpt.com/backend-api/codex"),
                model="gpt-6.3-astra",
            )
            kw_codex = await _call(eng_codex)
            assert kw_codex["prompt_cache_key"] == "20261228-test-sess"
            assert kw_codex["extra_headers"] == {
                "Accept": "text/event-stream",
                "session_id": "20261228-test-sess",
            }

            # 3. OpenAI API & SIWC
            eng_api = OpenAIResponsesEngine(
                client=_mock_client("https://api.openai.com/v1"),
                model="gpt-6.3-astra",
                provider=PROVIDER_OPENAI_API,
            )
            kw_api = await _call(eng_api)
            assert kw_api["prompt_cache_key"] == "20261228-test-sess"
            assert kw_api["extra_headers"] == {"Accept": "text/event-stream"}

            eng_siwc = OpenAISiwcEngine(
                client=_mock_client("https://api.openai.com/v1"),
                model="gpt-6.3-astra",
            )
            kw_siwc = await _call(eng_siwc)
            assert kw_siwc["prompt_cache_key"] == "20261228-test-sess"
            assert kw_siwc["extra_headers"] == {"Accept": "text/event-stream"}

            # 4. GitHub Copilot Responses route: sends Accept, omits prompt_cache_key
            eng_copilot = GitHubCopilotEngine(
                client=_mock_client("https://api.githubcopilot.com"),
                model="gpt-5.4",
            )
            assert eng_copilot._responses_engine is not None
            kw_copilot = await _call(eng_copilot._responses_engine)
            assert "prompt_cache_key" not in kw_copilot
            assert kw_copilot["extra_headers"] == {"Accept": "text/event-stream"}

    asyncio.run(_run())


def test_is_codex_websocket_enabled_parsing():
    """驗證 is_codex_websocket_enabled 預設為 True 且嚴格解析字串布林值。"""
    from pocket_agent.system.config import is_codex_websocket_enabled

    def _mgr(val):
        return SimpleNamespace(get=lambda key, default=None: val)

    assert is_codex_websocket_enabled(_mgr(True)) is True
    assert is_codex_websocket_enabled(_mgr(False)) is False
    assert is_codex_websocket_enabled(_mgr("false")) is False
    assert is_codex_websocket_enabled(_mgr("0")) is False
    assert is_codex_websocket_enabled(_mgr("no")) is False
    assert is_codex_websocket_enabled(_mgr("true")) is True
    assert is_codex_websocket_enabled(_mgr("1")) is True
    assert is_codex_websocket_enabled(_mgr(None)) is True
    assert is_codex_websocket_enabled(_mgr("unknown")) is True


def test_openai_should_use_codex_websocket_guardrails():
    """僅真實 AsyncOpenAI + chatgpt.com + 非空 api_key 且開關啟用時走 Codex WebSocket。"""
    from openai import AsyncOpenAI

    from pocket_agent.engines.github_copilot_engine import GitHubCopilotEngine
    from pocket_agent.engines.openai_siwc_engine import OpenAISiwcEngine

    async def _run():
        codex_client = AsyncOpenAI(
            api_key="eyJ.fake.jwt",
            base_url="https://chatgpt.com/backend-api/codex",
            default_headers={"originator": "pocket-agent", "chatgpt-account-id": "acc_1"},
        )
        api_client = AsyncOpenAI(api_key="sk-test", base_url="https://api.openai.com/v1")
        try:
            eng_codex = OpenAIResponsesEngine(client=codex_client, model="gpt-6.3-astra", provider=PROVIDER_OPENAI)
            eng_api = OpenAIResponsesEngine(client=api_client, model="gpt-6.3-astra", provider=PROVIDER_OPENAI_API)
            eng_mock = OpenAIResponsesEngine(
                client=SimpleNamespace(api_key="eyJ.fake.jwt", base_url="https://chatgpt.com/backend-api/codex"),
                model="gpt-6.3-astra",
            )
            eng_siwc = OpenAISiwcEngine(client=codex_client, model="gpt-6.3-astra")
            eng_copilot = GitHubCopilotEngine(client=codex_client, model="gpt-5.4")

            with patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=True):
                assert eng_codex._should_use_codex_websocket() is True
                assert eng_api._should_use_codex_websocket() is False
                assert eng_mock._should_use_codex_websocket() is False
                assert eng_siwc._should_use_codex_websocket() is False
                assert eng_copilot._responses_engine is not None
                assert eng_copilot._responses_engine._should_use_codex_websocket() is False

            with patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=False):
                assert eng_codex._should_use_codex_websocket() is False

            eng_codex._ws_fallback_to_http = True
            with patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=True):
                assert eng_codex._should_use_codex_websocket() is False
        finally:
            await codex_client.close()
            await api_client.close()

    asyncio.run(_run())


def test_openai_codex_websocket_stream_and_handshake_fallback():
    """驗證 WS 成功消費新進度事件，以及握手失敗自動降級 HTTP SSE 並記住降級狀態。"""
    from openai import AsyncOpenAI

    from pocket_agent.engines.codex_ws import CodexWebSocketAPIError, CodexWebSocketHandshakeError

    async def _run():
        client = AsyncOpenAI(
            api_key="eyJ.fake.jwt",
            base_url="https://chatgpt.com/backend-api/codex",
            default_headers={"originator": "pocket-agent", "chatgpt-account-id": "acc_1"},
        )
        try:
            engine = OpenAIResponsesEngine(client=client, model="gpt-6.3-astra", provider=PROVIDER_OPENAI)
            ws_stream = _ResponsesFakeStream(
                [
                    SimpleNamespace(type="codex.rate_limits"),
                    SimpleNamespace(type="codex.response.metadata"),
                    SimpleNamespace(type="response.output_text.delta", delta="WS"),
                    SimpleNamespace(type="response.metadata"),
                    SimpleNamespace(type="responsesapi.websocket_timing"),
                    SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None)),
                ]
            )
            with (
                patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=True),
                patch(
                    "pocket_agent.engines.openai_engine.open_codex_ws_stream",
                    new=AsyncMock(return_value=ws_stream),
                ) as mock_ws,
            ):
                events = [ev async for ev in engine.stream_chat([], "sys", [], None)]

            assert mock_ws.await_count == 1
            assert [e.stage for e in events if isinstance(e, EventStreamProgress)] == [
                "codex.rate_limits",
                "codex.response.metadata",
                "response.metadata",
                "responsesapi.websocket_timing",
            ]
            assert [e for e in events if isinstance(e, EventText)] == [EventText("WS")]
            assert ws_stream.closed is True

            # 握手失敗自動降級 HTTP，且第二輪直接走 HTTP 不再重試 WS
            http_stream = _ResponsesFakeStream(
                [
                    SimpleNamespace(type="response.output_text.delta", delta="HTTP"),
                    SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None)),
                ]
            )
            with (
                patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=True),
                patch(
                    "pocket_agent.engines.openai_engine.open_codex_ws_stream",
                    new=AsyncMock(side_effect=CodexWebSocketHandshakeError("HTTP 403", status_code=403)),
                ) as mock_ws_fail,
                patch.object(client.responses, "create", new=AsyncMock(return_value=http_stream)) as mock_http,
            ):
                ev1 = [ev async for ev in engine.stream_chat([], "sys", [], None)]
                assert engine._ws_fallback_to_http is True
                ev2 = [ev async for ev in engine.stream_chat([], "sys", [], None)]

            assert mock_ws_fail.await_count == 1
            assert mock_http.await_count == 2
            assert [e for e in ev1 if isinstance(e, EventText)] == [EventText("HTTP")]
            assert [e for e in ev2 if isinstance(e, EventText)] == [EventText("HTTP")]

            # 驗證 WS 結構化 error 事件保留 status_code 與 body，相容既有限流／超載判斷
            err_429 = engine._build_stream_failure_error(
                "error",
                SimpleNamespace(
                    raw_payload={
                        "type": "error",
                        "status": 429,
                        "error": {"code": "usage_limit_reached", "message": "limit"},
                    }
                ),
            )
            assert isinstance(err_429, CodexWebSocketAPIError)
            assert isinstance(err_429, RuntimeError)
            assert engine.is_non_retryable_error(err_429) is True

            err_ctx = engine._build_stream_failure_error(
                "error",
                SimpleNamespace(
                    raw_payload={
                        "type": "error",
                        "status": 400,
                        "error": {"code": "context_length_exceeded", "message": "context length exceeded"},
                    }
                ),
            )
            assert engine.is_context_overflow(err_ctx) is True
        finally:
            await client.close()

    asyncio.run(_run())


def test_openai_ws_error_without_status_infers_non_retryable_and_overflow():
    """WS 錯誤事件缺少 HTTP status 時，應依語意推導 429/400 並正確支援限流提示與超載偵測。"""
    engine = OpenAIResponsesEngine(
        client=SimpleNamespace(base_url="https://chatgpt.com/backend-api/codex"),
        model="gpt-6.3-astra",
        provider=PROVIDER_OPENAI,
    )

    err_limit = engine._build_stream_failure_error(
        "error",
        SimpleNamespace(
            raw_payload={
                "type": "error",
                "error": {"message": "The usage limit has been reached"},
            }
        ),
    )
    assert err_limit.status_code == 429
    assert engine.is_non_retryable_error(err_limit) is True
    hint = engine.parse_api_error(err_limit)
    assert hint is not None
    assert "API 用量已達上限" in hint

    err_ctx_failed = engine._build_stream_failure_error(
        "response.failed",
        SimpleNamespace(
            raw_payload={
                "type": "response.failed",
                "response": {
                    "error": {
                        "code": "context_length_exceeded",
                        "message": "Your input exceeds the context window.",
                    }
                },
            }
        ),
    )
    assert err_ctx_failed.status_code == 400
    assert engine.is_context_overflow(err_ctx_failed) is True
    assert err_ctx_failed.body == {
        "error": {
            "code": "context_length_exceeded",
            "message": "Your input exceeds the context window.",
        }
    }

    err_str_status = engine._build_stream_failure_error(
        "error",
        SimpleNamespace(
            raw_payload={
                "type": "error",
                "status": "429",
                "error": {"message": "slow down"},
            }
        ),
    )
    assert err_str_status.status_code == 429
    assert engine.is_non_retryable_error(err_str_status) is True


def test_openai_ws_handshake_429_raises_api_error_without_http_fallback():
    """WS 握手直接回 429 時應保留標頭與本文、不永久降級 HTTP，並產出含視窗明細的一致訊息。"""
    from openai import AsyncOpenAI

    from pocket_agent.engines.codex_ws import CodexWebSocketAPIError, CodexWebSocketHandshakeError

    CodexOAuthQuotaStrategy._usage_cache = None

    async def _run():
        jwt_token = _make_fake_jwt(plan_type="business")
        client = AsyncOpenAI(
            api_key=jwt_token,
            base_url="https://chatgpt.com/backend-api/codex",
            default_headers={"originator": "pocket-agent", "chatgpt-account-id": "acc_1"},
        )
        future_ts = time.time() + 1800
        wham_payload = {
            "plan_type": "business",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 100,
                    "reset_after_seconds": 1800,
                    "reset_at": future_ts,
                },
                "secondary_window": {
                    "used_percent": 40,
                    "reset_after_seconds": 300000,
                    "reset_at": future_ts + 300000,
                },
            },
        }
        fake_resp = Mock(status_code=200)
        fake_resp.json.return_value = wham_payload
        mock_http_instance = AsyncMock()
        mock_http_instance.get.return_value = fake_resp
        mock_http_ctx = AsyncMock()
        mock_http_ctx.__aenter__.return_value = mock_http_instance

        try:
            engine = OpenAIResponsesEngine(client=client, model="gpt-6.3-astra", provider=PROVIDER_OPENAI)
            ws_err = CodexWebSocketHandshakeError(
                "WebSocket 握手失敗：HTTP/1.1 429 Too Many Requests",
                status_code=429,
                headers={"x-codex-primary-used-percent": "100"},
                body_text='{"error": {"message": "The usage limit has been reached"}}',
            )
            with (
                patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=True),
                patch(
                    "pocket_agent.engines.openai_engine.open_codex_ws_stream",
                    new=AsyncMock(side_effect=ws_err),
                ),
                patch.object(client.responses, "create", new=AsyncMock()) as mock_http_create,
            ):
                with pytest.raises(CodexWebSocketAPIError) as exc_info:
                    async for _ in engine.stream_chat([], "sys", [], None):
                        pass

            err = exc_info.value
            assert err.status_code == 429
            assert engine.is_non_retryable_error(err) is True
            assert engine._ws_fallback_to_http is False
            mock_http_create.assert_not_called()

            with patch("httpx.AsyncClient", return_value=mock_http_ctx):
                formatted = await engine.format_api_error_async(err)
            assert "HTTP 429 Rate Limit Exceeded" in formatted
            assert "伺服器回傳：The usage limit has been reached" in formatted
            assert "💳 **API 用量已達上限** (方案：Business)" in formatted
            assert "- Codex 5 小時視窗: 已用 100%" in formatted
            assert "- Codex 7 天週額度視窗: 已用 40%" in formatted
            assert "⏳ **重置時間**：" in formatted
        finally:
            await client.close()

    asyncio.run(_run())


def test_openai_ws_send_error_does_not_fallback_to_http_or_auto_retry():
    """WS 請求送出後發生 CodexWebSocketSendError 時，不得降級 HTTP SSE 亦不得由 TurnLoopRunner 自動重試。"""
    from openai import AsyncOpenAI

    from pocket_agent.core.agent import Agent
    from pocket_agent.engines.codex_ws import CodexWebSocketSendError

    async def _run():
        client = AsyncOpenAI(
            api_key="eyJ.fake.jwt",
            base_url="https://chatgpt.com/backend-api/codex",
            default_headers={"originator": "pocket-agent", "chatgpt-account-id": "acc_1"},
        )
        try:
            engine = OpenAIResponsesEngine(client=client, model="gpt-6.3-astra", provider=PROVIDER_OPENAI)
            with (
                patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=True),
                patch(
                    "pocket_agent.engines.openai_engine.open_codex_ws_stream",
                    new=AsyncMock(side_effect=CodexWebSocketSendError("drain failed")),
                ) as mock_ws,
                patch.object(client.responses, "create", new=AsyncMock()) as mock_http_create,
            ):
                with pytest.raises(CodexWebSocketSendError):
                    async for _ in engine.stream_chat([], "sys", [], None):
                        pass

            assert mock_ws.await_count == 1
            assert mock_http_create.await_count == 0
            assert engine._ws_fallback_to_http is False

            # 驗證 TurnLoopRunner 也不會對 retryable=False 的送出後例外自動重試
            mock_mcp = Mock()
            mock_mcp.openai_tools.return_value = []
            mock_mcp.list_lazy_activatable_servers.return_value = []
            agent = Agent(client=client, mcp=mock_mcp, model="gpt-6.3-astra", provider=PROVIDER_OPENAI)
            agent.max_stream_retries = 3
            agent.stream_retry_base_sec = 0.0
            stream_calls = 0

            async def _failing_stream(*_args, **_kwargs):
                nonlocal stream_calls
                stream_calls += 1
                raise CodexWebSocketSendError("drain failed after write")
                yield  # pragma: no cover

            agent.engine.stream_chat = _failing_stream  # type: ignore[method-assign]
            with pytest.raises(CodexWebSocketSendError):
                await agent.chat("hello")
            assert stream_calls == 1
        finally:
            await client.close()

    asyncio.run(_run())


def test_openai_codex_ws_fallback_shared_across_engines_on_same_client():
    """共用同一 AsyncOpenAI client 的 Planner／Executor 引擎應共享 WebSocket 降級狀態，不影響其他 client。"""
    from openai import AsyncOpenAI

    from pocket_agent.engines.codex_ws import CodexWebSocketHandshakeError

    async def _run():
        shared_client = AsyncOpenAI(
            api_key="eyJ.fake.jwt",
            base_url="https://chatgpt.com/backend-api/codex",
            default_headers={"originator": "pocket-agent", "chatgpt-account-id": "acc_1"},
        )
        other_client = AsyncOpenAI(
            api_key="eyJ.fake.jwt",
            base_url="https://chatgpt.com/backend-api/codex",
            default_headers={"originator": "pocket-agent", "chatgpt-account-id": "acc_2"},
        )
        try:
            planner_eng = OpenAIResponsesEngine(
                client=shared_client,
                model="gpt-6.3-astra",
                provider=PROVIDER_OPENAI,
            )
            executor_eng = OpenAIResponsesEngine(
                client=shared_client,
                model="gpt-6.2-sol",
                provider=PROVIDER_OPENAI,
            )
            other_eng = OpenAIResponsesEngine(
                client=other_client,
                model="gpt-6.3-astra",
                provider=PROVIDER_OPENAI,
            )

            http_stream = _ResponsesFakeStream(
                [
                    SimpleNamespace(type="response.output_text.delta", delta="HTTP"),
                    SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None)),
                ]
            )
            with (
                patch("pocket_agent.engines.openai_engine.is_codex_websocket_enabled", return_value=True),
                patch(
                    "pocket_agent.engines.openai_engine.open_codex_ws_stream",
                    new=AsyncMock(side_effect=CodexWebSocketHandshakeError("HTTP 403", status_code=403)),
                ) as mock_ws_fail,
                patch.object(shared_client.responses, "create", new=AsyncMock(return_value=http_stream)) as mock_http,
            ):
                _ = [ev async for ev in planner_eng.stream_chat([], "sys", [], None)]
                assert planner_eng._ws_fallback_to_http is True
                assert executor_eng._should_use_codex_websocket() is False
                assert other_eng._should_use_codex_websocket() is True

                _ = [ev async for ev in executor_eng.stream_chat([], "sys", [], None)]

            assert mock_ws_fail.await_count == 1
            assert mock_http.await_count == 2
        finally:
            await shared_client.close()
            await other_client.close()

    asyncio.run(_run())
