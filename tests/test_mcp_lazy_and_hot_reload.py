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
from pocket_agent.system.constants import MCP_ACTIVATE_TOOL, PROVIDER_GEMINI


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
                "instructions": instructions,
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
