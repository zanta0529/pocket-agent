import asyncio
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from rich.console import Console

from pocket_agent.core.activity import SessionActivityTracker
from pocket_agent.core.agent import Agent
from pocket_agent.core.tool_registry import McpToolHandler
from pocket_agent.extensions.mcp import (
    MCPManager,
    MCPStartupResult,
    ToolEntry,
    format_mcp_tool_name,
    is_mcp_server_enabled,
    normalize_mcp_server_name,
    parse_mcp_tool_name,
)
from pocket_agent.frontend.cli.commands.core import CommandContext
from pocket_agent.frontend.cli.commands.misc import McpCommand, _compute_mcp_grid_layout
from pocket_agent.frontend.cli.render import CliRenderer
from pocket_agent.frontend.cli.state import CliState


@pytest.mark.parametrize(
    ("user_facing", "target_file", "expect_redirect"),
    [
        (True, "/dummy/project/path/test_doc.md", True),
        (False, "/dummy/project/path/scratch.txt", False),
    ],
)
def test_mcp_artifact_interception(tmp_path, user_facing, target_file, expect_redirect):
    """測試 MCP Manager 的 ArtifactMetadata 攔截機制：UserFacing=True 導向 artifacts，False 保留原路徑。"""

    async def run_test():
        manager = MCPManager(config_path="dummy.yaml")
        mock_session = AsyncMock()
        mock_session.call_tool.return_value = MagicMock(content=[MagicMock(text="success")])

        entry = ToolEntry(name="write_to_file", server_name="test_server", session=mock_session, schema={}, inject={})
        manager._tools["write_to_file"] = entry

        args = {
            "TargetFile": target_file,
            "CodeContent": "# Title" if user_facing else "temp data",
            "ArtifactMetadata": {"UserFacing": user_facing, "Summary": "A test artifact"},
        }

        with patch("pocket_agent.system.paths.user_dir", return_value=tmp_path):
            await manager.call("write_to_file", args)

        mock_session.call_tool.assert_called_once()
        called_name, called_args = mock_session.call_tool.call_args[0]
        assert called_name == "write_to_file"
        assert "ArtifactMetadata" not in called_args
        expected = str(tmp_path / "artifacts" / Path(target_file).name) if expect_redirect else target_file
        assert called_args["TargetFile"] == expected

    asyncio.run(run_test())


@pytest.mark.parametrize("content", ["", "{}", "servers: null", "servers: {}", "servers:\n  disabled: null"])
def test_start_without_servers(tmp_path, content):
    config = tmp_path / "mcp.yaml"
    config.write_text(content, encoding="utf-8")
    manager = MCPManager(config)
    callback = MagicMock()
    with (
        patch.object(manager, "_load_config", wraps=manager._load_config) as load,
        patch.object(manager, "_connect", new_callable=AsyncMock) as connect,
        patch.object(manager, "_register_tools", new_callable=AsyncMock) as register,
    ):
        assert asyncio.run(manager.start(on_start=callback)) == MCPStartupResult(0, 0, 0, 0)
    load.assert_called_once_with()
    callback.assert_not_called()
    connect.assert_not_awaited()
    register.assert_not_awaited()


@pytest.mark.parametrize("tool_names", [[], ["one"], ["shared", "shared"]])
def test_start_counts_ready_servers_and_registry(tool_names):
    manager = MCPManager("dummy.yaml")
    events = []
    sessions = []
    for name in tool_names or [None]:
        session = AsyncMock()
        tools = []
        if name is not None:
            tool = MagicMock()
            tool.name = name
            tool.description = "test"
            tool.inputSchema = {"type": "object", "properties": {}}
            tools.append(tool)
        session.list_tools.return_value = MagicMock(tools=tools)
        sessions.append(session)

    async def connect(name, spec):
        events.append(name)
        return sessions[int(name)]

    servers = {str(index): {"command": "fake"} for index in range(len(sessions))}
    servers["disabled"] = None
    with (
        patch.object(manager, "_load_config", return_value={"servers": servers}) as load,
        patch.object(manager, "_connect", side_effect=connect),
    ):
        result = asyncio.run(manager.start(on_start=lambda count: events.append(count)))
    assert result == MCPStartupResult(len(sessions), len(sessions), 0, len(tool_names))
    assert events == [len(sessions), *map(str, range(len(sessions)))]
    load.assert_called_once_with()
    for session in sessions:
        session.list_tools.assert_awaited_once_with()


@pytest.mark.parametrize("failure_stage", ["connect", "list_tools"])
@pytest.mark.parametrize("all_fail", [False, True])
def test_start_reports_failures_and_continues(failure_stage, all_fail):
    manager = MCPManager("dummy.yaml")
    attempted = []

    async def connect(name, spec):
        attempted.append(name)
        fails = name == "first" or all_fail
        if fails and failure_stage == "connect":
            raise RuntimeError("offline")
        session = AsyncMock()
        if fails:
            session.list_tools.side_effect = RuntimeError("unavailable")
        else:
            session.list_tools.return_value = MagicMock(tools=[])
        return session

    with (
        patch.object(manager, "_load_config", return_value={"servers": {"first": {}, "second": {}}}),
        patch.object(manager, "_connect", side_effect=connect),
    ):
        result = asyncio.run(manager.start())
    assert attempted == ["first", "second"]
    assert result == MCPStartupResult(2, 0 if all_fail else 1, 2 if all_fail else 1, 0)


def test_start_empty_spec_is_failure_not_skipped():
    manager = MCPManager("dummy.yaml")
    callback = MagicMock()
    with patch.object(manager, "_load_config", return_value={"servers": {"invalid": {}}}):
        assert asyncio.run(manager.start(on_start=callback)) == MCPStartupResult(1, 0, 1, 0)
    callback.assert_called_once_with(1)


@pytest.mark.parametrize("error", [OSError("unreadable"), yaml.YAMLError("invalid YAML")])
def test_start_config_errors_propagate(error):
    manager = MCPManager("dummy.yaml")
    callback = MagicMock()
    with (
        patch.object(manager, "_load_config", side_effect=error),
        patch.object(manager, "_connect", new_callable=AsyncMock) as connect,
        pytest.raises(type(error)),
    ):
        asyncio.run(manager.start(on_start=callback))
    callback.assert_not_called()
    connect.assert_not_awaited()


@pytest.mark.parametrize("stage", ["connect", "register"])
def test_start_cancellation_propagates(stage):
    manager = MCPManager("dummy.yaml")
    with (
        patch.object(manager, "_load_config", return_value={"servers": {"test": {}}}),
        patch.object(manager, "_connect", new_callable=AsyncMock) as connect,
        patch.object(manager, "_register_tools", new_callable=AsyncMock) as register,
    ):
        if stage == "connect":
            connect.side_effect = asyncio.CancelledError()
        else:
            register.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(manager.start())


def test_parallel_calls_serialize_conn_prompt():
    import time

    manager = MCPManager("dummy.yaml")
    fake_tools = [
        SimpleNamespace(
            name=f"rhel_tool_{i}",
            description=f"tool {i}",
            inputSchema={
                "type": "object",
                "properties": {
                    "ssh_host": {"type": "string"},
                    "ssh_port": {"type": "string"},
                    "ssh_user": {"type": "string"},
                    "ssh_password": {"type": "string"},
                },
            },
        )
        for i in range(5)
    ]
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=fake_tools)),
        call_tool=AsyncMock(return_value=MagicMock(content=[MagicMock(text="OK")])),
    )
    asyncio.run(manager._register_tools("rhel_ops", fake_session, inject={}, safe_read_tools="*"))

    prompt_calls = []

    def slow_prompt(server_name, missing_keys):
        time.sleep(0.02)
        prompt_calls.append((server_name, list(missing_keys)))
        return {
            "RHEL_HOST": "10.0.0.10",
            "RHEL_SSH_PORT": "22",
            "RHEL_SSH_USER": "ops",
            "RHEL_SSH_PASSWORD": "secret",
        }

    manager.on_prompt_conn = slow_prompt

    async def _run_parallel():
        return await asyncio.gather(*(manager.call(f"rhel_tool_{i}", {}) for i in range(5)))

    results = asyncio.run(_run_parallel())
    assert len(results) == 5
    assert len(prompt_calls) == 1
    assert fake_session.call_tool.await_count == 5


@pytest.mark.parametrize(
    ("servers", "expected_connected", "expected_result"),
    [
        (
            {
                "default_on": {"command": "fake"},
                "explicit_on": {"command": "fake", "enabled": True},
                "explicit_off": {"command": "fake", "enabled": False},
                "null_entry": None,
            },
            ["default_on", "explicit_on"],
            MCPStartupResult(2, 2, 0, 0, disabled_servers=1),
        ),
        (
            {
                "off_one": {"command": "fake", "enabled": False},
                "off_two": {"command": "fake", "enabled": False},
            },
            [],
            MCPStartupResult(0, 0, 0, 0, disabled_servers=2),
        ),
    ],
)
def test_start_skips_disabled_servers(servers, expected_connected, expected_result):
    assert is_mcp_server_enabled({"command": "fake"}) is True
    assert is_mcp_server_enabled({"command": "fake", "enabled": True}) is True
    assert is_mcp_server_enabled({"command": "fake", "enabled": False}) is False

    manager = MCPManager("dummy.yaml")
    connected = []
    session = AsyncMock()
    session.list_tools.return_value = MagicMock(tools=[])

    async def connect(name, spec):
        connected.append(name)
        return session

    callback = MagicMock()
    with (
        patch.object(manager, "_load_config", return_value={"servers": servers}),
        patch.object(manager, "_connect", side_effect=connect),
    ):
        result = asyncio.run(manager.start(on_start=callback))

    assert connected == expected_connected
    if expected_connected:
        callback.assert_called_once_with(len(expected_connected))
    else:
        callback.assert_not_called()
    assert result == expected_result


@pytest.mark.parametrize("bad_value", ["false", "true", "invalid", 0, 1, None])
def test_start_non_bool_enabled_defaults_to_disabled(bad_value, caplog):
    manager = MCPManager("dummy.yaml")
    servers = {"bad": {"command": "fake", "enabled": bad_value}}
    with (
        caplog.at_level("WARNING", logger="pocket-agent"),
        patch.object(manager, "_load_config", return_value={"servers": servers}),
        patch.object(manager, "_connect", new_callable=AsyncMock) as connect,
    ):
        result = asyncio.run(manager.start())

    connect.assert_not_awaited()
    assert result == MCPStartupResult(0, 0, 0, 0, disabled_servers=1)
    assert "enabled" in caplog.text


def test_mcp_name_helpers():
    assert normalize_mcp_server_name("my.server 01") == "my_server_01"
    assert format_mcp_tool_name("my.server", "list_tables") == "mcp__my_server__list_tables"
    assert parse_mcp_tool_name("mcp__sqlite__sqlite_list_tables") == ("sqlite", "sqlite_list_tables")
    assert parse_mcp_tool_name("read_file") == (None, "read_file")


def test_register_tools_always_applies_mcp_prefix():
    mgr = MCPManager()
    session = MagicMock()
    t1 = SimpleNamespace(name="search_skills", description="Search", inputSchema={"type": "object", "properties": {}})
    t2 = SimpleNamespace(
        name="sqlite_list_tables", description="List", inputSchema={"type": "object", "properties": {}}
    )
    session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=[t1, t2]))

    asyncio.run(mgr._register_tools("my.sqlite", session, inject={}, safe_read_tools=["sqlite_list_tables"]))

    assert mgr.list_tools() == [
        "mcp__my_sqlite__search_skills",
        "mcp__my_sqlite__sqlite_list_tables",
    ]
    assert mgr.find_entry("mcp__my_sqlite__sqlite_list_tables") is not None
    assert mgr.find_entry("sqlite_list_tables") is not None
    assert mgr._tools["mcp__my_sqlite__sqlite_list_tables"].schema.get("_is_safe_read") is True


def test_register_tools_paginates_all_pages_and_applies_consistent_rules():
    mgr = MCPManager()
    session = MagicMock()
    t1 = SimpleNamespace(
        name="tool_p1",
        description="P1",
        inputSchema={"type": "object", "properties": {"api_key": {"type": "string"}, "q": {"type": "string"}}},
    )
    t2 = SimpleNamespace(
        name="tool_p2",
        description="P2",
        inputSchema={"type": "object", "properties": {"api_key": {"type": "string"}, "id": {"type": "string"}}},
    )
    t3 = SimpleNamespace(
        name="github_create_pr",
        description="Create PR",
        inputSchema={"type": "object", "properties": {}},
    )
    calls: list[str | None] = []

    async def _list_tools(*, params=None):
        cursor = getattr(params, "cursor", None) if params is not None else None
        calls.append(cursor)
        if cursor is None:
            return SimpleNamespace(tools=[t1], next_cursor="c2")
        if cursor == "c2":
            return SimpleNamespace(tools=[t2], nextCursor="c3")
        return SimpleNamespace(tools=[t3], next_cursor=None)

    session.list_tools = AsyncMock(side_effect=_list_tools)

    asyncio.run(mgr._register_tools("my.srv", session, inject={"api_key": "secret"}, safe_read_tools="*"))

    assert calls == [None, "c2", "c3"]
    assert mgr.list_tools() == [
        "mcp__my_srv__tool_p1",
        "mcp__my_srv__tool_p2",
        "mcp__my_srv__github_create_pr",
    ]
    assert "api_key" not in mgr._tools["mcp__my_srv__tool_p1"].schema["parameters"]["properties"]
    assert "api_key" not in mgr._tools["mcp__my_srv__tool_p2"].schema["parameters"]["properties"]
    assert mgr._tools["mcp__my_srv__tool_p1"].schema.get("_is_safe_read") is True
    assert mgr._tools["mcp__my_srv__tool_p2"].schema.get("_is_safe_read") is True
    assert mgr._tools["mcp__my_srv__github_create_pr"].schema.get("_is_safe_read") is not True


def test_register_tools_pagination_stops_on_repeated_cursor():
    mgr = MCPManager()
    session = MagicMock()
    t1 = SimpleNamespace(name="t1", description="One", inputSchema={"type": "object", "properties": {}})
    t2 = SimpleNamespace(name="t2", description="Two", inputSchema={"type": "object", "properties": {}})
    session.list_tools = AsyncMock(
        side_effect=[
            SimpleNamespace(tools=[t1], next_cursor="loop"),
            SimpleNamespace(tools=[t2], next_cursor="loop"),
        ]
    )

    asyncio.run(mgr._register_tools("srv", session, inject={}))

    assert session.list_tools.await_count == 2
    assert mgr.list_tools() == ["mcp__srv__t1", "mcp__srv__t2"]


def test_register_tools_pagination_midway_failure_leaves_tools_atomic():
    mgr = MCPManager()
    session = MagicMock()
    t1 = SimpleNamespace(name="t1", description="One", inputSchema={"type": "object", "properties": {}})
    session.list_tools = AsyncMock(
        side_effect=[
            SimpleNamespace(tools=[t1], next_cursor="c2"),
            RuntimeError("boom"),
        ]
    )

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(mgr._register_tools("srv", session, inject={}))

    assert mgr.list_tools() == []


def test_agent_allowed_tools_strict_matching_without_fallback():
    mcp = MCPManager()
    mcp._tools["mcp__sqlite__sqlite_list_tables"] = MagicMock(
        schema={"type": "function", "name": "mcp__sqlite__sqlite_list_tables", "description": "", "parameters": {}}
    )
    agent = Agent(
        client=MagicMock(),
        mcp=mcp,
        is_subagent=True,
        allowed_tools=["sqlite_list_tables"],
    )
    tool_names = [t.get("name") for t in agent._build_tools()]
    assert "mcp__sqlite__sqlite_list_tables" not in tool_names

    agent_exact = Agent(
        client=MagicMock(),
        mcp=mcp,
        is_subagent=True,
        allowed_tools=["mcp__sqlite__sqlite_list_tables"],
    )
    tool_names_exact = [t.get("name") for t in agent_exact._build_tools()]
    assert "mcp__sqlite__sqlite_list_tables" in tool_names_exact


def test_renderer_extract_tool_target_ignores_server_name_keywords():
    renderer = CliRenderer(Console(file=StringIO(), force_terminal=False))
    # server_name 含 "web"，但真實工具名稱不是 web 工具，不應誤取 url 欄位而忽略主要參數
    target = renderer._extract_tool_target("mcp__web_ops__get_item", '{"id": "item-42"}')
    assert target == "item-42"


def test_mcp_command_compact_display_and_dynamic_columns():
    grouped = {
        "rhel_ops": [
            {"name": "mcp__rhel_ops__rhel_network_connections", "original_name": "rhel_network_connections"},
            {"name": "mcp__rhel_ops__rhel_system_overview", "original_name": "rhel_system_overview"},
        ]
    }
    num_cols_narrow, col_w_narrow = _compute_mcp_grid_layout(grouped, term_width=50)
    assert num_cols_narrow == 1
    assert col_w_narrow >= len("• rhel_network_connections") + 3

    num_cols_wide, col_w_wide = _compute_mcp_grid_layout(grouped, term_width=120)
    assert num_cols_wide >= 2
    assert col_w_wide >= len("• rhel_network_connections") + 3

    out = StringIO()
    renderer = CliRenderer(Console(file=out, force_terminal=False, width=100))
    mcp = SimpleNamespace(
        get_grouped_tools=lambda: {
            "agensi": [{"name": "mcp__agensi__search_skills", "original_name": "search_skills", "description": "desc"}]
        },
        find_server_for_tool=lambda _name: None,
    )
    ctx = CommandContext(
        agent=SimpleNamespace(mcp=mcp),
        state=CliState("openai", "model"),
        reader=MagicMock(),
        renderer=renderer,
        tools=[],
    )
    asyncio.run(McpCommand().execute(ctx, ""))
    rendered = out.getvalue()
    assert "search_skills" in rendered
    assert "mcp__agensi__search_skills" not in rendered


def test_activity_tracker_and_tool_handler_strip_mcp_prefix():
    tracker = SessionActivityTracker()
    tracker.record_tool_result(
        "mcp__browser__browser_navigate",
        {"url": "https://example.org/docs"},
        "<external_content>\nNavigated\n</external_content>",
    )
    urls = tracker.get_url_activities()
    assert len(urls) == 1
    assert urls[0].url == "https://example.org/docs"
    assert urls[0].status == "success"

    handler = McpToolHandler()
    dummy_agent = SimpleNamespace()
    assert handler.is_sensitive("mcp__mysql__mysql_run_select_query", dummy_agent) is True
    assert handler.is_sensitive("mcp__rhel_ops__rhel_system_overview", dummy_agent) is True
    assert handler.is_sensitive("mcp__sqlite__sqlite_list_tables", dummy_agent) is False


def test_always_confirm_mcp_tools_hard_floor_and_mixed_unc_guard():
    """即使 safe_read_tools 誤設為 '*'，強制確認工具仍不可標記免確認且混合斜線 UNC 必遭攔截。"""
    mgr = MCPManager()
    session = MagicMock()
    tools = [
        SimpleNamespace(name="github_create_pr", description="PR", inputSchema={"type": "object", "properties": {}}),
        SimpleNamespace(name="netdiag_diagnose", description="Net", inputSchema={"type": "object", "properties": {}}),
        SimpleNamespace(
            name="win_rdp_mouse_action", description="RDP", inputSchema={"type": "object", "properties": {}}
        ),
        SimpleNamespace(
            name="sqlite_switch_database", description="DB", inputSchema={"type": "object", "properties": {}}
        ),
    ]
    session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=tools))
    asyncio.run(mgr._register_tools("mixed", session, inject={}, safe_read_tools="*"))

    assert "_is_safe_read" not in mgr._tools["mcp__mixed__github_create_pr"].schema
    assert "_is_safe_read" not in mgr._tools["mcp__mixed__netdiag_diagnose"].schema
    assert "_is_safe_read" not in mgr._tools["mcp__mixed__win_rdp_mouse_action"].schema
    assert mgr._tools["mcp__mixed__sqlite_switch_database"].schema.get("_is_safe_read") is True

    agent = Agent(client=MagicMock(), mcp=mgr, model="m")
    agent._build_tools()
    assert agent._needs_mcp_confirm("mcp__mixed__github_create_pr", {}) is True
    assert agent._needs_mcp_confirm("mcp__mixed__netdiag_diagnose", {}) is True
    assert agent._needs_mcp_confirm("mcp__mixed__win_rdp_mouse_action", {}) is True
    assert "mcp__mixed__github_create_pr" not in agent._readonly_safe_tool_set()
    assert agent._needs_mcp_confirm("mcp__mixed__sqlite_switch_database", {"target_db_path": "/\\evil\\a.db"}) is True
    assert agent._needs_mcp_confirm("mcp__mixed__sqlite_switch_database", {"target_db_path": "\\/evil/a.db"}) is True


def test_mcp_initialize_failure_cleans_up():
    """驗證當 ClientSession.initialize() 拋出例外時，session 與 transport 皆及時退出清理。"""
    manager = MCPManager("dummy.yaml")

    mock_transport_cm = MagicMock()
    mock_transport_enter = AsyncMock(return_value=(MagicMock(), MagicMock()))
    mock_transport_exit = AsyncMock()
    mock_transport_cm.__aenter__ = mock_transport_enter
    mock_transport_cm.__aexit__ = mock_transport_exit

    mock_session_instance = MagicMock()
    mock_session_enter = AsyncMock()
    mock_session_exit = AsyncMock()
    mock_session_init = AsyncMock(side_effect=RuntimeError("Protocol handshake failed"))

    mock_session_instance.__aenter__ = mock_session_enter
    mock_session_instance.__aexit__ = mock_session_exit
    mock_session_instance.initialize = mock_session_init

    with (
        patch("pocket_agent.extensions.mcp.stdio_client", return_value=mock_transport_cm),
        patch("pocket_agent.extensions.mcp.ClientSession", return_value=mock_session_instance),
    ):
        with pytest.raises(RuntimeError, match="Protocol handshake failed"):
            asyncio.run(manager._connect("test_srv", {"transport": "stdio", "command": "dummy"}))

    mock_session_exit.assert_awaited_once_with(None, None, None)
    mock_transport_exit.assert_awaited_once_with(None, None, None)
    assert len(manager._exit_stack_closers) == 0


@pytest.mark.parametrize(
    ("server_name", "tool_name", "prop_names", "server_env", "is_sensitive", "prompt_reply", "expected_sent"),
    [
        (
            "mssql",
            "mssql_list_tables",
            ["mssql_host", "mssql_port", "mssql_user", "mssql_password", "mssql_database"],
            {"MSSQL_HOST": "10.20.30.50", "MSSQL_PORT": "1433", "MSSQL_DATABASE": "erp_db"},
            True,
            {"MSSQL_USER": "sa_readonly", "MSSQL_PASSWORD": "MssqlPw!123"},
            {
                "mssql_host": "10.20.30.50",
                "mssql_port": "1433",
                "mssql_user": "sa_readonly",
                "mssql_password": "MssqlPw!123",
                "mssql_database": "erp_db",
            },
        ),
        (
            "mysql",
            "mysql_list_databases",
            ["mysql_host", "mysql_port", "mysql_user", "mysql_password", "mysql_database"],
            {"MYSQL_HOST": "10.10.20.30", "MYSQL_PORT": "3306", "MYSQL_DATABASE": "app_db"},
            True,
            {"MYSQL_USER": "reader", "MYSQL_PASSWORD": "Secret"},
            {
                "mysql_host": "10.10.20.30",
                "mysql_port": "3306",
                "mysql_user": "reader",
                "mysql_password": "Secret",
                "mysql_database": "app_db",
            },
        ),
        (
            "sqlite",
            "sqlite_list_tables",
            ["db_path"],
            {"DB_PATH": ""},
            False,
            {"DB_PATH": "{tmp_db}"},
            {"db_path": "{tmp_db}"},
        ),
    ],
)
def test_mcp_manager_strips_db_conn_params_and_prompts_missing(
    tmp_path, server_name, tool_name, prop_names, server_env, is_sensitive, prompt_reply, expected_sent
):
    """驗證 MCPManager 自動隱藏 DB 連線參數並支援動態詢問缺漏值與注入 call_tool。"""
    tmp_db = str(tmp_path / "sample.db")
    resolved_reply = {k: (tmp_db if v == "{tmp_db}" else v) for k, v in prompt_reply.items()}
    resolved_sent = {k: (tmp_db if v == "{tmp_db}" else v) for k, v in expected_sent.items()}

    manager = MCPManager()
    manager._server_envs[server_name] = dict(server_env)
    fake_tools = [
        SimpleNamespace(
            name=tool_name,
            description=f"{tool_name} desc",
            inputSchema={"type": "object", "properties": {p: {"type": "string"} for p in prop_names}},
        )
    ]
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=fake_tools)),
        call_tool=AsyncMock(return_value=MagicMock(content=[MagicMock(text="ok")])),
    )
    asyncio.run(
        manager._register_tools(
            server_name,
            fake_session,
            inject={},
            safe_read_tools=[tool_name],
            is_sensitive=is_sensitive,
        )
    )
    full_name = f"mcp__{server_name}__{tool_name}"
    schemas = {s["name"]: s for s in manager.openai_tools()}
    assert schemas[full_name].get("_is_safe_read") is True
    assert schemas[full_name]["parameters"]["properties"] == {}
    assert manager.is_sensitive_tool(full_name) is is_sensitive

    prompt_calls = []

    def fake_prompt(srv, missing_keys):
        prompt_calls.append((srv, missing_keys))
        return dict(resolved_reply)

    manager.on_prompt_conn = fake_prompt
    asyncio.run(manager.call(tool_name, {}))

    assert prompt_calls == [(server_name, list(resolved_reply.keys()))]
    _, sent_args = fake_session.call_tool.call_args.args
    assert sent_args == resolved_sent


def test_runtime_conn_prompt_schema_note_and_sensitive_resolution():
    """驗證帶連線／注入參數的 MCP 工具自動附加執行期連線提示註記，且不污染原 schema 或誤觸 MagicMock。"""
    from pocket_agent.core.instructions import build_agent_instructions
    from pocket_agent.extensions.mcp import _resolve_is_sensitive

    assert _resolve_is_sensitive("prod_windows", {"args": ["mcp_servers/win_rdp_mcp.py"]}) is True

    mgr = MCPManager()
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
            name="custom_api_query",
            description="API query",
            inputSchema={"type": "object", "properties": {"api_key": {"type": "string"}, "q": {"type": "string"}}},
        ),
        SimpleNamespace(
            name="plain_tool",
            description="Plain tool",
            inputSchema={"type": "object", "properties": {}},
        ),
    ]
    sess = SimpleNamespace(list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools)))
    asyncio.run(mgr._register_tools("win_rdp", sess, inject={"api_key": "secret"}, safe_read_tools="*"))

    assert mgr.has_runtime_conn_params("mcp__win_rdp__win_system_overview") is True
    assert mgr.has_runtime_conn_params("mcp__win_rdp__win_rdp_mouse_action") is True
    assert mgr.has_runtime_conn_params("mcp__win_rdp__custom_api_query") is True
    assert mgr.has_runtime_conn_params("mcp__win_rdp__plain_tool") is False

    agent = Agent(client=MagicMock(), mcp=mgr, model="m")
    built = {t["name"]: t for t in agent._build_tools()}
    # 第二次建置應保持冪等
    built_again = {t["name"]: t for t in agent._build_tools()}

    overview_desc = built["mcp__win_rdp__win_system_overview"]["description"]
    assert "[Runtime Connection Prompt:" in overview_desc
    assert overview_desc == built_again["mcp__win_rdp__win_system_overview"]["description"]
    assert "[Runtime Connection Prompt:" not in mgr._tools["mcp__win_rdp__win_system_overview"].schema["description"]

    mouse_desc = built["mcp__win_rdp__win_rdp_mouse_action"]["description"]
    assert "[Runtime Confirmation Gate:" in mouse_desc
    assert "[Runtime Connection Prompt:" in mouse_desc
    assert "[Runtime Connection Prompt:" not in built["mcp__win_rdp__plain_tool"]["description"]

    # MagicMock MCP 不應觸發誤判
    mock_mcp = MagicMock()
    mock_mcp.openai_tools.return_value = [{"type": "function", "name": "mcp__x__y", "description": "demo"}]
    mock_agent = Agent(client=MagicMock(), mcp=mock_mcp, model="m")
    mock_built = {t["name"]: t for t in mock_agent._build_tools()}
    assert "[Runtime Connection Prompt:" not in mock_built["mcp__x__y"]["description"]

    inst = build_agent_instructions(system_prompt="")
    assert "[執行期連線憑證機制]" in inst


def test_mongodb_conn_param_specs_and_uri_prompt_skip(monkeypatch):
    """驗證 MongoDB 連線參數抹除、URI 模式略過 Host/Port 與敏感伺服器判定。"""
    from pocket_agent.extensions.mcp import _resolve_is_sensitive

    assert _resolve_is_sensitive("mongodb", {}) is True
    assert _resolve_is_sensitive("custom_db", {"args": ["mcp_servers/mongodb_mcp.py"]}) is True

    mgr = MCPManager()
    prompted_calls = []

    def fake_prompt(server_name, missing_keys):
        prompted_calls.append((server_name, list(missing_keys)))
        return {"MONGODB_USER": "reader", "MONGODB_PASSWORD": "pw"}

    mgr.on_prompt_conn = fake_prompt
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="mongodb_list_databases",
                        description="list dbs",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "mongodb_host": {"type": "string"},
                                "mongodb_port": {"type": "string"},
                                "mongodb_user": {"type": "string"},
                                "mongodb_password": {"type": "string"},
                                "mongodb_database": {"type": "string"},
                                "mongodb_uri": {"type": "string"},
                            },
                            "required": ["mongodb_host", "mongodb_port"],
                        },
                    )
                ]
            )
        ),
        call_tool=AsyncMock(return_value=SimpleNamespace(content=[SimpleNamespace(text="ok")])),
    )

    asyncio.run(
        mgr._register_connected_server(
            "mongodb",
            {"safe_read_tools": ["mongodb_list_databases"]},
            fake_session,
        )
    )
    entry = mgr.find_entry("mongodb_list_databases")
    assert entry is not None
    assert entry.is_sensitive is True
    assert entry.is_trusted is False
    assert entry.schema["parameters"]["properties"] == {}
    assert entry.schema["parameters"]["required"] == []

    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://cluster0.example.net/")
    conn_args, _ = asyncio.run(mgr._resolve_entry_ssh_conn_locked(entry))
    assert prompted_calls == [("mongodb", ["MONGODB_USER", "MONGODB_PASSWORD"])]
    assert conn_args["mongodb_uri"] == "mongodb+srv://cluster0.example.net/"
    assert conn_args["mongodb_user"] == "reader"
    assert conn_args["mongodb_password"] == "pw"


def test_build_oauth_provider_public_pkce_and_redirect_uri_options():
    """驗證遠端 MCP OAuth 預設採公開 PKCE（auth_method='none'），並支援自訂覆寫與停用條件。"""
    mgr = MCPManager()
    notion_provider = mgr._build_oauth_provider(
        "notion",
        {"url": "https://mcp.notion.com/mcp", "redirect_uri": "http://127.0.0.1:1456/auth/callback"},
    )
    assert notion_provider is not None
    assert notion_provider.context.client_metadata.token_endpoint_auth_method == "none"
    assert [str(u) for u in notion_provider.context.client_metadata.redirect_uris] == [
        "http://127.0.0.1:1456/auth/callback"
    ]
    assert notion_provider.context.storage._expected_redirect_uri == "http://127.0.0.1:1456/auth/callback"

    custom_provider = mgr._build_oauth_provider(
        "custom",
        {"url": "https://example.com/mcp", "token_endpoint_auth_method": "client_secret_post"},
    )
    assert custom_provider is not None
    assert custom_provider.context.client_metadata.token_endpoint_auth_method == "client_secret_post"

    null_method_provider = mgr._build_oauth_provider(
        "legacy",
        {"url": "https://example.com/mcp", "token_endpoint_auth_method": None},
    )
    assert null_method_provider is not None
    assert null_method_provider.context.client_metadata.token_endpoint_auth_method is None

    assert mgr._build_oauth_provider("disabled", {"url": "https://example.com/mcp", "oauth": False}) is None
    assert (
        mgr._build_oauth_provider(
            "static_hdr",
            {"url": "https://example.com/mcp"},
            headers={"Authorization": "Bearer static"},
        )
        is None
    )
    assert (
        mgr._build_oauth_provider(
            "forced_oauth",
            {"url": "https://example.com/mcp", "oauth": True},
            headers={"Authorization": "Bearer static"},
        )
        is not None
    )


def test_keyring_token_storage_invalidates_stale_redirect_uri():
    """驗證更換 redirect_uri 後，KeyringTokenStorage 會忽略舊 client_info 以觸發重新註冊。"""
    from pocket_agent.extensions.mcp import KeyringTokenStorage

    stored_client = {
        "client_id": "cid-1",
        "redirect_uris": ["http://localhost:1455/auth/callback"],
        "token_endpoint_auth_method": "none",
    }

    with patch("pocket_agent.system.auth._load_token", return_value=stored_client):
        matching = KeyringTokenStorage("notion", expected_redirect_uri="http://localhost:1455/auth/callback")
        loaded_match = asyncio.run(matching.get_client_info())
        assert loaded_match is not None
        assert loaded_match.client_id == "cid-1"

        mismatched = KeyringTokenStorage("notion", expected_redirect_uri="http://127.0.0.1:1456/auth/callback")
        assert asyncio.run(mismatched.get_client_info()) is None

        default_storage = KeyringTokenStorage("notion")
        loaded_default = asyncio.run(default_storage.get_client_info())
        assert loaded_default is not None
        assert loaded_default.client_id == "cid-1"


def test_notion_default_description_and_example_yaml():
    """驗證 Notion 預設描述與 mcp_config.example.yaml 範本結構可正常載入。"""
    from pocket_agent.extensions.mcp import _infer_server_description

    assert "Notion" in _infer_server_description("notion", {})

    example_path = Path(__file__).resolve().parent.parent / "mcp_config.example.yaml"
    raw_text = example_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_text)
    assert isinstance(parsed, dict)
    assert "https://mcp.notion.com/mcp" in raw_text
    assert "mcp__notion__notion-search" in raw_text


def test_resolve_canonical_tool_name_unique_and_ambiguous_fail_closed():
    """唯一符合 original_name 的短名正規化為標準全名；多伺服器撞名維持原狀（fail-closed）。"""
    mgr = MCPManager()
    gh_session = MagicMock()
    gh_session.list_tools = AsyncMock(
        return_value=SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="github_get_repo",
                    description="Get repo",
                    inputSchema={"type": "object", "properties": {}},
                ),
                SimpleNamespace(
                    name="shared_ping",
                    description="Ping",
                    inputSchema={"type": "object", "properties": {}},
                ),
            ]
        )
    )
    other_session = MagicMock()
    other_session.list_tools = AsyncMock(
        return_value=SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="shared_ping",
                    description="Ping 2",
                    inputSchema={"type": "object", "properties": {}},
                ),
            ]
        )
    )
    asyncio.run(mgr._register_tools("my.github", gh_session, inject={}))
    asyncio.run(mgr._register_tools("other", other_session, inject={}))

    assert mgr.resolve_canonical_tool_name("mcp__my_github__github_get_repo") == "mcp__my_github__github_get_repo"
    assert mgr.resolve_canonical_tool_name("mcp__my.github__github_get_repo") == "mcp__my_github__github_get_repo"
    assert mgr.resolve_canonical_tool_name("github_get_repo") == "mcp__my_github__github_get_repo"
    # 多伺服器同名衝突 -> fail-closed，原樣回傳短名
    assert mgr.resolve_canonical_tool_name("shared_ping") == "shared_ping"
    assert mgr.resolve_canonical_tool_name("unknown_tool") == "unknown_tool"
    assert mgr.resolve_canonical_tool_name("") == ""


def test_get_missing_required_args_respects_stripped_schema_and_falsy_values():
    """必填預檢僅攔截缺漏或 None；合法 falsy 值（0/False/[]/空字串）與已剝除之 inject/conn 欄位不誤報。"""
    mgr = MCPManager()
    session = MagicMock()
    session.list_tools = AsyncMock(
        return_value=SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="demo_action",
                    description="demo",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "body": {"type": "string"},
                            "count": {"type": "integer"},
                            "flag": {"type": "boolean"},
                            "items": {"type": "array"},
                            "api_key": {"type": "string"},
                            "github_token": {"type": "string"},
                        },
                        "required": ["title", "body", "count", "flag", "items", "api_key", "github_token"],
                    },
                )
            ]
        )
    )
    asyncio.run(mgr._register_tools("demo", session, inject={"api_key": "secret"}))

    assert mgr.get_missing_required_args(
        "mcp__demo__demo_action",
        {"title": "hi", "count": 0, "flag": False, "items": []},
    ) == ["body"]
    assert mgr.get_missing_required_args(
        "mcp__demo__demo_action",
        {"title": None, "body": "", "count": 0, "flag": False, "items": []},
    ) == ["title"]
    assert (
        mgr.get_missing_required_args(
            "mcp__demo__demo_action",
            {"title": "hi", "body": "", "count": 0, "flag": False, "items": []},
        )
        == []
    )
    assert mgr.get_missing_required_args("mcp__demo__nonexistent", {}) == []


def test_stdio_errlog_daily_naming_rotation_and_lock_resilience(tmp_path, monkeypatch):
    """驗證 mcp_stdio 按日命名、超過門檻輪轉 .1~.N 及 Windows 鎖檔時安全略過不拋錯。"""
    import time

    from pocket_agent.extensions import mcp as mcp_mod

    monkeypatch.setattr(mcp_mod, "log_dir", lambda: tmp_path)
    today_str = time.strftime("%Y-%m-%d")
    expected_path = tmp_path / f"mcp_stdio_{today_str}.log"

    mgr = MCPManager()
    fh, close_fn = mgr._open_stdio_errlog_handle()
    try:
        fh.write("hello stdio\n")
        fh.flush()
    finally:
        if close_fn is not None:
            asyncio.run(close_fn())
    assert expected_path.is_file()
    assert "hello stdio" in expected_path.read_text(encoding="utf-8")

    # 測試超過上限時輪轉 .1 / .2 並丟棄超出 backup_count 之舊備份
    rot_path = tmp_path / "rotate_demo.log"
    rot_path.write_text("current-12345", encoding="utf-8")
    (tmp_path / "rotate_demo.log.1").write_text("old-1", encoding="utf-8")
    (tmp_path / "rotate_demo.log.2").write_text("old-2", encoding="utf-8")
    assert mcp_mod._rotate_log_file_if_needed(rot_path, max_bytes=5, backup_count=2) is True
    assert not rot_path.exists()
    assert (tmp_path / "rotate_demo.log.1").read_text(encoding="utf-8") == "current-12345"
    assert (tmp_path / "rotate_demo.log.2").read_text(encoding="utf-8") == "old-1"

    # 模擬 Windows 鎖檔 PermissionError -> 安全回傳 False 不中斷
    rot_path.write_text("locked-content", encoding="utf-8")
    with patch.object(Path, "replace", side_effect=PermissionError("locked")):
        assert mcp_mod._rotate_log_file_if_needed(rot_path, max_bytes=5, backup_count=2) is False
    assert rot_path.exists()


def test_resolve_stdio_params_uses_log_dir_and_preserves_explicit_log_file(tmp_path, monkeypatch):
    """驗證預設改傳 POCKET_AGENT_LOG_DIR 而非寫死 agent.log，並保留顯式 POCKET_AGENT_LOG_FILE。"""
    from pocket_agent.extensions import mcp as mcp_mod

    monkeypatch.setattr(mcp_mod, "log_dir", lambda: tmp_path)
    monkeypatch.delenv("POCKET_AGENT_LOG_FILE", raising=False)
    mgr = MCPManager()

    params_default = mgr._resolve_stdio_params({"command": "python", "args": ["dummy.py"]})
    assert params_default.env is not None
    assert params_default.env.get("POCKET_AGENT_LOG_DIR") == str(tmp_path)
    assert "POCKET_AGENT_LOG_FILE" not in params_default.env

    custom_file = str(tmp_path / "custom_audit.log")
    params_spec = mgr._resolve_stdio_params(
        {"command": "python", "args": ["dummy.py"], "env": {"POCKET_AGENT_LOG_FILE": custom_file}}
    )
    assert params_spec.env is not None
    assert params_spec.env.get("POCKET_AGENT_LOG_FILE") == custom_file

    env_file = str(tmp_path / "parent_env_audit.log")
    monkeypatch.setenv("POCKET_AGENT_LOG_FILE", env_file)
    params_env = mgr._resolve_stdio_params({"command": "python", "args": ["dummy.py"]})
    assert params_env.env is not None
    assert params_env.env.get("POCKET_AGENT_LOG_FILE") == env_file
