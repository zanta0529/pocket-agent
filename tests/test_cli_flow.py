import asyncio
from contextlib import ExitStack, contextmanager
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from rich.console import Console

from pocket_agent.extensions.mcp import MCPStartupResult
from pocket_agent.frontend.cli.commands import CommandResult
from pocket_agent.frontend.cli.main import CliFrontend, conversation, send_turn
from pocket_agent.frontend.cli.render import CliRenderer
from pocket_agent.frontend.cli.state import CliState


@contextmanager
def _patch_run_cli_stack(
    tmp_path,
    *,
    client,
    mcp,
    agent=None,
    renderer=None,
    reader=None,
    conversation_patch=None,
    extra_patches=(),
):
    with ExitStack() as stack:
        stack.enter_context(patch("pocket_agent.system.paths.user_dir", return_value=tmp_path))
        stack.enter_context(patch("pocket_agent.system.auth.get_provider_client", return_value=client))
        stack.enter_context(patch("pocket_agent.system.auth.get_model", return_value="model"))
        stack.enter_context(patch("pocket_agent.system.auth.load_config", return_value={"active_provider": "openai"}))
        stack.enter_context(patch("pocket_agent.system.auth.fetch_available_models", return_value=["model"]))
        stack.enter_context(patch("pocket_agent.extensions.mcp.MCPManager", return_value=mcp))
        if agent is not None:
            stack.enter_context(patch("pocket_agent.core.agent.Agent", return_value=agent))
        if renderer is not None:
            stack.enter_context(patch("pocket_agent.frontend.cli.render.CliRenderer", return_value=renderer))
        else:
            stack.enter_context(patch("rich.console.Console", return_value=Console(file=StringIO())))
        if reader is not None:
            stack.enter_context(patch("pocket_agent.frontend.cli.input.CliInput", return_value=reader))
        else:
            stack.enter_context(patch("pocket_agent.frontend.cli.input.CliInput"))
        if conversation_patch is not None:
            stack.enter_context(conversation_patch)
        for p in extra_patches:
            stack.enter_context(p)
        yield


@pytest.mark.parametrize("action", ["chat", "image"])
@pytest.mark.parametrize("fails", [False, True])
def test_send_transaction(tmp_path, action, fails):
    path = tmp_path / "a.txt"
    path.write_text("data")
    state = CliState("openai", "model")
    state.add_files([str(path)])
    output = StringIO()
    renderer = CliRenderer(Console(file=output, force_terminal=False))
    chat = AsyncMock(return_value=("", "normal error reply", ""))
    image = AsyncMock(return_value="image.png")
    if fails:
        chat.side_effect = RuntimeError("offline")
        image.side_effect = RuntimeError("offline")
    agent = SimpleNamespace(chat=chat, total_tokens=0, on_stream=None, request_stop=Mock())
    with patch("pocket_agent.tools.image.generate_image", image):
        asyncio.run(send_turn(agent, state, renderer, "original", CommandResult(action, "prompt")))
    assert bool(state.pending_files) == fails
    assert state.last_failed_input == ("original" if fails else "")
    if action == "chat":
        chat.assert_awaited_once()
        image.assert_not_awaited()
    else:
        image.assert_awaited_once()
        chat.assert_not_awaited()
    if fails:
        assert "可能部分完成" in output.getvalue()


def test_send_turn_ctrl_c_stops_agent():
    """Ctrl+C（CancelledError）在 send_turn 執行期間應呼叫 request_stop 並保留 last_failed_input。"""
    state = CliState("openai", "model")
    output = StringIO()
    renderer = CliRenderer(Console(file=output, force_terminal=False))

    async def cancellable_chat(*args, **kwargs):
        raise asyncio.CancelledError()

    agent = SimpleNamespace(
        chat=cancellable_chat,
        total_tokens=0,
        on_stream=None,
        request_stop=Mock(),
    )
    asyncio.run(send_turn(agent, state, renderer, "hello", CommandResult("chat", "hello")))
    agent.request_stop.assert_called_once()
    assert state.last_failed_input == "hello"
    assert "已停止" in output.getvalue()


def test_send_turn_missing_at_reference_renders_error_without_unbound_local(tmp_path, monkeypatch):
    """不存在的 @ 路徑在 add_files 失敗時應顯示錯誤面板，不應觸發 UnboundLocalError。"""
    monkeypatch.chdir(tmp_path)
    raw = "請審視生圖指令。\n@vision/frameworks\\ "
    state = CliState("openai", "model")
    output = StringIO()
    renderer = CliRenderer(Console(file=output, force_terminal=False))
    agent = SimpleNamespace(
        chat=AsyncMock(),
        total_tokens=0,
        on_stream=None,
        request_stop=Mock(),
        history=[],
    )
    asyncio.run(send_turn(agent, state, renderer, raw, CommandResult("chat", raw)))
    agent.chat.assert_not_awaited()
    assert agent.on_stream is None
    assert state.last_failed_input == raw
    assert state.pending_files == []
    assert "可能部分完成" in output.getvalue()


def test_failed_input_prefilled_without_auto_retry():
    reader = SimpleNamespace(read=AsyncMock(side_effect=["hello", "/quit"]))
    agent = SimpleNamespace(
        chat=AsyncMock(side_effect=RuntimeError("offline")),
        on_stream=None,
        request_stop=Mock(),
        history=[],
    )
    state = CliState("openai", "model")
    renderer = CliRenderer(Console(file=StringIO()))
    with patch("pocket_agent.core.sessions.save_session"):
        asyncio.run(conversation(agent, state, reader, renderer, []))
    assert reader.read.call_args_list[1].kwargs["default"] == "hello"
    agent.chat.assert_awaited_once()


@pytest.mark.parametrize("startup_fails", [False, True])
def test_frontend_cleans_up_clients_and_mcp(startup_fails, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = SimpleNamespace(close=AsyncMock())
    mcp = SimpleNamespace(
        start=AsyncMock(return_value=MCPStartupResult(0, 0, 0, 0)),
        stop=AsyncMock(),
        list_tools=Mock(return_value=[]),
    )
    if startup_fails:
        mcp.start.side_effect = RuntimeError("startup")
    agent = SimpleNamespace(client=client, on_stream=None, history=[])
    reader = SimpleNamespace(read=AsyncMock(side_effect=EOFError))
    with _patch_run_cli_stack(
        tmp_path,
        client=client,
        mcp=mcp,
        agent=agent,
        reader=reader,
        extra_patches=[patch("pocket_agent.core.sessions.save_session")],
    ):
        asyncio.run(CliFrontend()._run_cli("system"))
    client.close.assert_awaited_once()
    mcp.stop.assert_awaited_once()


@pytest.mark.parametrize(
    ("result", "message", "style"),
    [
        (MCPStartupResult(0, 0, 0, 0), "MCP 已略過：未設定服務", "dim"),
        (MCPStartupResult(2, 2, 0, 12), "MCP 已就緒：2 已連線（12 工具）", "dim"),
        (MCPStartupResult(1, 1, 0, 0), "MCP 已就緒：1 已連線（0 工具）", "dim"),
        (
            MCPStartupResult(1, 1, 0, 4, disabled_servers=1, lazy_servers=8),
            "MCP 已就緒：1 已連線（4 工具） · 8 待命 (Lazy) · 1 停用",
            "dim",
        ),
        (MCPStartupResult(2, 1, 1, 3), "MCP 部分就緒：1 已連線（3 工具） · 1 失敗", "yellow"),
        (MCPStartupResult(2, 1, 1, 0), "MCP 部分就緒：1 已連線（0 工具） · 1 失敗", "yellow"),
        (MCPStartupResult(2, 0, 2, 0), "MCP 初始化失敗：2 失敗", "red"),
    ],
)
def test_frontend_mcp_startup_messages(result, message, style, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    renderer = Mock()
    client = SimpleNamespace(close=AsyncMock())

    async def start(*, on_start):
        if result.configured_servers:
            on_start(result.configured_servers)
        renderer.message.assert_not_called()
        return result

    mcp = SimpleNamespace(start=AsyncMock(side_effect=start), stop=AsyncMock(), list_tools=Mock(return_value=[]))
    agent = SimpleNamespace(client=client, on_stream=None, history=[])
    with _patch_run_cli_stack(
        tmp_path,
        client=client,
        mcp=mcp,
        agent=agent,
        renderer=renderer,
        conversation_patch=patch("pocket_agent.frontend.cli.main.conversation", new_callable=AsyncMock),
    ):
        asyncio.run(CliFrontend()._run_cli("system"))
    calls = [entry.args for entry in renderer.message.call_args_list]
    assert calls == [(message, style)]
    client.close.assert_awaited_once()
    mcp.stop.assert_awaited_once()


def test_new_command_cleans_context_and_saves_old_session(tmp_path, monkeypatch):
    from pocket_agent.core import sessions
    from pocket_agent.frontend.cli.commands.core import CommandContext
    from pocket_agent.frontend.cli.commands.session import NewCommand

    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    renderer = Mock()
    reader = Mock()
    agent = SimpleNamespace(
        history=[{"role": "user", "content": "舊對話內容"}],
        clear_history=Mock(side_effect=lambda: agent.history.clear()),
        context_usage="some_usage",
        last_images=["img.png"],
        last_files=["doc.docx"],
    )
    state = CliState("openai", "model")
    old_session_id = state.session_id
    state.pending_files = ["file.txt"]
    state.session_tokens = 5000
    state.last_failed_input = "failed"
    state.session_approved_commands.add("git status")
    state.session_approved_files["/tmp/a.py"] = 1
    state.session_approved_mcp_tools["mcp(notion/notion-create-pages)"] = frozenset({"mcp:notion"})
    state.session_approved_shell_rules.add("shell(git diff *)")
    state.edit_policy = "strict"
    state.accept_edits = False
    agent.edit_policy = "strict"
    agent.accept_edits = False

    ctx = CommandContext(agent=agent, state=state, reader=reader, renderer=renderer, tools=[])
    cmd = NewCommand()
    res = asyncio.run(cmd.execute(ctx, ""))
    assert res.action == "handled"

    # 1. 驗證原先對話已自動儲存至磁碟
    saved_old = sessions.load_session(old_session_id)
    assert saved_old is not None
    assert saved_old["history"][0]["content"] == "舊對話內容"

    # 2. 驗證新對話具有全新乾淨的狀態與新 Session ID
    assert state.session_id != old_session_id
    assert len(agent.history) == 0
    assert len(state.pending_files) == 0
    assert state.session_tokens == 0
    assert state.last_failed_input == ""
    assert len(state.session_approved_commands) == 0
    assert len(state.session_approved_files) == 0
    assert len(state.session_approved_mcp_tools) == 0
    assert len(state.session_approved_shell_rules) == 0
    assert state.edit_policy == "auto"
    assert state.accept_edits is True
    assert agent.edit_policy == "auto"
    assert agent.accept_edits is True
    assert agent.context_usage is None
    assert len(agent.last_images) == 0
    assert len(agent.last_files) == 0
    renderer.message.assert_called()
    assert "已開啟全新對話" in renderer.message.call_args[0][0]


def test_new_command_preserves_state_when_save_fails(tmp_path, monkeypatch):
    from pocket_agent.core import sessions
    from pocket_agent.frontend.cli.commands.core import CommandContext
    from pocket_agent.frontend.cli.commands.session import NewCommand

    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(sessions, "save_session", Mock(side_effect=OSError("disk full")))
    renderer = Mock()
    reader = Mock()
    original_history = [{"role": "user", "content": "未儲存的對話內容"}]
    agent = SimpleNamespace(
        history=list(original_history),
        clear_history=Mock(side_effect=lambda: agent.history.clear()),
        context_usage="some_usage",
        last_images=["img.png"],
        last_files=["doc.docx"],
        accept_edits=True,
        is_sensitive_session=False,
    )
    state = CliState("openai", "model")
    old_session_id = state.session_id
    state.pending_files = ["file.txt"]
    state.session_tokens = 5000
    state.last_failed_input = "failed"
    state.session_approved_commands.add("git status")
    state.accept_edits = True

    ctx = CommandContext(agent=agent, state=state, reader=reader, renderer=renderer, tools=[])
    res = asyncio.run(NewCommand().execute(ctx, ""))
    assert res.action == "handled"

    agent.clear_history.assert_not_called()
    assert state.session_id == old_session_id
    assert agent.history == original_history
    assert state.pending_files == ["file.txt"]
    assert state.session_tokens == 5000
    assert state.last_failed_input == "failed"
    assert state.session_approved_commands == {"git status"}
    assert state.accept_edits is True
    assert agent.accept_edits is True
    assert agent.context_usage == "some_usage"
    assert agent.last_images == ["img.png"]
    assert agent.last_files == ["doc.docx"]
    renderer.message.assert_called_once()
    msg, style = renderer.message.call_args.args
    assert "前次會話自動存檔失敗" in msg
    assert "disk full" in msg
    assert style == "red"


def test_rename_command_updates_title_and_persists(tmp_path, monkeypatch):
    from pocket_agent.core import sessions
    from pocket_agent.frontend.cli.commands.core import CommandContext
    from pocket_agent.frontend.cli.commands.session import RenameCommand

    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    renderer = Mock()
    reader = SimpleNamespace(read=AsyncMock(return_value="互動輸入的新標題"))
    agent = SimpleNamespace(
        history=[{"role": "user", "content": "初始問題"}],
    )
    state = CliState("openai", "model")
    sessions.save_session(state.session_id, agent.history, title="初始標題")

    ctx = CommandContext(agent=agent, state=state, reader=reader, renderer=renderer, tools=[])
    cmd = RenameCommand()

    # 1. 測試直接帶參數重新命名
    res = asyncio.run(cmd.execute(ctx, "新標題 A"))
    assert res.action == "handled"
    data_a = sessions.load_session(state.session_id)
    assert data_a["title"] == "新標題 A"

    # 2. 測試無參數時互動式提示輸入
    res2 = asyncio.run(cmd.execute(ctx, ""))
    assert res2.action == "handled"
    data_b = sessions.load_session(state.session_id)
    assert data_b["title"] == "互動輸入的新標題"

    # 3. 測試改名後再次自動存檔（不傳 title）仍保留自訂標題
    from pocket_agent.frontend.cli.main import _autosave_session

    agent.history.append({"role": "assistant", "content": "回覆"})
    agent.history.append({"role": "user", "content": "後續的新問題"})
    _autosave_session(agent, state, renderer, silent=True)
    data_c = sessions.load_session(state.session_id)
    assert data_c is not None
    assert data_c["title"] == "互動輸入的新標題"
    assert len(data_c["history"]) == 3


def test_cli_confirm_with_custom_instruction(tmp_path, monkeypatch):
    """測試在 CLI 確認流程中輸入 c 自訂指示，或直接輸入口語指示時，會記錄至 agent 並回傳指示"""
    monkeypatch.chdir(tmp_path)
    client = SimpleNamespace(close=AsyncMock())
    mcp = SimpleNamespace(
        start=AsyncMock(return_value=MCPStartupResult(0, 0, 0, 0)),
        stop=AsyncMock(),
        list_tools=Mock(return_value=[]),
    )
    agent = SimpleNamespace(client=client, on_stream=None, history=[], user_instructions=[])
    reader = SimpleNamespace(read=AsyncMock(side_effect=EOFError))

    with _patch_run_cli_stack(
        tmp_path,
        client=client,
        mcp=mcp,
        agent=agent,
        reader=reader,
        conversation_patch=patch("pocket_agent.frontend.cli.main.conversation", new_callable=AsyncMock),
        extra_patches=[patch("pocket_agent.core.sessions.save_session")],
    ):
        asyncio.run(CliFrontend()._run_cli("system"))

    confirm_func = agent.on_confirm
    assert confirm_func is not None

    # 1. 測試輸入 c 並提供自訂指示
    custom_text = "請不要自己執行測試指令，改由手動執行"
    with patch("builtins.input", side_effect=["c", custom_text]):
        res = confirm_func("pytest tests/")
        assert res == custom_text
        assert custom_text in agent.user_instructions

    # 2. 測試智慧相容：直接輸入口語指示
    direct_text = "請先不要動資料庫，先列出 SQL 即可"
    with patch("builtins.input", side_effect=[direct_text]):
        res2 = confirm_func("drop table users;")
        assert res2 == direct_text
        assert direct_text in agent.user_instructions

    # 3. 測試在 ask 模式下檔案編輯確認提示當下按下 Shift+Tab：直接啟用 Accept-edits 並放行當下與後續檔案
    agent.edit_policy = "ask"
    agent.accept_edits = False
    confirm_func.state.edit_policy = "ask"
    confirm_func.state.accept_edits = False

    def fake_pt_prompt(prompt_msg, key_bindings=None, **kwargs):
        from prompt_toolkit.keys import Keys

        assert "Shift+Tab: 自動編輯(Accept-edits)" in prompt_msg
        assert "bottom_toolbar" in kwargs
        handler = key_bindings.get_bindings_for_keys((Keys.BackTab,))[-1].handler
        result_holder = {}
        event = SimpleNamespace(app=SimpleNamespace(exit=lambda result=None: result_holder.setdefault("res", result)))
        handler(event)
        return result_holder["res"]

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("prompt_toolkit.prompt", side_effect=fake_pt_prompt) as mock_pt,
    ):
        assert confirm_func("局部修改檔案：A.py") is True
        assert getattr(agent, "accept_edits", False) is True
        assert mock_pt.call_count == 1
        # 後續檔案 B 不再彈出詢問，直接放行
        assert confirm_func("建立新檔：B.py") is True
        assert mock_pt.call_count == 1


def test_agent_dynamic_instructions_with_user_instructions():
    """測試 Agent._instructions 會即時注入使用者指示"""
    from pocket_agent.core.agent import Agent

    client = Mock()
    mcp = Mock()
    mcp.openai_tools.return_value = []
    agent = Agent(client=client, mcp=mcp, model="test-model")
    agent.user_instructions.append("請不要自行執行測試，最後列出指令即可")

    instructions = agent._instructions()
    assert "[使用者即時指示，請務必嚴格遵守]" in instructions
    assert "- 請不要自行執行測試，最後列出指令即可" in instructions

    # 驗證 clear_history 會清空指示
    agent.clear_history()
    assert len(agent.user_instructions) == 0


def test_agent_accept_edits_auto_approves_fs_writes_only(tmp_path, monkeypatch):
    """測試開啟 accept_edits 時，跨檔建立與修改自動核准不觸發 on_confirm，但 run_command 仍需 on_confirm。"""
    import json

    from pocket_agent.core.agent import Agent
    from pocket_agent.engines import EventText, EventToolCallDone, EventToolCallStart

    monkeypatch.chdir(tmp_path)
    client = Mock()
    mcp = Mock()
    mcp.openai_tools.return_value = []
    agent = Agent(client=client, mcp=mcp, model="test-model")
    confirm_mock = Mock(return_value=False)
    agent.on_confirm = confirm_mock
    agent.accept_edits = True

    assert "Accept-edits mode" in agent._instructions()

    rounds = [
        [
            EventToolCallStart(call_id="c1", name="write_to_file"),
            EventToolCallDone(
                call_id="c1",
                name="write_to_file",
                full_args=json.dumps({"path": "file_a.py", "content": "x = 1\n"}),
            ),
            EventToolCallStart(call_id="c2", name="write_to_file"),
            EventToolCallDone(
                call_id="c2",
                name="write_to_file",
                full_args=json.dumps({"path": "file_b.py", "content": "y = 2\n"}),
            ),
            EventToolCallStart(call_id="c3", name="replace_file_content"),
            EventToolCallDone(
                call_id="c3",
                name="replace_file_content",
                full_args=json.dumps({"path": "file_a.py", "target": "x = 1", "replacement": "x = 10"}),
            ),
            EventToolCallStart(call_id="c4", name="run_command"),
            EventToolCallDone(
                call_id="c4",
                name="run_command",
                full_args=json.dumps({"command": "echo hi"}),
            ),
        ],
        [EventText(delta="done")],
    ]

    async def fake_stream_chat(**kwargs):
        for ev in rounds.pop(0):
            yield ev

    with (
        patch.object(agent.engine, "stream_chat", side_effect=fake_stream_chat),
        patch("pocket_agent.system.paths.user_dir", return_value=tmp_path / ".pa"),
    ):
        _, reply = asyncio.run(agent._run_loop())

    assert reply == "done"
    assert (tmp_path / "file_a.py").read_text(encoding="utf-8") == "x = 10\n"
    assert (tmp_path / "file_b.py").read_text(encoding="utf-8") == "y = 2\n"
    # 檔案操作均自動放行，僅 run_command 觸發 on_confirm 一次
    confirm_mock.assert_called_once_with("echo hi")


def test_activity_command_completer_and_dispatch():
    """測試 AC-1：/activity 與別名 /changes 註冊、Tab 補全顯示及參數檢查。"""
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from pocket_agent.core.activity import SessionActivityTracker
    from pocket_agent.frontend.cli.commands import CommandHandler
    from pocket_agent.frontend.cli.input import BUILTINS, SlashCommandCompleter

    assert "activity" in BUILTINS
    state = CliState("openai", "model")
    completer = SlashCommandCompleter(state)

    with (
        patch("pocket_agent.system.commands.list_commands", return_value=[]),
        patch("pocket_agent.extensions.skills.list_skills", return_value=[]),
        patch("pocket_agent.core.subagents.list_subagents", return_value=[]),
    ):
        act_Matches = list(completer.get_completions(Document("/act"), CompleteEvent()))
        ch_matches = list(completer.get_completions(Document("/ch"), CompleteEvent()))

    assert any(c.text == "activity" and c.display_text == "activity (changes)" for c in act_Matches)
    assert any(c.text == "activity" and c.display_text == "activity (changes)" for c in ch_matches)

    output = StringIO()
    renderer = CliRenderer(Console(file=output, force_terminal=False, width=80))
    agent = SimpleNamespace(history=[], activity=SessionActivityTracker(), workspace_dirs=[])
    handler = CommandHandler(agent, state, Mock(), renderer, [])

    res1 = asyncio.run(handler.dispatch("/activity"))
    assert res1.action == "handled"
    res2 = asyncio.run(handler.dispatch("/changes"))
    assert res2.action == "handled"

    with pytest.raises(ValueError, match="不接受參數"):
        asyncio.run(handler.dispatch("/activity extra"))


def test_activity_command_files_and_urls_separated_with_status(tmp_path, monkeypatch):
    """測試 AC-2、AC-3、AC-4：檔案（新增／修改／刪除）與網址（完整網址＋成功／失敗＋次數）分區顯示。"""
    from pocket_agent.core.activity import SessionActivityTracker
    from pocket_agent.frontend.cli.commands import CommandHandler

    monkeypatch.chdir(tmp_path)
    existing_file = tmp_path / "existing.py"
    existing_file.write_text("old = 1\n", encoding="utf-8")
    to_delete_file = tmp_path / "obsolete.py"
    to_delete_file.write_text("remove_me = True\n", encoding="utf-8")

    tracker = SessionActivityTracker()

    # 1. 新建檔案（後續再局部修改仍應維持為「新增」）
    new_file = tmp_path / "created.py"
    existed_new = tracker.inspect_file_before_tool(new_file)
    new_file.write_text("a = 1\n", encoding="utf-8")
    tracker.record_tool_result(
        "write_to_file",
        {"path": str(new_file)},
        f"[SUCCESS] 成功寫入檔案 {new_file}",
        existed_before=existed_new,
    )
    tracker.record_tool_result(
        "replace_file_content",
        {"path": str(new_file)},
        f"[SUCCESS] 成功替換檔案 {new_file} 的局部內容",
        existed_before=True,
    )

    # 2. 修改既有檔案
    existed_mod = tracker.inspect_file_before_tool(existing_file)
    existing_file.write_text("old = 2\n", encoding="utf-8")
    tracker.record_tool_result(
        "replace_file_content",
        {"path": str(existing_file)},
        f"[SUCCESS] 成功替換檔案 {existing_file} 的局部內容",
        existed_before=existed_mod,
    )

    # 3. 使用者拒絕寫入的檔案不得列入
    rejected_file = tmp_path / "rejected.py"
    tracker.record_tool_result(
        "write_to_file",
        {"path": str(rejected_file)},
        "[使用者拒絕執行此檔案寫入操作]",
        existed_before=False,
    )

    # 4. 透過工作區快照捕捉刪除檔案
    snap_before = tracker.take_workspace_snapshot()
    to_delete_file.unlink()
    tracker.apply_workspace_diff(snap_before)

    # 5. 記錄網路查詢（含極長完整網址、404 失敗、以及方案 A 重複查詢更新狀態與次數）
    long_url = (
        "https://docs.python.org/3.14/whatsnew/3.14.html"
        "?section=free-threaded-cpython&detail=very-long-query-parameter-that-must-not-be-truncated"
    )
    fail_url = "https://example.com/missing/documentation/page/404"
    retry_url = "https://api.example.org/v1/status?env=prod"

    tracker.record_tool_result(
        "read_url_content",
        {"url": long_url},
        "<external_content>\nPython 3.14 notes\n</external_content>",
    )
    tracker.record_tool_result(
        "read_url_content",
        {"url": fail_url},
        "[ERROR] 網路操作失敗: HTTP 404",
    )
    # retry_url 第一次失敗、第二次成功 -> 方案 A 應保留單筆、狀態更新為 [成功] 且顯示 (2 次)
    tracker.record_tool_result("read_url_content", {"url": retry_url}, "[ERROR] 網路操作失敗: timeout")
    tracker.record_tool_result(
        "read_url_content",
        {"url": retry_url},
        "<external_content>\nOK\n</external_content>",
    )

    output = StringIO()
    # 故意設定較窄的 console width=60，驗證完整網址仍不會被截斷
    renderer = CliRenderer(Console(file=output, force_terminal=False, width=60))
    state = CliState("openai", "model")
    agent = SimpleNamespace(history=[], activity=tracker, workspace_dirs=[])
    handler = CommandHandler(agent, state, Mock(), renderer, [])

    asyncio.run(handler.dispatch("/changes"))
    rendered = output.getvalue()

    file_sec_idx = rendered.index("📁 本次會話檔案異動清單")
    url_sec_idx = rendered.index("🌐 本次會話上網查詢網址清單")
    assert file_sec_idx < url_sec_idx

    file_section = rendered[file_sec_idx:url_sec_idx]
    url_section = rendered[url_sec_idx:]

    # 檔案區塊驗證：區分新增、修改、刪除，且不包含拒絕項目與網址
    assert "[新增] (1)" in file_section
    assert "+ created.py" in file_section
    assert "[修改] (1)" in file_section
    assert "~ existing.py" in file_section
    assert "[刪除] (1)" in file_section
    assert "- obsolete.py" in file_section
    assert "rejected.py" not in rendered
    assert "https://" not in file_section

    # 網址區塊驗證：完整網址不截斷、附帶成功／失敗狀態與重複次數
    assert f"1. [成功] {long_url}" in url_section
    assert f"2. [失敗] {fail_url}" in url_section
    assert f"3. [成功] {retry_url} (2 次)" in url_section
    assert "created.py" not in url_section


def test_activity_command_lifecycle_clear_new_and_session_load(tmp_path, monkeypatch):
    """測試 AC-5：/clear、/new 清空活動紀錄，以及 /session load 從歷史對話重建紀錄。"""
    import json

    from pocket_agent.core import sessions
    from pocket_agent.core.agent import Agent
    from pocket_agent.frontend.cli.commands import CommandHandler

    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    client = Mock()
    mcp = Mock()
    mcp.openai_tools.return_value = []
    agent = Agent(client=client, mcp=mcp, model="test-model")

    agent.activity.record_file_change(tmp_path / "temp.py", "added", existed_before=False)
    agent.activity.record_url("https://example.com/a", success=True)
    assert len(agent.activity.get_url_activities()) == 1

    output = StringIO()
    renderer = CliRenderer(Console(file=output, force_terminal=False, width=100))
    state = CliState("openai", "model")
    handler = CommandHandler(agent, state, Mock(), renderer, [])

    # 1. /clear 應清空 activity
    asyncio.run(handler.dispatch("/clear"))
    assert sum(len(v) for v in agent.activity.get_file_changes().values()) == 0
    assert len(agent.activity.get_url_activities()) == 0

    # 2. 儲存一份含工具呼叫的歷史對話，再透過 /session load 載入並重建 activity
    saved_id = "20261109-120000-abcdef"
    saved_history = [
        {"role": "user", "content": "請查資料並寫檔"},
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "read_url_content",
            "arguments": json.dumps({"url": "https://python.org/doc"}),
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "<external_content>\nDoc\n</external_content>",
        },
        {
            "type": "function_call",
            "call_id": "call_2",
            "name": "write_to_file",
            "arguments": json.dumps({"path": "notes.md", "content": "hello", "overwrite": False}),
        },
        {
            "type": "function_call_output",
            "call_id": "call_2",
            "output": "[SUCCESS] 成功寫入檔案 notes.md",
        },
    ]
    sessions.save_session(saved_id, saved_history, title="測試載入重建")

    asyncio.run(handler.dispatch(f"/session load {saved_id}"))
    changes = agent.activity.get_file_changes(sync_disk=False)
    urls = agent.activity.get_url_activities()
    assert "notes.md" in changes["added"]
    assert len(urls) == 1
    assert urls[0].url == "https://python.org/doc"
    assert urls[0].status == "success"


def test_mcp_streamable_http_and_oauth_keyring_storage(tmp_path, monkeypatch):
    """測試 MCPManager 支援 Streamable HTTP 傳輸協定、自訂 Headers、OAuth Provider 及 Keyring 儲存。"""
    from contextlib import asynccontextmanager

    from pocket_agent.extensions.mcp import KeyringTokenStorage, MCPManager, OAuthClientInformationFull, OAuthToken

    cfg_file = tmp_path / "mcp_config.yaml"
    cfg_file.write_text(
        "servers:\n"
        "  agensi:\n"
        "    transport: Streamable HTTP\n"
        "    url: https://mcp.agensi.io/mcp/auth\n"
        "  custom_http:\n"
        "    transport: streamable-http\n"
        "    url: https://example.com/mcp\n"
        "    headers:\n"
        "      Authorization: 'Bearer ${MY_TOKEN}'\n"
        "    env:\n"
        "      MY_TOKEN: 'secret-token-123'\n",
        encoding="utf-8",
    )

    created_clients: list[dict] = []
    entered_urls: list[str] = []

    class DummyHttpClient:
        def __init__(self, headers=None, auth=None):
            self.headers = headers
            self.auth = auth
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self.closed = True

    def fake_create_http_client(headers=None, timeout=None, auth=None):
        client = DummyHttpClient(headers=headers, auth=auth)
        created_clients.append({"headers": headers, "auth": auth, "client": client})
        return client

    @asynccontextmanager
    async def fake_streamable_http_client(url, *, http_client=None, **kwargs):
        entered_urls.append(url)
        idx = len(entered_urls)
        yield (f"read_stream_{idx}", f"write_stream_{idx}")

    class DummySession:
        def __init__(self, read, write):
            self.read = read
            self.write = write

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def initialize(self):
            return None

        async def list_tools(self):
            idx = self.read.removeprefix("read_stream_")
            tool = SimpleNamespace(
                name=f"tool_{idx}",
                description="test tool",
                inputSchema={"type": "object", "properties": {}},
            )
            return SimpleNamespace(tools=[tool])

    with (
        patch("pocket_agent.extensions.mcp.create_mcp_http_client", side_effect=fake_create_http_client),
        patch("pocket_agent.extensions.mcp.streamable_http_client", side_effect=fake_streamable_http_client),
        patch("pocket_agent.extensions.mcp.ClientSession", side_effect=DummySession),
    ):
        mgr = MCPManager(config_path=cfg_file)
        res = asyncio.run(mgr.start())
        assert res.configured_servers == 2
        assert res.ready_servers == 2
        assert res.failed_servers == 0
        assert res.tool_count == 2
        assert entered_urls == ["https://mcp.agensi.io/mcp/auth", "https://example.com/mcp"]
        # agensi 未提供靜態 Authorization header，應自動掛載 OAuthClientProvider
        assert created_clients[0]["headers"] is None
        assert created_clients[0]["auth"] is not None
        # custom_http 已提供 Authorization header，應解析環境變數並略過 OAuth
        assert created_clients[1]["headers"] == {"Authorization": "Bearer secret-token-123"}
        assert created_clients[1]["auth"] is None

        asyncio.run(mgr.stop())
        assert all(item["client"].closed for item in created_clients)

    # 驗證 KeyringTokenStorage 讀寫 OAuthToken 與 OAuthClientInformationFull
    store: dict[str, dict] = {}
    with (
        patch("pocket_agent.system.auth._save_token", side_effect=lambda k, v: store.__setitem__(k, dict(v))),
        patch("pocket_agent.system.auth._load_token", side_effect=lambda k: store.get(k)),
    ):
        storage = KeyringTokenStorage("agensi")
        tok = OAuthToken(access_token="acc-1", token_type="Bearer", expires_in=3600, refresh_token="ref-1")
        asyncio.run(storage.set_tokens(tok))
        loaded_tok = asyncio.run(storage.get_tokens())
        assert loaded_tok is not None
        assert loaded_tok.access_token == "acc-1"
        assert loaded_tok.refresh_token == "ref-1"

        info = OAuthClientInformationFull(client_id="cid-123", client_secret="csec-456")
        asyncio.run(storage.set_client_info(info))
        loaded_info = asyncio.run(storage.get_client_info())
        assert loaded_info is not None
        assert loaded_info.client_id == "cid-123"
        assert loaded_info.client_secret == "csec-456"


def test_builtin_search_skills_tool():
    """驗證內建 search_skills 工具之註冊、判定與格式化回傳。"""
    from pocket_agent.extensions.skills import SEARCH_SKILLS_TOOL, call_skill_tool, is_skill_tool

    assert is_skill_tool("search_skills") is True
    assert is_skill_tool("use_skill") is True
    assert is_skill_tool("other_tool") is False
    assert SEARCH_SKILLS_TOOL["_is_safe_read"] is True

    # 查無結果情境
    with patch("pocket_agent.extensions.skills.search_skills", return_value=[]):
        with patch("pocket_agent.extensions.skills.list_skills", return_value=[{"name": "weekly-report"}]):
            res_empty = call_skill_tool("search_skills", {"query": "nonexistent"})
            assert "找不到與「nonexistent」相關的技能" in res_empty
            assert "weekly-report" in res_empty

    # 搜尋成功情境
    fake_hits = [{"name": "pbv", "description": "plan build verify workflow"}]
    with patch("pocket_agent.extensions.skills.search_skills", return_value=fake_hits):
        res_hit = call_skill_tool("search_skills", {"query": "plan", "top_k": 3})
        assert "pbv" in res_hit
        assert "plan build verify workflow" in res_hit
        assert "use_skill" in res_hit


def test_mcp_claude_code_namespacing_and_dispatch(tmp_path):
    """驗證 MCPManager 對齊 Claude Code 雙底線命名空間（mcp__<server>__<tool>）與雙向轉發。"""
    from pocket_agent.extensions.mcp import MCPManager

    fake_tool = SimpleNamespace(
        name="search_skills",
        description="Search Agensi remote skills registry",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}},
    )
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[fake_tool])),
        call_tool=AsyncMock(return_value=MagicMock(content=[MagicMock(text='{"skills": ["remote-skill"]} blend')])),
    )

    manager = MCPManager(config_path=tmp_path / "mcp_config.yaml")
    asyncio.run(
        manager._register_tools(
            "agensi",
            fake_session,
            inject={},
            safe_read_tools=["search_skills"],
        )
    )

    # 1. 驗證對外工具 schema 冠上 mcp__agensi__ 前綴且 safe_read 正確判定
    tools = manager.openai_tools()
    assert len(tools) == 1
    assert tools[0]["name"] == "mcp__agensi__search_skills"
    assert tools[0]["_is_safe_read"] is True

    # 2. 驗證透過完整前綴呼叫時，轉發給 session 執行的是原始名稱 "search_skills"
    out1 = asyncio.run(manager.call("mcp__agensi__search_skills", {"query": "python"}))
    assert "remote-skill" in out1
    fake_session.call_tool.assert_awaited_with("search_skills", {"query": "python"})

    # 3. 驗證向下相容：透過原始名稱呼叫亦能正確轉發
    out2 = asyncio.run(manager.call("search_skills", {"query": "asyncio"}))
    assert "remote-skill" in out2
    fake_session.call_tool.assert_awaited_with("search_skills", {"query": "asyncio"})


def test_run_operation_drain_timeout_and_force_abort():
    """驗證 run_operation 在背景任務阻塞時能在收尾逾時或二次中斷下安全結束。"""
    from pocket_agent.frontend.cli.interrupts import OperationInterrupted, run_operation

    async def stuck_operation():
        await asyncio.sleep(10.0)

    stop_called = False

    def on_stop():
        nonlocal stop_called
        stop_called = True

    async def _test():
        task = asyncio.create_task(run_operation(stuck_operation(), on_stop))
        await asyncio.sleep(0.05)
        # 模擬第一次 Ctrl+C 觸發中斷
        import signal

        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)
        await asyncio.sleep(0.05)
        # 模擬第二次 Ctrl+C 觸發強制中止
        handler(signal.SIGINT, None)

        with pytest.raises(OperationInterrupted):
            await task

    asyncio.run(_test())
    assert stop_called is True


def test_setup_win_sigint_workaround_retains_strong_ref(monkeypatch):
    """驗證 Windows 下 setup_win_sigint_workaround 能將 Task 存入強引用集合避免 GC。"""
    import sys

    from pocket_agent.system import compat

    monkeypatch.setattr(sys, "platform", "win32")

    async def _test():
        task = compat.setup_win_sigint_workaround()
        assert task is not None
        assert task in compat._GLOBAL_BACKGROUND_TASKS
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert task not in compat._GLOBAL_BACKGROUND_TASKS

    asyncio.run(_test())


def test_agent_sleep_with_cancel_quick_response():
    """驗證 Agent._sleep_with_cancel 在 cancel_requested 為 True 時立即返回，且支援 Task 取消。"""
    from types import SimpleNamespace

    from pocket_agent.core.agent import Agent

    agent_inst = SimpleNamespace(cancel_requested=True)
    sleep_func = Agent._sleep_with_cancel.__get__(agent_inst)

    async def _test():
        # 當已要求取消時，直接返回不 sleep
        await sleep_func(10.0)

        # 支援 asyncio.CancelledError 取消
        agent_normal = SimpleNamespace(cancel_requested=False)
        sleep_normal = Agent._sleep_with_cancel.__get__(agent_normal)
        task = asyncio.create_task(sleep_normal(10.0))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_test())


def test_confirmation_bridge_recognizes_overwrite_prefix():
    """ConfirmationBridge._is_fs_edit 應辨識新的覆寫既有檔案確認前綴。"""
    from pocket_agent.frontend.cli.confirmation import ConfirmationBridge

    assert ConfirmationBridge._is_fs_edit("覆寫既有檔案：docs/architecture/architecture-generated.md") is True
    assert ConfirmationBridge._is_fs_edit("建立新檔：docs/new.md") is True
    assert ConfirmationBridge._is_fs_edit("修改檔案：legacy.md") is True
    assert ConfirmationBridge._is_fs_edit("rm -rf /") is False


def test_activity_rebuild_from_history_distinguishes_create_and_overwrite(tmp_path, monkeypatch):
    """rebuild_from_history 應依成功覆寫／建立輸出優先判定 added／modified，並相容舊紀錄。"""
    import json

    from pocket_agent.core.activity import SessionActivityTracker

    monkeypatch.chdir(tmp_path)
    tracker = SessionActivityTracker()
    history = [
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "write_to_file",
            "arguments": json.dumps({"path": "created_new.md", "content": "a"}),
        },
        {
            "type": "function_call_output",
            "call_id": "c1",
            "output": "[SUCCESS] 成功建立檔案 created_new.md",
        },
        {
            "type": "function_call",
            "call_id": "c2",
            "name": "write_to_file",
            "arguments": json.dumps({"path": "updated_existing.md", "content": "b"}),
        },
        {
            "type": "function_call_output",
            "call_id": "c2",
            "output": "[SUCCESS] 成功覆寫檔案 updated_existing.md",
        },
        {
            "type": "function_call",
            "call_id": "c3",
            "name": "write_to_file",
            "arguments": json.dumps({"path": "legacy_mod.md", "content": "c", "overwrite": True}),
        },
        {
            "type": "function_call_output",
            "call_id": "c3",
            "output": "[SUCCESS] 成功寫入檔案 legacy_mod.md",
        },
        {
            "type": "function_call",
            "call_id": "c4",
            "name": "write_to_file",
            "arguments": json.dumps({"path": "legacy_add.md", "content": "d", "overwrite": False}),
        },
        {
            "type": "function_call_output",
            "call_id": "c4",
            "output": "[SUCCESS] 成功寫入檔案 legacy_add.md",
        },
    ]

    tracker.rebuild_from_history(history)
    changes = tracker.get_file_changes(sync_disk=False)
    assert "created_new.md" in changes["added"]
    assert "legacy_add.md" in changes["added"]
    assert "updated_existing.md" in changes["modified"]
    assert "legacy_mod.md" in changes["modified"]


def test_confirmation_bridge_panel_style_differs_between_file_edit_and_shell():
    """檔案編輯確認面板應顯示溫和標題與黃色邊框，Shell 指令則維持紅色安全警告面板。"""
    from pocket_agent.frontend.cli.confirmation import ConfirmationBridge
    from pocket_agent.system.i18n import set_locale

    for locale, fs_title, fs_body, shell_title in (
        ("zh_TW", "【檔案編輯確認】", "預計變更：", "【安全警告】"),
        ("en_US", "【File Edit Confirmation】", "Planned file change:", "【Security Warning】"),
    ):
        set_locale(locale)
        rendered_panels = []
        fake_console = SimpleNamespace(print=lambda obj: rendered_panels.append(obj))
        fake_renderer = SimpleNamespace(
            _ensure_newline=lambda: None,
            _active_status=None,
            console=fake_console,
        )
        bridge = object.__new__(ConfirmationBridge)
        bridge.renderer = fake_renderer

        bridge._render_confirm_panel("建立新檔：docs/demo.md", is_fs_edit=True)
        bridge._render_confirm_panel("pytest tests/", is_fs_edit=False)

        assert len(rendered_panels) == 2
        fs_panel, shell_panel = rendered_panels
        assert fs_title in fs_panel.title
        assert shell_title not in fs_panel.title
        assert fs_panel.border_style == "bold yellow"
        assert fs_body in fs_panel.renderable.plain
        assert shell_title in shell_panel.title
        assert shell_panel.border_style == "bold red"


def test_accept_edits_syncs_active_subagents_via_agent_and_confirmation_bridge():
    """CR-008：確認面板啟用與 Agent.set_accept_edits 皆須同步所有執行中子代理。"""
    from pocket_agent.core.agent import Agent
    from pocket_agent.frontend.cli.confirmation import ConfirmationBridge

    parent = Agent(client=Mock(), mcp=Mock(openai_tools=lambda: []), model="m")
    sub = SimpleNamespace(accept_edits=False)
    parent.active_subagents.append(sub)

    state = CliState("openai", "m")
    bridge = object.__new__(ConfirmationBridge)
    bridge.state = state
    bridge.agent = parent
    bridge.renderer = SimpleNamespace(message=Mock())

    bridge._enable_accept_edits()
    assert state.accept_edits is True
    assert parent.accept_edits is True
    assert sub.accept_edits is True

    parent.set_accept_edits(False)
    assert parent.accept_edits is False
    assert sub.accept_edits is False


def test_confirmation_bridge_structured_policy_decoupled_from_locale():
    """結構化 ConfirmationPolicy 不應受顯示語系文字變更影響（en_US 仍強制阻擋 PR/netdiag 自動放行）。"""
    from pocket_agent.frontend.cli.confirmation import (
        ConfirmationBridge,
        ConfirmationPolicy,
        ConfirmationRequest,
    )
    from pocket_agent.system.i18n import set_locale

    set_locale("en_US")
    state = CliState("openai", "m")
    state.accept_edits = True
    renderer = SimpleNamespace(message=Mock(), _ensure_newline=lambda: None)
    bridge = object.__new__(ConfirmationBridge)
    bridge.state = state
    bridge.renderer = renderer

    nd_req = bridge._build_request(("mcp__netdiag__netdiag_diagnose", {"target": "https://example.com/"}))
    pr_req = bridge._build_request(
        ("mcp__github__github_create_pr", {"owner": "o", "repo": "r", "head": "h", "title": "t"})
    )
    assert nd_req.policy.allow_auto_approve is False
    assert nd_req.policy.allow_allowlist is False
    assert bridge._is_auto_allowed(nd_req) is False
    assert pr_req.policy.allow_auto_approve is False
    assert pr_req.policy.allow_allowlist is False
    assert bridge._is_auto_allowed(pr_req) is False

    with patch("pocket_agent.frontend.cli.confirmation.add_command_to_allowlist") as mock_allow:
        assert bridge._apply_fixed_choice("a", nd_req) is True
        assert bridge._apply_fixed_choice("A", nd_req) is True
        assert bridge._apply_fixed_choice("a", pr_req) is True
    assert not state.session_approved_commands
    assert mock_allow.call_count == 0

    custom_req = bridge._build_request(
        (
            ConfirmationRequest(
                display_text="arbitrary command text",
                policy=ConfirmationPolicy(is_fs_edit=True, allow_auto_approve=False),
            ),
        )
    )
    assert custom_req.policy.is_fs_edit is True
    assert bridge._is_auto_allowed(custom_req) is False


def test_cli_main_conversation_option_and_resume_conflict():
    """Click 入口應支援 -c / --conversation，並與 --resume 互斥。"""
    from click.testing import CliRunner

    from pocket_agent.main import main as cli_main

    runner = CliRunner()
    with patch("pocket_agent.frontend.CliFrontend") as mock_frontend_cls:
        res_short = runner.invoke(cli_main, ["-c", "20261201-100000-a1b2c3"])
        assert res_short.exit_code == 0
        mock_frontend_cls.return_value.run.assert_called_once_with(
            "You are a helpful assistant.",
            resume=False,
            session_id="20261201-100000-a1b2c3",
        )

    with patch("pocket_agent.frontend.CliFrontend") as mock_frontend_cls:
        res_long = runner.invoke(cli_main, ["--conversation", "20261201-100000-d4e5f6"])
        assert res_long.exit_code == 0
        mock_frontend_cls.return_value.run.assert_called_once_with(
            "You are a helpful assistant.",
            resume=False,
            session_id="20261201-100000-d4e5f6",
        )

    res_conflict = runner.invoke(cli_main, ["--resume", "-c", "20261201-100000-a1b2c3"])
    assert res_conflict.exit_code != 0
    assert "--resume" in res_conflict.output


def test_frontend_session_id_restores_and_replays_history(tmp_path, monkeypatch):
    """使用 -c <session_id> 啟動時應載入指定對話並呼叫 render_history 回放。"""
    from pocket_agent.core import sessions

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    sessions._reset_hmac_key_cache()

    sid = "20261201-101010-abc123"
    saved_history = [
        {"role": "user", "content": "前次提問"},
        {"role": "assistant", "content": "前次回覆"},
    ]
    sessions.save_session(sid, saved_history, title="指定恢復測試")

    client = SimpleNamespace(close=AsyncMock())
    mcp = SimpleNamespace(
        start=AsyncMock(return_value=MCPStartupResult(0, 0, 0, 0)),
        stop=AsyncMock(),
        list_tools=Mock(return_value=[]),
    )
    agent = SimpleNamespace(client=client, on_stream=None, history=[])
    renderer = Mock()

    with _patch_run_cli_stack(
        tmp_path,
        client=client,
        mcp=mcp,
        agent=agent,
        renderer=renderer,
        conversation_patch=patch(
            "pocket_agent.frontend.cli.main.conversation", new_callable=AsyncMock, return_value=False
        ),
    ):
        exit_code = asyncio.run(CliFrontend()._run_cli("system", session_id=sid))

    assert exit_code == 0
    assert agent.history == saved_history
    assert agent.session_id == sid
    renderer.render_history.assert_called_once_with(saved_history)
    assert any("指定恢復測試" in call.args[0] for call in renderer.message.call_args_list)


@pytest.mark.parametrize(
    ("bad_id", "expected_snippet"),
    [
        ("../evil", "無效的 Session ID 格式"),
        ("20261201-000000-missing", "找不到指定對話"),
    ],
)
def test_frontend_session_id_fail_fast_before_mcp(bad_id, expected_snippet, tmp_path, monkeypatch):
    """-c 指定無效或不存在的 session_id 時應在 MCP 啟動前失敗並回傳 1。"""
    from pocket_agent.core import sessions

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)

    client = SimpleNamespace(close=AsyncMock())
    mcp = SimpleNamespace(
        start=AsyncMock(return_value=MCPStartupResult(0, 0, 0, 0)),
        stop=AsyncMock(),
        list_tools=Mock(return_value=[]),
    )
    renderer = Mock()

    with _patch_run_cli_stack(
        tmp_path,
        client=client,
        mcp=mcp,
        renderer=renderer,
    ):
        exit_code = asyncio.run(CliFrontend()._run_cli("system", session_id=bad_id))

    assert exit_code == 1
    mcp.start.assert_not_awaited()
    client.close.assert_awaited_once()
    assert any(expected_snippet in call.args[0] for call in renderer.message.call_args_list)


@pytest.mark.parametrize(
    ("scenario", "expect_hint"),
    [
        ("saved", True),
        ("empty", False),
        ("sensitive", False),
        ("save_failed", False),
        ("logout", False),
        ("update_restart", False),
    ],
)
def test_frontend_exit_resume_hint_conditions(scenario, expect_hint, tmp_path, monkeypatch):
    """僅在正常離開且實際存檔成功（非敏感、非登出、非更新重啟）時顯示恢復指令。"""
    from pocket_agent.core import sessions

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    sessions._reset_hmac_key_cache()

    client = SimpleNamespace(close=AsyncMock())
    mcp = SimpleNamespace(
        start=AsyncMock(return_value=MCPStartupResult(0, 0, 0, 0)),
        stop=AsyncMock(),
        list_tools=Mock(return_value=[]),
    )
    history = [] if scenario == "empty" else [{"role": "user", "content": "hi"}]
    agent = SimpleNamespace(
        client=client,
        on_stream=None,
        history=history,
        is_sensitive_session=(scenario == "sensitive"),
    )
    renderer = Mock()

    async def fake_conversation(_agent, state, _reader, _renderer, _tools):
        if scenario == "logout":
            state.logged_out = True
        if scenario == "update_restart":
            state.pending_update_restart = True
        from pocket_agent.frontend.cli.main import _autosave_session

        return _autosave_session(_agent, state, _renderer)

    save_ctx = (
        patch("pocket_agent.core.sessions.save_session", side_effect=OSError("disk full"))
        if scenario == "save_failed"
        else patch("pocket_agent.core.sessions.save_session", wraps=sessions.save_session)
    )

    with _patch_run_cli_stack(
        tmp_path,
        client=client,
        mcp=mcp,
        agent=agent,
        renderer=renderer,
        conversation_patch=patch("pocket_agent.frontend.cli.main.conversation", side_effect=fake_conversation),
        extra_patches=[save_ctx],
    ):
        exit_code = asyncio.run(CliFrontend()._run_cli("system"))

    assert exit_code == 0
    if expect_hint:
        renderer.exit_resume_hint.assert_called_once()
        assert " -c " in renderer.exit_resume_hint.call_args.args[0]
    else:
        renderer.exit_resume_hint.assert_not_called()


@pytest.mark.parametrize(
    ("argv", "is_frozen", "is_portable", "which_pocket", "executable", "expected_prefix"),
    [
        (["pocket.cmd"], False, False, None, None, "pocket -c "),
        (["-m"], True, False, None, "C:/Program Files/PocketAgent/PocketAgent-cli.exe", "PocketAgent-cli.exe -c "),
        (["-m"], False, True, None, "python", "pocket.bat -c "),
        (["-m"], False, False, None, "python", "python -m pocket_agent -c "),
        (["-m"], False, False, "/usr/local/bin/pocket", "python", "pocket -c "),
    ],
)
def test_resolve_resume_command_modes(
    monkeypatch, argv, is_frozen, is_portable, which_pocket, executable, expected_prefix
):
    """resolve_resume_command 應依執行模式回傳最精簡的恢復指令。"""
    import sys

    from pocket_agent.frontend.cli.main import resolve_resume_command

    sid = "20261201-112233-aabbcc"
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr("pocket_agent.system.paths.is_frozen", lambda: is_frozen)
    monkeypatch.setattr("pocket_agent.system.paths.is_portable", lambda: is_portable)
    monkeypatch.setattr("shutil.which", lambda name: which_pocket if name == "pocket" else None)
    if executable is not None:
        monkeypatch.setattr(sys, "executable", executable)
    assert resolve_resume_command(sid) == f"{expected_prefix}{sid}"


@pytest.mark.parametrize(
    ("max_retries", "passwords", "always_locked", "expected_exit", "expect_init"),
    [
        (1, ["good"], False, 0, True),
        (3, ["bad1", "bad2", "good"], False, 0, True),
        (2, ["bad1", "bad2"], False, 1, False),
        (2, ["good", "good", "good"], True, 1, False),
    ],
)
def test_cli_unlock_last_attempt_succeeds_and_failure_exits_nonzero(
    tmp_path,
    monkeypatch,
    max_retries: int,
    passwords: list[str],
    always_locked: bool,
    expected_exit: int,
    expect_init: bool,
):
    """最後一次解鎖成功須正常進入初始化；解鎖失敗達上限須以非零退出且嚴守重試次數。"""
    from rich.prompt import Prompt

    from pocket_agent.system import config as config_mod
    from pocket_agent.system.config import AuthException

    monkeypatch.chdir(tmp_path)
    unlocked = False
    prompt_iter = iter(passwords)
    prompt_calls = 0

    def fake_get_client():
        if always_locked or not unlocked:
            raise AuthException("locked")
        return SimpleNamespace(close=AsyncMock())

    def fake_unlock(pw: str) -> bool:
        nonlocal unlocked
        if pw == "good":
            unlocked = True
            return True
        return False

    def fake_ask(*_args, **_kwargs) -> str:
        nonlocal prompt_calls
        prompt_calls += 1
        return next(prompt_iter)

    mcp = SimpleNamespace(
        start=AsyncMock(return_value=MCPStartupResult(0, 0, 0, 0)),
        stop=AsyncMock(),
        list_tools=Mock(return_value=[]),
    )
    agent = SimpleNamespace(client=SimpleNamespace(close=AsyncMock()), on_stream=None, history=[])
    renderer = Mock()
    monkeypatch.setattr(
        config_mod.config,
        "get",
        lambda key, default=None: max_retries if key == "cli.max_retries" else default,
    )
    monkeypatch.setattr(config_mod.config, "unlock", fake_unlock)
    monkeypatch.setattr(Prompt, "ask", fake_ask)

    with (
        patch("pocket_agent.system.paths.user_dir", return_value=tmp_path),
        patch("pocket_agent.system.auth.get_provider_client", side_effect=fake_get_client),
        patch("pocket_agent.system.auth.get_model", return_value="model"),
        patch("pocket_agent.system.auth.load_config", return_value={"active_provider": "openai"}),
        patch("pocket_agent.system.auth.fetch_available_models", return_value=["model"]),
        patch("pocket_agent.extensions.mcp.MCPManager", return_value=mcp),
        patch("pocket_agent.core.agent.Agent", return_value=agent) as agent_cls,
        patch("pocket_agent.frontend.cli.render.CliRenderer", return_value=renderer),
        patch("pocket_agent.frontend.cli.main.conversation", new_callable=AsyncMock),
    ):
        exit_code = asyncio.run(CliFrontend()._run_cli("system"))

    assert exit_code == expected_exit
    assert prompt_calls <= max_retries
    if expect_init:
        agent_cls.assert_called_once()
        mcp.start.assert_awaited_once()
    else:
        agent_cls.assert_not_called()
        mcp.start.assert_not_awaited()
