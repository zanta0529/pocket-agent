import asyncio
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from rich.console import Console

from pocket_agent.core.agent import Agent
from pocket_agent.frontend.cli.commands import CommandHandler, switch_model
from pocket_agent.frontend.cli.render import CliRenderer
from pocket_agent.frontend.cli.state import CliState


def test_model_switch_commits_state_and_closes_old_client():
    old, new = SimpleNamespace(close=AsyncMock()), SimpleNamespace(close=AsyncMock())
    agent = SimpleNamespace(client=old, model="old", history=["preserve"])
    state = CliState("openai", "old", ["pending"])
    with patch("pocket_agent.system.auth.get_provider_client", return_value=new):
        asyncio.run(switch_model(agent, state, "ollama", "new", Mock()))
    assert agent.client is new
    assert (state.provider, state.model, agent.model) == ("ollama", "new", "new")
    assert state.pending_files == ["pending"]
    assert agent.history == ["preserve"]
    old.close.assert_awaited_once()


def test_failed_switch_preserves_state():
    old = SimpleNamespace(close=AsyncMock())
    agent = SimpleNamespace(client=old, model="old")
    state = CliState("openai", "old")
    with patch("pocket_agent.system.auth.get_provider_client", side_effect=RuntimeError("offline")):
        with pytest.raises(RuntimeError):
            asyncio.run(switch_model(agent, state, "ollama", "new", Mock()))
    assert agent.client is old
    assert (state.provider, state.model) == ("openai", "old")
    old.close.assert_not_awaited()


@pytest.mark.parametrize("raw", ["/modelxxx", "/quit extra", "/image", "/attachments remove 0", "/thought extra"])
def test_invalid_commands_preserve_attachments(raw):
    state = CliState("openai", "model", ["pending"])
    agent = Mock()
    agent.workspace_dirs = []
    handler = CommandHandler(agent, state, Mock(), Mock(), [])
    with patch("pocket_agent.system.commands.get_command", return_value=None):
        with pytest.raises(ValueError):
            asyncio.run(handler.dispatch(raw))
    assert state.pending_files == ["pending"]


@pytest.mark.parametrize("name", ["code-search", "cs"])
def test_code_search_dispatch(name: str) -> None:
    handler = CommandHandler(Mock(), CliState("openai", "model"), Mock(), Mock(), [])
    with patch("pocket_agent.frontend.cli.commands.CodeSearchCommand.execute", new_callable=AsyncMock) as execute:
        result = asyncio.run(handler.dispatch(f"/{name} example query"))

    execute.assert_awaited_once_with(handler.context, "example query")
    assert result is execute.return_value


def test_clear_and_add_dir_do_not_consume_attachments():
    agent, renderer = Mock(), Mock()
    agent.workspace_dirs = []
    agent.check_new_workspace_dir.return_value = ("in_default", "加入成功，但不會讀取目錄", "dir")
    state = CliState("openai", "model", ["pending"])
    handler = CommandHandler(agent, state, Mock(), renderer, [])
    asyncio.run(handler.dispatch("/clear"))
    asyncio.run(handler.dispatch("/add-dir any-directory"))
    agent.clear_history.assert_called_once()
    assert state.pending_files == ["pending"]
    assert "不會讀取目錄" in renderer.message.call_args.args[0]


def test_model_selection_unavailable_allows_manual_entry():
    state = CliState("openai", "old")
    from pocket_agent.system.i18n import t
    from pocket_agent.system.providers import PROVIDER_STRATEGIES

    ollama_display = PROVIDER_STRATEGIES["ollama"].display_name
    reader = SimpleNamespace(choose=AsyncMock(side_effect=[ollama_display, "manual"]))
    handler = CommandHandler(Mock(), state, reader, Mock(), [])
    with (
        patch("pocket_agent.system.auth.fetch_available_models", return_value=[]),
        patch("pocket_agent.frontend.cli.commands.system.switch_model", new_callable=AsyncMock) as switch,
    ):
        asyncio.run(handler.dispatch("/model"))
        switch.assert_awaited_once()
        assert switch.call_args.args[2:4] == ("ollama", "manual")
    assert reader.choose.call_args.args[1][0] in (
        t("system_cmd.model_auto_route_option"),
        reader.choose.call_args.args[1][0],
    )
    assert len(reader.choose.call_args.args[1]) == 1
    assert "Auto-Route" in reader.choose.call_args.args[1][0]


def test_model_selection_cancel_keeps_state():
    state = CliState("openai", "old")
    reader = SimpleNamespace(choose=AsyncMock(return_value=None))
    handler = CommandHandler(Mock(), state, reader, Mock(), [])
    with patch("pocket_agent.system.auth.get_provider_client") as create:
        asyncio.run(handler.dispatch("/model"))
        create.assert_not_called()
    assert state.model == "old"


def test_old_client_cleanup_failure_does_not_rollback():
    old = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("close")))
    new = SimpleNamespace(close=AsyncMock())
    agent = SimpleNamespace(client=old, model="old")
    state = CliState("openai", "old")
    with patch("pocket_agent.system.auth.get_provider_client", return_value=new):
        asyncio.run(switch_model(agent, state, "ollama", "new", Mock()))
    assert agent.client is new and state.model == "new"


def test_custom_expansion_failure_retains_queue():
    state = CliState("openai", "model", ["pending"])
    handler = CommandHandler(Mock(), state, Mock(), Mock(), [])
    with (
        patch("pocket_agent.system.commands.get_command", return_value={"name": "custom"}),
        patch("pocket_agent.system.commands.expand_command", return_value=None),
    ):
        with pytest.raises(ValueError):
            asyncio.run(handler.dispatch("/custom"))
    assert state.pending_files == ["pending"]


# ── F5: /session 指令 ─────────────────────────────────


def _make_handler(agent=None, state=None, renderer=None):
    agent = agent or Mock()
    state = state or CliState("openai", "model")
    renderer = renderer or Mock()
    return CommandHandler(agent, state, Mock(), renderer, [])


def test_session_list_empty():
    """空白時顯示「尚無歷史對話」。"""
    renderer = Mock()
    handler = _make_handler(renderer=renderer)
    with patch("pocket_agent.core.sessions.list_sessions", return_value=[]):
        asyncio.run(handler.dispatch("/session list"))
    renderer.message.assert_called_once()
    assert "尚無歷史對話" in renderer.message.call_args.args[0]


def test_session_list_shows_recent():
    """list_sessions 回傳 2 筆時，應印出 2 行摘要。"""
    import time

    renderer = Mock()
    handler = _make_handler(renderer=renderer)
    sessions = [
        {"id": "20260909-120000-aabbcc", "title": "第一輪對話", "updated_at": time.time()},
        {"id": "20260909-130000-ddeeff", "title": "第二輪對話", "updated_at": time.time()},
    ]
    with patch("pocket_agent.core.sessions.list_sessions", return_value=sessions):
        asyncio.run(handler.dispatch("/session list"))
    assert renderer.message.call_count == 2
    first_call = renderer.message.call_args_list[0].args[0]
    assert "20260909-120000-aabbcc" in first_call
    assert "第一輪對話" in first_call


def test_session_load_ok():
    """/session load <id> 成功時更新 agent.history 與 state.session_id。"""
    agent = Mock()
    agent.history = []
    state = CliState("openai", "model")
    renderer = Mock()
    handler = _make_handler(agent=agent, state=state, renderer=renderer)
    mock_data = {
        "id": "20260909-120000-aabbcc",
        "title": "測試對話",
        "history": [{"role": "user", "content": "hi"}],
    }
    with patch("pocket_agent.core.sessions.load_session", return_value=mock_data):
        asyncio.run(handler.dispatch("/session load 20260909-120000-aabbcc"))
    assert agent.history == mock_data["history"]
    assert state.session_id == "20260909-120000-aabbcc"
    assert "已載入" in renderer.message.call_args.args[0]
    renderer.render_history.assert_called_once_with(mock_data["history"])


def test_session_load_not_found():
    """/session load 不存在的 id 應拋 ValueError，不改 history。"""
    agent = Mock()
    agent.history = ["original"]
    handler = _make_handler(agent=agent)
    with patch("pocket_agent.core.sessions.load_session", return_value=None):
        with pytest.raises(ValueError, match="找不到 session"):
            asyncio.run(handler.dispatch("/session load nonexistent"))
    assert agent.history == ["original"]


def test_session_load_current_session_is_noop_and_preserves_newer_history():
    """/session load <目前 id> 應為 no-op，不得以舊快照覆蓋較新記憶體歷史或清除敏感旗標。"""
    agent = Mock()
    newer_history = [{"role": "user", "content": "A"}, {"role": "assistant", "content": "B"}]
    agent.history = list(newer_history)
    agent.is_sensitive_session = True
    state = CliState("openai", "model")
    state.session_id = "20260909-120000-cur"
    renderer = Mock()
    handler = _make_handler(agent=agent, state=state, renderer=renderer)

    with (
        patch("pocket_agent.core.sessions.load_session") as mock_load,
        patch("pocket_agent.core.sessions.save_session") as mock_save,
    ):
        asyncio.run(handler.dispatch("/session load 20260909-120000-cur"))

    mock_load.assert_not_called()
    mock_save.assert_not_called()
    assert agent.history == newer_history
    assert agent.is_sensitive_session is True
    assert "目前已位於此會話" in renderer.message.call_args.args[0]

    # 載入不同會話 ID 仍維持既有先存後載流程（非敏感會話）
    agent.is_sensitive_session = False
    other_data = {
        "id": "20260909-130000-other",
        "title": "其他對話",
        "history": [{"role": "user", "content": "other"}],
    }
    with (
        patch("pocket_agent.core.sessions.load_session", return_value=other_data) as mock_load_other,
        patch("pocket_agent.core.sessions.save_session") as mock_save_other,
    ):
        asyncio.run(handler.dispatch("/session load 20260909-130000-other"))

    mock_load_other.assert_called_once_with("20260909-130000-other")
    mock_save_other.assert_called_once_with("20260909-120000-cur", newer_history)
    assert agent.history == other_data["history"]
    assert state.session_id == "20260909-130000-other"


def test_session_save_ok():
    """有 history 時 /session save 呼叫 save_session。"""
    agent = Mock()
    agent.history = [{"role": "user", "content": "test"}]
    state = CliState("openai", "model")
    handler = _make_handler(agent=agent, state=state)
    with patch("pocket_agent.core.sessions.save_session") as mock_save:
        asyncio.run(handler.dispatch("/session save"))
    mock_save.assert_called_once_with(state.session_id, agent.history)


def test_session_delete_ok():
    """/session delete <id> 呼叫 delete_session。"""
    renderer = Mock()
    handler = _make_handler(renderer=renderer)
    mock_data = {"id": "abc", "title": "要刪除的對話"}
    with (
        patch("pocket_agent.core.sessions.load_session", return_value=mock_data),
        patch("pocket_agent.core.sessions.delete_session") as mock_del,
    ):
        asyncio.run(handler.dispatch("/session delete abc"))
    mock_del.assert_called_once_with("abc")
    assert "已刪除" in renderer.message.call_args.args[0]
    assert "要刪除的對話" in renderer.message.call_args.args[0]


def test_config_set_numeric_and_bool_types():
    from pocket_agent.system.config import config
    from pocket_agent.system.sys_commands import sys_registry

    res_int = sys_registry.execute("/config set test_int 42", None)
    assert res_int.status == "success"
    assert config.get("test_int") == 42

    res_float = sys_registry.execute("/config set test_float 0.75", None)
    assert res_float.status == "success"
    assert config.get("test_float") == 0.75

    res_bool = sys_registry.execute("/config set test_bool false", None)
    assert res_bool.status == "success"
    assert config.get("test_bool") is False


def test_mcp_command():
    renderer = Mock()
    agent = Mock()
    mock_mcp = Mock()
    mock_mcp.get_grouped_tools.return_value = {
        "rhel-ops": [
            {"name": "rhel_system_overview", "description": "系統概況"},
            {"name": "rhel_storage_and_fs", "description": "儲存與檔案系統"},
        ],
        "win-rdp": [
            {"name": "win_rdp_screenshot", "description": "遠端桌面截圖"},
        ],
    }
    agent.mcp = mock_mcp
    handler = _make_handler(agent=agent, renderer=renderer)
    handler.tools = ["rhel_system_overview", "rhel_storage_and_fs", "win_rdp_screenshot"]
    handler.context.tools = handler.tools

    # 1. 測試 /mcp 正確分組輸出
    asyncio.run(handler.dispatch("/mcp"))
    assert renderer.console.print.called
    printed_texts = [str(call.args[0]) for call in renderer.console.print.call_args_list if call.args]
    all_output = "".join(printed_texts)
    assert "rhel-ops" in all_output
    assert "win-rdp" in all_output
    assert "rhel_system_overview" in all_output
    assert "win_rdp_screenshot" in all_output

    # 2. 測試舊指令別名 /tools 保持相容
    renderer.console.print.reset_mock()
    asyncio.run(handler.dispatch("/tools"))
    assert renderer.console.print.called

    # 3. 測試 /mcp <server_name> 查詢特定 MCP 工具之詳細說明
    renderer.console.print.reset_mock()
    asyncio.run(handler.dispatch("/mcp rhel-ops"))
    detail_output = "".join(str(call.args[0]) for call in renderer.console.print.call_args_list if call.args)
    assert "rhel-ops" in detail_output
    assert "系統概況" in detail_output

    # 4. 測試查詢不存在的 MCP 工具
    renderer.message.reset_mock()
    asyncio.run(handler.dispatch("/mcp nonexistent"))
    renderer.message.assert_called_with("找不到 MCP 工具「nonexistent」。目前啟用的工具：rhel-ops, win-rdp", "yellow")

    # 5. 測試無工具時輸出未掛載訊息
    renderer.message.reset_mock()
    mock_mcp.get_grouped_tools.return_value = {}
    handler.tools = []
    handler.context.tools = []
    asyncio.run(handler.dispatch("/mcp"))
    renderer.message.assert_called_with("目前未掛載任何 MCP 工具。")


def test_prune_sessions_and_cli_command(tmp_path, monkeypatch):
    import time

    from pocket_agent.core import sessions as sess_mod

    fake_sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(sess_mod, "SESSIONS_DIR", fake_sessions_dir)
    sess_mod._reset_hmac_key_cache()

    # 建立三筆測試 session（透過 save_session 並調整 updated_at）
    sess_mod.save_session("cur-sess", [{"role": "user", "content": "current"}], title="目前對話")
    sess_mod.save_session("old-sess", [{"role": "user", "content": "old"}], title="舊對話")
    sess_mod.save_session("mid-sess", [{"role": "user", "content": "mid"}], title="近期對話")

    # 將 old-sess 的 payload updated_at 改為 40 天前並重簽
    old_data = sess_mod.load_session("old-sess")
    old_data["updated_at"] = time.time() - (40 * 86400)
    payload_str = __import__("json").dumps(old_data, ensure_ascii=False)
    sig, sig_ver = sess_mod._sign_payload(payload_str)
    sess_mod._path("old-sess").write_text(
        __import__("json").dumps(
            {
                "sig_version": sig_ver,
                "signature": sig,
                "meta": {"id": "old-sess", "title": "舊對話", "updated_at": old_data["updated_at"]},
                "payload": payload_str,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    state = CliState("openai", "model")
    state.session_id = "cur-sess"
    renderer = Mock()
    reader = SimpleNamespace(choose=AsyncMock(return_value="確認刪除"))
    handler = CommandHandler(Mock(), state, reader, renderer, [])

    # 測試 /prune 30 應只清理 old-sess，保護 cur-sess 與 mid-sess
    asyncio.run(handler.dispatch("/prune 30"))
    assert sess_mod.load_session("old-sess") is None
    assert sess_mod.load_session("cur-sess") is not None
    assert sess_mod.load_session("mid-sess") is not None
    assert "已清理 1 筆歷史對話" in renderer.message.call_args.args[0]

    # 測試 --keep 0 仍必須保護當前進行中的 cur-sess
    reader.choose = AsyncMock(return_value="確認刪除")
    renderer.message.reset_mock()
    asyncio.run(handler.dispatch("/prune --keep 0"))
    assert sess_mod.load_session("cur-sess") is not None
    assert sess_mod.load_session("mid-sess") is None


def test_prune_ignores_forged_meta_and_mismatched_filename_id(tmp_path, monkeypatch):
    import json
    import time

    from pocket_agent.core import sessions as sess_mod

    fake_sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(sess_mod, "SESSIONS_DIR", fake_sessions_dir)
    sess_mod._reset_hmac_key_cache()

    sess_mod.save_session("cur-sess", [{"role": "user", "content": "current"}], title="目前對話")
    sess_mod.save_session("victim-sess", [{"role": "user", "content": "victim"}], title="受害會話")
    sess_mod.save_session("recent-sess", [{"role": "user", "content": "recent"}], title="近期會話")

    # 1. 竄改 recent-sess 的未受保護外層 meta（偽造為過期且指向 victim-sess）
    recent_file = sess_mod._path("recent-sess")
    recent_raw = json.loads(recent_file.read_text(encoding="utf-8"))
    old_ts = time.time() - (40 * 86400)
    recent_raw["meta"] = {"id": "victim-sess", "title": "偽造過期對話", "updated_at": old_ts}
    recent_file.write_text(json.dumps(recent_raw, ensure_ascii=False), encoding="utf-8")

    # 2. 建立一個簽章合法但檔名與 payload id 不符的檔案（payload 指向 victim-sess 且已過期）
    mismatch_payload = json.dumps(
        {
            "id": "victim-sess",
            "title": "假冒檔案",
            "updated_at": old_ts,
            "history": [{"role": "user", "content": "fake"}],
        },
        ensure_ascii=False,
    )
    mismatch_sig, mismatch_ver = sess_mod._sign_payload(mismatch_payload)
    (fake_sessions_dir / "mismatched-file.json").write_text(
        json.dumps(
            {
                "sig_version": mismatch_ver,
                "signature": mismatch_sig,
                "meta": {"id": "victim-sess", "title": "假冒檔案", "updated_at": old_ts},
                "payload": mismatch_payload,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    state = CliState("openai", "model")
    state.session_id = "cur-sess"
    renderer = Mock()
    reader = SimpleNamespace(choose=AsyncMock(return_value="確認刪除"))
    handler = CommandHandler(Mock(), state, reader, renderer, [])

    asyncio.run(handler.dispatch("/prune 30"))
    reader.choose.assert_not_awaited()
    assert sess_mod.load_session("victim-sess") is not None
    assert sess_mod.load_session("recent-sess") is not None
    assert sess_mod.load_session("cur-sess") is not None


def test_session_delete_and_prune_remove_scratch_dirs(tmp_path, monkeypatch):
    """/session delete 與 /prune 應同步刪除對應之 scratch/<session_id>/ 目錄，並保護進行中會話。"""
    import json
    import time

    from pocket_agent.core import sessions as sess_mod
    from pocket_agent.system.paths import scratch_dir

    monkeypatch.setattr("pocket_agent.core.sessions._CACHED_HMAC_KEY", b"test-key-32-bytes-long-enough-1234")
    sess_mod.save_session("cur-sess", [{"role": "user", "content": "cur"}], title="進行中")
    sess_mod.save_session("del-sess", [{"role": "user", "content": "del"}], title="單筆刪除")
    sess_mod.save_session("old-sess", [{"role": "user", "content": "old"}], title="過期清理")

    cur_scratch = scratch_dir("cur-sess", create=True)
    (cur_scratch / "notes.md").write_text("keep", encoding="utf-8")
    del_scratch = scratch_dir("del-sess", create=True)
    (del_scratch / "notes.md").write_text("remove me", encoding="utf-8")
    old_scratch = scratch_dir("old-sess", create=True)
    (old_scratch / "outputs").mkdir(parents=True)
    (old_scratch / "outputs" / "big.log").write_text("x" * 2048, encoding="utf-8")

    old_data = sess_mod.load_session("old-sess")
    old_data["updated_at"] = time.time() - (40 * 86400)
    payload_str = json.dumps(old_data, ensure_ascii=False)
    sig = sess_mod._sign_data(payload_str)
    sess_mod._path("old-sess").write_text(
        json.dumps(
            {
                "signature": sig,
                "meta": {"id": "old-sess", "title": "過期清理", "updated_at": old_data["updated_at"]},
                "payload": payload_str,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    state = CliState("openai", "model")
    state.session_id = "cur-sess"
    renderer = Mock()
    reader = SimpleNamespace(choose=AsyncMock(return_value="確認刪除"))
    handler = CommandHandler(Mock(), state, reader, renderer, [])

    asyncio.run(handler.dispatch("/session delete del-sess"))
    assert sess_mod.load_session("del-sess") is None
    assert not del_scratch.exists()

    asyncio.run(handler.dispatch("/prune 30"))
    assert sess_mod.load_session("old-sess") is None
    assert not old_scratch.exists()
    assert sess_mod.load_session("cur-sess") is not None
    assert cur_scratch.exists()


def test_logout_command_marks_logged_out_state():
    """/logout 應設定 state.logged_out 並回傳 quit。"""
    state = CliState("openai", "model")
    handler = _make_handler(state=state)
    with patch("pocket_agent.system.auth.logout") as mock_logout:
        res = asyncio.run(handler.dispatch("/logout"))
    mock_logout.assert_called_once()
    assert res.action == "quit"
    assert state.logged_out is True


def test_model_command_provider_only_opens_model_picker(monkeypatch) -> None:
    """/model <provider> 應開啟第二段模型光棒選單而非誤將 provider 當成模型名稱。"""

    async def _scenario() -> None:
        mock_mcp = Mock()
        mock_mcp.openai_tools.return_value = []

        agent = Agent(client=Mock(), mcp=mock_mcp, model="m", provider="openai")
        state = CliState("openai", "m")
        output = StringIO()
        renderer = CliRenderer(Console(file=output, force_terminal=False, no_color=True, width=120))
        reader = Mock()
        reader.choose = AsyncMock(return_value="openai/gpt-5")
        handler = CommandHandler(agent, state, reader, renderer, [])

        fetched: list[str] = []

        def _fake_fetch(prov: str) -> list[str]:
            fetched.append(prov)
            return ["openai/gpt-5", "anthropic/claude-sonnet-4"]

        switched: list[tuple[str, str]] = []

        async def _fake_switch(_agent, _state, prov: str, model: str, _renderer) -> None:
            switched.append((prov, model))

        monkeypatch.setattr("pocket_agent.system.auth.fetch_available_models", _fake_fetch)
        monkeypatch.setattr("pocket_agent.frontend.cli.commands.system.switch_model", _fake_switch)

        await handler.dispatch("/model openrouter")
        assert fetched == ["openrouter"]
        choices = reader.choose.call_args[0][1]
        assert len(choices) == 3
        assert "Auto-Route" in choices[0]
        assert choices[1:] == ["openai/gpt-5", "anthropic/claude-sonnet-4"]
        assert switched == [("openrouter", "openai/gpt-5")]

    asyncio.run(_scenario())


def test_attachment_batch_and_snapshot(tmp_path):
    first, second = tmp_path / "中文 a.txt", tmp_path / "b.txt"
    first.write_text("a")
    second.write_text("b")
    state = CliState("openai", "model")
    state.add_files([str(first), str(first)])
    assert state.pending_files == [str(first.resolve())]
    snapshot = state.snapshot()
    state.add_files([str(second)])
    state.consume(snapshot)
    assert state.pending_files == [str(second.resolve())]


def test_invalid_batch_is_atomic(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("a")
    state = CliState("openai", "model")
    with pytest.raises(OSError):
        state.add_files([str(path), str(tmp_path / "missing")])
    assert state.pending_files == []
    added = state.add_files([str(tmp_path)])
    assert added == [str(tmp_path.resolve())]


def test_deleted_attachment_and_invalid_number_are_retained(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("a")
    state = CliState("openai", "model")
    state.add_files([str(path)])
    path.unlink()
    with pytest.raises(OSError):
        state.snapshot()
    with pytest.raises(ValueError):
        state.remove(0)
    assert len(state.pending_files) == 1
    state.remove(1)
    assert not state.pending_files


def test_goal_command_empty_args_preserves_attachments():
    """未提供目標描述或僅空白時，/goal 應報錯並保留待送附件。"""
    from pocket_agent.frontend.cli.commands.misc import GoalCommand

    state = CliState("openai", "model", ["pending"])
    handler = _make_handler(state=state)

    with pytest.raises(ValueError, match="用法：/goal"):
        asyncio.run(handler.dispatch("/goal"))
    assert state.pending_files == ["pending"]

    with pytest.raises(ValueError, match="用法：/goal"):
        asyncio.run(GoalCommand().execute(handler.context, "   "))
    assert state.pending_files == ["pending"]


def test_goal_command_builds_structured_prompt_and_display_text():
    """/goal 應組裝結構化作業紀律提示詞、保留乾淨 display_text 並相容 @路徑引用。"""
    from pocket_agent.core.instructions import extract_goal_display_text
    from pocket_agent.frontend.cli.input import references
    from pocket_agent.system.constants import GOAL_PROMPT_PREFIX, GOAL_TARGET_HEADER

    handler = _make_handler()
    res = asyncio.run(handler.dispatch("/goal   盤點所有斜線指令並產出報告  "))
    assert res.action == "chat"
    assert res.display_text == "/goal 盤點所有斜線指令並產出報告"
    assert res.prompt.startswith(GOAL_PROMPT_PREFIX)
    assert res.prompt.endswith(f"{GOAL_TARGET_HEADER}盤點所有斜線指令並產出報告")
    for keyword in ("先拆解步驟", "沙盒暫存筆記", "嚴守安全與規範", "已完成項目"):
        assert keyword in res.prompt
    assert extract_goal_display_text(res.prompt) == "/goal 盤點所有斜線指令並產出報告"

    ref_res = asyncio.run(handler.dispatch("/goal @docs/guide.md 比對規格"))
    assert references(ref_res.prompt) == ["docs/guide.md"]


def test_make_title_extracts_goal_prompt_variants():
    """make_title 應從新版、舊版與多模態 /goal 提示詞提取實際目標，並於異常格式安全退回。"""
    from pocket_agent.core.instructions import build_goal_prompt
    from pocket_agent.core.sessions import make_title
    from pocket_agent.system.constants import GOAL_PROMPT_PREFIX

    new_prompt = build_goal_prompt("盤點所有斜線指令並整理缺口")
    new_title = make_title([{"role": "user", "content": new_prompt}])
    assert new_title == "/goal 盤點所有斜線指令並整理缺口"
    assert not new_title.startswith("[System]")

    legacy_prompt = (
        f"{GOAL_PROMPT_PREFIX}這是一個長期且可能包含多個步驟的目標。\n"
        "請你獨立作業，持續使用工具直到達成目標為止。\n\n"
        "終極目標：\n舊版目標內容"
    )
    assert make_title([{"role": "user", "content": legacy_prompt}]) == "/goal 舊版目標內容"

    multimodal_history = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": build_goal_prompt("含附件目標")},
                {"type": "input_text", "text": "[a.txt]\nbody"},
            ],
        }
    ]
    assert make_title(multimodal_history) == "/goal 含附件目標"

    assert make_title([{"role": "user", "content": "一般提問"}]) == "一般提問"
    malformed = f"{GOAL_PROMPT_PREFIX}缺少目標標記"
    assert make_title([{"role": "user", "content": malformed}]) == malformed[:40]


def test_parallel_command_validates_url_colon_and_unknown_subagent():
    """驗證 /parallel 會攔截含 URL 冒號誤切與不存在的子代理名稱，不啟動執行。"""
    handler = _make_handler()
    with pytest.raises(ValueError, match="平行任務格式錯誤"):
        asyncio.run(handler.dispatch("/parallel 讀取這個網站：https://example.com"))

    with (
        patch("pocket_agent.core.subagents.get_subagent", return_value=None),
        patch("pocket_agent.core.subagents.list_subagents", return_value=[{"name": "researcher"}]),
    ):
        with pytest.raises(ValueError, match="找不到子代理「ghost」"):
            asyncio.run(handler.dispatch("/parallel ghost:檢查網站"))


def test_builtin_pr_command_macro_and_packaging_sync():
    from build_scripts import build_portable
    from pocket_agent.system import updater
    from pocket_agent.system.commands import expand_command, get_command

    cmd = get_command("pr")
    assert cmd is not None
    assert "GitHub Pull Request" in cmd["description"]
    assert cmd["argument_hint"]

    expanded = expand_command("/pr passed ruff and pytest")
    assert expanded is not None
    assert "mcp__github__github_create_pr" in expanded
    assert "mcp__github__github_list_branches" in expanded
    assert "mcp__memory__memory_search" in expanded
    assert "subsequent round" in expanded
    assert "non-empty" in expanded
    assert "ask_question" in expanded
    assert "pyproject.toml" in expanded
    assert "passed ruff and pytest" in expanded

    assert "commands" in updater.APP_SYNC_ITEMS
    assert "commands" in build_portable.APP_ITEMS
    assert "sandbox" in updater.APP_SYNC_ITEMS
    assert "sandbox" in build_portable.APP_ITEMS


def test_builtin_ci_and_issue_command_macros():
    from pocket_agent.system.commands import expand_command, get_command

    ci_cmd = get_command("ci")
    assert ci_cmd is not None
    assert "CI" in ci_cmd["description"]
    assert ci_cmd["argument_hint"]

    ci_expanded = expand_command("/ci #42")
    assert ci_expanded is not None
    assert "mcp__github__github_get_pr_checks" in ci_expanded
    assert "mcp__github__github_get_check_annotations" in ci_expanded
    assert "mcp__github__github_list_workflow_runs" in ci_expanded
    assert "mcp__github__github_get_workflow_job_logs" in ci_expanded
    assert "mcp__memory__memory_search" in ci_expanded
    assert "in_progress" in ci_expanded
    assert "queued" in ci_expanded
    assert "pyproject.toml" in ci_expanded
    assert "ask_question" in ci_expanded
    assert "#42" in ci_expanded

    issue_cmd = get_command("issue")
    assert issue_cmd is not None
    assert "GitHub Issue" in issue_cmd["description"]
    assert issue_cmd["argument_hint"]

    issue_expanded = expand_command("/issue #15")
    assert issue_expanded is not None
    assert "mcp__github__github_read_issue" in issue_expanded
    assert "mcp__github__github_read_comments" in issue_expanded
    assert "mcp__github__github_list_issues" in issue_expanded
    assert "mcp__github__github_create_issue" in issue_expanded
    assert "mcp__memory__memory_search" in issue_expanded
    assert "pyproject.toml" in issue_expanded
    assert "ask_question" in issue_expanded
    assert "#15" in issue_expanded


def test_permissions_command_crud_and_reset_session():
    agent = Mock()
    state = CliState("openai", "model")
    state.session_approved_mcp_tools["mcp(notion/notion-create-pages)"] = frozenset({"mcp:notion"})
    state.session_approved_shell_rules.add("shell(git diff *)")
    renderer = Mock()
    handler = CommandHandler(agent, state, Mock(), renderer, [])

    asyncio.run(handler.dispatch("/permissions allow mcp(notion/notion-create-pages)"))
    asyncio.run(handler.dispatch("/permissions ask mcp(notion/notion-delete-pages)"))
    asyncio.run(handler.dispatch("/permissions deny shell(rm -rf *)"))
    asyncio.run(handler.dispatch("/perm list"))
    printed = "\n".join(str(call.args[0]) for call in renderer.message.call_args_list)
    assert "mcp(notion/notion-create-pages)" in printed
    assert "mcp(notion/notion-delete-pages)" in printed
    assert "shell(rm -rf *)" in printed

    # 硬底線工具禁止列入 allow
    with pytest.raises(ValueError, match="硬底線"):
        asyncio.run(handler.dispatch("/permissions allow mcp(github/github_create_pr)"))

    # 無效語法報錯
    with pytest.raises(ValueError):
        asyncio.run(handler.dispatch("/permissions allow shell(*)"))

    asyncio.run(handler.dispatch("/permissions remove mcp(notion/notion-create-pages)"))
    asyncio.run(handler.dispatch("/permissions reset-session"))
    assert state.session_approved_mcp_tools == {}
    assert state.session_approved_shell_rules == set()


def test_thought_command_empty_single_multi_and_clear(tmp_path, monkeypatch):
    """/thought 應支援空狀態提示、單輪／多輪（含階段標籤）顯示，且 /clear 與 /new 會清空。"""
    from pocket_agent.core import sessions

    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)

    # 1. 無思考紀錄
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=100))
    state = CliState("openai", "model")
    agent = SimpleNamespace(
        history=[],
        clear_history=Mock(),
        is_sensitive_session=False,
        edit_policy="auto",
        accept_edits=True,
        context_usage=None,
        last_images=[],
        last_files=[],
        user_instructions=[],
        activity=None,
        workspace_dirs=[],
    )
    handler = CommandHandler(agent, state, Mock(), renderer, [])
    asyncio.run(handler.dispatch("/thought"))
    assert "上一輪沒有可檢視的思考紀錄。" in stream.getvalue()

    # 2. 單輪無階段標籤
    stream_single = StringIO()
    renderer_single = CliRenderer(Console(file=stream_single, force_terminal=False, no_color=True, width=100))
    state.last_turn_thoughts = [("", "Check git status before creating PR.")]
    handler_single = CommandHandler(agent, state, Mock(), renderer_single, [])
    asyncio.run(handler_single.dispatch("/thought"))
    out_single = stream_single.getvalue()
    assert "💭 上一輪思考過程" in out_single
    assert "Check git status before creating PR." in out_single

    # 3. 多輪含 Auto-Route 階段標籤
    stream_multi = StringIO()
    renderer_multi = CliRenderer(Console(file=stream_multi, force_terminal=False, no_color=True, width=100))
    state.last_turn_thoughts = [
        ("Planner", "Plan the edits."),
        ("Executor", "Apply the minimal diff."),
    ]
    handler_multi = CommandHandler(agent, state, Mock(), renderer_multi, [])
    asyncio.run(handler_multi.dispatch("/thought"))
    out_multi = stream_multi.getvalue()
    assert "Planner · 第 1 輪" in out_multi
    assert "Plan the edits." in out_multi
    assert "Executor · 第 2 輪" in out_multi
    assert "Apply the minimal diff." in out_multi

    # 4. /clear 清空 last_turn_thoughts
    asyncio.run(handler_multi.dispatch("/clear"))
    assert state.last_turn_thoughts == []

    # 5. /new 清空 last_turn_thoughts
    state.last_turn_thoughts = [("Planner", "Stale thought")]
    asyncio.run(handler_multi.dispatch("/new"))
    assert state.last_turn_thoughts == []


def test_prune_handles_orphan_sessions_and_protects_locked_v2(tmp_path, monkeypatch):
    """/prune 應找出並清理過期未簽章/毀損 .json 與逾時 .tmp，但絕不誤刪金鑰鎖定中之 v2 會話。"""
    import json
    import os
    import time

    from pocket_agent.core import sessions as sess_mod
    from pocket_agent.system.constants import SESSION_SIG_VERSION_CURRENT

    fake_sessions_dir = tmp_path / "sessions"
    fake_sessions_dir.mkdir(parents=True)
    monkeypatch.setattr(sess_mod, "SESSIONS_DIR", fake_sessions_dir)
    monkeypatch.setattr(sess_mod, "_get_v2_hmac_key", lambda *, create_if_missing=False: None)
    sess_mod._reset_hmac_key_cache()

    now = time.time()
    forty_days_ago = now - (40 * 86400)
    two_hours_ago = now - 7200

    # 1. 目前作用中會話
    sess_mod.save_session("cur-sess", [{"role": "user", "content": "current"}], title="目前對話")

    # 2. 未簽章／毀損且 mtime 超過 30 天的孤兒 .json
    corrupt_file = fake_sessions_dir / "corrupt-orphan.json"
    corrupt_file.write_text("{not valid json", encoding="utf-8")
    os.utime(corrupt_file, (forty_days_ago, forty_days_ago))

    # 3. 逾時 .tmp 與新鮮 .tmp
    stale_tmp = fake_sessions_dir / "cur-sess-stale.tmp"
    stale_tmp.write_text("stale tmp", encoding="utf-8")
    os.utime(stale_tmp, (two_hours_ago, two_hours_ago))
    fresh_tmp = fake_sessions_dir / "cur-sess-fresh.tmp"
    fresh_tmp.write_text("fresh tmp", encoding="utf-8")

    # 4. sig_version == 2 且目前無法取得 v2 金鑰的會話（即使 mtime 很舊亦不可視為毀損刪除）
    locked_v2 = fake_sessions_dir / "locked-v2.json"
    locked_v2.write_text(
        json.dumps(
            {
                "sig_version": SESSION_SIG_VERSION_CURRENT,
                "signature": "deadbeef",
                "payload": json.dumps({"id": "locked-v2", "title": "鎖定中", "updated_at": forty_days_ago}),
            }
        ),
        encoding="utf-8",
    )
    os.utime(locked_v2, (forty_days_ago, forty_days_ago))

    # 先確認 --keep 20 也會將孤兒檔列為候選，但排除鎖定中之 v2 與新鮮 .tmp
    keep_candidates, _, _ = sess_mod.find_prunable_sessions(keep=20, exclude_session_id="cur-sess")
    keep_ids = {c["id"] for c in keep_candidates}
    assert keep_ids == {"corrupt-orphan.json", "cur-sess-stale.tmp"}

    state = CliState("openai", "model")
    state.session_id = "cur-sess"
    renderer = Mock()
    reader = SimpleNamespace(choose=AsyncMock(return_value="確認刪除"))
    handler = CommandHandler(Mock(), state, reader, renderer, [])

    asyncio.run(handler.dispatch("/prune 30"))
    assert not corrupt_file.exists()
    assert not stale_tmp.exists()
    assert fresh_tmp.exists()
    assert locked_v2.exists()
    assert sess_mod._path("cur-sess").exists()
    assert "已清理 2 筆歷史對話" in renderer.message.call_args.args[0]
