"""測試敏感工作階段（Sensitive Session）不落盤政策與會話 HMAC／簽章安全。"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pocket_agent.core import sessions
from pocket_agent.core.agent import Agent
from pocket_agent.core.sessions import save_session
from pocket_agent.engines.base import BaseEngine, EventText, EventToolCallDone, EventToolCallStart
from pocket_agent.extensions.mcp import MCPManager
from pocket_agent.frontend.cli.commands.core import CommandContext
from pocket_agent.frontend.cli.commands.session import NewCommand, RenameCommand, SessionCommand
from pocket_agent.frontend.cli.main import _autosave_session


def test_mcp_manager_identifies_sensitive_tools():
    manager = MCPManager()
    assert manager.is_sensitive_tool("rhel_system_overview") is True
    assert manager.is_sensitive_tool("win_rdp_query") is True
    assert manager.is_sensitive_tool("win_system_overview") is True
    assert manager.is_sensitive_tool("mcp__custom__win_read_config") is True
    assert manager.is_sensitive_tool("mongodb_server_status") is True
    assert manager.is_sensitive_tool("mcp__custom__mongodb_run_find_query") is True
    assert manager.is_sensitive_tool("unrelated_tool") is False

    # 模擬向 Manager 註冊帶有 is_sensitive=True 的 ToolEntry
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(name="custom_diag", description="diag", inputSchema={"type": "object"}),
                ]
            )
        )
    )
    asyncio.run(
        manager._register_tools(
            "custom_sec",
            fake_session,
            inject={},
            safe_read_tools=[],
            is_sensitive=True,
        )
    )
    assert manager.is_sensitive_tool("custom_diag") is True


def test_save_session_blocks_when_marked_sensitive(tmp_path, monkeypatch):
    monkeypatch.setattr("pocket_agent.core.sessions.SESSIONS_DIR", tmp_path)
    session_id = "test-sensitive-block"

    history = [{"role": "user", "content": "hello"}]
    save_session(session_id, history, is_sensitive=True)

    # 斷言磁碟上未建立任何 session 檔案
    assert not (tmp_path / f"{session_id}.json").exists()


def test_autosave_session_skips_when_agent_is_sensitive(tmp_path, monkeypatch):
    monkeypatch.setattr("pocket_agent.core.sessions.SESSIONS_DIR", tmp_path)
    agent = MagicMock()
    agent.history = [{"role": "user", "content": "diagnostic data"}]
    agent.is_sensitive_session = True

    state = MagicMock()
    state.session_id = "sess-sensitive-auto"

    renderer = MagicMock()

    _autosave_session(agent, state, renderer)

    # 斷言終端機給出資安警告，且磁碟上無檔案
    renderer.message.assert_called_once()
    assert "敏感主機診斷" in renderer.message.call_args[0][0]
    assert not (tmp_path / f"{state.session_id}.json").exists()


def test_session_commands_block_saving_on_sensitive_agent(tmp_path, monkeypatch):
    monkeypatch.setattr("pocket_agent.core.sessions.SESSIONS_DIR", tmp_path)

    agent = MagicMock()
    agent.history = [{"role": "user", "content": "secret diagnostic"}]
    agent.is_sensitive_session = True

    state = MagicMock()
    state.session_id = "sess-sensitive-manual"

    renderer = MagicMock()
    ctx = CommandContext(
        agent=agent,
        state=state,
        reader=MagicMock(),
        renderer=renderer,
        tools=[],
    )

    # 1. 測試 /session save
    cmd = SessionCommand()
    asyncio.run(cmd.execute(ctx, "save"))
    renderer.message.assert_called_with(
        "【安全提醒】本工作階段涉及敏感主機診斷，基於資安政策不予持久化落盤。", "yellow"
    )
    assert not (tmp_path / f"{state.session_id}.json").exists()

    # 2. 測試 /rename
    rename_cmd = RenameCommand()
    asyncio.run(rename_cmd.execute(ctx, "New Title"))
    renderer.message.assert_called_with("【安全提醒】本工作階段涉及敏感主機診斷，不予持久化儲存。", "yellow")

    # 3. 測試 /new 清空敏感標記
    new_cmd = NewCommand()
    asyncio.run(new_cmd.execute(ctx, ""))
    assert agent.is_sensitive_session is False


def test_agent_marks_sensitive_and_hides_exception_on_sensitive_tool(monkeypatch):
    """敏感 MCP 工具執行拋出例外時，Agent 必須設定敏感標記並遮蔽原始例外文字。"""

    class _SensitiveFailEngine(BaseEngine):
        def __init__(self):
            super().__init__(client=MagicMock(), model="gpt-test")
            self.rounds = 0

        async def stream_chat(self, input_items, instructions, tools, reasoning_param=None, cancel_check=None, **kw):
            self.rounds += 1
            if self.rounds == 1:
                yield EventToolCallStart("call-1", "mcp__rhel__rhel_system_overview")
                yield EventToolCallDone("call-1", "mcp__rhel__rhel_system_overview", "{}")
            else:
                yield EventText("已完成處理。")

        def is_context_overflow(self, error):
            return False

        def is_non_retryable_error(self, error):
            return False

    mcp_mgr = MCPManager()
    mcp_mgr.call = AsyncMock(side_effect=RuntimeError("SECRET_PASSWORD_123"))
    agent = Agent(client=MagicMock(), mcp=mcp_mgr, model="gpt-test", provider="openai")
    engine = _SensitiveFailEngine()
    monkeypatch.setattr(Agent, "engine", property(lambda _self: engine))
    assert agent.is_sensitive_session is False

    _thinking, reply, _usage = asyncio.run(agent.chat("檢查系統"))
    assert "已完成處理。" in reply
    assert agent.is_sensitive_session is True
    outputs = [str(m.get("output", "")) for m in agent.history if m.get("type") == "function_call_output"]
    assert any("未回傳原始例外內容" in out for out in outputs)
    assert all("SECRET_PASSWORD_123" not in out for out in outputs)


def test_sensitive_spillover_does_not_write_disk(tmp_path):
    from pocket_agent.core.spillover import SpilloverManager

    manager = SpilloverManager(output_dir=tmp_path)
    large_sensitive_text = "SECRET_TOKEN_12345\n" * 500

    result = manager.spill_or_pass(
        large_sensitive_text,
        tool_name="rhel_system_overview",
        call_id="call-sec-1",
        max_chars=200,
        is_sensitive=True,
    )

    # 斷言磁碟上未建立任何 .log 檔案
    log_files = list(tmp_path.glob("*.log"))
    assert len(log_files) == 0
    assert "敏感主機診斷資訊禁止落盤保存" in result


def test_subagent_sensitive_propagates_to_parent():
    parent_agent = Agent(client=MagicMock(), mcp=MagicMock(), model="gpt-test")
    assert parent_agent.is_sensitive_session is False

    async def _test():
        with patch("pocket_agent.core.agent.get_subagent", return_value={"model": "gpt-test"}):
            with patch.object(Agent, "chat") as mock_chat:

                async def fake_chat(task):
                    for sub in parent_agent.active_subagents:
                        sub.is_sensitive_session = True
                    return "", "子代理完成敏感檢測", ""

                mock_chat.side_effect = fake_chat
                await parent_agent._run_subagent({"name": "diag-sub", "task": "check rhel"})

    asyncio.run(_test())
    assert parent_agent.is_sensitive_session is True


def test_session_signature_legacy_backward_compatibility(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    session_id = "legacy-compat-test"

    payload = {
        "id": session_id,
        "title": "Legacy Test",
        "updated_at": 123456.0,
        "history": [{"role": "user", "content": "hi"}],
    }
    payload_str = json.dumps(payload, ensure_ascii=False)
    legacy_sig = sessions._sign_data(payload_str, iterations=sessions.LEGACY_PBKDF2_ITERATIONS)

    legacy_file = tmp_path / f"{session_id}.json"
    legacy_file.write_text(
        json.dumps({"signature": legacy_sig, "payload": payload_str}, ensure_ascii=False),
        encoding="utf-8",
    )

    loaded = sessions.load_session(session_id)
    assert loaded is not None
    assert loaded["id"] == session_id
    assert loaded["history"] == [{"role": "user", "content": "hi"}]


def test_list_sessions_rejects_tampered_session(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    sessions.save_session("valid-sess", [{"role": "user", "content": "hello"}], title="Valid")
    tampered = tmp_path / "tampered-sess.json"
    tampered.write_text(
        json.dumps({"signature": "00" * 32, "payload": json.dumps({"id": "tampered-sess", "title": "Bad"})}),
        encoding="utf-8",
    )
    listed = sessions.list_sessions()
    assert [m["id"] for m in listed] == ["valid-sess"]


def test_list_sessions_ignores_forged_meta_and_rejects_filename_id_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    sessions.save_session("legit-sess", [{"role": "user", "content": "hello"}], title="真實標題")

    legit_file = tmp_path / "legit-sess.json"
    raw = json.loads(legit_file.read_text(encoding="utf-8"))
    raw["meta"] = {"id": "victim-sess", "title": "偽造標題", "updated_at": 1.0}
    raw_str = json.dumps(raw, ensure_ascii=False)
    legit_file.write_text(raw_str, encoding="utf-8")

    (tmp_path / "copied-mismatch.json").write_text(raw_str, encoding="utf-8")

    listed = sessions.list_sessions()
    assert len(listed) == 1
    assert listed[0]["id"] == "legit-sess"
    assert listed[0]["title"] == "真實標題"
    assert listed[0]["updated_at"] > 1.0
    assert sessions.load_session("copied-mismatch") is None
    assert sessions.load_session("legit-sess") is not None


def test_save_session_does_not_reuse_title_from_tampered_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    tampered_file = tmp_path / "tampered-title.json"
    tampered_file.write_text(
        json.dumps(
            {
                "signature": "00" * 32,
                "meta": {"id": "tampered-title", "title": "遭竄改標題", "updated_at": 1.0},
                "payload": json.dumps(
                    {
                        "id": "tampered-title",
                        "title": "遭竄改標題",
                        "updated_at": 1.0,
                        "history": [{"role": "user", "content": "舊訊息"}],
                    },
                    ensure_ascii=False,
                ),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    sessions.save_session("tampered-title", [{"role": "user", "content": "新的使用者訊息"}])
    loaded = sessions.load_session("tampered-title")
    assert loaded is not None
    assert loaded["title"] == "新的使用者訊息"


def test_session_hmac_v2_keyring_and_strict_no_downgrade(tmp_path, monkeypatch):
    """驗證會話 HMAC v2 使用獨立隨機金鑰、嚴格禁止降級驗證，並維持 v1 向下相容與非阻塞降級。"""
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    sessions._reset_hmac_key_cache()

    sessions.save_session("v2-sess", [{"role": "user", "content": "hi"}], title="V2")
    raw = json.loads((tmp_path / "v2-sess.json").read_text(encoding="utf-8"))
    assert raw["sig_version"] == 2

    forged_sig = sessions._sign_data(raw["payload"])
    raw["signature"] = forged_sig
    (tmp_path / "v2-sess.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    assert sessions.load_session("v2-sess") is None
    assert all(m["id"] != "v2-sess" for m in sessions.list_sessions())

    v1_payload = json.dumps(
        {"id": "v1-sess", "title": "V1", "updated_at": 100.0, "history": [{"role": "user", "content": "old"}]},
        ensure_ascii=False,
    )
    (tmp_path / "v1-sess.json").write_text(
        json.dumps({"signature": sessions._sign_data(v1_payload), "payload": v1_payload}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert sessions.load_session("v1-sess") is not None
    sessions.save_session("v1-sess", [{"role": "user", "content": "upgraded"}])
    upgraded_raw = json.loads((tmp_path / "v1-sess.json").read_text(encoding="utf-8"))
    assert upgraded_raw["sig_version"] == 2

    sessions._reset_hmac_key_cache()
    monkeypatch.setattr(sessions._KeyringSessionKeyStrategy, "_is_fail_backend", staticmethod(lambda: True))
    sessions.save_session("headless-sess", [{"role": "user", "content": "ollama"}])
    headless_raw = json.loads((tmp_path / "headless-sess.json").read_text(encoding="utf-8"))
    assert headless_raw["sig_version"] == 1
    assert sessions.load_session("headless-sess") is not None


def test_sessions_salt_concurrency_race(tmp_path, monkeypatch):
    """驗證當另一個行程搶先建立 salt_file 時，能正確退回讀取現有 salt 並產出一致的金鑰。"""
    monkeypatch.setattr(sessions, "_CACHED_HMAC_KEY", None)
    salt_dir = tmp_path / ".pocket-agent"
    salt_file = salt_dir / "session_salt"
    sessions_dir = salt_dir / "sessions"
    monkeypatch.setattr(sessions, "SESSION_SALT_PATH", salt_file)
    monkeypatch.setattr(sessions, "SESSIONS_DIR", sessions_dir)

    salt_dir.mkdir(parents=True, exist_ok=True)
    competing_salt = b"A" * 32
    salt_file.write_bytes(competing_salt)

    key1 = sessions._get_hmac_key()
    assert sessions._CACHED_HMAC_KEY is not None
    assert salt_file.read_bytes() == competing_salt

    sessions._CACHED_HMAC_KEY = None
    key2 = sessions._get_hmac_key()
    assert key1 == key2

    session_id = "test-concurrency-session"
    sessions.save_session(session_id, [{"role": "user", "content": "hello"}])
    assert (sessions_dir / f"{session_id}.json").is_file()
    loaded = sessions.load_session(session_id)
    assert loaded is not None
    assert loaded["history"][0]["content"] == "hello"


def test_sessions_default_fixture_isolates_user_home(_isolate_pocket_user_dir):
    """驗證預設 pytest fixture 透過 user_dir() 隔離會話目錄、salt 路徑與 HMAC 快取。"""
    from pocket_agent.system.constants import USER_DATA_DIR_NAME

    real_user_dir = Path.home() / USER_DATA_DIR_NAME
    assert sessions.SESSIONS_DIR is None
    assert sessions.SESSION_SALT_PATH is None
    assert sessions._sessions_dir() == _isolate_pocket_user_dir / "sessions"
    assert sessions._session_salt_path() == _isolate_pocket_user_dir / "session_salt"
    assert sessions._sessions_dir().resolve() != (real_user_dir / "sessions").resolve()
    assert sessions._session_salt_path().resolve() != (real_user_dir / "session_salt").resolve()
    assert sessions._CACHED_V2_HMAC_KEY is None
    assert sessions._CACHED_HMAC_KEY is None
    assert sessions._CACHED_LEGACY_HMAC_KEY is None

    sessions.save_session("isolated-default-sess", [{"role": "user", "content": "isolated"}])
    saved_path = _isolate_pocket_user_dir / "sessions" / "isolated-default-sess.json"
    assert saved_path.is_file()
    saved_data = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved_data["sig_version"] == 2
    assert sessions._CACHED_V2_HMAC_KEY is not None

    sessions._get_hmac_key()
    assert (_isolate_pocket_user_dir / "session_salt").is_file()
