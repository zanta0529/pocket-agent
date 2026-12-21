"""離線驗證每顆模型的 reasoning_effort 雙層自動偵測、快取粒度與單次顯式降級。"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai import NOT_GIVEN

from pocket_agent.core.agent import Agent
from pocket_agent.core.routing import AutoRouteConfig, LoopRunOptions, RoleModelConfig
from pocket_agent.engines.base import BaseEngine, EventText, EventUsage
from pocket_agent.engines.mistral_engine import MistralEngine
from pocket_agent.engines.ollama_engine import OllamaChatEngine
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.engines.openrouter_engine import OpenRouterEngine
from pocket_agent.system.i18n import set_locale


class _FakeHttpError(Exception):
    def __init__(self, status_code: int, message: str, *, code: str | None = None, param: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.param = param
        err_dict: dict[str, object] = {"message": message}
        if code is not None:
            err_dict["code"] = code
        if param is not None:
            err_dict["param"] = param
        self.body = {"error": err_dict}


@pytest.fixture(autouse=True)
def _isolate_engine_caches(monkeypatch):
    monkeypatch.setattr(BaseEngine, "_reasoning_capability_cache", {})
    monkeypatch.setattr(BaseEngine, "_context_window_cache", {})
    set_locale("zh_TW")
    yield
    set_locale("zh_TW")


def _make_agent(engine, *, model: str, provider: str = "mistral", effort: str = "high") -> Agent:
    agent = Agent.__new__(Agent)
    agent.model = model
    agent.provider = provider
    agent.reasoning_effort = effort
    agent.max_tool_rounds = 5
    agent.max_stream_retries = 3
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
    return agent


def test_ollama_show_metadata_records_reasoning_capabilities(monkeypatch):
    async def _run():
        client = SimpleNamespace(base_url="http://localhost:11434/v1")

        # 1. 非思考模型：capabilities 不含 thinking
        non_think_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "capabilities": ["completion", "tools"],
                "model_info": {"llama.context_length": 131072},
            },
        )
        fake_http = MagicMock()
        fake_http.__aenter__ = AsyncMock(return_value=fake_http)
        fake_http.__aexit__ = AsyncMock(return_value=False)
        fake_http.post = AsyncMock(return_value=non_think_resp)
        monkeypatch.setattr("httpx.AsyncClient", lambda **kw: fake_http)

        eng_non_think = OllamaChatEngine(client=client, model="llama3.2:latest")
        assert await eng_non_think.fetch_context_window() == 131072
        assert eng_non_think.resolve_reasoning_param("high") is None

        # 2. 僅支援 low/medium/high（不支援 none）的模型
        tiers_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "capabilities": ["completion", "thinking"],
                "thinking": {"values": ["low", "medium", "high"]},
                "model_info": {"gptoss.context_length": 65536},
            },
        )
        fake_http.post = AsyncMock(return_value=tiers_resp)
        eng_tiers = OllamaChatEngine(client=client, model="gpt-oss:20b")
        assert await eng_tiers.fetch_context_window() == 65536
        assert eng_tiers.resolve_reasoning_param("high") == "high"
        assert eng_tiers.resolve_reasoning_param("none") is None

        # 3. 布林開關思考模型：[False, True] -> 支援 none 與 high
        bool_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "capabilities": ["completion", "thinking"],
                "thinking": {"values": [False, True]},
                "model_info": {"qwen3.context_length": 32768},
            },
        )
        fake_http.post = AsyncMock(return_value=bool_resp)
        eng_bool = OllamaChatEngine(client=client, model="qwen3:8b")
        assert await eng_bool.fetch_context_window() == 32768
        assert eng_bool.resolve_reasoning_param("none") == "none"
        assert eng_bool.resolve_reasoning_param("high") == "high"

        # 4. 舊版端點未回傳 capabilities：保持未知（不誤鎖）
        legacy_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {"model_info": {"llama.context_length": 8192}},
        )
        fake_http.post = AsyncMock(return_value=legacy_resp)
        eng_legacy = OllamaChatEngine(client=client, model="legacy-model:latest")
        assert await eng_legacy.fetch_context_window() == 8192
        assert eng_legacy.get_reasoning_capability() is None
        assert eng_legacy.resolve_reasoning_param("high") == "high"

    asyncio.run(_run())


def test_openrouter_models_metadata_records_reasoning_capability():
    async def _run():
        client = SimpleNamespace(api_key="sk-test", base_url="https://openrouter.ai/api/v1")
        models_payload = {
            "data": [
                {
                    "id": "meta-llama/llama-3.3-70b-instruct",
                    "context_length": 131072,
                    "supported_parameters": ["tools", "temperature"],
                },
                {
                    "id": "deepseek/deepseek-r1",
                    "context_length": 64000,
                    "supported_parameters": ["reasoning", "tools"],
                },
            ]
        }
        fake_resp = SimpleNamespace(status_code=200, json=lambda: models_payload)

        eng_plain = OpenRouterEngine(client=client, model="meta-llama/llama-3.3-70b-instruct")
        eng_plain._http_get = AsyncMock(return_value=fake_resp)
        assert await eng_plain.fetch_context_window() == 131072
        assert eng_plain.resolve_reasoning_param("high") is None

        eng_reason = OpenRouterEngine(client=client, model="deepseek/deepseek-r1")
        eng_reason._http_get = AsyncMock(return_value=fake_resp)
        assert await eng_reason.fetch_context_window() == 64000
        assert eng_reason.resolve_reasoning_param("high") == {"effort": "high"}

    asyncio.run(_run())


def test_classify_and_calibrate_reasoning_errors_and_ttl():
    ollama_eng = OllamaChatEngine(client=SimpleNamespace(base_url="http://localhost:11434/v1"), model="llama3.2")
    err_ollama = _FakeHttpError(400, "registry.ollama.ai/library/llama3.2:latest does not support thinking")
    assert ollama_eng.calibrate_reasoning_capability_from_error(err_ollama, "high") == "model"
    assert ollama_eng.resolve_reasoning_param("high") is None
    assert ollama_eng.resolve_reasoning_param("low") is None

    openai_client = SimpleNamespace(base_url="https://api.openai.com/v1")
    oai_gpt4o = OpenAIResponsesEngine(client=openai_client, model="gpt-4o")
    err_oai_model = _FakeHttpError(
        400,
        "Unsupported parameter: 'reasoning' is not supported with this model.",
        code="unsupported_parameter",
        param="reasoning",
    )
    assert oai_gpt4o.calibrate_reasoning_capability_from_error(err_oai_model, "high") == "model"
    resolved_auto = oai_gpt4o.resolve_reasoning_param("high")
    assert resolved_auto is NOT_GIVEN
    assert oai_gpt4o.is_reasoning_param_active(resolved_auto) is False

    oai_o3 = OpenAIResponsesEngine(client=openai_client, model="o3")
    err_oai_none = _FakeHttpError(
        400,
        "Unsupported value: 'reasoning.effort' does not support 'none' with this model. "
        "Supported values are: 'low', 'medium', and 'high'.",
        code="unsupported_value",
        param="reasoning.effort",
    )
    assert oai_o3.calibrate_reasoning_capability_from_error(err_oai_none, "none") == "effort"
    assert oai_o3.is_reasoning_effort_supported("none") is False
    assert oai_o3.resolve_reasoning_param("high") == {"effort": "high", "summary": "auto"}

    mistral_client = SimpleNamespace(base_url="https://api.mistral.ai/v1")
    mis_plain = MistralEngine(client=mistral_client, model="mistral-small-latest")
    err_mis_model = _FakeHttpError(
        422,
        "Extra inputs are not permitted: reasoning_effort",
        code="validation_error",
        param="reasoning_effort",
    )
    assert mis_plain.calibrate_reasoning_capability_from_error(err_mis_model, "high") == "model"
    assert mis_plain.resolve_reasoning_param("high") is None

    mis_reason = MistralEngine(client=mistral_client, model="magistral-medium-latest")
    err_mis_none = _FakeHttpError(
        400,
        "Invalid value for reasoning_effort: 'none' is not supported; expected one of ['high']",
        code="3051",
        param="reasoning_effort",
    )
    assert mis_reason.calibrate_reasoning_capability_from_error(err_mis_none, "none") == "effort"
    assert mis_reason.resolve_reasoning_param("none") is None
    assert mis_reason.resolve_reasoning_param("high") == "high"

    # 非推理相關錯誤不應觸發降級與快取
    fresh_eng = MistralEngine(client=mistral_client, model="codestral-latest")
    for non_reasoning_err in (
        _FakeHttpError(400, "This model's maximum context length is 32768 tokens"),
        _FakeHttpError(400, "No tool output found for function_call call_1"),
        _FakeHttpError(400, "The model does not exist", code="model_not_found"),
        _FakeHttpError(400, "Invalid JSON payload"),
        _FakeHttpError(429, "Rate limit exceeded for reasoning_effort"),
        _FakeHttpError(500, "Internal server error regarding reasoning_effort"),
    ):
        assert fresh_eng.calibrate_reasoning_capability_from_error(non_reasoning_err, "high") is None
    assert fresh_eng.get_reasoning_capability() is None

    # TTL 過期後應重新允許探測
    fresh_eng.record_reasoning_capability(supported=False, ttl=-1.0)
    assert fresh_eng.get_reasoning_capability() is None
    assert fresh_eng.resolve_reasoning_param("high") == "high"


def test_agent_run_loop_retries_without_reasoning_on_400_and_skips_next_turn():
    """首次遇不支援 reasoning_effort 的 HTTP 400 時，發出系統通知並無參數重送一次，下一輪自動略過。"""

    async def _run():
        sent_params: list[object] = []

        class _FakeMistral(MistralEngine):
            async def stream_chat(self, input_items, instructions, tools, reasoning_param, **kwargs):
                sent_params.append(reasoning_param)
                if reasoning_param is not None:
                    raise _FakeHttpError(
                        400,
                        "reasoning_effort is not supported for this model",
                        code="unsupported_parameter",
                        param="reasoning_effort",
                    )
                yield EventText("ok-fallback")
                yield EventUsage(total_tokens=15, input_tokens=10)

        engine = _FakeMistral(
            client=SimpleNamespace(base_url="https://api.mistral.ai/v1"),
            model="mistral-small-latest",
        )
        agent = _make_agent(engine, model="mistral-small-latest", provider="mistral", effort="high")
        emitted: list[tuple[str, object]] = []
        agent._emit = lambda kind, data=None: emitted.append((kind, data))

        # 第一輪：先送 "high" 被拒 → 印出 zh_TW 系統通知 → 單次無參數重送成功
        items1 = [{"role": "user", "content": "hi"}]
        _, reply1 = await agent._run_loop(options=LoopRunOptions(working_items=items1, commit_to_history=False))
        assert reply1 == "ok-fallback"
        assert sent_params == ["high", None]
        assert not any(isinstance(m, dict) and "[System Error]" in str(m.get("content", "")) for m in items1)
        sys_notices = [data for kind, data in emitted if kind == "system"]
        assert len(sys_notices) == 1
        assert "mistral-small-latest" in str(sys_notices[0])
        assert not any(kind == "thinking" and "連線異常" in str(data) for kind, data in emitted)

        # 第二輪：快取已命中 → 直接略過 reasoning_param，無二次 400、無重複通知
        emitted.clear()
        sent_params.clear()
        items2 = [{"role": "user", "content": "hi again"}]
        _, reply2 = await agent._run_loop(options=LoopRunOptions(working_items=items2, commit_to_history=False))
        assert reply2 == "ok-fallback"
        assert sent_params == [None]
        assert [data for kind, data in emitted if kind == "system"] == []

        # 驗證英文語系通知
        BaseEngine._reasoning_capability_cache.clear()
        set_locale("en_US")
        emitted.clear()
        sent_params.clear()
        items3 = [{"role": "user", "content": "hello"}]
        _, reply3 = await agent._run_loop(options=LoopRunOptions(working_items=items3, commit_to_history=False))
        assert reply3 == "ok-fallback"
        en_notices = [str(data) for kind, data in emitted if kind == "system"]
        assert len(en_notices) == 1
        assert "does not support reasoning_effort" in en_notices[0]

    asyncio.run(_run())


def test_agent_run_loop_openai_responses_and_effort_only_and_midstream_guard():
    async def _run():
        # 1. OpenAIResponsesEngine 使用 NOT_GIVEN 降級重送
        oai_sent: list[object] = []

        class _FakeOpenAI(OpenAIResponsesEngine):
            async def stream_chat(self, input_items, instructions, tools, reasoning_param, **kwargs):
                oai_sent.append(reasoning_param)
                if reasoning_param is not NOT_GIVEN:
                    raise _FakeHttpError(
                        400,
                        "Unsupported parameter: 'reasoning' is not supported with this model.",
                        code="unsupported_parameter",
                        param="reasoning",
                    )
                yield EventText("gpt4o-ok")

        oai_eng = _FakeOpenAI(client=SimpleNamespace(base_url="https://api.openai.com/v1"), model="gpt-4o")
        oai_agent = _make_agent(oai_eng, model="gpt-4o", provider="openai-api", effort="high")
        _, reply_oai = await oai_agent._run_loop(
            options=LoopRunOptions(working_items=[{"role": "user", "content": "hi"}], commit_to_history=False)
        )
        assert reply_oai == "gpt4o-ok"
        assert oai_sent[0] == {"effort": "high", "summary": "auto"}
        assert oai_sent[1] is NOT_GIVEN

        # 2. 僅拒絕 "none" 時，後續 "high" 仍可正常送出
        mis_sent: list[object] = []

        class _FakeEffortOnly(MistralEngine):
            async def stream_chat(self, input_items, instructions, tools, reasoning_param, **kwargs):
                mis_sent.append(reasoning_param)
                if reasoning_param == "none":
                    raise _FakeHttpError(
                        400,
                        "Invalid value for reasoning_effort: 'none' is not supported",
                        code="invalid_value",
                        param="reasoning_effort",
                    )
                yield EventText("effort-ok")

        eff_eng = _FakeEffortOnly(
            client=SimpleNamespace(base_url="https://api.mistral.ai/v1"),
            model="magistral-medium-latest",
        )
        eff_agent = _make_agent(eff_eng, model="magistral-medium-latest", provider="mistral", effort="none")
        _, reply_none = await eff_agent._run_loop(
            options=LoopRunOptions(working_items=[{"role": "user", "content": "hi"}], commit_to_history=False)
        )
        assert reply_none == "effort-ok"
        assert mis_sent == ["none", None]

        mis_sent.clear()
        eff_agent.reasoning_effort = "high"
        _, reply_high = await eff_agent._run_loop(
            options=LoopRunOptions(working_items=[{"role": "user", "content": "hi"}], commit_to_history=False)
        )
        assert reply_high == "effort-ok"
        assert mis_sent == ["high"]

        # 3. 若已開始輸出串流文字才發生 400，不可觸發推理降級重送
        mid_sent: list[object] = []

        class _FakeMidStreamErr(MistralEngine):
            async def stream_chat(self, input_items, instructions, tools, reasoning_param, **kwargs):
                mid_sent.append(reasoning_param)
                yield EventText("partial-")
                raise _FakeHttpError(
                    400,
                    "reasoning_effort is not supported",
                    code="unsupported_parameter",
                    param="reasoning_effort",
                )

        mid_eng = _FakeMidStreamErr(
            client=SimpleNamespace(base_url="https://api.mistral.ai/v1"),
            model="mid-err-model",
        )
        mid_agent = _make_agent(mid_eng, model="mid-err-model", provider="mistral", effort="high")
        mid_agent.max_stream_retries = 1
        _, reply_mid = await mid_agent._run_loop(
            options=LoopRunOptions(working_items=[{"role": "user", "content": "hi"}], commit_to_history=False)
        )
        assert "連續發生太多次執行錯誤" in reply_mid
        assert mid_eng.get_reasoning_capability() is None

        # 4. Auto-Route 模型隔離：Executor 降級不影響 Planner
        client = SimpleNamespace(base_url="https://api.mistral.ai/v1")
        planner_eng = MistralEngine(client=client, model="magistral-medium-latest")
        executor_eng = MistralEngine(client=client, model="mistral-small-latest")
        _ = AutoRouteConfig(
            provider="mistral",
            planner=RoleModelConfig(model="magistral-medium-latest", reasoning_effort="high"),
            executor=RoleModelConfig(model="mistral-small-latest", reasoning_effort="high"),
        )
        executor_eng.calibrate_reasoning_capability_from_error(
            _FakeHttpError(400, "reasoning_effort is not supported for this model"),
            "high",
        )
        assert executor_eng.resolve_reasoning_param("high") is None
        assert planner_eng.resolve_reasoning_param("high") == "high"
        assert time.time() < executor_eng.get_reasoning_capability().expire_ts

    asyncio.run(_run())


def test_openrouter_upstream_reasoning_error_triggers_fallback_and_mandatory_effort():
    """OpenRouter 將推理參數錯誤包在 metadata.raw 時，應正確分類並觸發單次無參數降級重送。"""

    def _make_or_err(raw: str) -> Exception:
        err = Exception("Error code: 400 - Provider returned error")
        err.status_code = 400
        err.code = "400"
        err.body = {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {"provider_name": "NVIDIA", "raw": raw},
        }
        return err

    async def _run():
        # 1. 上游以 JSON 拒絕 reasoning_effort（頂層 code=400 不得遮蔽內層 code）
        sent_params: list[object] = []

        class _FakeOpenRouterModelErr(OpenRouterEngine):
            async def stream_chat(self, input_items, instructions, tools, reasoning_param, **kwargs):
                sent_params.append(reasoning_param)
                if reasoning_param is not None:
                    raise _make_or_err(
                        '{"error": {"message": "enable_thinking is not supported for this model", '
                        '"param": "enable_thinking", "code": "unsupported_parameter"}}'
                    )
                yield EventText("openrouter-fallback-ok")

        client = SimpleNamespace(base_url="https://openrouter.ai/api/v1")
        or_eng = _FakeOpenRouterModelErr(client=client, model="nvidia/nemotron-3-ultra-550b-a55b:free")
        agent = _make_agent(or_eng, model=or_eng.model, provider="openrouter", effort="high")

        _, reply = await agent._run_loop(
            options=LoopRunOptions(working_items=[{"role": "user", "content": "hi"}], commit_to_history=False)
        )
        assert reply == "openrouter-fallback-ok"
        assert sent_params == [{"effort": "high"}, None]
        assert or_eng.resolve_reasoning_param("high") is None

        # 2. 上游以純文字回報 Reasoning is mandatory（effort="none" 時僅排除 none，不誤鎖 high）
        mandatory_eng = OpenRouterEngine(client=client, model="some/mandatory-reasoning-model")
        mandatory_err = _make_or_err("Reasoning is mandatory for this endpoint and cannot be disabled")
        assert mandatory_eng.calibrate_reasoning_capability_from_error(mandatory_err, "none") == "effort"
        assert mandatory_eng.is_reasoning_effort_supported("none") is False
        assert mandatory_eng.resolve_reasoning_param("high") == {"effort": "high"}

    asyncio.run(_run())
