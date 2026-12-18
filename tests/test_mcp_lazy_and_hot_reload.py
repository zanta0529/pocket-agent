"""離線測試：MCP 三態 enabled (true/lazy/false)、熱掛載/卸載與 AI 按需激活。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pocket_agent.core.agent import Agent
from pocket_agent.core.routing import AutoRouteConfig, RoleModelConfig
from pocket_agent.engines.base import EventText, EventToolCallDone, EventToolCallStart
from pocket_agent.extensions.mcp import (
    MCPManager,
    is_mcp_server_enabled,
    resolve_mcp_server_mode,
)
from pocket_agent.frontend.cli.arg_completers import complete_slash_command_args
from pocket_agent.frontend.cli.commands.misc import McpCommand
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.system.constants import AUTO_ROUTE_HANDOFF_TOOL, MCP_ACTIVATE_TOOL, PROVIDER_GEMINI


def _make_tool(name: str, description: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=description or f"Tool {name}",
        inputSchema={"type": "object", "properties": {}},
    )


def _fake_session(tools: list[SimpleNamespace]) -> MagicMock:
    session = MagicMock()
    session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=tools))
    return session


def test_resolve_mcp_server_mode_three_states_and_fail_closed():
    assert resolve_mcp_server_mode({}, "a") == "eager"
    assert resolve_mcp_server_mode({"enabled": True}, "a") == "eager"
    assert resolve_mcp_server_mode({"enabled": "lazy"}, "a") == "lazy"
    assert resolve_mcp_server_mode({"enabled": " LAZY "}, "a") == "lazy"
    assert resolve_mcp_server_mode({"enabled": False}, "a") == "disabled"
    for invalid in ("false", "true", "yes", 0, 1, None, []):
        assert resolve_mcp_server_mode({"enabled": invalid}, "a") == "disabled"
    assert is_mcp_server_enabled({"enabled": True}, "a") is True
    assert is_mcp_server_enabled({"enabled": "lazy"}, "a") is False
    assert is_mcp_server_enabled({"enabled": False}, "a") is False


def test_mcp_manager_start_skips_lazy_and_enables_disables_dynamically(tmp_path):
    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  sqlite:",
                "    enabled: true",
                "    transport: stdio",
                "    command: python",
                "    args: [sqlite.py]",
                "    safe_read_tools: [sqlite_list_tables]",
                "  mysql:",
                "    enabled: lazy",
                "    description: MySQL read-only inspection",
                "    transport: stdio",
                "    command: python",
                "    args: [mysql.py]",
                "    safe_read_tools: [mysql_list_tables]",
                "  netdiag:",
                "    enabled: false",
                "    transport: stdio",
                "    command: python",
                "    args: [netdiag.py]",
            ]
        ),
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg)
    sessions = {
        "sqlite": _fake_session([_make_tool("sqlite_list_tables")]),
        "mysql": _fake_session([_make_tool("mysql_list_tables"), _make_tool("mysql_check_table")]),
        "netdiag": _fake_session([_make_tool("netdiag_diagnose")]),
    }
    connected: list[str] = []

    async def _fake_connect(name: str, _spec: dict):
        connected.append(name)
        stop_ev = asyncio.Event()
        task = asyncio.create_task(stop_ev.wait())
        sess = sessions[name]
        mgr._runners[name] = SimpleNamespace(name=name, task=task, stop_event=stop_ev, session=sess)
        mgr._runners[name].stop_event = stop_ev
        return sess

    async def _run():
        with patch.object(mgr, "_connect", side_effect=_fake_connect):
            res = await mgr.start()
            assert res.configured_servers == 1
            assert res.ready_servers == 1
            assert res.lazy_servers == 1
            assert res.disabled_servers == 1
            assert connected == ["sqlite"]
            assert mgr.list_tools() == ["mcp__sqlite__sqlite_list_tables"]

            lazy_list = mgr.list_lazy_activatable_servers()
            assert [s.name for s in lazy_list] == ["mysql"]
            assert lazy_list[0].description == "MySQL read-only inspection"

            ok_dis, msg_dis, cnt_dis = await mgr.enable_server("netdiag", allow_disabled=False)
            assert ok_dis is False
            assert "enabled: false" in msg_dis
            assert cnt_dis == 0

            ok_lazy, srv_lazy, cnt_lazy = await mgr.enable_server("mysql", allow_disabled=False)
            assert (ok_lazy, srv_lazy, cnt_lazy) == (True, "mysql", 2)
            assert "mcp__mysql__mysql_list_tables" in mgr.list_tools()
            assert mgr.list_lazy_activatable_servers() == []

            ok_manual, srv_manual, cnt_manual = await mgr.enable_server("netdiag", allow_disabled=True)
            assert (ok_manual, srv_manual, cnt_manual) == (True, "netdiag", 1)

            ok_off, srv_off, cnt_off = await mgr.disable_server("mysql")
            assert (ok_off, srv_off, cnt_off) == (True, "mysql", 2)
            assert "mcp__mysql__mysql_list_tables" not in mgr.list_tools()
            assert "mcp__sqlite__sqlite_list_tables" in mgr.list_tools()
            assert [s.name for s in mgr.list_lazy_activatable_servers()] == ["mysql"]

            await mgr.stop()

    asyncio.run(_run())


class _FakeScriptedEngine:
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
                "tool_names": [tool.get("name") for tool in tools],
                "tool_descriptions": {tool.get("name"): tool.get("description", "") for tool in tools},
                "instructions": instructions,
                "input_items": list(input_items),
            }
        )
        for ev in self._scripts.pop(0):
            yield ev


def _setup_lazy_manager(tmp_path) -> MCPManager:
    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  mysql:",
                "    enabled: lazy",
                "    description: MySQL inspection",
                "    transport: stdio",
                "    command: python",
                "    args: [mysql.py]",
                "    safe_read_tools: [mysql_list_tables]",
            ]
        ),
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg)
    sess = _fake_session([_make_tool("mysql_list_tables"), _make_tool("mysql_check_table")])

    async def _fake_connect(name: str, _spec: dict):
        stop_ev = asyncio.Event()
        task = asyncio.create_task(stop_ev.wait())
        mgr._runners[name] = SimpleNamespace(name=name, task=task, stop_event=stop_ev, session=sess)
        return sess

    mgr._fake_connect = _fake_connect  # type: ignore[attr-defined]
    return mgr


def test_agent_activate_mcp_server_refreshes_tools_next_round_and_blocks_subagents(tmp_path):
    mgr = _setup_lazy_manager(tmp_path)
    engine = _FakeScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("c1", MCP_ACTIVATE_TOOL),
                EventToolCallDone("c1", MCP_ACTIVATE_TOOL, '{"server_name": "mysql"}'),
            ],
            [EventText("已取得 MySQL 工具並完成。")],
        ],
    )

    async def _run():
        with patch.object(mgr, "_connect", side_effect=mgr._fake_connect):
            await mgr.start()
            agent = Agent(client=MagicMock(), mcp=mgr, model="gemini-4-neon", provider=PROVIDER_GEMINI)
            agent.get_engine_for_model = lambda model=None: engine  # type: ignore[method-assign]

            sub = agent.create_ephemeral_subagent("sub")
            sub_tools = [t.get("name") for t in sub._build_tools()]
            assert MCP_ACTIVATE_TOOL not in sub_tools

            _, reply, _ = await agent.chat("查詢 MySQL 資料表")
            assert "完成" in reply
            assert len(engine.calls) == 2
            assert MCP_ACTIVATE_TOOL in engine.calls[0]["tool_names"]
            assert "mcp__mysql__mysql_list_tables" not in engine.calls[0]["tool_names"]
            assert "[可按需啟用的 MCP 服務（Lazy）]" in engine.calls[0]["instructions"]

            assert "mcp__mysql__mysql_list_tables" in engine.calls[1]["tool_names"]
            assert "mcp__mysql__mysql_check_table" in engine.calls[1]["tool_names"]
            assert MCP_ACTIVATE_TOOL not in engine.calls[1]["tool_names"]
            await mgr.stop()

    asyncio.run(_run())


def test_auto_route_planner_activates_lazy_server_with_readonly_filter(tmp_path):
    mgr = _setup_lazy_manager(tmp_path)
    planner_eng = _FakeScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", MCP_ACTIVATE_TOOL),
                EventToolCallDone("p1", MCP_ACTIVATE_TOOL, '{"server_name": "mysql"}'),
            ],
            [EventText("唯讀查詢完成，無需寫入。")],
        ],
    )
    executor_eng = _FakeScriptedEngine("gemini-4-hydrogen", [])

    async def _run():
        with patch.object(mgr, "_connect", side_effect=mgr._fake_connect):
            await mgr.start()
            agent = Agent(client=MagicMock(), mcp=mgr, model="gemini-4-neon", provider=PROVIDER_GEMINI)
            agent.auto_route = AutoRouteConfig(
                provider=PROVIDER_GEMINI,
                planner=RoleModelConfig("gemini-4-neon", "high"),
                executor=RoleModelConfig("gemini-4-hydrogen", "medium"),
            )
            engines = {"gemini-4-neon": planner_eng, "gemini-4-hydrogen": executor_eng}
            agent.get_engine_for_model = lambda model=None: engines[model or agent.model]  # type: ignore[method-assign]

            _, reply, _ = await agent.chat("查看 MySQL 有哪些資料表")
            assert "唯讀查詢完成" in reply
            assert len(planner_eng.calls) == 2
            assert len(executor_eng.calls) == 0
            assert MCP_ACTIVATE_TOOL in planner_eng.calls[0]["tool_names"]
            assert "mcp__mysql__mysql_list_tables" in planner_eng.calls[1]["tool_names"]
            assert "mcp__mysql__mysql_check_table" not in planner_eng.calls[1]["tool_names"]
            activate_outputs = [
                str(item.get("output", ""))
                for item in planner_eng.calls[1]["input_items"]
                if isinstance(item, dict) and item.get("type") == "function_call_output"
            ]
            assert len(activate_outputs) == 1
            assert "mcp__mysql__mysql_list_tables" in activate_outputs[0]
            assert "mcp__mysql__mysql_check_table" in activate_outputs[0]
            assert "供交棒給 Executor 使用的實際工具名稱" in activate_outputs[0]
            assert AUTO_ROUTE_HANDOFF_TOOL in activate_outputs[0]
            assert "已連線但僅限 Executor 執行的 MCP 工具" in planner_eng.calls[1]["instructions"]
            assert "mcp__mysql__mysql_check_table" in planner_eng.calls[1]["instructions"]
            await mgr.stop()

    asyncio.run(_run())


def test_auto_route_planner_activates_write_only_lazy_mcp_guides_handoff(tmp_path):
    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  writer_mcp:",
                "    enabled: lazy",
                "    description: Write-only MCP",
                "    transport: stdio",
                "    command: python",
                "    args: [writer.py]",
            ]
        ),
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg)
    sess = _fake_session([_make_tool("write_item")])

    async def _fake_connect(name: str, _spec: dict):
        stop_ev = asyncio.Event()
        task = asyncio.create_task(stop_ev.wait())
        mgr._runners[name] = SimpleNamespace(name=name, task=task, stop_event=stop_ev, session=sess)
        return sess

    planner_eng = _FakeScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", MCP_ACTIVATE_TOOL),
                EventToolCallDone("p1", MCP_ACTIVATE_TOOL, '{"server_name": "writer_mcp"}'),
            ],
            [EventText("確認須交棒處理。")],
        ],
    )
    executor_eng = _FakeScriptedEngine("gemini-4-hydrogen", [])

    async def _run():
        with patch.object(mgr, "_connect", side_effect=_fake_connect):
            await mgr.start()
            agent = Agent(client=MagicMock(), mcp=mgr, model="gemini-4-neon", provider=PROVIDER_GEMINI)
            agent.auto_route = AutoRouteConfig(
                provider=PROVIDER_GEMINI,
                planner=RoleModelConfig("gemini-4-neon", "high"),
                executor=RoleModelConfig("gemini-4-hydrogen", "medium"),
            )
            engines = {"gemini-4-neon": planner_eng, "gemini-4-hydrogen": executor_eng}
            agent.get_engine_for_model = lambda model=None: engines[model or agent.model]  # type: ignore[method-assign]

            _, reply, _ = await agent.chat("使用 writer_mcp 建立項目")
            assert "確認須交棒處理" in reply
            activate_outputs = [
                str(item.get("output", ""))
                for item in planner_eng.calls[1]["input_items"]
                if isinstance(item, dict) and item.get("type") == "function_call_output"
            ]
            assert len(activate_outputs) == 1
            assert "沒有可直接呼叫的唯讀工具" in activate_outputs[0]
            assert "mcp__writer_mcp__write_item" in activate_outputs[0]
            assert AUTO_ROUTE_HANDOFF_TOOL in activate_outputs[0]
            assert "mcp__writer_mcp__write_item" not in planner_eng.calls[1]["tool_names"]
            assert "已連線但僅限 Executor 執行的 MCP 工具" in planner_eng.calls[1]["instructions"]
            assert "mcp__writer_mcp__write_item" in planner_eng.calls[1]["instructions"]
            await mgr.stop()

    asyncio.run(_run())


def test_mcp_cli_commands_and_arg_completers_for_enable_disable_toggle(tmp_path):
    from io import StringIO

    from rich.console import Console

    from pocket_agent.frontend.cli.commands.core import CommandContext
    from pocket_agent.frontend.cli.render import CliRenderer

    mgr = _setup_lazy_manager(tmp_path)

    async def _run():
        with patch.object(mgr, "_connect", side_effect=mgr._fake_connect):
            await mgr.start()
            agent = SimpleNamespace(mcp=mgr, workspace_dirs=[])
            state = CliState("openai", "m")
            output = StringIO()
            renderer = CliRenderer(Console(file=output, force_terminal=False, no_color=True, width=100))
            reader = MagicMock()
            ctx = CommandContext(agent=agent, state=state, reader=reader, renderer=renderer, tools=[])
            cmd = McpCommand()

            await cmd.execute(ctx, "")
            assert "mysql" in output.getvalue()

            enable_comps = [c.text for c in complete_slash_command_args("/mcp enable ", state, agent, iter)]
            assert enable_comps == ["mysql"]
            disable_comps = [c.text for c in complete_slash_command_args("/mcp disable ", state, agent, iter)]
            assert disable_comps == []

            await cmd.execute(ctx, "enable mysql")
            assert "mcp__mysql__mysql_list_tables" in ctx.tools
            disable_comps_after = [c.text for c in complete_slash_command_args("/mcp disable ", state, agent, iter)]
            assert disable_comps_after == ["mysql"]

            await cmd.execute(ctx, "disable mysql")
            assert ctx.tools == []

            reader.choose = AsyncMock(return_value="💤 mysql (按需啟用 · Lazy)")
            await cmd.execute(ctx, "toggle")
            assert "mcp__mysql__mysql_list_tables" in ctx.tools
            await mgr.stop()

    asyncio.run(_run())


def test_format_mcp_startup_summary_single_line_all_states():
    from pocket_agent.extensions.mcp import MCPStartupResult
    from pocket_agent.frontend.cli.main import _format_mcp_startup_summary
    from pocket_agent.system.i18n import get_locale, set_locale

    orig_locale = get_locale()
    try:
        set_locale("zh_TW")
        msg, style = _format_mcp_startup_summary(MCPStartupResult(1, 1, 0, 4, disabled_servers=1, lazy_servers=8))
        assert "\n" not in msg
        assert style == "dim"
        assert msg == "MCP 已就緒：1 已連線（4 工具） · 8 待命 (Lazy) · 1 停用"

        msg, style = _format_mcp_startup_summary(MCPStartupResult(3, 3, 0, 18))
        assert (msg, style) == ("MCP 已就緒：3 已連線（18 工具）", "dim")

        msg, style = _format_mcp_startup_summary(MCPStartupResult(2, 1, 1, 4, lazy_servers=8))
        assert style == "yellow"
        assert "1 失敗" in msg and "8 待命 (Lazy)" in msg

        msg, style = _format_mcp_startup_summary(MCPStartupResult(1, 0, 1, 0, disabled_servers=1, lazy_servers=8))
        assert style == "red"
        assert "1 失敗" in msg

        msg, style = _format_mcp_startup_summary(MCPStartupResult(0, 0, 0, 0, disabled_servers=1, lazy_servers=9))
        assert (msg, style) == ("MCP 待命中：9 待命 (Lazy) · 1 停用", "cyan")

        msg, style = _format_mcp_startup_summary(MCPStartupResult(0, 0, 0, 0, disabled_servers=10, lazy_servers=0))
        assert (msg, style) == ("MCP 已略過：10 停用", "dim")

        msg, style = _format_mcp_startup_summary(MCPStartupResult(0, 0, 0, 0))
        assert (msg, style) == ("MCP 已略過：未設定服務", "dim")

        set_locale("en_US")
        msg, style = _format_mcp_startup_summary(MCPStartupResult(1, 1, 0, 4, disabled_servers=1, lazy_servers=8))
        assert "\n" not in msg
        assert (msg, style) == ("MCP ready: 1 connected (4 tools) · 8 lazy · 1 disabled", "dim")

        msg, style = _format_mcp_startup_summary(MCPStartupResult(3, 3, 0, 18))
        assert (msg, style) == ("MCP ready: 3 connected (18 tools)", "dim")

        msg, style = _format_mcp_startup_summary(MCPStartupResult(2, 1, 1, 4, lazy_servers=8))
        assert style == "yellow"
        assert "1 failed" in msg and "8 lazy" in msg

        msg, style = _format_mcp_startup_summary(MCPStartupResult(1, 0, 1, 0, disabled_servers=1, lazy_servers=8))
        assert style == "red"
        assert "1 failed" in msg

        msg, style = _format_mcp_startup_summary(MCPStartupResult(0, 0, 0, 0, disabled_servers=1, lazy_servers=9))
        assert (msg, style) == ("MCP standby: 9 lazy · 1 disabled", "cyan")

        msg, style = _format_mcp_startup_summary(MCPStartupResult(0, 0, 0, 0, disabled_servers=10, lazy_servers=0))
        assert (msg, style) == ("MCP skipped: 10 disabled", "dim")

        msg, style = _format_mcp_startup_summary(MCPStartupResult(0, 0, 0, 0))
        assert (msg, style) == ("MCP skipped: no servers configured", "dim")
    finally:
        set_locale(orig_locale)


def test_start_mcp_with_spinner_tty_and_non_tty():
    from io import StringIO

    from rich.console import Console

    from pocket_agent.extensions.mcp import MCPStartupResult
    from pocket_agent.frontend.cli.main import _start_mcp_with_spinner
    from pocket_agent.frontend.cli.render import CliRenderer

    async def _run():
        # Non-TTY: never creates spinner
        renderer_non_tty = CliRenderer(Console(file=StringIO(), force_terminal=False, no_color=True, width=100))
        saw_status_during_non_tty = []

        class _MockMcpNonTty:
            async def start(self, *, on_start=None):
                if on_start is not None:
                    on_start(1)
                saw_status_during_non_tty.append(renderer_non_tty._active_status)
                return MCPStartupResult(1, 1, 0, 4)

        res = await _start_mcp_with_spinner(_MockMcpNonTty(), renderer_non_tty)
        assert res.ready_servers == 1
        assert saw_status_during_non_tty == [None]
        assert renderer_non_tty._active_status is None

        # TTY: starts Status during mcp.start and stops it after return (and on exception)
        renderer_tty = CliRenderer(Console(file=StringIO(), force_terminal=True, no_color=True, width=100))
        events: list[str] = []

        class _SpyStatus:
            def __init__(self, *_args, **_kwargs):
                events.append("init")

            def start(self):
                events.append("start")

            def stop(self):
                events.append("stop")

        class _MockMcpTty:
            async def start(self, *, on_start=None):
                if on_start is not None:
                    on_start(1)
                assert renderer_tty._active_status is not None
                return MCPStartupResult(1, 1, 0, 4)

        class _MockMcpErr:
            async def start(self, *, on_start=None):
                if on_start is not None:
                    on_start(1)
                raise RuntimeError("boom")

        with patch("rich.status.Status", _SpyStatus):
            res2 = await _start_mcp_with_spinner(_MockMcpTty(), renderer_tty)
            assert res2.ready_servers == 1
            assert events == ["init", "start", "stop"]
            assert renderer_tty._active_status is None

            events.clear()
            try:
                await _start_mcp_with_spinner(_MockMcpErr(), renderer_tty)
            except RuntimeError:
                pass
            else:
                raise AssertionError("Expected RuntimeError")
            assert events == ["init", "start", "stop"]
            assert renderer_tty._active_status is None

    asyncio.run(_run())


def test_mcp_enable_server_cancelled_mid_registration_rolls_back_completely(tmp_path):
    """enable_server 在工具註冊中途被取消時，必須回滾 runner、session 與工具並重新傳播取消。"""
    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  mysql:",
                "    enabled: lazy",
                "    transport: stdio",
                "    command: python",
                "    args: [mysql.py]",
            ]
        ),
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg)
    reg_started = asyncio.Event()
    release_reg = asyncio.Event()
    runner_tasks: list[asyncio.Task] = []
    attempt = 0

    class _BlockingSession:
        async def list_tools(self):
            if attempt == 1:
                reg_started.set()
                await release_reg.wait()
            return SimpleNamespace(tools=[_make_tool("mysql_list_tables")])

    async def _fake_connect(name: str, _spec: dict):
        nonlocal attempt
        attempt += 1
        stop_ev = asyncio.Event()
        task = asyncio.create_task(stop_ev.wait())
        runner_tasks.append(task)
        sess = _BlockingSession()
        mgr._runners[name] = SimpleNamespace(name=name, task=task, stop_event=stop_ev, session=sess)
        return sess

    async def _run():
        with patch.object(mgr, "_connect", side_effect=_fake_connect):
            enable_task = asyncio.create_task(mgr.enable_server("mysql"))
            await asyncio.wait_for(reg_started.wait(), timeout=1.0)
            enable_task.cancel()
            try:
                await enable_task
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("Expected CancelledError")

            assert "mysql" not in mgr._runners
            assert mgr._sessions == []
            assert mgr.list_tools() == []
            assert runner_tasks[0].done()

            ok, srv, cnt = await mgr.enable_server("mysql")
            assert (ok, srv, cnt) == (True, "mysql", 1)
            assert mgr.list_tools() == ["mcp__mysql__mysql_list_tables"]
            await mgr.stop()

    asyncio.run(_run())


def test_mcp_disable_server_distinguishes_caller_cancel_and_runner_cancel(tmp_path):
    """disable_server 應區分呼叫端取消與 runner 自身取消，並保證清除 session 與連線快取。"""
    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  mysql:",
                "    enabled: true",
                "    transport: stdio",
                "    command: python",
                "    args: [mysql.py]",
            ]
        ),
        encoding="utf-8",
    )

    async def _run():
        # 1. 呼叫端取消：應清除 session 與快取，並把 CancelledError 傳播給呼叫端
        mgr1 = MCPManager(config_path=cfg)
        sess1 = _fake_session([_make_tool("mysql_list_tables")])
        release_runner1 = asyncio.Event()

        async def _stuck_runner1():
            try:
                await release_runner1.wait()
            except asyncio.CancelledError:
                raise

        t1 = asyncio.create_task(_stuck_runner1())
        mgr1._runners["mysql"] = SimpleNamespace(name="mysql", task=t1, stop_event=asyncio.Event(), session=sess1)
        await mgr1._register_connected_server("mysql", {}, sess1)
        mgr1._runtime_conn_cache["mysql"] = {"MYSQL_HOST": "127.0.0.1"}

        dis_task = asyncio.create_task(mgr1.disable_server("mysql"))
        await asyncio.sleep(0.05)
        dis_task.cancel()
        try:
            await dis_task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Expected CancelledError when caller cancels disable_server")
        assert sess1 not in mgr1._sessions
        assert "mysql" not in mgr1._runtime_conn_cache

        # 2. runner 自身被外部取消（非呼叫端取消）：應正常完成卸載且不吞錯
        mgr2 = MCPManager(config_path=cfg)
        sess2 = _fake_session([_make_tool("mysql_list_tables")])
        release_runner2 = asyncio.Event()

        async def _runner2():
            await release_runner2.wait()

        t2 = asyncio.create_task(_runner2())
        mgr2._runners["mysql"] = SimpleNamespace(name="mysql", task=t2, stop_event=asyncio.Event(), session=sess2)
        await mgr2._register_connected_server("mysql", {}, sess2)
        mgr2._runtime_conn_cache["mysql"] = {"MYSQL_HOST": "127.0.0.1"}

        dis_task2 = asyncio.create_task(mgr2.disable_server("mysql"))
        await asyncio.sleep(0.05)
        t2.cancel()
        ok, srv, cnt = await dis_task2
        assert (ok, srv, cnt) == (True, "mysql", 1)
        assert sess2 not in mgr2._sessions
        assert "mysql" not in mgr2._runtime_conn_cache

    asyncio.run(_run())


def test_auto_route_planner_receives_real_win_rdp_tool_names_for_handoff(tmp_path):
    """驗證 win_rdp 等有狀態 MCP 於 Planner 啟用後，會獲得真實工具名稱供交棒（不可直接呼叫亦不可編造名稱）。"""
    from pocket_agent.core.routing import build_executor_instructions

    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  win_rdp:",
                "    enabled: lazy",
                "    description: Windows RDP visual & inspection",
                "    transport: stdio",
                "    command: python",
                "    args: [win_rdp_mcp.py]",
                "    safe_read_tools: [win_system_overview, win_storage_and_fs, win_network_status]",
            ]
        ),
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg)
    sess = _fake_session(
        [
            _make_tool("win_system_overview"),
            _make_tool("win_storage_and_fs"),
            _make_tool("win_network_status"),
        ]
    )

    async def _fake_connect(name: str, _spec: dict):
        stop_ev = asyncio.Event()
        task = asyncio.create_task(stop_ev.wait())
        mgr._runners[name] = SimpleNamespace(name=name, task=task, stop_event=stop_ev, session=sess)
        return sess

    planner_eng = _FakeScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", MCP_ACTIVATE_TOOL),
                EventToolCallDone("p1", MCP_ACTIVATE_TOOL, '{"server_name": "win_rdp"}'),
            ],
            [EventText("已取得真實工具名稱並準備交棒。")],
        ],
    )
    executor_eng = _FakeScriptedEngine("gemini-4-hydrogen", [])

    async def _run():
        with patch.object(mgr, "_connect", side_effect=_fake_connect):
            await mgr.start()
            agent = Agent(client=MagicMock(), mcp=mgr, model="gemini-4-neon", provider=PROVIDER_GEMINI)
            agent.auto_route = AutoRouteConfig(
                provider=PROVIDER_GEMINI,
                planner=RoleModelConfig("gemini-4-neon", "high"),
                executor=RoleModelConfig("gemini-4-hydrogen", "medium"),
            )
            engines = {"gemini-4-neon": planner_eng, "gemini-4-hydrogen": executor_eng}
            agent.get_engine_for_model = lambda model=None: engines[model or agent.model]  # type: ignore[method-assign]

            await agent.chat("透過 Windows RDP 檢查系統概況、磁碟空間與網路狀態")
            activate_outputs = [
                str(item.get("output", ""))
                for item in planner_eng.calls[1]["input_items"]
                if isinstance(item, dict) and item.get("type") == "function_call_output"
            ]
            assert len(activate_outputs) == 1
            for real_name in (
                "mcp__win_rdp__win_system_overview",
                "mcp__win_rdp__win_storage_and_fs",
                "mcp__win_rdp__win_network_status",
            ):
                assert real_name in activate_outputs[0]
                assert real_name in planner_eng.calls[1]["instructions"]
                assert real_name not in planner_eng.calls[1]["tool_names"]
            await mgr.stop()

    asyncio.run(_run())
    exec_inst = build_executor_instructions(plan="Use win_system_overview")
    assert "[Runtime Connection Prompt: ...]" in exec_inst


def test_single_model_mode_activates_lazy_win_rdp_and_triggers_runtime_conn_prompt(tmp_path):
    """驗證單模型模式啟用 lazy win_rdp 後，直接取得真實工具、Schema 註記與執行期連線詢問。"""
    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  win_rdp:",
                "    enabled: lazy",
                "    description: Windows RDP visual & inspection",
                "    transport: stdio",
                "    command: python",
                "    args: [win_rdp_mcp.py]",
                "    safe_read_tools: [win_system_overview, win_rdp_disconnect]",
            ]
        ),
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg)
    tools = [
        SimpleNamespace(
            name="win_system_overview",
            description="System overview",
            inputSchema={
                "type": "object",
                "properties": {"rdp_host": {"type": "string"}, "rdp_password": {"type": "string"}},
            },
        ),
        SimpleNamespace(
            name="win_rdp_mouse_action",
            description="Mouse action",
            inputSchema={
                "type": "object",
                "properties": {"action": {"type": "string"}, "rdp_host": {"type": "string"}},
            },
        ),
        SimpleNamespace(
            name="win_rdp_disconnect",
            description="Disconnect session",
            inputSchema={"type": "object", "properties": {}},
        ),
    ]
    sess = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools)),
        call_tool=AsyncMock(return_value=MagicMock(content=[MagicMock(text="Windows Server 2022")])),
    )

    async def _fake_connect(name: str, _spec: dict):
        stop_ev = asyncio.Event()
        task = asyncio.create_task(stop_ev.wait())
        mgr._runners[name] = SimpleNamespace(name=name, task=task, stop_event=stop_ev, session=sess)
        return sess

    prompt_calls: list[tuple[str, list[str]]] = []

    def _fake_prompt(server_name: str, missing_keys: list[str]) -> dict[str, str]:
        prompt_calls.append((server_name, list(missing_keys)))
        return {"WIN_HOST": "10.1.2.3", "WIN_RDP_PASSWORD": "Secret!"}

    mgr.on_prompt_conn = _fake_prompt

    engine = _FakeScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("c1", MCP_ACTIVATE_TOOL),
                EventToolCallDone("c1", MCP_ACTIVATE_TOOL, '{"server_name": "win_rdp"}'),
            ],
            [
                EventToolCallStart("c2", "mcp__win_rdp__win_system_overview"),
                EventToolCallDone("c2", "mcp__win_rdp__win_system_overview", "{}"),
            ],
            [EventText("已完成 Windows RDP 系統概況巡檢。")],
        ],
    )

    async def _run():
        with patch.object(mgr, "_connect", side_effect=_fake_connect):
            await mgr.start()
            agent = Agent(client=MagicMock(), mcp=mgr, model="gemini-4-neon", provider=PROVIDER_GEMINI)
            assert agent.auto_route is None
            agent.get_engine_for_model = lambda model=None: engine  # type: ignore[method-assign]

            _, reply, _ = await agent.chat("透過 Windows RDP 檢查系統概況")
            assert "已完成 Windows RDP 系統概況巡檢" in reply
            assert len(engine.calls) == 3

            round2 = engine.calls[1]
            for real_name in (
                "mcp__win_rdp__win_system_overview",
                "mcp__win_rdp__win_rdp_mouse_action",
                "mcp__win_rdp__win_rdp_disconnect",
            ):
                assert real_name in round2["tool_names"]

            descs = round2["tool_descriptions"]
            assert "[Runtime Connection Prompt:" in descs["mcp__win_rdp__win_system_overview"]
            assert "[Runtime Confirmation Gate:" not in descs["mcp__win_rdp__win_system_overview"]
            assert "[Runtime Confirmation Gate:" in descs["mcp__win_rdp__win_rdp_mouse_action"]
            assert "[Runtime Connection Prompt:" in descs["mcp__win_rdp__win_rdp_mouse_action"]
            assert "[Runtime Connection Prompt:" not in descs["mcp__win_rdp__win_rdp_disconnect"]

            assert "[執行期連線憑證機制]" in round2["instructions"]
            assert "[已連線但僅限 Executor 執行的 MCP 工具" not in round2["instructions"]

            activate_outputs = [
                str(item.get("output", ""))
                for item in round2["input_items"]
                if isinstance(item, dict) and item.get("type") == "function_call_output"
            ]
            assert len(activate_outputs) == 1
            assert "切勿向使用者索取帳密" in activate_outputs[0]
            assert AUTO_ROUTE_HANDOFF_TOOL not in activate_outputs[0]

            assert prompt_calls == [("win_rdp", ["WIN_HOST", "WIN_RDP_PASSWORD"])]
            sess.call_tool.assert_awaited_once_with(
                "win_system_overview",
                {"rdp_host": "10.1.2.3", "rdp_password": "Secret!"},
            )
            await mgr.stop()

    asyncio.run(_run())


def test_auto_route_planner_exposes_mixed_mcp_write_tools_for_handoff(tmp_path):
    """驗證含 safe_read_tools 的混合型 MCP（如 Notion）於 Planner 階段仍會列出 Executor 專屬寫入工具名稱。"""
    import json

    cfg = tmp_path / "mcp_config.yaml"
    cfg.write_text(
        "\n".join(
            [
                "servers:",
                "  notion:",
                "    enabled: true",
                "    description: Notion remote MCP",
                "    transport: stdio",
                "    command: python",
                "    args: [notion_mcp.py]",
                "    safe_read_tools: [notion-search, notion-fetch]",
            ]
        ),
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg)
    sess = _fake_session(
        [
            _make_tool("notion-search"),
            _make_tool("notion-fetch"),
            _make_tool("notion-create-pages"),
            _make_tool("notion-update-page"),
            _make_tool("notion-create-database"),
            _make_tool("notion-move-pages"),
        ]
    )

    async def _fake_connect(name: str, _spec: dict):
        stop_ev = asyncio.Event()
        task = asyncio.create_task(stop_ev.wait())
        mgr._runners[name] = SimpleNamespace(name=name, task=task, stop_event=stop_ev, session=sess)
        return sess

    handoff_payload = json.dumps(
        {
            "plan": "Use mcp__notion__notion-create-pages to create the Notion page.",
            "target_files": [],
            "steps": ["Create the requested Notion page via mcp__notion__notion-create-pages"],
        }
    )
    planner_eng = _FakeScriptedEngine(
        "gemini-4-neon",
        [
            [
                EventToolCallStart("p1", AUTO_ROUTE_HANDOFF_TOOL),
                EventToolCallDone("p1", AUTO_ROUTE_HANDOFF_TOOL, handoff_payload),
            ]
        ],
    )
    executor_eng = _FakeScriptedEngine(
        "gemini-4-hydrogen",
        [[EventText("已完成 Notion 寫入交棒流程。")]],
    )

    async def _run():
        with patch.object(mgr, "_connect", side_effect=_fake_connect):
            await mgr.start()
            agent = Agent(client=MagicMock(), mcp=mgr, model="gemini-4-neon", provider=PROVIDER_GEMINI)
            agent.auto_route = AutoRouteConfig(
                provider=PROVIDER_GEMINI,
                planner=RoleModelConfig("gemini-4-neon", "high"),
                executor=RoleModelConfig("gemini-4-hydrogen", "medium"),
            )
            engines = {"gemini-4-neon": planner_eng, "gemini-4-hydrogen": executor_eng}
            agent.get_engine_for_model = lambda model=None: engines[model or agent.model]  # type: ignore[method-assign]

            _, reply, _ = await agent.chat("在 Notion 建立新頁面")
            assert "已完成 Notion 寫入交棒流程" in reply
            assert len(planner_eng.calls) == 1
            assert len(executor_eng.calls) == 1

            p_call = planner_eng.calls[0]
            assert "mcp__notion__notion-search" in p_call["tool_names"]
            assert "mcp__notion__notion-fetch" in p_call["tool_names"]
            for write_tool in (
                "mcp__notion__notion-create-pages",
                "mcp__notion__notion-update-page",
                "mcp__notion__notion-create-database",
                "mcp__notion__notion-move-pages",
            ):
                assert write_tool not in p_call["tool_names"]

            inst = p_call["instructions"]
            assert "[已連線但僅限 Executor 執行的 MCP 工具" in inst
            notion_exec_line = next(
                (line for line in inst.splitlines() if line.startswith("- notion:")),
                "",
            )
            assert notion_exec_line
            assert "mcp__notion__notion-search" not in notion_exec_line
            assert "mcp__notion__notion-fetch" not in notion_exec_line
            for write_tool in (
                "mcp__notion__notion-create-pages",
                "mcp__notion__notion-update-page",
                "mcp__notion__notion-create-database",
                "mcp__notion__notion-move-pages",
            ):
                assert write_tool in notion_exec_line

            e_call = executor_eng.calls[0]
            for all_tool in (
                "mcp__notion__notion-search",
                "mcp__notion__notion-fetch",
                "mcp__notion__notion-create-pages",
                "mcp__notion__notion-update-page",
                "mcp__notion__notion-create-database",
                "mcp__notion__notion-move-pages",
            ):
                assert all_tool in e_call["tool_names"]
            await mgr.stop()

    asyncio.run(_run())


def test_collect_executor_only_mcp_tools_and_preview_truncation():
    """驗證 MCP 工具預覽字串與 Planner 專屬寫入清單在超過上限時的截斷與總數附註。"""
    from pocket_agent.core.tool_catalog import collect_executor_only_mcp_tools, format_mcp_tool_preview

    assert format_mcp_tool_preview(["a", "b"], limit=2) == "a, b"
    assert format_mcp_tool_preview(["a", "b", "c"], limit=2) == "a, b, ... (共 3 個)"

    fake_mcp = SimpleNamespace(
        get_grouped_tools=lambda: {
            "notion": [
                {"name": "mcp__notion__notion-search"},
                {"name": "mcp__notion__w1"},
                {"name": "mcp__notion__w2"},
                {"name": "mcp__notion__w3"},
                {"name": "mcp__notion__w4"},
            ]
        }
    )
    collected = collect_executor_only_mcp_tools(fake_mcp, ["mcp__notion__notion-search"], limit=2)
    assert collected == {
        "notion": [
            "mcp__notion__w1",
            "mcp__notion__w2",
            "... (共 4 個，其餘將於 Executor 階段完整載入)",
        ]
    }
    assert (
        collect_executor_only_mcp_tools(
            fake_mcp,
            [
                "mcp__notion__notion-search",
                "mcp__notion__w1",
                "mcp__notion__w2",
                "mcp__notion__w3",
                "mcp__notion__w4",
            ],
            limit=2,
        )
        is None
    )
