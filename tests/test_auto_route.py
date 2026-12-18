"""離線測試：Auto-Route 雙模型自動路由、GeminiEngine 推理參數、CLI 選單與階段渲染。"""

import asyncio
import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text
from rich.cells import cell_len
from rich.console import Console

from pocket_agent.core.agent import Agent
from pocket_agent.core.routing import (
    HANDOFF_TO_EXECUTOR_SCHEMA,
    AutoRouteConfig,
    RoleModelConfig,
    build_executor_instructions,
    build_planner_instructions,
    detect_planner_missing_tool_excuse,
    is_auto_route_enabled,
    load_auto_route_profile,
    resolve_auto_route_max_rounds,
    save_auto_route_profile,
    set_auto_route_enabled,
)
from pocket_agent.engines.base import (
    EventText,
    EventThinking,
    EventToolCallDone,
    EventToolCallStart,
    EventUsage,
)
from pocket_agent.engines.factory import EngineFactory
from pocket_agent.engines.gemini_engine import GeminiEngine
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.frontend.cli.commands import CommandHandler
from pocket_agent.frontend.cli.render import CliRenderer, toolbar
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.system.config import ConfigManager
from pocket_agent.system.constants import (
    AUTO_ROUTE_HANDOFF_TOOL,
    AUTO_ROUTE_REPORT_TOOL,
    DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS,
    DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS,
    PROVIDER_GEMINI,
    PROVIDER_GEMINI_OAUTH,
    PROVIDER_MISTRAL,
    PROVIDER_OLLAMA,
    PROVIDER_OLLAMACLOUD,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPATIBLE,
)
from pocket_agent.system.i18n import t


def _make_dummy_mcp() -> MagicMock:
    mcp = MagicMock()
    mcp.openai_tools.return_value = []
    mcp.list_tools.return_value = []
    mcp.is_sensitive_tool.return_value = False
    return mcp


def test_auto_route_config_validation_and_same_model_allowed():
    cfg = AutoRouteConfig(
        provider=PROVIDER_GEMINI,
        planner=RoleModelConfig(model="gemini-4-neon", reasoning_effort="high"),
        executor=RoleModelConfig(model="gemini-4-neon", reasoning_effort="low"),
    )
    assert cfg.provider == PROVIDER_GEMINI
    assert cfg.planner.model == "gemini-4-neon"
    assert cfg.executor.model == "gemini-4-neon"
    assert cfg.planner.reasoning_effort == "high"
    assert cfg.executor.reasoning_effort == "low"

    with pytest.raises(ValueError, match="供應商"):
        AutoRouteConfig(
            provider="unknown-provider",
            planner=RoleModelConfig(model="m1", reasoning_effort="high"),
            executor=RoleModelConfig(model="m2", reasoning_effort="medium"),
        )

    with pytest.raises(ValueError, match="模型名稱"):
        RoleModelConfig(model="bad model", reasoning_effort="high")

    with pytest.raises(ValueError, match="推理強度"):
        RoleModelConfig(model="m1", reasoning_effort="ultra")


def test_auto_route_profile_persistence(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)

    assert is_auto_route_enabled() is False
    assert load_auto_route_profile(PROVIDER_GEMINI) is None

    cfg = AutoRouteConfig(
        provider=PROVIDER_GEMINI,
        planner=RoleModelConfig(model="gemini-4-neon", reasoning_effort="high"),
        executor=RoleModelConfig(model="gemini-4-hydrogen", reasoning_effort="medium"),
    )
    save_auto_route_profile(cfg)
    set_auto_route_enabled(True)

    loaded = load_auto_route_profile(PROVIDER_GEMINI)
    assert loaded is not None
    assert loaded.provider == PROVIDER_GEMINI
    assert loaded.planner == RoleModelConfig("gemini-4-neon", "high")
    assert loaded.executor == RoleModelConfig("gemini-4-hydrogen", "medium")
    assert is_auto_route_enabled() is True


def test_agent_set_auto_route_rejects_cross_provider():
    client = MagicMock()
    client.base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
    agent = Agent(
        client=client,
        mcp=_make_dummy_mcp(),
        model="gemini-4-neon",
        provider=PROVIDER_GEMINI,
    )
    bad_cfg = AutoRouteConfig(
        provider=PROVIDER_OPENAI,
        planner=RoleModelConfig(model="gpt-5.5", reasoning_effort="high"),
        executor=RoleModelConfig(model="gpt-5.5-mini", reasoning_effort="medium"),
    )
    with pytest.raises(ValueError, match="不可跨供應商"):
        agent.set_auto_route(bad_cfg)


def test_gemini_engine_reasoning_param_and_factory():
    dummy_client = MagicMock()
    eng = EngineFactory.create(PROVIDER_GEMINI, dummy_client, "gemini-4-neon")
    eng_oauth = EngineFactory.create(PROVIDER_GEMINI_OAUTH, dummy_client, "gemini-4-hydrogen")

    assert isinstance(eng, GeminiEngine)
    assert isinstance(eng_oauth, GeminiEngine)
    assert eng.supports_reasoning_effort is True
    assert eng.format_reasoning_param("auto") is None
    assert eng._build_extra_body(eng.format_reasoning_param("auto")) is None
    assert eng.format_reasoning_param("high") == "high"
    assert eng._build_extra_body("high") == {"reasoning_effort": "high"}
    assert eng._build_extra_body("medium") == {"reasoning_effort": "medium"}
    assert eng._build_extra_body("none") == {"reasoning_effort": "none"}


class _ScriptedEngine:
    """可依呼叫順序回放串流事件的離線假引擎。"""

    supports_image_generation = False
    supports_reasoning_effort = True

    def __init__(self, model: str, scripts: list[list[object]]) -> None:
        self.model = model
        self.provider_name = PROVIDER_GEMINI
        self._scripts = list(scripts)
        self.calls: list[dict] = []

    def context_window(self) -> int:
        return 128_000

    async def fetch_context_window(self) -> int:
        return 128_000

    def format_reasoning_param(self, reasoning_effort: str | None) -> str | None:
        return reasoning_effort

    def is_non_retryable_error(self, _exc: Exception) -> bool:
        return False

    def is_context_overflow(self, _exc: Exception) -> bool:
        return False

    def is_invalid_tool_call_error(self, _exc: Exception) -> bool:
        return False

    def connection_error_hint(self, _exc: Exception) -> str | None:
        return None

    async def stream_chat(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        reasoning_param: object,
        cancel_check=None,
        build_tools_callback=None,
    ):
        self.calls.append(
            {
                "model": self.model,
                "reasoning_param": reasoning_param,
                "tool_names": [tool.get("name") for tool in tools],
                "instructions": instructions,
                "input_items": list(input_items),
            }
        )
        events = self._scripts.pop(0)
        for ev in events:
            yield ev


def _make_auto_route_agent(planner_engine: _ScriptedEngine, executor_engine: _ScriptedEngine) -> Agent:
    client = MagicMock()
    client.base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
    agent = Agent(
        client=client,
        mcp=_make_dummy_mcp(),
        model=planner_engine.model,
        provider=PROVIDER_GEMINI,
    )
    cfg = AutoRouteConfig(
        provider=PROVIDER_GEMINI,
        planner=RoleModelConfig(model=planner_engine.model, reasoning_effort="high"),
        executor=RoleModelConfig(model=executor_engine.model, reasoning_effort="medium"),
        max_replans=2,
    )
    agent.auto_route = cfg
    agent.model = cfg.planner.model
    agent.reasoning_effort = cfg.planner.reasoning_effort
    engines = {
        planner_engine.model: planner_engine,
        executor_engine.model: executor_engine,
    }
    agent.get_engine_for_model = lambda model=None: engines[model or agent.model]  # type: ignore[method-assign]
    return agent


def test_auto_route_pure_qa_skips_executor():
    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventThinking("Analyzing question..."),
                EventText("這是純問答回覆，不需交棒。"),
                EventUsage(total_tokens=42, input_tokens=20),
            ]
        ],
    )
    executor_eng = _ScriptedEngine("gemini-4-hydrogen", [])
    agent = _make_auto_route_agent(planner_eng, executor_eng)

    emitted: list[tuple[str, object]] = []
    agent.on_stream = lambda kind, data: emitted.append((kind, data))

    _, reply, _ = asyncio.run(agent.chat("什麼是 Strategy Pattern？"))
    assert "純問答回覆" in reply
    assert len(planner_eng.calls) == 1
    assert len(executor_eng.calls) == 0
    assert planner_eng.calls[0]["reasoning_param"] == "high"
    assert "write_to_file" not in planner_eng.calls[0]["tool_names"]
    assert AUTO_ROUTE_HANDOFF_TOOL in planner_eng.calls[0]["tool_names"]
    phases = [d["phase"] for k, d in emitted if k == "phase_change" and isinstance(d, dict)]
    assert phases == ["planner"]
    assert agent.last_turn_route_summary == "P"


def test_auto_route_handoff_and_replan_keeps_clean_history():
    handoff_args = json.dumps(
        {
            "plan": "1. Edit target file.",
            "target_files": [],
            "steps": ["Edit target.py"],
            "replan_criteria": "If file is missing, report back.",
            "summary": "Edit target file",
        }
    )
    replan_args = json.dumps(
        {
            "issue": "Target file does not exist.",
            "completed_steps": "None",
            "evidence": "FileNotFoundError",
        }
    )
    revised_handoff_args = json.dumps(
        {
            "plan": "1. Create new file instead.",
            "target_files": [],
            "steps": ["Create target.py"],
            "summary": "Create new file",
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("c1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("c1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
                EventUsage(total_tokens=50, input_tokens=25),
            ],
            [
                EventToolCallStart("c3", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("c3", AUTO_ROUTE_HANDOFF_TOOL, revised_handoff_args),
                EventUsage(total_tokens=40, input_tokens=20),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("c2", AUTO_ROUTE_REPORT_TOOL),
                EventToolCallDone("c2", AUTO_ROUTE_REPORT_TOOL, replan_args),
                EventUsage(total_tokens=30, input_tokens=15),
            ],
            [
                EventText("已完成檔案建立與說明。"),
                EventUsage(total_tokens=60, input_tokens=30),
            ],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)

    emitted: list[tuple[str, object]] = []
    agent.on_stream = lambda kind, data: emitted.append((kind, data))

    _, reply, _ = asyncio.run(agent.chat("幫我修改目標檔案"))
    assert "已完成檔案建立" in reply
    assert len(planner_eng.calls) == 2
    assert len(executor_eng.calls) == 2
    assert executor_eng.calls[0]["reasoning_param"] == "medium"
    assert AUTO_ROUTE_REPORT_TOOL in executor_eng.calls[0]["tool_names"]
    assert "write_to_file" in executor_eng.calls[0]["tool_names"]

    phases = [d["phase"] for k, d in emitted if k == "phase_change" and isinstance(d, dict)]
    assert phases == ["planner", "executor", "replan", "planner", "executor"]
    assert agent.last_turn_route_summary == "P→E, 1 replan"
    assert agent.total_tokens == 180

    # 持久化歷史不可殘留內部交接／回報工具呼叫
    serialized = json.dumps(agent.history, ensure_ascii=False)
    assert AUTO_ROUTE_HANDOFF_TOOL not in serialized
    assert AUTO_ROUTE_REPORT_TOOL not in serialized
    assert [m.get("role") for m in agent.history] == ["user", "assistant"]


def test_auto_route_planner_blocks_write_tools():
    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("w1", "write_to_file"),
                EventToolCallDone("w1", "write_to_file", '{"path": "a.txt", "content": "x"}'),
            ],
            [
                EventText("已結束。"),
            ],
            [
                EventText("已確認純說明結束。"),
            ],
        ],
    )
    executor_eng = _ScriptedEngine("gemini-4-hydrogen", [])
    agent = _make_auto_route_agent(planner_eng, executor_eng)

    _, reply, _ = asyncio.run(agent.chat("測試唯讀邊界"))
    assert "已確認純說明結束" in reply
    assert len(planner_eng.calls) == 3
    assert len(executor_eng.calls) == 0
    round2_input = json.dumps(planner_eng.calls[1]["input_items"], ensure_ascii=False)
    assert "未經授權" in round2_input
    assert AUTO_ROUTE_HANDOFF_TOOL in round2_input
    round3_input = json.dumps(planner_eng.calls[2]["input_items"], ensure_ascii=False)
    assert "[系統交棒稽核]" in round3_input


def test_auto_route_max_replans_guard():
    handoff = json.dumps({"plan": "Step 1", "target_files": [], "steps": ["Execute Step 1"]})
    replan = json.dumps({"issue": "Still broken"})
    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff),
            ],
            [
                EventToolCallStart("p2", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p2", AUTO_ROUTE_HANDOFF_TOOL, handoff),
            ],
            [
                EventToolCallStart("p3", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p3", AUTO_ROUTE_HANDOFF_TOOL, handoff),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [EventToolCallStart("e1", AUTO_ROUTE_REPORT_TOOL), EventToolCallDone("e1", AUTO_ROUTE_REPORT_TOOL, replan)],
            [EventToolCallStart("e2", AUTO_ROUTE_REPORT_TOOL), EventToolCallDone("e2", AUTO_ROUTE_REPORT_TOOL, replan)],
            [EventText("已達最大重規劃次數，已收斂回報阻塞點。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    _, reply, _ = asyncio.run(agent.chat("測試重規劃上限"))
    assert "已收斂" in reply
    # 第 3 次 Executor 階段不應再注入 report_to_planner
    assert AUTO_ROUTE_REPORT_TOOL not in executor_eng.calls[-1]["tool_names"]


def test_model_menu_auto_route_plan_b_and_reasoning_dual_role(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod
    from pocket_agent.system.providers import PROVIDER_STRATEGIES

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)

    old_client = SimpleNamespace(close=AsyncMock())
    new_client = SimpleNamespace(close=AsyncMock())
    agent = Agent(
        client=old_client,
        mcp=_make_dummy_mcp(),
        model="gemini-4-neon",
        provider=PROVIDER_GEMINI,
    )
    state = CliState(PROVIDER_GEMINI, "gemini-4-neon")
    renderer = Mock()

    gemini_display = PROVIDER_STRATEGIES[PROVIDER_GEMINI].display_name
    ar_option = t("system_cmd.model_auto_route_option")
    high_label = t("system_cmd.reasoning_high")
    med_label = t("system_cmd.reasoning_medium")

    reader = SimpleNamespace(
        choose=AsyncMock(
            side_effect=[
                gemini_display,
                ar_option,
                "gemini-4-neon",
                high_label,
                "gemini-4-hydrogen",
                med_label,
            ]
        )
    )
    handler = CommandHandler(agent, state, reader, renderer, [])

    with (
        patch("pocket_agent.system.auth.fetch_available_models", return_value=["gemini-4-neon", "gemini-4-hydrogen"]),
        patch("pocket_agent.system.auth.get_provider_client", return_value=new_client),
    ):
        asyncio.run(handler.dispatch("/model"))

    # 驗證第二層選單第 1 個位置固定為 Auto-Route
    second_level_choices = reader.choose.call_args_list[1].args[1]
    assert second_level_choices[0] == ar_option
    assert second_level_choices[1:] == ["gemini-4-neon", "gemini-4-hydrogen"]

    assert state.auto_route_enabled is True
    assert state.planner_model == "gemini-4-neon"
    assert state.planner_effort == "high"
    assert state.executor_model == "gemini-4-hydrogen"
    assert state.executor_effort == "medium"
    assert agent.auto_route is not None
    assert load_auto_route_profile(PROVIDER_GEMINI) is not None

    # 透過 /reasoning 調整 Executor 強度
    asyncio.run(handler.dispatch("/reasoning executor low"))
    assert state.executor_effort == "low"
    assert agent.auto_route.executor.reasoning_effort == "low"

    # 切回單一模型時停用 Auto-Route，但保留既有 Profile
    with patch("pocket_agent.system.auth.get_provider_client", return_value=SimpleNamespace(close=AsyncMock())):
        asyncio.run(handler.dispatch("/model gemini gemini-4-hydrogen"))
    assert state.auto_route_enabled is False
    assert agent.auto_route is None
    assert load_auto_route_profile(PROVIDER_GEMINI) is not None


def test_renderer_phase_change_and_toolbar():
    stream = StringIO()
    state = CliState(
        PROVIDER_GEMINI,
        "gemini-4-neon",
        auto_route_enabled=True,
        planner_model="gemini-4-neon",
        planner_effort="high",
        executor_model="gemini-4-hydrogen",
        executor_effort="medium",
    )
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=100))
    renderer._state = state

    renderer.event("phase_change", {"phase": "planner", "model": "gemini-4-neon", "effort": "high"})
    renderer.event("text", "Planning output")
    renderer.event("phase_change", {"phase": "executor", "model": "gemini-4-hydrogen", "effort": "medium"})
    renderer.event("text", "Execution output")
    state.last_turn_route_summary = "P→E"
    renderer.reply("Execution output", 1.2, 100, streamed=True)

    output = stream.getvalue()
    assert "Planner · gemini-4-neon (High)" in output
    assert "● Pocket Agent · Planner (gemini-4-neon)" in output
    assert "Executor · gemini-4-hydrogen (Medium)" in output
    assert "● Pocket Agent · Executor (gemini-4-hydrogen)" in output
    assert "Auto-Route (P→E)" in output

    tb_text = fragment_list_to_text(toolbar(state, 120))
    assert "⚡ gemini · gemini-4-neon (H) → gemini-4-hydrogen (M)" in tb_text
    assert "待送 0" not in tb_text
    assert "/help" in tb_text
    assert "⏵⏵ Edit: AUTO" in tb_text
    assert cell_len(tb_text) <= 118

    state.pending_files = ["a.txt"]
    state.edit_policy = "ask"
    state.accept_edits = False
    state.session_tokens = 12800
    tb_active = fragment_list_to_text(toolbar(state, 120))
    assert "待送 1" in tb_active
    assert "Edit: ASK" in tb_active
    assert "12k/128k (10%)" in tb_active


def test_switch_model_and_auto_route_persist_paired_active_provider_and_model(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    isolated.set("active_provider", "openrouter")
    isolated.set("active_model", "openrouter/free")
    monkeypatch.setattr(config_mod, "config", isolated)

    old_client = SimpleNamespace(close=AsyncMock())
    agent = Agent(
        client=old_client,
        mcp=_make_dummy_mcp(),
        model="openrouter/free",
        provider="openrouter",
    )
    state = CliState("openrouter", "openrouter/free")
    renderer = Mock()

    cfg = AutoRouteConfig(
        provider=PROVIDER_OPENAI,
        planner=RoleModelConfig(model="gpt-6.2-astra", reasoning_effort="high"),
        executor=RoleModelConfig(model="gpt-6.2-sol", reasoning_effort="medium"),
    )

    from pocket_agent.frontend.cli.commands.system import switch_auto_route, switch_model

    with patch("pocket_agent.system.auth.get_provider_client", return_value=SimpleNamespace(close=AsyncMock())):
        asyncio.run(switch_auto_route(agent, state, cfg, renderer))

    assert isolated.get("active_provider") == PROVIDER_OPENAI
    assert isolated.get("active_model") == "gpt-6.2-astra"
    assert isolated.get("auto_route.enabled") is True

    # 切回單模型時，active_provider 與 active_model 一併更新，且保留 openai 的 Auto-Route Profile
    with patch("pocket_agent.system.auth.get_provider_client", return_value=SimpleNamespace(close=AsyncMock())):
        asyncio.run(switch_model(agent, state, "openrouter", "openrouter/free", renderer))

    assert isolated.get("active_provider") == "openrouter"
    assert isolated.get("active_model") == "openrouter/free"
    assert isolated.get("auto_route.enabled") is False
    assert load_auto_route_profile(PROVIDER_OPENAI) is not None


def test_wizard_step_model_resets_auto_route_enabled(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod
    from pocket_agent.system import wizard

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)

    cfg = AutoRouteConfig(
        provider=PROVIDER_OPENAI,
        planner=RoleModelConfig(model="gpt-6.2-astra", reasoning_effort="high"),
        executor=RoleModelConfig(model="gpt-6.2-sol", reasoning_effort="medium"),
    )
    save_auto_route_profile(cfg)
    set_auto_route_enabled(True)

    with (
        patch("pocket_agent.system.auth.fetch_available_models", return_value=["openrouter/free"]),
        patch("pocket_agent.system.wizard.Prompt.ask", side_effect=["2", "2"]),
    ):
        wizard._step_model("openrouter")

    assert isolated.get("active_model") == "openrouter/free"
    assert isolated.get("auto_route.enabled") is False
    assert isolated.get("system.reasoning_effort") == "high"
    assert load_auto_route_profile(PROVIDER_OPENAI) is not None


def test_wizard_step_model_single_model_skips_reasoning_when_unsupported(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod
    from pocket_agent.system import wizard

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)

    with (
        patch("pocket_agent.system.auth.fetch_available_models", return_value=["local-model"]),
        patch("pocket_agent.system.wizard.Prompt.ask", side_effect=["2"]) as ask_mock,
    ):
        wizard._step_model(PROVIDER_OPENAI_COMPATIBLE)

    assert ask_mock.call_count == 1
    assert isolated.get("active_model") == "local-model"
    assert isolated.get("auto_route.enabled") is False


def test_wizard_step_model_auto_route_configure_and_reuse(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod
    from pocket_agent.system import wizard

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)

    # 第一次設定 Auto-Route：
    # 1(Auto-Route) -> 1(planner:gpt-6.2-astra) -> 2(high) -> 2(executor:gpt-6.2-sol) -> 3(medium)
    with (
        patch("pocket_agent.system.auth.fetch_available_models", return_value=["gpt-6.2-astra", "gpt-6.2-sol"]),
        patch("pocket_agent.system.wizard.Prompt.ask", side_effect=["1", "1", "2", "2", "3"]),
    ):
        wizard._step_model(PROVIDER_OPENAI)

    assert isolated.get("auto_route.enabled") is True
    assert isolated.get("active_model") == "gpt-6.2-astra"
    saved = load_auto_route_profile(PROVIDER_OPENAI)
    assert saved is not None
    assert saved.planner == RoleModelConfig("gpt-6.2-astra", "high")
    assert saved.executor == RoleModelConfig("gpt-6.2-sol", "medium")

    # 再次執行精靈並選擇 1(Auto-Route) -> 1(沿用既有設定)
    with (
        patch("pocket_agent.system.auth.fetch_available_models", return_value=["gpt-6.2-astra", "gpt-6.2-sol"]),
        patch("pocket_agent.system.wizard.Prompt.ask", side_effect=["1", "1"]),
    ):
        wizard._step_model(PROVIDER_OPENAI)

    assert isolated.get("auto_route.enabled") is True
    assert isolated.get("active_model") == "gpt-6.2-astra"


def test_single_model_reasoning_command_persists_to_config(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)

    agent = Agent(
        client=MagicMock(),
        mcp=_make_dummy_mcp(),
        model="gpt-6.2-astra",
        provider=PROVIDER_OPENAI,
    )
    state = CliState(PROVIDER_OPENAI, "gpt-6.2-astra")
    handler = CommandHandler(agent, state, Mock(), Mock(), [])

    asyncio.run(handler.dispatch("/reasoning high"))
    assert agent.reasoning_effort == "high"
    assert state.reasoning_effort == "high"
    assert isolated.get("system.reasoning_effort") == "high"


def test_startup_model_state_self_heals_stale_active_model_for_auto_route(tmp_path, monkeypatch):
    from pocket_agent.frontend.cli.main import _resolve_startup_model_state
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    isolated.set("active_provider", PROVIDER_OPENAI)
    isolated.set("active_model", "openrouter/free")
    monkeypatch.setattr(config_mod, "config", isolated)

    cfg = AutoRouteConfig(
        provider=PROVIDER_OPENAI,
        planner=RoleModelConfig(model="gpt-6.2-astra", reasoning_effort="high"),
        executor=RoleModelConfig(model="gpt-6.2-sol", reasoning_effort="medium"),
    )
    save_auto_route_profile(cfg)
    set_auto_route_enabled(True)

    renderer = Mock()
    resolved_model, resolved_ar = _resolve_startup_model_state(
        PROVIDER_OPENAI,
        "openrouter/free",
        ["gpt-6.2-astra", "gpt-6.2-sol"],
        renderer,
    )

    assert resolved_model == "gpt-6.2-astra"
    assert resolved_ar == cfg
    assert isolated.get("active_model") == "gpt-6.2-astra"


def test_auto_route_executor_round_limit_notifies_model_instead_of_silent_strip(monkeypatch, tmp_path):
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    isolated.set("auto_route.executor_max_rounds", 4)
    monkeypatch.setattr(config_mod, "config", isolated)
    sample_file = tmp_path / "sample.txt"
    sample_file.write_text("hello", encoding="utf-8")

    handoff_args = json.dumps(
        {
            "plan": f"Inspect {sample_file} and report.",
            "target_files": [],
            "steps": [f"Inspect {sample_file} and summarize"],
        }
    )
    read_args = json.dumps({"path": str(sample_file)})

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("call_h1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("call_h1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ]
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("call_r1", "read_file"),
                EventToolCallDone("call_r1", "read_file", read_args),
            ],
            [
                EventToolCallStart("call_r2", "get_file_info"),
                EventToolCallDone("call_r2", "get_file_info", read_args),
            ],
            [
                EventToolCallStart("call_r3", "read_file"),
                EventToolCallDone("call_r3", "read_file", read_args),
            ],
            [
                EventText("已達上限並總結進度"),
            ],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.max_tool_rounds = 4

    _, reply, _ = asyncio.run(agent.chat("檢查檔案"))
    assert "已達上限並總結進度" in reply
    assert len(executor_eng.calls) == 4

    penultimate_msgs = " ".join(str(m.get("content", "")) for m in executor_eng.calls[2]["input_items"])
    assert "僅剩最後 1 次工具呼叫機會" in penultimate_msgs

    final_call = executor_eng.calls[3]
    assert final_call["tool_names"] == []
    final_msgs = " ".join(str(m.get("content", "")) for m in final_call["input_items"])
    assert "已達工具呼叫輪次上限" in final_msgs
    assert "請勿宣稱環境缺少編輯或執行工具" in final_msgs


def test_auto_route_instructions_enforce_scope_and_executor_budget():
    assert DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS == 25
    assert DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS == 50
    assert HANDOFF_TO_EXECUTOR_SCHEMA["parameters"]["required"] == ["plan", "target_files", "steps"]
    p_inst = build_planner_instructions()
    assert "scoped strictly to THIS turn" in p_inst
    assert "out-of-scope" in p_inst
    assert "hand off promptly" in p_inst
    assert "Protocol Precedence" in p_inst
    assert "Intentional Tool Withholding" in p_inst
    assert "Planner Ownership" in p_inst
    assert "self-contained" in p_inst
    assert "standalone utility script" in p_inst

    e_inst = build_executor_instructions("Edit test_compaction.py")
    assert "do NOT re-scan or re-read unrelated modules" in e_inst
    assert "Do NOT call `use_skill`" in e_inst
    assert "replace_file_content" in e_inst
    assert "write_to_file" in e_inst


def test_openai_engine_stream_chat_handles_response_completed_usage_once():
    class _FakeStream:
        def __init__(self, events: list[object]) -> None:
            self._events = events

        def __aiter__(self):
            async def _gen():
                for ev in self._events:
                    yield ev

            return _gen()

        async def close(self) -> None:
            return None

    fake_events = [
        SimpleNamespace(type="response.output_text.delta", delta="hi"),
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(usage={"input_tokens": 120, "output_tokens": 30}),
        ),
        SimpleNamespace(
            type="response.done",
            response=SimpleNamespace(usage={"total_tokens": 999, "input_tokens": 999}),
        ),
    ]

    async def _create(**_kwargs):
        return _FakeStream(fake_events)

    fake_client = SimpleNamespace(
        base_url="https://chatgpt.com/backend-api/codex",
        responses=SimpleNamespace(create=_create),
    )
    engine = OpenAIResponsesEngine(fake_client, "gpt-6.2-astra")

    async def _collect() -> list[object]:
        out: list[object] = []
        async for ev in engine.stream_chat(
            input_items=[{"role": "user", "content": "hi"}],
            instructions="sys",
            tools=[],
            reasoning_param=None,
        ):
            out.append(ev)
        return out

    events = asyncio.run(_collect())
    usages = [ev for ev in events if isinstance(ev, EventUsage)]
    assert len(usages) == 1
    assert usages[0].total_tokens == 150
    assert usages[0].input_tokens == 120


def test_auto_route_planner_penultimate_reminder_and_config_override(monkeypatch, tmp_path):
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)

    assert resolve_auto_route_max_rounds("planner") == 25
    assert resolve_auto_route_max_rounds("executor") == 50

    isolated.set("auto_route.planner_max_rounds", 30)
    isolated.set("auto_route.executor_max_rounds", "100")
    assert resolve_auto_route_max_rounds("planner") == 30
    assert resolve_auto_route_max_rounds("executor") == 100

    for bad_val in (0, 1, "bad", True):
        isolated.set("auto_route.planner_max_rounds", bad_val)
        isolated.set("auto_route.executor_max_rounds", bad_val)
        assert resolve_auto_route_max_rounds("planner") == 25
        assert resolve_auto_route_max_rounds("executor") == 50

    monkeypatch.setenv("POCKET_AGENT_PLANNER_MAX_ROUNDS", "32")
    monkeypatch.setenv("POCKET_AGENT_EXECUTOR_MAX_ROUNDS", "80")
    assert resolve_auto_route_max_rounds("planner") == 32
    assert resolve_auto_route_max_rounds("executor") == 80

    monkeypatch.delenv("POCKET_AGENT_PLANNER_MAX_ROUNDS")
    monkeypatch.delenv("POCKET_AGENT_EXECUTOR_MAX_ROUNDS")
    isolated.set("auto_route.planner_max_rounds", 4)

    sample_file = tmp_path / "sample.txt"
    sample_file.write_text("hello", encoding="utf-8")
    read_args = json.dumps({"path": str(sample_file)})

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [EventToolCallStart("call_p1", "read_file"), EventToolCallDone("call_p1", "read_file", read_args)],
            [EventToolCallStart("call_p2", "get_file_info"), EventToolCallDone("call_p2", "get_file_info", read_args)],
            [EventToolCallStart("call_p3", "read_file"), EventToolCallDone("call_p3", "read_file", read_args)],
            [EventText("規劃階段達上限並總結")],
        ],
    )
    executor_eng = _ScriptedEngine("gemini-4-hydrogen", [])
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]

    _, reply, _ = asyncio.run(agent.chat("檢視檔案"))
    assert "規劃階段達上限並總結" in reply
    assert len(planner_eng.calls) == 4

    penultimate_msgs = " ".join(str(m.get("content", "")) for m in planner_eng.calls[2]["input_items"])
    assert "僅剩最後 1 次工具呼叫機會" in penultimate_msgs
    assert "handoff_to_executor" in penultimate_msgs

    final_call = planner_eng.calls[3]
    assert final_call["tool_names"] == []
    final_msgs = " ".join(str(m.get("content", "")) for m in final_call["input_items"])
    assert "已達工具呼叫輪次上限" in final_msgs


def test_auto_route_replan_resets_stale_working_items_and_preserves_ledger(tmp_path):
    sample_file = tmp_path / "target.py"
    sample_file.write_text("print('hi')\n", encoding="utf-8")

    handoff_1 = json.dumps(
        {
            "plan": f"1. Inspect and edit {sample_file}.",
            "target_files": [],
            "steps": [f"Inspect and edit {sample_file}"],
        }
    )
    replan_args = json.dumps({"issue": "Need updated plan.", "completed_steps": "Read target.py"})
    handoff_2 = json.dumps(
        {
            "plan": "1. Finish edit cleanly.",
            "target_files": [],
            "steps": ["Finish edit cleanly"],
        }
    )
    read_args = json.dumps({"path": str(sample_file)})

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_1),
            ],
            [
                EventToolCallStart("p2", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p2", AUTO_ROUTE_HANDOFF_TOOL, handoff_2),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e_read", "read_file"),
                EventToolCallDone("e_read", "read_file", read_args),
            ],
            [
                EventToolCallStart("e_replan", AUTO_ROUTE_REPORT_TOOL),
                EventToolCallDone("e_replan", AUTO_ROUTE_REPORT_TOOL, replan_args),
            ],
            [
                EventText("完成修訂任務。"),
            ],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]

    _, reply, _ = asyncio.run(agent.chat("修改 target.py"))
    assert "完成修訂任務" in reply
    assert len(planner_eng.calls) == 2

    replan_input = planner_eng.calls[1]["input_items"]
    assert not any(isinstance(m, dict) and m.get("type") == "function_call" for m in replan_input)
    assert not any(isinstance(m, dict) and m.get("type") == "function_call_output" for m in replan_input)

    joined = "\n".join(str(m.get("content", "")) for m in replan_input)
    assert "[Auto-Route Replan Report #1]" in joined
    assert "Workspace Operations So Far:" in joined
    assert "target.py" in joined


def test_auto_route_blocks_same_round_read_and_handoff(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")
    read_args = json.dumps({"path": str(target)})
    handoff_args = json.dumps(
        {
            "plan": f"1. Update x = 2 in {target}.",
            "target_files": [str(target)],
            "steps": ["Replace x = 1 with x = 2"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("r1", "read_file"),
                EventToolCallDone("r1", "read_file", read_args),
                EventToolCallStart("h1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ],
            [
                EventToolCallStart("h2", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h2", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "replace_file_content"),
                EventToolCallDone(
                    "e1",
                    "replace_file_content",
                    json.dumps(
                        {
                            "path": str(target),
                            "start_line": 1,
                            "end_line": 1,
                            "target": "x = 1",
                            "replacement": "x = 2",
                        }
                    ),
                ),
            ],
            [EventText("已完成更新。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True

    _, reply, _ = asyncio.run(agent.chat("更新 x = 2"))
    assert "已完成更新" in reply
    assert len(planner_eng.calls) == 2
    second_input = json.dumps(planner_eng.calls[1]["input_items"], ensure_ascii=False)
    assert "不可與其他工具在同一輪併發呼叫" in second_input
    assert target.read_text(encoding="utf-8") == "x = 2\n"


def test_auto_route_planner_instructions_respect_readonly_and_suppress_accept_edits(tmp_path):
    planner_eng = _ScriptedEngine("gemini-4-neon", [[EventText("純問答結束。")]])
    executor_eng = _ScriptedEngine("gemini-4-hydrogen", [])
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.accept_edits = True
    agent.workspace_dirs = [str(tmp_path)]

    asyncio.run(agent.chat("說明目前架構"))
    p_inst = planner_eng.calls[0]["instructions"]
    assert "write_scratch_note" not in p_inst
    assert "write_scratch_note" not in planner_eng.calls[0]["tool_names"]
    assert "write_to_file" not in p_inst
    assert "Accept-edits mode" not in p_inst
    assert "額外讀寫" not in p_inst
    assert "唯讀檢索階段" in p_inst


def test_auto_route_clean_handoff_deduplicates_plan_and_preserves_skill_query(tmp_path):
    target = tmp_path / "mod.py"
    target.write_text("val = 10\n", encoding="utf-8")
    token = "UNIQUE_BLUEPRINT_TOKEN_789"
    handoff_args = json.dumps(
        {
            "plan": f"{token}: edit {target}",
            "target_files": [str(target)],
            "steps": ["Update val to 20"],
            "summary": "Update mod.py",
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("r1", "read_file"),
                EventToolCallDone("r1", "read_file", json.dumps({"path": str(target)})),
            ],
            [
                EventToolCallStart("h1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "replace_file_content"),
                EventToolCallDone(
                    "e1",
                    "replace_file_content",
                    json.dumps(
                        {
                            "path": str(target),
                            "start_line": 1,
                            "end_line": 1,
                            "target": "val = 10",
                            "replacement": "val = 20",
                        }
                    ),
                ),
            ],
            [EventText("完成。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True

    asyncio.run(agent.chat("修改 mod.py"))
    exec_call = executor_eng.calls[0]
    exec_items = exec_call["input_items"]
    assert not any(isinstance(m, dict) and m.get("type") == "function_call" for m in exec_items)
    combined_payload = exec_call["instructions"] + "\n" + json.dumps(exec_items, ensure_ascii=False)
    assert combined_payload.count(token) == 1


def test_auto_route_executor_action_audit_catches_no_op_and_missing_target_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "audited.py"
    target.write_text("a = 1\n", encoding="utf-8")
    handoff_args = json.dumps(
        {
            "plan": f"Change a = 1 to a = 2 in {target}.",
            "target_files": [str(target)],
            "steps": ["Modify audited.py"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ]
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [EventText("已完成口頭說明。")],
            [
                EventToolCallStart("e1", "replace_file_content"),
                EventToolCallDone(
                    "e1",
                    "replace_file_content",
                    json.dumps(
                        {
                            "path": str(target),
                            "start_line": 1,
                            "end_line": 1,
                            "target": "a = 1",
                            "replacement": "a = 2",
                        }
                    ),
                ),
            ],
            [EventText("已實際寫入修改。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True

    _, reply, _ = asyncio.run(agent.chat("修改 audited.py"))
    assert "已實際寫入修改" in reply
    assert len(executor_eng.calls) == 3
    nudge_msgs = " ".join(str(m.get("content", "")) for m in executor_eng.calls[1]["input_items"])
    assert "[系統落地稽核]" in nudge_msgs
    assert target.read_text(encoding="utf-8") == "a = 2\n"


def test_auto_route_soft_edit_failures_trigger_replan_with_evidence_and_turn_scoped_ledger(tmp_path):
    target = tmp_path / "soft.py"
    target.write_text("hello = 1\n", encoding="utf-8")
    handoff_1 = json.dumps(
        {
            "plan": f"Edit {target}.",
            "target_files": [str(target)],
            "steps": [f"Update {target}"],
        }
    )
    handoff_2 = json.dumps(
        {
            "plan": f"Edit {target} with exact target.",
            "target_files": [str(target)],
            "steps": [f"Replace exact line in {target}"],
        }
    )
    bad_replace = json.dumps(
        {
            "path": str(target),
            "start_line": 1,
            "end_line": 1,
            "target": "nonexistent_line",
            "replacement": "hello = 2",
        }
    )
    good_replace = json.dumps(
        {
            "path": str(target),
            "start_line": 1,
            "end_line": 1,
            "target": "hello = 1",
            "replacement": "hello = 2",
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_1),
            ],
            [
                EventToolCallStart("p2", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p2", AUTO_ROUTE_HANDOFF_TOOL, handoff_2),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "replace_file_content"),
                EventToolCallDone("e1", "replace_file_content", bad_replace),
            ],
            [
                EventToolCallStart("e2", "replace_file_content"),
                EventToolCallDone("e2", "replace_file_content", bad_replace),
            ],
            [
                EventToolCallStart("e3", "replace_file_content"),
                EventToolCallDone("e3", "replace_file_content", bad_replace),
            ],
            [
                EventToolCallStart("e4", "replace_file_content"),
                EventToolCallDone("e4", "replace_file_content", good_replace),
            ],
            [EventText("重規劃後已成功更新。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True
    agent.activity.record_file_change(tmp_path / "prev_round_only.py", "modified", existed_before=True)

    _, reply, _ = asyncio.run(agent.chat("更新 soft.py"))
    assert "重規劃後已成功更新" in reply
    assert len(planner_eng.calls) == 2
    replan_text = "\n".join(str(m.get("content", "")) for m in planner_eng.calls[1]["input_items"])
    assert "[Auto-Route Replan Report #1]" in replan_text
    assert "[TARGET_NOT_FOUND]" in replan_text
    assert "prev_round_only.py" not in replan_text


def test_auto_route_stream_checkpoint_and_divergence_warn_no_report_tool_leak(tmp_path, monkeypatch):
    from pocket_agent.core.guards import DivergenceGuard

    monkeypatch.setattr("pocket_agent.system.paths.scratch_dir", lambda cwd=None: tmp_path / "scratch")

    sample = tmp_path / "chk.txt"
    sample.write_text("data\n", encoding="utf-8")
    read_args = json.dumps({"path": str(sample), "start_line": 1, "end_line": 5})

    class _FailingStreamEngine(_ScriptedEngine):
        async def stream_chat(
            self,
            input_items: list,
            instructions: str,
            tools: list,
            reasoning_param: object,
            cancel_check=None,
            build_tools_callback=None,
        ):
            self.calls.append(
                {
                    "model": self.model,
                    "reasoning_param": reasoning_param,
                    "tool_names": [tool.get("name") for tool in tools],
                    "instructions": instructions,
                    "input_items": list(input_items),
                }
            )
            item = self._scripts.pop(0)
            if isinstance(item, Exception):
                raise item
            for ev in item:
                yield ev

    planner_eng = _FailingStreamEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("c1", "read_file"),
                EventToolCallDone("c1", "read_file", read_args),
            ],
            RuntimeError("stream drop 1"),
            RuntimeError("stream drop 2"),
        ],
    )
    executor_eng = _ScriptedEngine("gemini-4-hydrogen", [])
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.max_stream_retries = 1
    agent.stream_retry_base_sec = 0.0

    _, reply, _ = asyncio.run(agent.chat("測試串流中斷保護"))
    assert "研究進度已自動保護" in reply
    assert (tmp_path / "scratch" / "research_checkpoint.md").is_file()

    # 驗證 Planner 階段觸發 redundant_read 警告時不洩漏 report_to_planner
    planner_dup_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [EventToolCallStart("d1", "read_file"), EventToolCallDone("d1", "read_file", read_args)],
            [EventToolCallStart("d2", "read_file"), EventToolCallDone("d2", "read_file", read_args)],
            [EventToolCallStart("d3", "read_file"), EventToolCallDone("d3", "read_file", read_args)],
            [EventText("完成檢視。")],
        ],
    )
    guard_agent = _make_auto_route_agent(planner_dup_eng, _ScriptedEngine("gemini-4-hydrogen", []))
    guard_agent.workspace_dirs = [str(tmp_path)]
    # 連續 3 次不同參數重疊讀取以觸發 redundant_read warn 而非 exact repeat
    planner_dup_eng._scripts = [
        [
            EventToolCallStart("d1", "read_file"),
            EventToolCallDone("d1", "read_file", json.dumps({"path": str(sample), "start_line": 1, "end_line": 4})),
        ],
        [
            EventToolCallStart("d2", "read_file"),
            EventToolCallDone("d2", "read_file", json.dumps({"path": str(sample), "start_line": 1, "end_line": 3})),
        ],
        [
            EventToolCallStart("d3", "read_file"),
            EventToolCallDone("d3", "read_file", json.dumps({"path": str(sample), "start_line": 1, "end_line": 2})),
        ],
        [
            EventToolCallStart("d4", "read_file"),
            EventToolCallDone("d4", "read_file", json.dumps({"path": str(sample), "start_line": 1, "end_line": 5})),
        ],
        [EventText("完成檢視。")],
    ]
    assert DivergenceGuard is not None
    asyncio.run(guard_agent.chat("測試重讀警告"))
    last_msgs = " ".join(str(m.get("content", "")) for m in planner_dup_eng.calls[-1]["input_items"])
    assert "重複讀取未修改檔案" in last_msgs
    assert AUTO_ROUTE_REPORT_TOOL not in last_msgs


def test_auto_route_planner_round_limit_summary_and_readonly_error_rollback(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    isolated.set("auto_route.planner_max_rounds", 2)
    monkeypatch.setattr(config_mod, "config", isolated)

    sample = tmp_path / "s.txt"
    sample.write_text("ok\n", encoding="utf-8")
    read_args = json.dumps({"path": str(sample)})

    planner_limit_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [EventToolCallStart("p1", "read_file"), EventToolCallDone("p1", "read_file", read_args)],
            [EventText("已達上限並總結。")],
        ],
    )
    agent = _make_auto_route_agent(planner_limit_eng, _ScriptedEngine("gemini-4-hydrogen", []))
    agent.workspace_dirs = [str(tmp_path)]
    asyncio.run(agent.chat("檢查"))
    assert agent.last_turn_route_summary == "P (limit)"

    class _NonRetryableEngine(_ScriptedEngine):
        def is_non_retryable_error(self, _exc: Exception) -> bool:
            return True

        def format_api_error(self, exc: Exception) -> str:
            return f"API fatal: {exc}"

        async def stream_chat(
            self,
            input_items: list,
            instructions: str,
            tools: list,
            reasoning_param: object,
            cancel_check=None,
            build_tools_callback=None,
        ):
            item = self._scripts.pop(0)
            if isinstance(item, Exception):
                raise item
            for ev in item:
                yield ev

    err_planner = _NonRetryableEngine(
        "gemini-4-neon",
        [
            [EventToolCallStart("p1", "read_file"), EventToolCallDone("p1", "read_file", read_args)],
            RuntimeError("quota 429"),
        ],
    )
    err_agent = _make_auto_route_agent(err_planner, _ScriptedEngine("gemini-4-hydrogen", []))
    err_agent.workspace_dirs = [str(tmp_path)]

    with pytest.raises(RuntimeError, match="API fatal"):
        asyncio.run(err_agent.chat("會失敗的請求"))
    assert err_agent.history == []


def test_renderer_replan_dedups_banner_shows_summary_and_keeps_phase_spinner():
    stream = StringIO()
    state = CliState(PROVIDER_GEMINI, "gemini-4-neon", auto_route_enabled=True)
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=100))
    renderer._state = state

    renderer.event(
        "phase_change",
        {"phase": "planner", "model": "gemini-4-neon", "effort": "high", "replan_count": 0},
    )
    assert renderer._phase_spinner_message() == t("cli.status_planning")

    renderer.event(
        "phase_change",
        {
            "phase": "executor",
            "model": "gemini-4-hydrogen",
            "effort": "medium",
            "summary": "Update routing",
        },
    )
    assert renderer._phase_spinner_message() == t("cli.status_executing")

    renderer.event(
        "phase_change",
        {
            "phase": "replan",
            "model": "gemini-4-neon",
            "attempt": 1,
            "max_replans": 3,
            "reason": "Missing symbol",
        },
    )
    assert renderer._phase_spinner_message() == t("cli.status_replanning")

    # 緊接在 replan 之後的 planner 事件不可重複印出 Planner 橫幅
    renderer.event(
        "phase_change",
        {"phase": "planner", "model": "gemini-4-neon", "effort": "high", "replan_count": 1},
    )

    output = stream.getvalue()
    assert output.count("◆ [Planner · gemini-4-neon (High)]") == 1
    assert "Update routing" in output
    assert "Missing symbol" in output
    assert "Re-plan 1/3" in output


def test_model_menu_skips_reasoning_for_unsupported_provider_and_env_max_replans(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod
    from pocket_agent.system.providers import PROVIDER_STRATEGIES

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    monkeypatch.setattr(config_mod, "config", isolated)
    monkeypatch.setenv("POCKET_AGENT_AUTO_ROUTE_MAX_REPLANS", "5")

    agent = Agent(
        client=SimpleNamespace(close=AsyncMock()),
        mcp=_make_dummy_mcp(),
        model="local-a",
        provider=PROVIDER_OPENAI_COMPATIBLE,
    )
    state = CliState(PROVIDER_OPENAI_COMPATIBLE, "local-a")
    renderer = Mock()

    compat_display = PROVIDER_STRATEGIES[PROVIDER_OPENAI_COMPATIBLE].display_name
    ar_option = t("system_cmd.model_auto_route_option")
    reader = SimpleNamespace(choose=AsyncMock(side_effect=[compat_display, ar_option, "local-a", "local-b"]))
    handler = CommandHandler(agent, state, reader, renderer, [])

    with (
        patch("pocket_agent.system.auth.fetch_available_models", return_value=["local-a", "local-b"]),
        patch("pocket_agent.system.auth.get_provider_client", return_value=SimpleNamespace(close=AsyncMock())),
    ):
        asyncio.run(handler.dispatch("/model"))

    assert reader.choose.call_count == 4
    loaded = load_auto_route_profile(PROVIDER_OPENAI_COMPATIBLE)
    assert loaded is not None
    assert loaded.planner == RoleModelConfig("local-a", "auto")
    assert loaded.executor == RoleModelConfig("local-b", "auto")
    assert loaded.max_replans == 5


def test_reasoning_command_rejects_unsupported_provider_in_single_and_auto_route_mode(tmp_path, monkeypatch):
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    isolated.set("system.reasoning_effort", "medium")
    monkeypatch.setattr(config_mod, "config", isolated)

    agent = Agent(
        client=MagicMock(),
        mcp=_make_dummy_mcp(),
        model="local-a",
        provider=PROVIDER_OPENAI_COMPATIBLE,
    )
    state = CliState(PROVIDER_OPENAI_COMPATIBLE, "local-a", reasoning_effort="medium")
    reader = SimpleNamespace(choose=AsyncMock())
    renderer = Mock()
    handler = CommandHandler(agent, state, reader, renderer, [])

    asyncio.run(handler.dispatch("/reasoning high"))
    asyncio.run(handler.dispatch("/reasoning"))

    reader.choose.assert_not_awaited()
    assert agent.reasoning_effort == "medium"
    assert state.reasoning_effort == "medium"
    assert isolated.get("system.reasoning_effort") == "medium"
    expected_msg = t("system_cmd.auto_route_reasoning_unsupported", provider=PROVIDER_OPENAI_COMPATIBLE)
    assert renderer.message.call_args_list == [
        ((expected_msg, "yellow"),),
        ((expected_msg, "yellow"),),
    ]

    cfg = AutoRouteConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE,
        planner=RoleModelConfig("local-a", "auto"),
        executor=RoleModelConfig("local-b", "auto"),
    )
    save_auto_route_profile(cfg)
    agent.set_auto_route(cfg)
    state.auto_route_enabled = True
    state.planner_model = "local-a"
    state.executor_model = "local-b"
    renderer.message.reset_mock()

    asyncio.run(handler.dispatch("/reasoning planner high"))
    asyncio.run(handler.dispatch("/reasoning"))

    reader.choose.assert_not_awaited()
    assert renderer.message.call_args_list == [
        ((expected_msg, "yellow"),),
        ((expected_msg, "yellow"),),
    ]
    assert load_auto_route_profile(PROVIDER_OPENAI_COMPATIBLE) == cfg


def test_toolbar_and_reasoning_completer_hide_effort_for_unsupported_provider():
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from pocket_agent.engines.factory import provider_supports_reasoning
    from pocket_agent.frontend.cli.input import SlashCommandCompleter

    assert provider_supports_reasoning(PROVIDER_OPENAI_COMPATIBLE) is False
    assert provider_supports_reasoning(PROVIDER_OLLAMA) is True
    assert provider_supports_reasoning(PROVIDER_OLLAMACLOUD) is True
    assert provider_supports_reasoning(PROVIDER_MISTRAL) is True

    compat_single = fragment_list_to_text(
        toolbar(CliState(PROVIDER_OPENAI_COMPATIBLE, "local-a", reasoning_effort="high"), 120)
    )
    assert "openai-compatible · local-a" in compat_single
    assert "(High)" not in compat_single

    compat_ar = fragment_list_to_text(
        toolbar(
            CliState(
                PROVIDER_OPENAI_COMPATIBLE,
                "local-a",
                auto_route_enabled=True,
                planner_model="local-a",
                planner_effort="high",
                executor_model="local-b",
                executor_effort="medium",
            ),
            120,
        )
    )
    assert "⚡ openai-compatible · local-a → local-b" in compat_ar
    assert "(H)" not in compat_ar
    assert "(M)" not in compat_ar
    assert "(A)" not in compat_ar

    for prov, model in (
        (PROVIDER_OPENAI, "gpt-6.2-astra"),
        (PROVIDER_OLLAMA, "qwen3:8b"),
        (PROVIDER_MISTRAL, "mistral-large-latest"),
    ):
        single = fragment_list_to_text(toolbar(CliState(prov, model, reasoning_effort="high"), 120))
        assert f"{prov} · {model} (High)" in single

    ev = CompleteEvent()
    compat_completer = SlashCommandCompleter(CliState(PROVIDER_OPENAI_COMPATIBLE, "local-a"))
    assert list(compat_completer.get_completions(Document("/reasoning ", 11), ev)) == []

    for prov, model in (
        (PROVIDER_OPENAI, "gpt-6.2-astra"),
        (PROVIDER_OLLAMA, "qwen3:8b"),
        (PROVIDER_MISTRAL, "mistral-large-latest"),
    ):
        completer = SlashCommandCompleter(CliState(prov, model))
        assert [c.text for c in completer.get_completions(Document("/reasoning ", 11), ev)] == [
            "auto",
            "high",
            "medium",
            "low",
            "none",
        ]


def test_switch_model_exiting_auto_route_restores_configured_reasoning_effort(tmp_path, monkeypatch):
    from pocket_agent.frontend.cli.commands.system import switch_auto_route, switch_model
    from pocket_agent.system import config as config_mod

    isolated = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
        eager_load=True,
    )
    isolated.set("system.reasoning_effort", "low")
    monkeypatch.setattr(config_mod, "config", isolated)

    agent = Agent(
        client=SimpleNamespace(close=AsyncMock()),
        mcp=_make_dummy_mcp(),
        model="gpt-6.2-astra",
        provider=PROVIDER_OPENAI,
    )
    state = CliState(PROVIDER_OPENAI, "gpt-6.2-astra", reasoning_effort="low")
    cfg = AutoRouteConfig(
        provider=PROVIDER_OPENAI,
        planner=RoleModelConfig("gpt-6.2-astra", "high"),
        executor=RoleModelConfig("gpt-6.2-sol", "medium"),
    )

    with patch("pocket_agent.system.auth.get_provider_client", return_value=SimpleNamespace(close=AsyncMock())):
        asyncio.run(switch_auto_route(agent, state, cfg, Mock()))
        assert agent.reasoning_effort == "high"
        assert state.reasoning_effort == "high"

        asyncio.run(switch_model(agent, state, PROVIDER_OPENAI, "gpt-6.2-sol", Mock()))

    assert agent.auto_route is None
    assert state.auto_route_enabled is False
    assert agent.reasoning_effort == "low"
    assert state.reasoning_effort == "low"


def test_internal_ephemeral_subagents_default_to_auto_reasoning_effort(monkeypatch):
    from pocket_agent.core.auto_learn import AutoLearnService

    agent = Agent(
        client=MagicMock(),
        mcp=_make_dummy_mcp(),
        model="gemini-4-neon",
        provider=PROVIDER_GEMINI,
    )
    assert agent.create_ephemeral_subagent("sp").reasoning_effort == "auto"

    recorded_efforts: list[str] = []

    def _spy_ephemeral(*_args, **kwargs):
        recorded_efforts.append(kwargs.get("reasoning_effort", ""))
        return SimpleNamespace(chat=AsyncMock(return_value=("", "summary result", "0s")))

    monkeypatch.setattr(agent, "create_ephemeral_subagent", _spy_ephemeral)
    monkeypatch.setattr(agent, "_run_subagent", AsyncMock(return_value="sub result"))
    monkeypatch.setattr("pocket_agent.core.agent.get_subagent", lambda _name: None)

    asyncio.run(agent.run_parallel_subagents([{"name": "researcher", "task": "check"}]))
    assert recorded_efforts == ["auto"]

    recorded_efforts.clear()
    agent.history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "done"}]
    asyncio.run(AutoLearnService.extract_skill(agent))
    assert recorded_efforts == ["auto"]


def test_auto_route_planner_blocked_write_guides_handoff_and_narrows_after_consecutive_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "mini_tool.py"
    handoff_args = json.dumps(
        {
            "plan": f"Create standalone utility script {target}.",
            "target_files": [str(target)],
            "steps": ["Create mini_tool.py"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("w1", "write_to_file"),
                EventToolCallDone(
                    "w1",
                    "write_to_file",
                    json.dumps({"path": str(target), "content": "print(1)\n"}),
                ),
            ],
            [
                EventToolCallStart("s1", "run_command"),
                EventToolCallDone("s1", "run_command", '{"command": "echo hi"}'),
            ],
            [
                EventToolCallStart("h1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone(
                    "e1",
                    "write_to_file",
                    json.dumps({"path": str(target), "content": "print(1)\n"}),
                ),
            ],
            [EventText("已建立 mini_tool.py。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True

    _, reply, _ = asyncio.run(agent.chat("幫我寫一個小工具 mini_tool.py"))
    assert "已建立 mini_tool.py" in reply
    assert len(planner_eng.calls) == 3
    assert planner_eng.calls[2]["tool_names"] == [AUTO_ROUTE_HANDOFF_TOOL]
    round3_msgs = " ".join(str(m.get("content", "")) for m in planner_eng.calls[2]["input_items"])
    assert "[系統強制導引]" in round3_msgs
    assert target.read_text(encoding="utf-8") == "print(1)\n"


def test_auto_route_planner_missing_tool_excuse_triggers_single_handoff_audit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert detect_planner_missing_tool_excuse("我目前沒有寫入檔案的工具，只能先提供以下程式碼。") is True
    assert detect_planner_missing_tool_excuse("目前處於唯讀模式，無法建立檔案。") is True
    assert detect_planner_missing_tool_excuse("I do not have write_to_file in this phase.") is True
    assert detect_planner_missing_tool_excuse("Planner is in read-only mode and cannot create files.") is True
    assert detect_planner_missing_tool_excuse("Strategy Pattern 是將演算法封裝為獨立類別的設計模式。") is False
    assert detect_planner_missing_tool_excuse("") is False

    target = tmp_path / "helper.py"
    handoff_args = json.dumps(
        {
            "plan": f"Create {target}.",
            "target_files": [str(target)],
            "steps": ["Write helper.py"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [EventText("我目前沒有可以寫入檔案的工具，以下是小工具程式碼：\n```python\nprint('ok')\n```")],
            [
                EventToolCallStart("h1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone(
                    "e1",
                    "write_to_file",
                    json.dumps({"path": str(target), "content": "print('ok')\n"}),
                ),
            ],
            [EventText("已完成建立 helper.py。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True

    _, reply, _ = asyncio.run(agent.chat("幫我寫一個 helper.py"))
    assert "已完成建立 helper.py" in reply
    assert len(planner_eng.calls) == 2
    nudge_msgs = " ".join(str(m.get("content", "")) for m in planner_eng.calls[1]["input_items"])
    assert "[系統交棒稽核]" in nudge_msgs
    assert target.read_text(encoding="utf-8") == "print('ok')\n"


def test_auto_route_planner_web_checkpoint_omits_write_and_scratch_reminders(monkeypatch):
    monkeypatch.setattr("pocket_agent.core.agent.call_web_tool", lambda _name, _args: "搜尋結果")

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [EventToolCallStart("s1", "search_web"), EventToolCallDone("s1", "search_web", '{"query": "q1"}')],
            [EventToolCallStart("s2", "search_web"), EventToolCallDone("s2", "search_web", '{"query": "q2"}')],
            [EventToolCallStart("s3", "search_web"), EventToolCallDone("s3", "search_web", '{"query": "q3"}')],
            [EventText("已完成唯讀整理。")],
        ],
    )
    executor_eng = _ScriptedEngine("gemini-4-hydrogen", [])
    agent = _make_auto_route_agent(planner_eng, executor_eng)

    _, reply, _ = asyncio.run(agent.chat("查詢網路資料"))
    assert "已完成唯讀整理" in reply
    last_outputs = [
        str(m.get("output", ""))
        for m in planner_eng.calls[3]["input_items"]
        if isinstance(m, dict) and m.get("type") == "function_call_output"
    ]
    assert len(last_outputs) == 3
    joined = "\n".join(last_outputs)
    assert "階段性筆記" not in joined
    assert "write_to_file" not in joined
    assert "write_scratch_note" not in joined


def test_auto_route_handoff_rejects_empty_steps_and_recovers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "script.py"
    bad_handoff = json.dumps(
        {
            "plan": f"Write utility script {target}.",
            "target_files": [str(target)],
            "steps": [],
        }
    )
    good_handoff = json.dumps(
        {
            "plan": f"Create {target} with main() printing ok.",
            "target_files": [str(target)],
            "steps": [f"Write {target} with main() printing ok"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("h_bad", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h_bad", AUTO_ROUTE_HANDOFF_TOOL, bad_handoff),
            ],
            [
                EventToolCallStart("h_good", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h_good", AUTO_ROUTE_HANDOFF_TOOL, good_handoff),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone(
                    "e1",
                    "write_to_file",
                    json.dumps({"path": str(target), "content": "print('ok')\n"}),
                ),
            ],
            [EventText("已依完整步驟建立 script.py。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True

    _, reply, _ = asyncio.run(agent.chat("幫我建立 script.py"))
    assert "已依完整步驟建立 script.py" in reply
    assert len(planner_eng.calls) == 2
    assert len(executor_eng.calls) == 2
    round2_msgs = " ".join(str(m.get("output", "")) for m in planner_eng.calls[1]["input_items"])
    assert "steps 參數不可為空" in round2_msgs
    assert target.read_text(encoding="utf-8") == "print('ok')\n"


def test_auto_route_clean_handoff_carries_turn_fetched_urls_and_anti_duplication_prompts(tmp_path, monkeypatch):
    """Planner 成功讀取網頁後，潔淨交棒僅攜帶本輪成功的實際網頁 URL（不含搜尋網址與上輪舊網址）。"""
    target = tmp_path / "coffee.md"

    def _fake_web(_name, args):
        if "query" in args:
            return "搜尋結果：https://ok.example.com/origins"
        url = args.get("url", "")
        if "fail" in url:
            return "[ERROR] HTTP 404"
        return f"網頁內容：{url}"

    monkeypatch.setattr("pocket_agent.core.agent.call_web_tool", _fake_web)

    handoff_args = json.dumps(
        {
            "plan": f"Create {target} with embedded verified coffee origin facts.",
            "target_files": [str(target)],
            "steps": [f"Write {target} using the embedded facts without re-fetching URLs"],
        }
    )
    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("w_s", "search_web"),
                EventToolCallDone("w_s", "search_web", '{"query": "coffee origin flavor"}'),
                EventToolCallStart("w_ok", "read_url_content"),
                EventToolCallDone("w_ok", "read_url_content", '{"url": "https://ok.example.com/origins"}'),
                EventToolCallStart("w_bad", "read_url_content"),
                EventToolCallDone("w_bad", "read_url_content", '{"url": "https://fail.example.com/404"}'),
            ],
            [
                EventToolCallStart("h1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone(
                    "e1",
                    "write_to_file",
                    json.dumps({"path": str(target), "content": "# Coffee\n"}),
                ),
            ],
            [EventText("已完成 coffee.md。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True
    agent.activity.record_url("https://stale-prev-turn.example.com/old", success=True, fetched=True)

    _, reply, _ = asyncio.run(agent.chat("查詢咖啡產區並輸出報告"))
    assert "已完成 coffee.md" in reply
    exec_handoff = json.dumps(executor_eng.calls[0]["input_items"], ensure_ascii=False)
    assert "https://ok.example.com/origins" in exec_handoff
    assert "duckduckgo.com" not in exec_handoff
    assert "https://fail.example.com/404" not in exec_handoff
    assert "stale-prev-turn.example.com" not in exec_handoff

    e_inst = build_executor_instructions()
    assert "Do NOT re-run `read_url_content` or `search_web`" in e_inst
    p_inst = build_planner_instructions()
    assert "re-fetch web pages" in p_inst
    assert "write_to_file" not in p_inst
    assert "write_scratch_note" not in p_inst


def test_auto_route_planner_allows_readonly_subagents_and_blocks_writable_subagents(tmp_path, monkeypatch):
    """Planner 僅暴露與執行唯讀子代理（強制唯讀、含研究網址增量入帳與 Planner 存檔提示），並拒絕可寫子代理。"""
    target = tmp_path / "report.md"
    ro_def = {
        "name": "researcher",
        "description": "ro web researcher",
        "allowed_tools": ["search_web", "read_url_content", "read_file", "write_scratch_note"],
        "post_actions": {"require_save_prompt": True},
        "system_prompt": "RO_SUB_PROMPT",
    }
    rw_def = {
        "name": "coder",
        "description": "writable coder",
        "allowed_tools": ["read_file", "write_to_file", "run_command"],
        "system_prompt": "RW_SUB_PROMPT",
    }
    defs = {"researcher": ro_def, "coder": rw_def}
    monkeypatch.setattr("pocket_agent.core.agent.get_subagent", lambda n: defs.get(n))
    monkeypatch.setattr("pocket_agent.core.tool_registry.get_subagent", lambda n: defs.get(n))
    monkeypatch.setattr("pocket_agent.core.subagents.list_subagents", lambda: [ro_def, rw_def])
    monkeypatch.setattr(
        "pocket_agent.core.agent.call_web_tool",
        lambda _name, args: f"內容：{args.get('url', '')}",
    )

    observed_sub_instances: list[Agent] = []
    orig_create = Agent.create_ephemeral_subagent

    def _spy_create(self, *args, **kwargs):
        sub = orig_create(self, *args, **kwargs)
        sub.get_engine_for_model = lambda _m=None: planner_eng
        observed_sub_instances.append(sub)
        return sub

    monkeypatch.setattr(Agent, "create_ephemeral_subagent", _spy_create)

    class _MixedPhaseEngine:
        supports_image_generation = False
        supports_reasoning_effort = True

        def __init__(self, model: str) -> None:
            self.model = model
            self.provider_name = PROVIDER_GEMINI
            self.calls: list[dict] = []
            self._planner_round = 0
            self._exec_round = 0

        def context_window(self) -> int:
            return 128_000

        async def fetch_context_window(self) -> int:
            return 128_000

        def format_reasoning_param(self, reasoning_effort: str | None) -> str | None:
            return reasoning_effort

        def is_non_retryable_error(self, _exc: Exception) -> bool:
            return False

        def is_context_overflow(self, _exc: Exception) -> bool:
            return False

        def is_invalid_tool_call_error(self, _exc: Exception) -> bool:
            return False

        def connection_error_hint(self, _exc: Exception) -> str | None:
            return None

        async def stream_chat(
            self,
            input_items: list,
            instructions: str,
            tools: list,
            reasoning_param: object,
            cancel_check=None,
            build_tools_callback=None,
        ):
            if "RO_SUB_PROMPT" in instructions:
                if not any(isinstance(m, dict) and m.get("type") == "function_call" for m in input_items):
                    yield EventToolCallStart("sub_u1", "read_url_content")
                    yield EventToolCallDone(
                        "sub_u1",
                        "read_url_content",
                        '{"url": "https://subagent.example.com/guide"}',
                    )
                else:
                    yield EventText("子代理已完成產區整理。")
                return

            self.calls.append(
                {
                    "tool_names": [tool.get("name") for tool in tools],
                    "tools": tools,
                    "input_items": list(input_items),
                    "instructions": instructions,
                }
            )
            if self.model == "gemini-4-neon":
                self._planner_round += 1
                if self._planner_round == 1:
                    yield EventToolCallStart("p_sub", "run_subagents_parallel")
                    yield EventToolCallDone(
                        "p_sub",
                        "run_subagents_parallel",
                        json.dumps({"tasks": [{"name": "researcher", "task": "研究手沖"}]}),
                    )
                elif self._planner_round == 2:
                    yield EventToolCallStart("p_rw", "run_subagent")
                    yield EventToolCallDone(
                        "p_rw",
                        "run_subagent",
                        json.dumps({"name": "coder", "task": "寫入檔案"}),
                    )
                else:
                    handoff_args = json.dumps(
                        {
                            "plan": f"Write {target} using subagent research.",
                            "target_files": [str(target)],
                            "steps": [f"Create {target}"],
                        }
                    )
                    yield EventToolCallStart("p_h", AUTO_ROUTE_HANDOFF_TOOL)
                    yield EventToolCallDone("p_h", AUTO_ROUTE_HANDOFF_TOOL, handoff_args)
            else:
                self._exec_round += 1
                if self._exec_round == 1:
                    yield EventToolCallStart("e_w", "write_to_file")
                    yield EventToolCallDone(
                        "e_w",
                        "write_to_file",
                        json.dumps({"path": str(target), "content": "# Report\n"}),
                    )
                else:
                    yield EventText("已完成報告落檔。")

    planner_eng = _MixedPhaseEngine("gemini-4-neon")
    executor_eng = _MixedPhaseEngine("gemini-4-hydrogen")
    agent = _make_auto_route_agent(planner_eng, executor_eng)  # type: ignore[arg-type]
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True
    agent.on_confirm = lambda *_a: True

    _, reply, _ = asyncio.run(agent.chat("派子代理研究並產出 report.md"))
    assert "已完成報告落檔" in reply
    assert target.read_text(encoding="utf-8") == "# Report\n"

    # Planner 工具清單含唯讀子代理工具但不含寫檔工具，且 Schema enum 僅列 researcher
    p_tool_names = planner_eng.calls[0]["tool_names"]
    assert "run_subagent" in p_tool_names
    assert "run_subagents_parallel" in p_tool_names
    assert "start_background_subagent" in p_tool_names
    assert "write_to_file" not in p_tool_names
    assert "write_scratch_note" not in p_tool_names

    parallel_schema = next(t for t in planner_eng.calls[0]["tools"] if t.get("name") == "run_subagents_parallel")
    enum_names = parallel_schema["parameters"]["properties"]["tasks"]["items"]["properties"]["name"]["enum"]
    assert enum_names == ["researcher"]

    # Planner 第 2 輪應收到 Planner 專屬存檔提示，且呼叫可寫子代理 coder 被拒絕
    p_round2 = json.dumps(planner_eng.calls[1]["input_items"], ensure_ascii=False)
    assert "目前處於唯讀 Planner 階段" in p_round2
    assert "無須**再呼叫 `ask_question`" in p_round2

    p_round3 = json.dumps(planner_eng.calls[2]["input_items"], ensure_ascii=False)
    assert "包含非唯讀工具" in p_round3

    # Executor 交棒訊息應包含唯讀子代理讀取的網址，且子代理強制唯讀無互動
    exec_handoff = json.dumps(executor_eng.calls[0]["input_items"], ensure_ascii=False)
    assert "https://subagent.example.com/guide" in exec_handoff
    assert len(observed_sub_instances) == 1
    sub_inst = observed_sub_instances[0]
    assert sub_inst.on_confirm is None
    assert sub_inst.accept_edits is False
    assert sub_inst._non_interactive is True
    assert "write_scratch_note" in (sub_inst.allowed_tools or [])
    assert "write_to_file" not in (sub_inst.allowed_tools or [])


def test_plan_step_tracker_unit_behavior():
    """PlanStepTracker 應正確轉型 1-based 編號、依優先序套用狀態、忽略無效編號且不報錯。"""
    from pocket_agent.core.routing import PlanStepTracker

    tracker = PlanStepTracker(["  Step one  ", "", "Step two", "Step three"])
    assert tracker.total == 3
    assert tracker.completed == 0

    changed, ignored = tracker.apply_updates(
        done=[1, "3", True, 99, "bad"],
        in_progress=[1, 2],
    )
    assert changed is True
    assert ignored == ["True", "99", "bad"]
    snap = tracker.snapshot()
    assert snap["completed"] == 2
    assert snap["total"] == 3
    assert [s["status"] for s in snap["steps"]] == ["done", "in_progress", "done"]

    changed_again, _ = tracker.apply_updates(done=[1], in_progress=[2])
    assert changed_again is False
    msg = tracker.format_status(changed=True, ignored=ignored)
    assert msg.startswith("[PLAN_STEPS]")
    assert "2/3 完成" in msg


def test_auto_route_step_tracking_single_vs_multi_step_and_clean_history(tmp_path, monkeypatch):
    """單一步驟交棒不注入 update_plan_steps；多步驟交棒支援同輪更新進度、Re-plan 重置且不殘留歷史。"""
    from pocket_agent.system.constants import AUTO_ROUTE_STEPS_TOOL

    monkeypatch.chdir(tmp_path)
    target = tmp_path / "app.py"
    single_handoff = json.dumps(
        {
            "plan": f"Create {target}.",
            "target_files": [str(target)],
            "steps": ["Create app.py"],
        }
    )
    planner_single = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("h1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("h1", AUTO_ROUTE_HANDOFF_TOOL, single_handoff),
            ]
        ],
    )
    executor_single = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("w1", "write_to_file"),
                EventToolCallDone("w1", "write_to_file", json.dumps({"path": str(target), "content": "x = 1\n"})),
            ],
            [EventText("單步完成。")],
        ],
    )
    agent_single = _make_auto_route_agent(planner_single, executor_single)
    agent_single.workspace_dirs = [str(tmp_path)]
    agent_single.accept_edits = True
    single_events: list[tuple[str, object]] = []
    agent_single.on_stream = lambda kind, data: single_events.append((kind, data))

    _, reply_single, _ = asyncio.run(agent_single.chat("建立單步 app.py"))
    assert "單步完成" in reply_single
    assert AUTO_ROUTE_STEPS_TOOL not in executor_single.calls[0]["tool_names"]
    exec_phase_single = next(d for k, d in single_events if k == "phase_change" and d["phase"] == "executor")
    assert len(exec_phase_single["steps"]) == 1

    # 多步驟（含 Re-plan 重置與同輪平行呼叫 update_plan_steps + write_to_file）
    target2 = tmp_path / "multi.py"
    handoff_v1 = json.dumps(
        {
            "plan": f"Create {target2}.",
            "target_files": [str(target2)],
            "steps": ["Old step 1", "Old step 2"],
            "summary": "Initial multi-step",
        }
    )
    handoff_v2 = json.dumps(
        {
            "plan": f"Create {target2} cleanly.",
            "target_files": [str(target2)],
            "steps": ["Write multi.py", "Verify output"],
            "summary": "Revised multi-step",
        }
    )
    planner_multi = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_v1),
            ],
            [
                EventToolCallStart("p2", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p2", AUTO_ROUTE_HANDOFF_TOOL, handoff_v2),
            ],
        ],
    )
    executor_multi = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("u0", AUTO_ROUTE_STEPS_TOOL),
                EventToolCallDone("u0", AUTO_ROUTE_STEPS_TOOL, '{"in_progress": [1]}'),
            ],
            [
                EventToolCallStart("rep", AUTO_ROUTE_REPORT_TOOL),
                EventToolCallDone("rep", AUTO_ROUTE_REPORT_TOOL, '{"issue": "Need revised steps"}'),
            ],
            [
                EventToolCallStart("u1", AUTO_ROUTE_STEPS_TOOL),
                EventToolCallDone("u1", AUTO_ROUTE_STEPS_TOOL, '{"done": [1], "in_progress": [2]}'),
                EventToolCallStart("w2", "write_to_file"),
                EventToolCallDone("w2", "write_to_file", json.dumps({"path": str(target2), "content": "y = 2\n"})),
            ],
            [
                EventToolCallStart("u2", AUTO_ROUTE_STEPS_TOOL),
                EventToolCallDone("u2", AUTO_ROUTE_STEPS_TOOL, '{"done": [2]}'),
            ],
            [EventText("多步完成。")],
        ],
    )
    agent_multi = _make_auto_route_agent(planner_multi, executor_multi)
    agent_multi.workspace_dirs = [str(tmp_path)]
    agent_multi.accept_edits = True
    multi_events: list[tuple[str, object]] = []
    agent_multi.on_stream = lambda kind, data: multi_events.append((kind, data))

    _, reply_multi, _ = asyncio.run(agent_multi.chat("建立多步 multi.py"))
    assert "多步完成" in reply_multi
    assert len(planner_multi.calls) == 2
    assert target2.read_text(encoding="utf-8") == "y = 2\n"
    assert AUTO_ROUTE_STEPS_TOOL in executor_multi.calls[0]["tool_names"]
    assert AUTO_ROUTE_STEPS_TOOL in executor_multi.calls[1]["instructions"]

    step_updates = [d for k, d in multi_events if k == "plan_steps_update" and isinstance(d, dict)]
    assert len(step_updates) >= 2
    assert step_updates[-1]["completed"] == 2
    assert step_updates[-1]["total"] == 2
    assert [s["title"] for s in step_updates[-1]["steps"]] == ["Write multi.py", "Verify output"]

    serialized = json.dumps(agent_multi.history, ensure_ascii=False)
    assert AUTO_ROUTE_STEPS_TOOL not in serialized
    assert agent_multi._plan_steps is None


def test_renderer_plan_steps_expansion_live_tree_and_silence_in_both_locales():
    """CliRenderer 應展開交棒步驟、支援雙語系 PlanStepStatus、相容 shape 重設且不洗版 update_plan_steps。"""
    from pocket_agent.frontend.cli.render import PlanStepStatus, reset_live_render_shape
    from pocket_agent.system.constants import AUTO_ROUTE_MAX_DISPLAY_STEPS, AUTO_ROUTE_STEPS_TOOL
    from pocket_agent.system.i18n import get_locale, set_locale

    prev_locale = get_locale()
    try:
        for locale, expected_header, expected_more in (
            ("zh_TW", "2/4 步驟 · 執行中", "尚有 2 項步驟"),
            ("en_US", "2/4 steps · Running", "2 more step(s)"),
        ):
            set_locale(locale)
            stream = StringIO()
            console = Console(file=stream, force_terminal=False, no_color=True, width=100)
            renderer = CliRenderer(console)
            renderer._state = CliState(PROVIDER_GEMINI, "gemini-4-neon", auto_route_enabled=True)

            steps = [
                {"index": 1, "title": "Inspect schema", "status": "pending"},
                {"index": 2, "title": "Update handler", "status": "pending"},
            ]
            renderer.event(
                "phase_change",
                {
                    "phase": "executor",
                    "model": "gemini-4-hydrogen",
                    "effort": "medium",
                    "summary": "Apply step changes",
                    "steps": steps,
                },
            )
            renderer.event(
                "plan_steps_update",
                {
                    "steps": [
                        {"index": 1, "title": "Inspect schema", "status": "done"},
                        {"index": 2, "title": "Update handler", "status": "in_progress"},
                    ],
                    "completed": 1,
                    "total": 2,
                },
            )
            # update_plan_steps 靜默執行，不應印出多餘 Action 行
            renderer.event("tool_stream_start", AUTO_ROUTE_STEPS_TOOL)
            renderer.event("tool_start", {"call_id": "s1", "name": AUTO_ROUTE_STEPS_TOOL, "arguments": "{}"})
            renderer.event("tool_done", {"call_id": "s1", "name": AUTO_ROUTE_STEPS_TOOL, "ok": True, "status": "ok"})
            renderer.reply("Done", 0.5, 10, streamed=False)

            out = stream.getvalue()
            assert "1. Inspect schema" in out
            assert "2. Update handler" in out
            assert AUTO_ROUTE_STEPS_TOOL not in out

            status_view = PlanStepStatus(
                "執行中" if locale == "zh_TW" else "Running",
                [
                    {"index": 1, "title": "Step A", "status": "done"},
                    {"index": 2, "title": "Step B", "status": "skipped"},
                    {"index": 3, "title": "Step C", "status": "in_progress"},
                    {"index": 4, "title": "Step D", "status": "failed"},
                ],
                console,
                completed=2,
                total=4,
            )
            buf = StringIO()
            render_console = Console(file=buf, force_terminal=False, no_color=True, width=100)
            render_console.print(status_view._build_renderable())
            rendered_tree = buf.getvalue()
            assert expected_header in rendered_tree
            assert "✓ Step A" in rendered_tree
            assert "– Step B" in rendered_tree
            assert "● Step C" in rendered_tree
            assert "✗ Step D" in rendered_tree

            # 超過顯示上限應顯示省略提示，且 reset_live_render_shape 可正常清除 _shape
            many_steps = [
                {"index": i + 1, "title": f"Item {i + 1}", "status": "pending"}
                for i in range(AUTO_ROUTE_MAX_DISPLAY_STEPS + 2)
            ]
            overflow_status = PlanStepStatus("Running", many_steps, console, completed=0, total=len(many_steps))
            buf_many = StringIO()
            Console(file=buf_many, force_terminal=False, no_color=True, width=100).print(
                overflow_status._build_renderable()
            )
            assert expected_more in buf_many.getvalue()
            overflow_status._live._live_render._shape = (10, 5)
            reset_live_render_shape(overflow_status)
            assert overflow_status._live._live_render._shape is None
    finally:
        set_locale(prev_locale)


def test_auto_route_role_usage_tracking_and_reset():
    from pocket_agent.core.routing import AutoRouteUsageStats

    handoff_args = json.dumps(
        {
            "plan": "1. Edit target file.",
            "target_files": [],
            "steps": ["Edit target.py"],
            "summary": "Edit target file",
        }
    )
    replan_args = json.dumps({"issue": "Target missing", "completed_steps": "None", "evidence": "Not found"})

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("c1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("c1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
                EventUsage(total_tokens=100, input_tokens=60),
            ],
            [
                EventToolCallStart("c3", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("c3", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
                EventUsage(total_tokens=50, input_tokens=30),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("c2", AUTO_ROUTE_REPORT_TOOL),
                EventToolCallDone("c2", AUTO_ROUTE_REPORT_TOOL, replan_args),
                EventUsage(total_tokens=200, input_tokens=120),
            ],
            [
                EventText("Completed."),
                EventUsage(total_tokens=250, input_tokens=150),
            ],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)

    _, reply, _ = asyncio.run(agent.chat("測試分角色用量統計"))
    assert "Completed." in reply
    assert agent.total_tokens == 600
    assert isinstance(agent.last_turn_role_usage, AutoRouteUsageStats)
    assert agent.last_turn_role_usage.planner.total_tokens == 150
    assert agent.last_turn_role_usage.planner.input_tokens == 90
    assert agent.last_turn_role_usage.planner.calls == 2
    assert agent.last_turn_role_usage.executor.total_tokens == 450
    assert agent.last_turn_role_usage.executor.input_tokens == 270
    assert agent.last_turn_role_usage.executor.calls == 2
    assert agent.last_turn_role_usage.executor_offload_pct == 75
    assert agent.last_turn_role_usage.planner_pct == 25

    assert agent.session_role_usage.planner.total_tokens == 150
    assert agent.session_role_usage.executor.total_tokens == 450

    agent.clear_history()
    assert agent.last_turn_role_usage is None
    assert agent.session_role_usage.total_tokens == 0
    assert agent.session_role_usage.total_calls == 0


def test_final_review_policy_strategy_table():
    from pocket_agent.core.routing import FinalReviewContext, normalize_final_review_mode, should_trigger_final_review

    assert normalize_final_review_mode("ALWAYS") == "always"
    assert normalize_final_review_mode("invalid-mode") == "auto"

    short_ctx = FinalReviewContext(mutating_executed=True, rounds_executed=2, step_count=2, mutated_file_count=1)
    long_rounds_ctx = FinalReviewContext(mutating_executed=True, rounds_executed=6, step_count=2, mutated_file_count=1)
    multi_file_ctx = FinalReviewContext(mutating_executed=True, rounds_executed=3, step_count=4, mutated_file_count=2)
    readonly_ctx = FinalReviewContext(mutating_executed=False, rounds_executed=8, step_count=5, mutated_file_count=0)

    assert should_trigger_final_review("off", long_rounds_ctx) is False
    assert should_trigger_final_review("always", short_ctx) is True
    assert should_trigger_final_review("always", readonly_ctx) is False
    assert should_trigger_final_review("auto", short_ctx) is False
    assert should_trigger_final_review("auto", long_rounds_ctx) is True
    assert should_trigger_final_review("auto", multi_file_ctx) is True
    assert should_trigger_final_review("auto", readonly_ctx) is False


def test_auto_route_scheduled_mid_task_review(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    handoff_1 = json.dumps(
        {
            "plan": "Create a.txt then b.txt.",
            "target_files": ["a.txt", "b.txt"],
            "steps": ["Write a.txt", "Write b.txt"],
            "summary": "Create two files",
        }
    )
    handoff_2 = json.dumps(
        {
            "plan": "Finish creating b.txt.",
            "target_files": ["b.txt"],
            "steps": ["Write b.txt"],
            "summary": "Finish b.txt",
        }
    )
    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_1),
                EventUsage(total_tokens=40, input_tokens=20),
            ],
            [
                # Mid-task scheduled review inspects and hands off remaining step
                EventToolCallStart("r1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("r1", AUTO_ROUTE_HANDOFF_TOOL, handoff_2),
                EventUsage(total_tokens=30, input_tokens=15),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone("e1", "write_to_file", json.dumps({"path": "a.txt", "content": "A"})),
                EventUsage(total_tokens=50, input_tokens=25),
            ],
            [
                EventToolCallStart("e2", "write_to_file"),
                EventToolCallDone("e2", "write_to_file", json.dumps({"path": "b.txt", "content": "B"})),
                EventUsage(total_tokens=50, input_tokens=25),
            ],
            [
                EventToolCallStart("e3", "write_to_file"),
                EventToolCallDone(
                    "e3",
                    "write_to_file",
                    json.dumps({"path": "b.txt", "content": "B2", "overwrite": True}),
                ),
                EventUsage(total_tokens=50, input_tokens=25),
            ],
            [
                EventText("已完成 a.txt 與 b.txt。"),
                EventUsage(total_tokens=30, input_tokens=15),
            ],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.auto_route = AutoRouteConfig(
        provider=PROVIDER_GEMINI,
        planner=RoleModelConfig(model="gemini-4-neon", reasoning_effort="high"),
        executor=RoleModelConfig(model="gemini-4-hydrogen", reasoning_effort="medium"),
        max_replans=2,
        max_reviews=1,
        review_interval=2,
        final_review="off",
    )
    agent.on_confirm = lambda _desc: True
    emitted: list[tuple[str, object]] = []
    agent.on_stream = lambda kind, data: emitted.append((kind, data))

    _, reply, _ = asyncio.run(agent.chat("建立兩個檔案"))
    assert "已完成 a.txt 與 b.txt" in reply
    assert agent.last_turn_route_summary == "P→E, 1 review"
    assert agent.last_turn_role_usage is not None
    assert agent.last_turn_role_usage.planner.total_tokens == 70
    assert agent.last_turn_role_usage.executor.total_tokens == 180

    review_events = [
        d for k, d in emitted if k == "phase_change" and isinstance(d, dict) and d.get("phase") == "review"
    ]
    assert len(review_events) == 1
    assert review_events[0]["trigger"] == "scheduled"
    # Review 階段必須保持嚴格唯讀
    assert "write_to_file" not in planner_eng.calls[1]["tool_names"]
    assert AUTO_ROUTE_HANDOFF_TOOL in planner_eng.calls[1]["tool_names"]

    serialized = json.dumps(agent.history, ensure_ascii=False)
    assert "[Auto-Route Plan Review" not in serialized


def test_auto_route_final_review_approval_and_rehandoff(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    handoff = json.dumps(
        {
            "plan": "Write out.txt.",
            "target_files": ["out.txt"],
            "steps": ["Write out.txt"],
            "summary": "Write out.txt",
        }
    )

    # 1. Final review approves without re-handoff -> combined reply
    p_approve = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff),
            ],
            [
                EventText("審查一致：out.txt 已依計畫寫入。"),
            ],
        ],
    )
    e_approve = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone("e1", "write_to_file", json.dumps({"path": "out.txt", "content": "ok"})),
            ],
            [
                EventText("已寫入 out.txt。"),
            ],
        ],
    )
    agent1 = _make_auto_route_agent(p_approve, e_approve)
    agent1.auto_route = AutoRouteConfig(
        provider=PROVIDER_GEMINI,
        planner=RoleModelConfig(model="gemini-4-neon", reasoning_effort="high"),
        executor=RoleModelConfig(model="gemini-4-hydrogen", reasoning_effort="medium"),
        max_reviews=1,
        review_interval=0,
        final_review="always",
    )
    agent1.on_confirm = lambda _desc: True
    _, reply1, _ = asyncio.run(agent1.chat("寫入 out.txt"))
    assert "已寫入 out.txt。" in reply1
    assert "審查一致：out.txt 已依計畫寫入。" in reply1
    assert agent1.last_turn_route_summary == "P→E, 1 review"

    # 2. Final review detects gap and hands off corrective step; max_reviews=1 prevents second review
    fix_handoff = json.dumps(
        {
            "plan": "Append missing footer to out.txt.",
            "target_files": ["out.txt"],
            "steps": ["Update out.txt"],
            "summary": "Fix out.txt",
        }
    )
    p_fix = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff),
            ],
            [
                EventToolCallStart("r1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("r1", AUTO_ROUTE_HANDOFF_TOOL, fix_handoff),
            ],
        ],
    )
    e_fix = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone("e1", "write_to_file", json.dumps({"path": "out.txt", "content": "v1"})),
            ],
            [EventText("初版完成。")],
            [
                EventToolCallStart("e2", "write_to_file"),
                EventToolCallDone(
                    "e2",
                    "write_to_file",
                    json.dumps({"path": "out.txt", "content": "v2", "overwrite": True}),
                ),
            ],
            [EventText("已補齊修正內容。")],
        ],
    )
    agent2 = _make_auto_route_agent(p_fix, e_fix)
    agent2.auto_route = AutoRouteConfig(
        provider=PROVIDER_GEMINI,
        planner=RoleModelConfig(model="gemini-4-neon", reasoning_effort="high"),
        executor=RoleModelConfig(model="gemini-4-hydrogen", reasoning_effort="medium"),
        max_reviews=1,
        review_interval=0,
        final_review="always",
    )
    agent2.on_confirm = lambda _desc: True
    _, reply2, _ = asyncio.run(agent2.chat("寫入並修正 out.txt"))
    assert "已補齊修正內容。" in reply2
    assert agent2.last_turn_route_summary == "P→E, 1 review"
    assert len(p_fix.calls) == 2


def test_review_phase_inherits_planner_readonly_boundaries():
    client = MagicMock()
    client.base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
    agent = Agent(
        client=client,
        mcp=_make_dummy_mcp(),
        model="gemini-4-neon",
        provider=PROVIDER_GEMINI,
    )
    agent._active_phase = "review"
    from pocket_agent.core.routing import build_planner_allowed_tools

    tools = agent._build_tools(allowed_tools_override=build_planner_allowed_tools(agent))
    tool_names = {t.get("name") for t in tools}
    assert "write_to_file" not in tool_names
    assert "run_command" not in tool_names
    assert "write_scratch_note" not in tool_names
    assert "read_file" in tool_names


def test_cli_review_banners_role_footer_and_usage_command():
    from pocket_agent.core.routing import AutoRouteUsageStats
    from pocket_agent.frontend.cli.commands.core import CommandContext
    from pocket_agent.frontend.cli.commands.misc import UsageCommand
    from pocket_agent.system.i18n import get_locale, set_locale

    prev_locale = get_locale()
    try:
        set_locale("zh_TW")
        stream = StringIO()
        state = CliState(
            PROVIDER_GEMINI,
            "gemini-4-neon",
            auto_route_enabled=True,
            planner_model="gemini-4-neon",
            planner_effort="high",
            executor_model="gemini-4-hydrogen",
            executor_effort="medium",
        )
        renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=120))
        renderer._state = state

        renderer.event(
            "phase_change",
            {"phase": "review", "trigger": "scheduled", "model": "gemini-4-neon", "review_count": 1, "max_reviews": 2},
        )
        renderer.event(
            "phase_change",
            {"phase": "review", "trigger": "final", "model": "gemini-4-neon", "review_count": 2, "max_reviews": 2},
        )

        role_usage = AutoRouteUsageStats()
        role_usage.record_call("planner")
        role_usage.record_usage("planner", total_tokens=2000, input_tokens=1000)
        role_usage.record_call("executor")
        role_usage.record_call("executor")
        role_usage.record_usage("executor", total_tokens=8000, input_tokens=4000)
        state.record_turn_role_usage(role_usage)
        state.last_turn_route_summary = "P→E, 1 review"
        state.session_tokens = 10000
        renderer.reply("Done", 1.5, 10000, streamed=False)

        out = stream.getvalue()
        assert "長任務中段進度審查" in out
        assert "收尾一致性審查" in out
        assert "Auto-Route (P→E, 1 review · P 2k / E 8k, E 80%)" in out

        # /usage 指令應顯示分角色明細
        usage_stream = StringIO()
        usage_renderer = CliRenderer(Console(file=usage_stream, force_terminal=False, no_color=True, width=120))
        dummy_agent = SimpleNamespace(context_usage=None)
        ctx = CommandContext(agent=dummy_agent, state=state, reader=Mock(), renderer=usage_renderer, tools=[])
        asyncio.run(UsageCommand().execute(ctx, ""))
        usage_out = usage_stream.getvalue()
        assert "Planner (gemini-4-neon)：2,000 tokens (20%) · 1 次呼叫" in usage_out
        assert "Executor (gemini-4-hydrogen)：8,000 tokens (80%) · 2 次呼叫" in usage_out
        assert "Executor 承接比例：80%" in usage_out

        state.reset_role_usage()
        assert state.session_planner_tokens == 0
        assert state.session_executor_tokens == 0
        assert state.last_turn_planner_tokens == 0
    finally:
        set_locale(prev_locale)


def test_resolve_subagent_model_and_effort_respects_auto_route_subagent_role():
    """Auto-Route 期間若子代理未覆寫模型，預設依 subagent_role='executor' 沿用輕量角色設定。"""
    from pocket_agent.core.routing import AutoRouteConfig, RoleModelConfig, resolve_subagent_model_and_effort

    cfg_exec = AutoRouteConfig(
        provider="openrouter",
        planner=RoleModelConfig(model="heavy-planner", reasoning_effort="high"),
        executor=RoleModelConfig(model="fast-executor", reasoning_effort="medium"),
        subagent_role="executor",
    )
    assert resolve_subagent_model_and_effort(
        sub_config={},
        parent_reasoning_effort="high",
        auto_route_cfg=cfg_exec,
        active_phase="planner",
    ) == ("fast-executor", "medium")

    cfg_plan = AutoRouteConfig(
        provider="openrouter",
        planner=RoleModelConfig(model="heavy-planner", reasoning_effort="high"),
        executor=RoleModelConfig(model="fast-executor", reasoning_effort="medium"),
        subagent_role="planner",
    )
    assert resolve_subagent_model_and_effort(
        sub_config={},
        parent_reasoning_effort="high",
        auto_route_cfg=cfg_plan,
        active_phase="planner",
    ) == ("heavy-planner", "high")

    assert resolve_subagent_model_and_effort(
        sub_config={"model": "custom-sub", "reasoning_effort": "low"},
        parent_reasoning_effort="high",
        auto_route_cfg=cfg_exec,
        active_phase="planner",
    ) == ("custom-sub", "low")

    assert resolve_subagent_model_and_effort(
        sub_config={},
        parent_reasoning_effort="high",
        auto_route_cfg=None,
        active_phase=None,
    ) == (None, "high")


def test_read_document_rejects_remote_url_with_read_url_content_hint():
    """read_document 遇到 http(s) URL 時應提早拒絕並引導改用 read_url_content。"""
    from pocket_agent.tools.document import call_document_tool

    res = call_document_tool("read_document", {"path": "https://example.com/report.pdf"})
    assert res.startswith("[ERROR]")
    assert "read_url_content" in res


def test_multi_status_updates_on_tool_done_and_prints_above():
    """平行子代理工具完成後應透過 print_above 印出並將該列狀態重置為思考中。"""
    from io import StringIO
    from unittest.mock import Mock

    from rich.console import Console

    from pocket_agent.frontend.cli.render import CliRenderer, MultiStatus
    from pocket_agent.system.i18n import get_locale, set_locale, t

    prev_locale = get_locale()
    set_locale("zh_TW")
    try:
        console = Console(file=StringIO(), force_terminal=False, no_color=True, width=100)
        renderer = CliRenderer(console)
        ms = MultiStatus("平行執行中", ["researcher#1", "researcher#2"], console)
        ms.is_running = True
        ms.print_above = Mock()
        ms.update("[researcher#1] 執行 search_web…")
        renderer._active_status = ms

        renderer._pending_tools.clear()
        renderer.event(
            "tool_start",
            {
                "call_id": "call-1",
                "name": "researcher#1::search_web",
                "arguments": '{"query": "quantum"}',
                "is_safe_read": True,
            },
        )
        assert "search_web" in ms._states["researcher#1"]
        renderer.event(
            "tool_done", {"name": "researcher#1::search_web", "call_id": "call-1", "ok": True, "status": "ok"}
        )

        ms.print_above.assert_called()
        assert ms._states["researcher#1"] == t("cli.status_thinking")
    finally:
        set_locale(prev_locale)


def test_run_subagent_merges_scratch_note_paths_into_parent(tmp_path):
    """子代理執行完畢後應將產生的 scratch_note_paths 去重併入父代理。"""
    from unittest.mock import AsyncMock, MagicMock, patch

    from pocket_agent.core.agent import Agent

    parent = Agent(client=MagicMock(), mcp=_make_dummy_mcp(), model="planner-model")
    parent.scratch_note_paths = [str(tmp_path / "existing.md")]

    sub = Agent(client=MagicMock(), mcp=_make_dummy_mcp(), model="executor-model", is_subagent=True)
    sub.scratch_note_paths = [str(tmp_path / "existing.md"), str(tmp_path / "note_1.md")]
    sub.chat = AsyncMock(return_value=("", "done", ""))

    parent.create_ephemeral_subagent = MagicMock(return_value=sub)
    sub_def = {"name": "researcher", "prompt": "research", "allowed_tools": ["search_web"]}

    with patch("pocket_agent.core.agent.get_subagent", return_value=sub_def):
        out = asyncio.run(parent._run_subagent({"name": "researcher", "task": "check quantum"}))

    assert "done" in out
    assert parent.scratch_note_paths == [
        str(tmp_path / "existing.md"),
        str(tmp_path / "note_1.md"),
    ]


def test_auto_route_handoff_propagates_subagent_notes_and_excludes_subagent_tools_in_executor():
    """交棒應帶入 Planner 已完成子代理與筆記路徑，且 Executor 工具清單與執行期皆排除子代理工具。"""
    from unittest.mock import MagicMock

    from pocket_agent.core.agent import Agent
    from pocket_agent.core.routing import (
        PLANNER_SUBAGENT_TOOL_NAMES,
        AutoRouteConfig,
        AutoRouteStrategy,
        HandoffSignal,
        RoleModelConfig,
    )
    from pocket_agent.engines.base import EventText, EventToolCallDone, EventToolCallStart

    cfg = AutoRouteConfig(
        provider="openrouter",
        planner=RoleModelConfig(model="planner-model", reasoning_effort="high"),
        executor=RoleModelConfig(model="executor-model", reasoning_effort="medium"),
    )
    agent = Agent(client=MagicMock(), mcp=_make_dummy_mcp(), model="planner-model")
    agent.history.append({"role": "user", "content": "研究並產出報告"})
    agent.scratch_note_paths = ["C:/tmp/pre_existing.md"]

    captured_tool_names: list[list[str]] = []

    class _MockEngine:
        supports_image_generation = False
        supports_header_quota = False
        supports_reasoning_effort = True
        provider_name = "openrouter"
        stream_idle_timeout_sec = None

        def __init__(self, model: str):
            self.model = model
            self._step = 0

        def context_window(self):
            return 128000

        def format_reasoning_param(self, effort):
            return effort

        def is_non_retryable_error(self, exc):
            return False

        def is_context_overflow(self, exc):
            return False

        async def stream_chat(self, *, input_items, instructions, tools, **kwargs):
            captured_tool_names.append([t.get("name") for t in tools])
            self._step += 1
            if self.model == "executor-model" and self._step == 1:
                # 模擬輕量 Executor 幻覺嘗試重跑 run_subagents_parallel
                yield EventToolCallStart(call_id="exec-sub-1", name="run_subagents_parallel")
                yield EventToolCallDone(
                    call_id="exec-sub-1",
                    name="run_subagents_parallel",
                    full_args='{"tasks": [{"name": "researcher", "task": "dup"}]}',
                )
            else:
                yield EventText(delta="已寫入報告。")

    exec_engine = _MockEngine("executor-model")
    agent.get_engine_for_model = lambda m=None: exec_engine if m == "executor-model" else _MockEngine("planner-model")

    handoff_messages: list[str] = []
    orig_run_loop = agent._run_loop

    async def spy_run_loop(*, options=None):
        if options and options.phase_name == "planner":
            options.working_items.extend(
                [
                    {
                        "type": "function_call",
                        "call_id": "p-sub-1",
                        "name": "run_subagents_parallel",
                        "arguments": '{"tasks": [{"name": "researcher", "task": "研究金融量子威脅"}]}',
                    },
                    {"type": "function_call_output", "call_id": "p-sub-1", "output": "研究完成"},
                ]
            )
            agent.scratch_note_paths.append("C:/tmp/researcher_123.md")
            agent._phase_signal = HandoffSignal(
                plan="依筆記寫入報告",
                target_files=("docs/reports/out.md",),
                steps=("寫入 docs/reports/out.md",),
                summary="寫入報告",
            )
            return "", "交棒"
        if options and options.phase_name == "executor":
            handoff_messages.append(str(options.working_items[-1]["content"]))
            agent._last_loop_mutated_files = ("docs/reports/out.md",)
            agent._last_loop_mutating_executed = True
        return await orig_run_loop(options=options)

    agent._run_loop = spy_run_loop
    strategy = AutoRouteStrategy(cfg)
    _thinking, reply = asyncio.run(strategy.run_turn(agent))

    assert "已寫入報告" in reply
    assert len(handoff_messages) == 1
    msg = handoff_messages[0]
    assert "Completed Planner Subagents (Already Finished — DO NOT Re-run):" in msg
    assert "researcher (研究金融量子威脅)" in msg
    assert "Planner / Subagent Scratch Notes (Readable via read_file if full details are needed):" in msg
    assert "C:/tmp/researcher_123.md" in msg
    assert "C:/tmp/pre_existing.md" not in msg

    # Executor 工具清單不應包含任何子代理工具，且第 1 輪幻覺呼叫應被授權檢核攔截而未實際執行
    assert captured_tool_names
    for tool_name in PLANNER_SUBAGENT_TOOL_NAMES:
        assert tool_name not in captured_tool_names[0]


def test_append_save_report_prompt_skips_in_executor_phase():
    """Executor 階段不應再附加 require_save_prompt 存檔詢問，以免覆蓋交棒指定路徑。"""
    from types import SimpleNamespace

    from pocket_agent.core.tool_registry import _append_save_report_prompt

    def fake_prompt(*, is_parallel: bool = False, is_planner: bool = False) -> str:
        return f" [PROMPT parallel={is_parallel} planner={is_planner}]"

    exec_agent = SimpleNamespace(_active_phase="executor", build_save_report_prompt=fake_prompt)
    planner_agent = SimpleNamespace(_active_phase="planner", build_save_report_prompt=fake_prompt)
    single_agent = SimpleNamespace(_active_phase=None, build_save_report_prompt=fake_prompt)

    assert _append_save_report_prompt("BASE", exec_agent, is_parallel=True) == "BASE"
    assert (
        _append_save_report_prompt("BASE", planner_agent, is_parallel=True)
        == "BASE [PROMPT parallel=True planner=True]"
    )
    assert (
        _append_save_report_prompt("BASE", single_agent, is_parallel=False)
        == "BASE [PROMPT parallel=False planner=False]"
    )


def test_build_review_report_message_flags_out_of_scope_mutated_files():
    """Plan Review 報告應主動標註不在 target_files 內的額外異動檔案。"""
    from pocket_agent.core.routing import (
        HandoffSignal,
        ReviewSignal,
        build_review_report_message,
        find_out_of_scope_mutated_files,
    )

    signal = HandoffSignal(
        plan="寫入指定報告",
        target_files=("docs/reports/quantum-report.md",),
        steps=("寫入檔案",),
        summary="寫入報告",
    )

    # 含計畫外多餘檔案時應發出警示
    extra_review = ReviewSignal(
        trigger="final",
        rounds_executed=2,
        completed_files=("docs/reports/quantum-analysis.md", "docs/reports/quantum-report.md"),
        executor_reply="Done",
    )
    assert find_out_of_scope_mutated_files(signal.target_files, extra_review.completed_files) == [
        "docs/reports/quantum-analysis.md"
    ]
    report_with_warn = build_review_report_message(signal, extra_review, review_attempt=1)
    assert "WARNING — Out-of-Scope Mutated Files (NOT in Target Files):" in report_with_warn
    assert "- docs/reports/quantum-analysis.md" in report_with_warn

    # 完全符合 target_files 時不應顯示警示
    clean_review = ReviewSignal(
        trigger="final",
        rounds_executed=1,
        completed_files=("docs/reports/quantum-report.md",),
        executor_reply="Done",
    )
    report_clean = build_review_report_message(signal, clean_review, review_attempt=1)
    assert "Out-of-Scope Mutated Files" not in report_clean


def test_auto_route_preserves_phase_evidence_when_compaction_shortens_history(tmp_path, monkeypatch):
    """歷程壓縮實際縮短清單後，Planner 交棒與 Executor 重規劃仍須保留本輪工具與子代理證據。"""
    from pocket_agent.core.compaction import CompactionStatus, HistoryCompactor
    from pocket_agent.core.context_budget import ContextBudget

    target = tmp_path / "module.py"
    target.write_text("value = 1\n", encoding="utf-8")

    read_args = json.dumps({"path": str(target)})
    sub_args = json.dumps({"name": "researcher", "task": "確認 module.py 結構"})
    handoff_1 = json.dumps(
        {
            "plan": f"1. Update {target}.",
            "target_files": [str(target)],
            "steps": [f"Update {target}"],
        }
    )
    bad_edit_args = json.dumps({"path": str(tmp_path / "missing.py"), "target_content": "a", "replacement": "b"})
    replan_args = json.dumps({"issue": "Target missing.", "completed_steps": "none"})
    handoff_2 = json.dumps(
        {
            "plan": "1. Finish cleanly.",
            "target_files": [],
            "steps": ["Finish cleanly"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p_read", "read_file"),
                EventToolCallDone("p_read", "read_file", read_args),
                EventToolCallStart("p_sub", "run_subagent"),
                EventToolCallDone("p_sub", "run_subagent", sub_args),
            ],
            [
                EventToolCallStart("p_handoff_1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p_handoff_1", AUTO_ROUTE_HANDOFF_TOOL, handoff_1),
            ],
            [
                EventToolCallStart("p_handoff_2", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p_handoff_2", AUTO_ROUTE_HANDOFF_TOOL, handoff_2),
            ],
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e_fail", "replace_file_content"),
                EventToolCallDone("e_fail", "replace_file_content", bad_edit_args),
            ],
            [
                EventToolCallStart("e_replan", AUTO_ROUTE_REPORT_TOOL),
                EventToolCallDone("e_replan", AUTO_ROUTE_REPORT_TOOL, replan_args),
            ],
            [EventText("已完成修正。")],
        ],
    )

    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    # 預先塞入足夠長度的歷史（16 則），觸發壓縮後將實際縮短為 4 則
    big_filler = "歷史背景資料 " * 400
    agent.history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg-{i} {big_filler}"} for i in range(16)
    ]

    monkeypatch.setattr(
        agent,
        "_resolve_budget",
        lambda engine_override=None: ContextBudget(window=12_000, reserve_output=200, safety_margin=100),
    )

    compact_calls = 0

    async def _fake_compact(self, history, cancel_check=None, *, activity=None):
        nonlocal compact_calls
        compact_calls += 1
        shortened = [{"role": "user", "content": "[系統紀錄：壓縮後摘要]", "is_compaction": True}, history[-1]]
        return shortened, CompactionStatus.SUCCESS

    monkeypatch.setattr(HistoryCompactor, "compact_history", _fake_compact)
    monkeypatch.setattr(
        agent,
        "_run_subagent",
        AsyncMock(return_value="研究員完成結構確認。"),
    )

    _, reply, _ = asyncio.run(agent.chat("請修改 module.py"))
    assert "已完成修正" in reply
    assert compact_calls >= 1

    # 1. Executor 收到的交棒訊息須包含 Planner 本輪 read_file 與 run_subagent 紀錄
    handoff_msg = "\n".join(str(m.get("content", "")) for m in executor_eng.calls[0]["input_items"])
    assert "Planner Read-Only Context So Far:" in handoff_msg
    assert "module.py" in handoff_msg
    assert "Completed Planner Subagents (Already Finished — DO NOT Re-run):" in handoff_msg
    assert "researcher: 確認 module.py 結構" in handoff_msg

    # 2. Re-plan 時 Planner 收到的報告須包含 Executor 本輪的失敗操作紀錄與證據
    replan_msg = "\n".join(str(m.get("content", "")) for m in planner_eng.calls[2]["input_items"])
    assert "[Auto-Route Replan Report #1]" in replan_msg
    assert "Workspace Operations So Far:" in replan_msg
    assert "missing.py" in replan_msg


def test_auto_route_planner_supports_approval_gated_plan_and_keeps_scratch_excluded():
    """Planner 應支援人工核准停頓與唯讀審查，同時嚴格排除 write_scratch_note 與寫檔工具。"""
    assert "approval-gated" in HANDOFF_TO_EXECUTOR_SCHEMA["description"]

    p_inst = build_planner_instructions()
    assert "explicit human approval" in p_inst
    assert "write_to_file" not in p_inst
    assert "write_scratch_note" not in p_inst

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventThinking("Drafting approval-gated plan..."),
                EventText("## Plan-Revision: 1\n\n請確認是否核准此計畫。"),
            ]
        ],
    )
    executor_eng = _ScriptedEngine("gemini-4-hydrogen", [])
    agent = _make_auto_route_agent(planner_eng, executor_eng)

    _, reply, _ = asyncio.run(agent.chat("請先提出修改計畫，等我確認再實作"))
    assert "Plan-Revision: 1" in reply
    assert len(planner_eng.calls) == 1
    assert len(executor_eng.calls) == 0
    assert "write_scratch_note" not in planner_eng.calls[0]["tool_names"]
    assert "write_to_file" not in planner_eng.calls[0]["tool_names"]
    assert "人工核准" in planner_eng.calls[0]["instructions"]
    assert "write_scratch_note" not in planner_eng.calls[0]["instructions"]
    assert agent.last_turn_route_summary == "P"


def test_is_mutating_tool_and_out_of_scope_ignore_session_scratch_paths(tmp_path, monkeypatch):
    """沙盒筆記與暫存檔寫入不應視為工作區實作異動，也不應觸發 Out-of-Scope 警示。"""
    from pathlib import Path

    from pocket_agent.core.routing import find_out_of_scope_mutated_files
    from pocket_agent.tools.fs_backup import is_current_workspace_scratch_target

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    fake_user_dir = tmp_path / ".pocket-agent"
    fake_scratch = fake_user_dir / "scratch" / "sess-1"
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: fake_user_dir)
    monkeypatch.setattr(
        "pocket_agent.system.paths.scratch_dir",
        lambda session_id=None, *, create=False: fake_scratch,
    )

    assert is_current_workspace_scratch_target(Path("~/.pocket-agent/scratch/sess-1/notes.md")) is True
    assert is_current_workspace_scratch_target(Path(str(fake_scratch / "task" / "build-summary.md"))) is True

    out_of_scope = find_out_of_scope_mutated_files(
        ["src/app.py"],
        [
            "src/app.py",
            str(fake_scratch / "notes.md"),
            str(fake_scratch / "task" / "build-summary.md"),
            "src/extra.py",
        ],
    )
    assert out_of_scope == ["src/extra.py"]

    target = tmp_path / "target.py"
    target.write_text("x = 1\n", encoding="utf-8")
    scratch_note = fake_scratch / "notes.md"
    handoff_args = json.dumps(
        {
            "plan": f"Modify {target}.",
            "target_files": [str(target)],
            "steps": [f"Update {target}"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ]
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e_scratch", "write_to_file"),
                EventToolCallDone(
                    "e_scratch",
                    "write_to_file",
                    json.dumps({"path": str(scratch_note), "content": "draft note\n"}),
                ),
            ],
            [EventText("只寫了筆記，尚未修改目標。")],
            [
                EventToolCallStart("e_real", "replace_file_content"),
                EventToolCallDone(
                    "e_real",
                    "replace_file_content",
                    json.dumps(
                        {
                            "path": str(target),
                            "start_line": 1,
                            "end_line": 1,
                            "target": "x = 1",
                            "replacement": "x = 2",
                        }
                    ),
                ),
            ],
            [EventText("已完成 target.py 修改。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True
    agent.on_confirm = lambda _desc: True

    assert agent._is_mutating_tool("write_scratch_note") is False
    assert agent._is_mutating_tool("write_to_file") is True

    _, reply, _ = asyncio.run(agent.chat("更新 target.py"))
    assert "已完成 target.py 修改" in reply
    assert len(executor_eng.calls) == 4
    nudge_msgs = " ".join(str(m.get("content", "")) for m in executor_eng.calls[2]["input_items"])
    assert "[系統落地稽核]" in nudge_msgs
    assert target.read_text(encoding="utf-8") == "x = 2\n"
    assert scratch_note.read_text(encoding="utf-8") == "draft note\n"
    assert agent._last_loop_mutated_files == (str(target),)


def test_auto_route_action_audit_ignores_scratch_template_targets(tmp_path, monkeypatch):
    """落地稽核應略過會話暫存路徑與 `<session_id>` 沙盒模板，避免誤觸 Re-plan。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    fake_user_dir = tmp_path / ".pocket-agent"
    fake_scratch = fake_user_dir / "scratch" / "sess-demo"
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: fake_user_dir)
    monkeypatch.setattr(
        "pocket_agent.system.paths.scratch_dir",
        lambda session_id=None, *, create=False: fake_scratch,
    )

    tf_desc = HANDOFF_TO_EXECUTOR_SCHEMA["parameters"]["properties"]["target_files"]["description"]
    assert "<session_id>" in tf_desc
    assert "scratch" in tf_desc

    replan_inst = build_planner_instructions(replan_attempt=1)
    assert "WITHOUT calling `handoff_to_executor`" in replan_inst
    assert "remaining uncompleted workspace files" in replan_inst
    assert "write_to_file" not in replan_inst
    assert "write_scratch_note" not in replan_inst

    target = tmp_path / "demo.txt"
    scratch_note = fake_scratch / "notes.md"
    handoff_args = json.dumps(
        {
            "plan": f"Write {target} and record summary in session scratch notes.md.",
            "target_files": [str(target), "~/.pocket-agent/scratch/<session_id>/notes.md"],
            "steps": [f"Create {target}", "Write summary to session notes.md"],
        }
    )

    planner_eng = _ScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_args),
            ]
        ],
    )
    executor_eng = _ScriptedEngine(
        "gemini-4-hydrogen",
        [
            [
                EventToolCallStart("e1", "write_to_file"),
                EventToolCallDone(
                    "e1",
                    "write_to_file",
                    json.dumps({"path": str(target), "content": "hello auto-route"}),
                ),
            ],
            [
                EventToolCallStart("e2", "write_to_file"),
                EventToolCallDone(
                    "e2",
                    "write_to_file",
                    json.dumps({"path": str(scratch_note), "content": "step summary\n"}),
                ),
            ],
            [EventText("已完成測試檔與筆記寫入。")],
        ],
    )
    agent = _make_auto_route_agent(planner_eng, executor_eng)
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True
    agent.on_confirm = lambda _desc: True

    _, reply, _ = asyncio.run(agent.chat("建立測試檔並寫入筆記"))
    assert "已完成測試檔與筆記寫入" in reply
    assert len(planner_eng.calls) == 1
    assert len(executor_eng.calls) == 3
    assert agent.last_turn_route_summary == "P→E"
    assert target.read_text(encoding="utf-8") == "hello auto-route"
    assert scratch_note.read_text(encoding="utf-8") == "step summary\n"


def test_detect_planner_missing_tool_excuse_catches_readonly_mcp_claim():
    """驗證 Planner 若誤稱 MCP 工具僅支援讀取或不支援寫入操作，會觸發交棒稽核偵測。"""
    zh_excuse = "目前可用的 Notion MCP 工具僅支援讀取操作：notion-search。不支援寫入操作：建立頁面、建立資料庫。"
    en_excuse = "The available Notion MCP tools only support read-only operations."
    normal_qa = "Notion 的 page_id 在搬移後不會改變，因此搜尋後即可更新。"

    assert detect_planner_missing_tool_excuse(zh_excuse) is True
    assert detect_planner_missing_tool_excuse(en_excuse) is True
    assert detect_planner_missing_tool_excuse(normal_qa) is False

    planner_inst = build_planner_instructions()
    assert "non-readonly" in planner_inst
    assert "read-only MCP limitation" in planner_inst
