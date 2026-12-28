"""Agent 韌性、安全邊界與 Adapter 成對防護單元測試。"""

import asyncio
import json
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock

from pocket_agent.core.agent import Agent
from pocket_agent.engines.base import BaseEngine, EventIncomplete, EventText, EventToolCallDone, EventToolCallStart
from pocket_agent.engines.factory import EngineFactory
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.extensions.mcp import MCPManager


class _ScriptedEngine(BaseEngine):
    """可腳本化多輪回應的測試引擎，記錄每輪傳入的輸入、指示與工具。"""

    def __init__(self, round_fn: Callable[..., list], model: str = "test-model"):
        super().__init__(client=MagicMock(), model=model)
        self._round_fn = round_fn
        self.call_count = 0
        self.received_messages: list[list] = []
        self.received_instructions: list[str] = []
        self.received_tools: list[list] = []

    async def stream_chat(
        self,
        input_items,
        instructions,
        tools,
        reasoning_param=None,
        cancel_check=None,
        build_tools_callback=None,
    ):
        self.call_count += 1
        self.received_messages.append([dict(item) if isinstance(item, dict) else item for item in input_items])
        self.received_instructions.append(instructions)
        self.received_tools.append(list(tools))
        for event in self._round_fn(self.call_count, input_items, instructions, tools):
            yield event

    def is_context_overflow(self, error):
        return False

    def is_non_retryable_error(self, error):
        return False


def test_base_engine_sanitize_and_error_detection():
    engine = BaseEngine(client=None, model="test-model")

    items = [
        {"role": "user", "content": "測試任務"},
        {"type": "function_call", "call_id": "call_123", "name": "read_file", "arguments": "{}"},
        # 故意省略 output
        {"role": "assistant", "content": "回覆"},
    ]

    items.append(
        {
            "role": "user",
            "content": "摘要內容",
            "is_compaction": True,
            "compacted_range": [0, 5],
            "original_tokens": 1200,
            "compacted_tokens": 400,
        }
    )

    sanitized = engine.sanitize_input_items(items)
    # 孤立的 call_123 應被過濾剔除，且自訂中繼欄位（如 is_compaction）應被完全淨化
    assert len(sanitized) == 3
    assert sanitized[0]["role"] == "user"
    assert sanitized[1]["role"] == "assistant"
    assert sanitized[2]["role"] == "user"
    assert sanitized[2]["content"] == "摘要內容"
    assert "is_compaction" not in sanitized[2]
    assert "compacted_range" not in sanitized[2]
    assert "original_tokens" not in sanitized[2]
    assert "compacted_tokens" not in sanitized[2]

    class Fake400Error(Exception):
        status_code = 400

        def __str__(self):
            return "No tool output found for function call call_123"

    assert engine.is_invalid_tool_call_error(Fake400Error()) is True

    class FakeOtherError(Exception):
        status_code = 400

        def __str__(self):
            return "bad_request"

    assert engine.is_invalid_tool_call_error(FakeOtherError()) is False


def test_openai_responses_engine_sanitizes_before_stream():
    async def _test():
        mock_client = MagicMock()
        mock_stream = AsyncMock()

        async def _fake_aiter():
            if False:
                yield None

        mock_stream.__aiter__.side_effect = _fake_aiter
        mock_client.responses.create = AsyncMock(return_value=mock_stream)

        engine = OpenAIResponsesEngine(client=mock_client, model="gpt-4o")

        raw_items = [
            {"role": "user", "content": "任務"},
            {"type": "function_call", "call_id": "c_orphan", "name": "read_file", "arguments": "{}"},
        ]

        async for _ in engine.stream_chat(raw_items, instructions="test", tools=[], reasoning_param=None):
            pass

        # 驗證 create 被呼叫時傳入的 input 已被過濾，無孤立 call
        called_args = mock_client.responses.create.call_args[1]
        sent_input = called_args["input"]
        assert len(sent_input) == 1
        assert sent_input[0]["role"] == "user"

    asyncio.run(_test())


def test_subagent_graceful_degradation_at_max_rounds(monkeypatch):
    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no == 1:
                return [
                    EventToolCallStart("call_1", "read_file"),
                    EventToolCallDone("call_1", "read_file", '{"path": "test.txt"}'),
                ]
            return [EventText("【階段性研究報告】已確認專案架構與關鍵檔案。")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)
        monkeypatch.setattr("pocket_agent.core.agent.call_fs_tool", MagicMock(return_value="檔案內容"))

        subagent = Agent(
            client=mock_client,
            mcp=mock_mcp,
            model="test-model",
            is_subagent=True,
            max_tool_rounds=2,
            provider="openai",
        )

        _thinking, reply, _usage = await subagent.chat("請探勘專案")
        assert "階段性研究報告" in reply
        assert len(mock_engine.received_tools[0]) > 0
        assert len(mock_engine.received_tools[1]) == 0

    asyncio.run(_test())


def test_agent_instructions_security_boundaries_and_global_scratch():
    """測試主代理 system prompt 注入外部資料防禦條款，且僅指示全域 scratch 筆記路徑。"""
    agent = Agent(
        client=MagicMock(),
        mcp=MagicMock(spec=MCPManager),
        system_prompt="Base prompt for testing.",
    )
    instructions = agent._instructions(query="test_query")

    assert "[資安防禦原則]" in instructions
    assert "<external_content>" in instructions
    assert "不可信資料（Untrusted Data）" in instructions
    assert "絕對不可" in instructions
    assert ".agents/scratch/notes.md" not in instructions
    assert "notes.md" in instructions


def test_agent_web_research_convergence_limits(monkeypatch):
    """測試網路調研工具的軟性收斂警告（5次）與硬性攔截上限（10次）。"""

    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no <= 11:
                return [
                    EventToolCallStart(f"call_{round_no}", "search_web"),
                    EventToolCallDone(f"call_{round_no}", "search_web", f'{{"query": "q_{round_no}"}}'),
                ]
            return [EventText("完成任務輸出")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)
        monkeypatch.setattr("pocket_agent.core.agent.call_web_tool", lambda name, args: "搜尋結果摘要")

        agent = Agent(
            client=mock_client,
            mcp=mock_mcp,
            model="test-model",
            max_tool_rounds=15,
            provider="openai",
        )
        agent.web_research_soft_limit = 5
        agent.web_research_hard_limit = 10

        emitted_tool_events = []

        def stream_listener(kind, data):
            if kind == "tool_done" and isinstance(data, dict):
                emitted_tool_events.append(data)

        agent.on_stream = stream_listener

        _thinking, reply, _usage = await agent.chat("進行調研任務")
        assert "完成任務輸出" in reply
        emitted_tool_results = [ev.get("result", "") for ev in emitted_tool_events]
        assert any("系統提醒：調研收斂" in out for out in emitted_tool_results)
        assert any("調研上限攔截" in out for out in emitted_tool_results)
        blocked_events = [ev for ev in emitted_tool_events if ev.get("status") == "web_limit_blocked"]
        assert len(blocked_events) == 1
        assert blocked_events[0].get("arguments") == '{"query": "q_11"}'

    asyncio.run(_test())


def test_agent_blocks_truncated_chat_completion_tool_call_with_valid_json(monkeypatch):
    """驗證 ChatCompletions 在 finish_reason='length' 且累積參數為合法 JSON 時，Agent 絕不執行該工具。"""

    async def _test():
        from types import SimpleNamespace

        from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
        from pocket_agent.engines.factory import EngineFactory

        chunk_tc = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_trunc",
                                function=SimpleNamespace(name="read_file", arguments='{"path": "valid.txt"}'),
                            )
                        ],
                        content=None,
                        reasoning_content=None,
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        chunk_len = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(tool_calls=None, content=None, reasoning_content=None),
                    finish_reason="length",
                )
            ],
            usage=None,
        )

        class _FakeStream:
            def __aiter__(self):
                async def _g():
                    yield chunk_tc
                    yield chunk_len

                return _g()

            async def close(self):
                pass

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=_FakeStream())
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        engine = StandardChatCompletionsEngine(client=mock_client, model="gemini-pro")
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: engine)

        fs_spy = MagicMock(return_value="should not run")
        monkeypatch.setattr("pocket_agent.core.agent.call_fs_tool", fs_spy)

        agent = Agent(client=mock_client, mcp=mock_mcp, model="gemini-pro", provider="gemini")
        await agent.chat("測試截斷工具呼叫")

        fs_spy.assert_not_called()

    asyncio.run(_test())


def test_divergence_guard_warns_and_stops():
    """驗證 DivergenceGuard 於連續 2 次重複時警告、連續 3 次重複時中止。"""
    from pocket_agent.core.guards import DivergenceGuard

    guard = DivergenceGuard(warn_threshold=2, stop_threshold=3)
    call_a = [{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 1}'}]
    call_a_reordered = [{"name": "read_file", "arguments": '{"start_line": 1, "path": "a.py"}'}]
    call_b = [{"name": "read_file", "arguments": '{"path": "b.py"}'}]

    assert guard.observe_round(call_a) == "ok"
    assert guard.observe_round(call_a_reordered) == "warn"
    assert guard.observe_round(call_a) == "stop"
    assert guard.observe_round(call_b) == "ok"


def test_instructions_static_prefix_invariant_across_queries():
    """驗證不同 query 與權限狀態下，_instructions() 的靜態核心前綴保持位元組一致。"""
    mock_client = MagicMock()
    mock_mcp = MagicMock()
    agent = Agent(client=mock_client, mcp=mock_mcp, model="gpt-5", system_prompt="CORE_SYSTEM_RULE")

    inst_1 = agent._instructions("query one", repo_map_str="MAP_A", skills_prompt="SKILLS_A")
    agent.accept_edits = True
    inst_2 = agent._instructions("query two", repo_map_str="MAP_B", skills_prompt="SKILLS_B")

    anchor = "CORE_SYSTEM_RULE"
    assert anchor in inst_1 and anchor in inst_2
    prefix_1 = inst_1.split(anchor, 1)[0] + anchor
    prefix_2 = inst_2.split(anchor, 1)[0] + anchor
    assert prefix_1 == prefix_2


def test_agent_not_found_probe_emits_not_found_status_and_avoids_error_bailout(monkeypatch):
    """連續兩輪 [NOT_FOUND] 探測應發出 status='not_found' 且不觸發連續錯誤熔斷。"""

    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no == 1:
                return [
                    EventToolCallStart("c1", "list_dir"),
                    EventToolCallDone("c1", "list_dir", '{"path": ".generate-system-docs"}'),
                ]
            if round_no == 2:
                return [
                    EventToolCallStart("c2", "read_file"),
                    EventToolCallDone("c2", "read_file", '{"path": "optional.yml"}'),
                ]
            return [EventText("已確認選用設定不存在，採用預設值。")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)

        def fake_fs(name, args, on_confirm, workspace_dirs=None):
            if name == "list_dir":
                return "[NOT_FOUND] 目錄不存在：.generate-system-docs"
            return "[NOT_FOUND] 檔案不存在：optional.yml"

        monkeypatch.setattr("pocket_agent.core.agent.call_fs_tool", fake_fs)

        events: list[tuple[str, object]] = []
        agent = Agent(client=mock_client, mcp=mock_mcp, model="test-model", provider="openai")
        agent.on_stream = lambda kind, data: events.append((kind, data))

        _thinking, reply, _usage = await agent.chat("分析專案")

        done_events = [data for kind, data in events if kind == "tool_done" and isinstance(data, dict)]
        assert len(done_events) == 2
        assert all(ev.get("ok") is True and ev.get("status") == "not_found" for ev in done_events)
        assert len(mock_engine.received_tools[2]) > 0
        expected_out = "[NOT_FOUND] 目錄不存在：.generate-system-docs"
        assert any(
            isinstance(item, dict) and expected_out in str(item.get("output", ""))
            for item in mock_engine.received_messages[1]
        )
        assert "已確認選用設定不存在，採用預設值。" in reply

    asyncio.run(_test())


def test_agent_accept_edits_overwrite_required_avoids_bailout_and_recovers(tmp_path, monkeypatch):
    """Accept-edits 模式下連續漏帶 overwrite=true 應發出 overwrite_required 且不觸發錯誤熔斷。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "file_a.md").write_text("old a", encoding="utf-8")
    (tmp_path / "file_b.md").write_text("old b", encoding="utf-8")

    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no == 1:
                return [
                    EventToolCallStart("c1", "write_to_file"),
                    EventToolCallDone("c1", "write_to_file", json.dumps({"path": "file_a.md", "content": "new a"})),
                ]
            if round_no == 2:
                return [
                    EventToolCallStart("c2", "write_to_file"),
                    EventToolCallDone("c2", "write_to_file", json.dumps({"path": "file_b.md", "content": "new b"})),
                ]
            if round_no == 3:
                return [
                    EventToolCallStart("c3", "write_to_file"),
                    EventToolCallDone(
                        "c3",
                        "write_to_file",
                        json.dumps({"path": "file_a.md", "content": "new a", "overwrite": True}),
                    ),
                ]
            return [EventText("已完成覆寫。")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)

        confirm_mock = MagicMock(return_value=False)
        events: list[tuple[str, object]] = []
        agent = Agent(client=mock_client, mcp=mock_mcp, model="test-model", provider="openai")
        agent.accept_edits = True
        agent.on_confirm = confirm_mock
        agent.on_stream = lambda kind, data: events.append((kind, data))

        _thinking, reply, _usage = await agent.chat("覆寫檔案")

        assert "已完成覆寫。" in reply
        assert "overwrite=true" in mock_engine.received_instructions[0]
        assert len(mock_engine.received_tools[2]) > 0
        done_events = [data for kind, data in events if kind == "tool_done" and isinstance(data, dict)]
        assert len(done_events) == 3
        assert done_events[0]["ok"] is True and done_events[0]["status"] == "overwrite_required"
        assert done_events[1]["ok"] is True and done_events[1]["status"] == "overwrite_required"
        assert done_events[2]["ok"] is True and done_events[2]["status"] == "ok"
        assert (tmp_path / "file_a.md").read_text(encoding="utf-8") == "new a"
        assert (tmp_path / "file_b.md").read_text(encoding="utf-8") == "old b"
        assert agent.activity.get_file_changes()["modified"] == ["file_a.md"]
        confirm_mock.assert_not_called()

    asyncio.run(_test())


def test_agent_manual_confirm_overwrites_existing_file_in_single_round(tmp_path, monkeypatch):
    """手動確認模式下（accept_edits=False）未帶 overwrite=true 寫入既有檔案應單輪確認並覆寫成功。"""
    monkeypatch.chdir(tmp_path)
    doc = tmp_path / "docs" / "architecture" / "architecture-generated.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("old doc", encoding="utf-8")

    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no == 1:
                return [
                    EventToolCallStart("c1", "write_to_file"),
                    EventToolCallDone(
                        "c1",
                        "write_to_file",
                        json.dumps({"path": "docs/architecture/architecture-generated.md", "content": "new doc"}),
                    ),
                ]
            return [EventText("已更新架構文件。")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)

        confirm_prompts: list[str] = []
        events: list[tuple[str, object]] = []
        agent = Agent(client=mock_client, mcp=mock_mcp, model="test-model", provider="openai")
        agent.accept_edits = False
        agent.on_confirm = lambda msg: (confirm_prompts.append(msg), True)[1]
        agent.on_stream = lambda kind, data: events.append((kind, data))

        _thinking, reply, _usage = await agent.chat("更新架構文件")

        assert "已更新架構文件。" in reply
        assert confirm_prompts == ["覆寫既有檔案：docs/architecture/architecture-generated.md"]
        assert doc.read_text(encoding="utf-8") == "new doc"
        done_events = [data for kind, data in events if kind == "tool_done" and isinstance(data, dict)]
        assert len(done_events) == 1
        assert done_events[0]["ok"] is True
        assert done_events[0]["status"] == "ok"
        assert "docs/architecture/architecture-generated.md" in agent.activity.get_file_changes()["modified"]

    asyncio.run(_test())


def test_agent_preserves_intermediate_assistant_text_across_tool_rounds(tmp_path, monkeypatch):
    """多輪工具迴圈中模型於工具呼叫前輸出的文字應保留在下一輪輸入與對話歷史中。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")

    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no == 1:
                return [
                    EventText("已載入規則，先讀取筆記檔案。"),
                    EventToolCallStart("c1", "read_file"),
                    EventToolCallDone("c1", "read_file", json.dumps({"path": "note.txt"})),
                ]
            return [EventText("已完成檢查。")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)

        agent = Agent(client=mock_client, mcp=mock_mcp, model="test-model", provider="openai")
        _thinking, reply, _usage = await agent.chat("檢視筆記")

        assert "已完成檢查。" in reply
        assert len(mock_engine.received_messages) == 2
        round2_roles = [m.get("role") or m.get("type") for m in mock_engine.received_messages[1]]
        assert round2_roles == ["user", "assistant", "function_call", "function_call_output"]
        assert mock_engine.received_messages[1][1]["content"] == "已載入規則，先讀取筆記檔案。"
        history_contents = [m.get("content") for m in agent.history if m.get("role") == "assistant"]
        assert "已載入規則，先讀取筆記檔案。" in history_contents
        assert any("已完成檢查。" in str(c) for c in history_contents)

    asyncio.run(_test())


def test_agent_replace_target_not_found_soft_status_avoids_error_bailout(tmp_path, monkeypatch):
    """replace_file_content 連續兩輪回傳 [TARGET_NOT_FOUND] 時屬可復原診斷，不應觸發雙錯誤迫停。"""
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample.py"
    sample.write_text("line\n" * 44 + "gamma = 1\n", encoding="utf-8")

    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no <= 2:
                return [
                    EventToolCallStart(f"c{round_no}", "replace_file_content"),
                    EventToolCallDone(
                        f"c{round_no}",
                        "replace_file_content",
                        json.dumps(
                            {
                                "path": "sample.py",
                                "start_line": 1,
                                "end_line": 2,
                                "target": "gamma = 1",
                                "replacement": "gamma = 2",
                            }
                        ),
                    ),
                ]
            if round_no == 3:
                return [
                    EventToolCallStart("c3", "replace_file_content"),
                    EventToolCallDone(
                        "c3",
                        "replace_file_content",
                        json.dumps(
                            {
                                "path": "sample.py",
                                "start_line": 40,
                                "end_line": 46,
                                "target": "gamma = 1",
                                "replacement": "gamma = 2",
                            }
                        ),
                    ),
                ]
            return [EventText("已完成替換。")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)

        events: list[tuple[str, object]] = []
        agent = Agent(client=mock_client, mcp=mock_mcp, model="test-model", provider="openai")
        agent.accept_edits = True
        agent.on_stream = lambda kind, data: events.append((kind, data))

        _thinking, reply, _usage = await agent.chat("更新 gamma")

        assert "已完成替換。" in reply
        assert mock_engine.call_count == 4
        assert "gamma = 2" in sample.read_text(encoding="utf-8")
        done_events = [data for kind, data in events if kind == "tool_done" and isinstance(data, dict)]
        assert len(done_events) == 3
        assert done_events[0]["ok"] is True and done_events[0]["status"] == "target_not_found"
        assert done_events[1]["ok"] is True and done_events[1]["status"] == "target_not_found"
        assert done_events[2]["ok"] is True and done_events[2]["status"] == "ok"

    asyncio.run(_test())


def test_agent_auto_allows_current_workspace_scratch_but_gates_sensitive_session(tmp_path, monkeypatch):
    """非敏感會話下寫入目前工作區 scratch_dir 應免確認放行；專案檔與敏感會話仍須確認。"""
    from pocket_agent.system.paths import scratch_dir

    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs").mkdir()

    async def _test():
        mock_client = MagicMock()
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []

        scratch_target = scratch_dir() / "assess" / "assess.md"
        repo_target = tmp_path / "docs" / "out.md"

        def _round_fn(round_no, _items, _inst, _tools):
            if round_no == 1:
                return [
                    EventToolCallStart("c1", "write_to_file"),
                    EventToolCallDone(
                        "c1",
                        "write_to_file",
                        json.dumps({"path": str(scratch_target), "content": "scratch report"}),
                    ),
                    EventToolCallStart("c2", "write_to_file"),
                    EventToolCallDone(
                        "c2",
                        "write_to_file",
                        json.dumps({"path": str(repo_target), "content": "repo doc"}),
                    ),
                ]
            if round_no == 2:
                return [EventText("第一輪完成。")]
            if round_no == 3:
                return [
                    EventToolCallStart("c3", "write_to_file"),
                    EventToolCallDone(
                        "c3",
                        "write_to_file",
                        json.dumps({"path": str(scratch_target), "content": "sensitive update", "overwrite": True}),
                    ),
                ]
            return [EventText("敏感會話完成。")]

        mock_engine = _ScriptedEngine(_round_fn)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: mock_engine)

        confirm_prompts: list[str] = []
        agent = Agent(client=mock_client, mcp=mock_mcp, model="test-model", provider="openai")
        agent.accept_edits = False
        agent.on_confirm = lambda msg: (confirm_prompts.append(msg), True)[1]

        _, reply1, _ = await agent.chat("撰寫評估與專案文件")
        assert "第一輪完成。" in reply1
        assert scratch_target.read_text(encoding="utf-8") == "scratch report"
        assert repo_target.read_text(encoding="utf-8") == "repo doc"
        assert len(confirm_prompts) == 1
        assert "out.md" in confirm_prompts[0]

        confirm_prompts.clear()
        agent.is_sensitive_session = True
        _, reply2, _ = await agent.chat("敏感模式寫入暫存檔")
        assert "敏感會話完成。" in reply2
        assert scratch_target.read_text(encoding="utf-8") == "sensitive update"
        assert len(confirm_prompts) == 1

    asyncio.run(_test())


def test_agent_consecutive_tool_errors_breaker(monkeypatch):
    """驗證連續兩輪工具全部失敗時，tool_consecutive_all_errors 能正確累計並觸發熔斷。"""

    def _round_fn(round_no, _items, _inst, _tools):
        if round_no <= 2:
            return [
                EventToolCallStart(f"call_{round_no}", "failing_tool"),
                EventToolCallDone(f"call_{round_no}", "failing_tool", "{}"),
            ]
        return [EventText("工具故障，建議手動排查。")]

    engine = _ScriptedEngine(_round_fn, model="test-breaker")
    mock_mcp = MagicMock()
    mock_mcp.openai_tools.return_value = []
    mock_mcp.call = AsyncMock(return_value="[ERROR] command failed with exit code 1")

    agent = Agent(
        client=MagicMock(),
        mcp=mock_mcp,
        model="test-model",
        max_tool_rounds=5,
        provider="openai",
    )
    monkeypatch.setattr(Agent, "engine", property(lambda self: engine))

    _thinking, reply, _usage = asyncio.run(agent.chat("請執行測試"))
    assert "工具故障，建議手動排查" in reply
    assert engine.call_count == 3

    third_turn_msgs = engine.received_messages[2]
    last_user_msg = third_turn_msgs[-1]
    assert last_user_msg["role"] == "user"
    assert "工具連續回傳錯誤" in last_user_msg["content"]
    assert "不要再呼叫工具" in last_user_msg["content"]


def test_agent_stream_retry_receives_system_prompt(monkeypatch):
    """驗證串流失敗重試時，[System Error] 提示訊息確實注入到了重試請求的 input_items 中。"""

    def _round_fn(round_no, _items, _inst, _tools):
        if round_no == 1:
            raise RuntimeError("Temporary network timeout")
        return [EventText("重試後成功回覆。")]

    engine = _ScriptedEngine(_round_fn, model="test-retry")
    mock_mcp = MagicMock()
    mock_mcp.openai_tools.return_value = []
    agent = Agent(
        client=MagicMock(),
        mcp=mock_mcp,
        model="test-model",
        max_tool_rounds=3,
        provider="openai",
    )
    agent.stream_retry_base_sec = 0.0
    monkeypatch.setattr(Agent, "engine", property(lambda self: engine))

    _thinking, reply, _usage = asyncio.run(agent.chat("測試串流重試"))
    assert reply == "重試後成功回覆。"
    assert engine.call_count == 2

    second_attempt_msgs = engine.received_messages[1]
    system_errors = [m for m in second_attempt_msgs if "[System Error]" in str(m.get("content"))]
    assert len(system_errors) == 1
    assert "Temporary network timeout" in system_errors[0]["content"]


def test_divergence_guard_detects_overlapping_rereads_and_resets_on_edit():
    """驗證 DivergenceGuard 能偵測微調行號的重疊重讀並於編輯後重設計數。"""
    from pocket_agent.core.guards import DivergenceGuard

    guard = DivergenceGuard(redundant_read_warn=3, redundant_read_stop=5)
    assert (
        guard.observe_round([{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 1, "end_line": 100}'}])
        == "ok"
    )
    assert (
        guard.observe_round(
            [{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 101, "end_line": 200}'}]
        )
        == "ok"
    )

    assert (
        guard.observe_round([{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 1, "end_line": 95}'}])
        == "ok"
    )
    assert (
        guard.observe_round([{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 5, "end_line": 110}'}])
        == "ok"
    )
    assert (
        guard.observe_round([{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 1, "end_line": 105}'}])
        == "warn"
    )
    assert guard.last_trigger_kind == "redundant_read"
    assert guard.last_redundant_paths == ["a.py"]

    assert (
        guard.observe_round(
            [
                {
                    "name": "replace_file_content",
                    "arguments": '{"path": "a.py", "target": "x", "replacement": "y"}',
                }
            ]
        )
        == "ok"
    )
    assert (
        guard.observe_round([{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 1, "end_line": 100}'}])
        == "ok"
    )

    for i in range(4):
        res = guard.observe_round(
            [{"name": "read_file", "arguments": f'{{"path": "a.py", "start_line": 1, "end_line": {90 + i}}}'}]
        )
        assert res in ("ok", "warn")
    assert (
        guard.observe_round([{"name": "read_file", "arguments": '{"path": "a.py", "start_line": 1, "end_line": 99}'}])
        == "stop"
    )
    assert guard.last_trigger_kind == "redundant_read"
    assert guard.last_redundant_paths == ["a.py"]


def test_collaborators_instructions_and_checkpoint_direct(tmp_path, monkeypatch):
    """直接驗證拆出後的 build_agent_instructions 與 write_research_checkpoint 行為。"""
    from pocket_agent.core.checkpoints import write_research_checkpoint
    from pocket_agent.core.instructions import build_agent_instructions

    fake_scratch = tmp_path / "scratch"
    monkeypatch.setattr("pocket_agent.system.paths.scratch_dir", lambda cwd=None: fake_scratch)

    inst = build_agent_instructions(
        system_prompt="SYS_CORE",
        accept_edits=True,
        repo_map_str="REPO_MAP",
        cwd=tmp_path,
    )
    assert "SYS_CORE" in inst
    assert "Accept-edits mode" in inst
    assert "REPO_MAP" in inst

    ckpt_path, count = write_research_checkpoint(
        [{"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": '{"path": "a.py"}'}],
        "Timeout",
        filename="direct_ckpt.md",
    )
    assert count == 1
    assert ckpt_path is not None and ckpt_path.is_file()
    assert "Timeout" in ckpt_path.read_text(encoding="utf-8")


def test_build_tools_annotates_always_confirm_mcp_tools_with_runtime_gate():
    create_pr_schema = {
        "type": "function",
        "name": "mcp__github__github_create_pr",
        "description": "Create a Pull Request.",
        "parameters": {"type": "object", "properties": {}},
    }
    list_prs_schema = {
        "type": "function",
        "name": "mcp__github__github_list_prs",
        "description": "List Pull Requests.",
        "parameters": {"type": "object", "properties": {}},
        "_is_safe_read": True,
    }
    mock_mcp = MagicMock(spec=MCPManager)
    mock_mcp.openai_tools.return_value = [create_pr_schema, list_prs_schema]
    mock_mcp.list_lazy_activatable_servers.return_value = []

    agent = Agent(client=MagicMock(), mcp=mock_mcp, model="gpt-6.2-sol", provider="openai")

    built_first = {t["name"]: t for t in agent._build_tools() if "name" in t}
    built_second = {t["name"]: t for t in agent._build_tools() if "name" in t}

    create_desc = built_first["mcp__github__github_create_pr"]["description"]
    list_desc = built_first["mcp__github__github_list_prs"]["description"]
    assert "[Runtime Confirmation Gate:" in create_desc
    assert "[Runtime Confirmation Gate:" not in list_desc
    assert create_pr_schema["description"] == "Create a Pull Request."
    assert built_second["mcp__github__github_create_pr"]["description"].count("[Runtime Confirmation Gate:") == 1

    inst = agent._instructions(repo_map_str="", skills_prompt="")
    assert "[確認閘門機制]" in inst
    assert "[Runtime Confirmation Gate:" in inst


def test_agent_run_loop_does_not_auto_continue_on_unexpected_eof_and_blocks_partial_tools(monkeypatch):
    """unexpected_eof 不得誤觸發輸出上限自動續接，且若同輪含已完成工具亦應阻斷派發。"""

    async def _test():
        # 1. unexpected_eof preserves partial text and does not re-send
        def _eof_round(_round_no, _items, _inst, _tools):
            return [EventText("部分回覆文字"), EventIncomplete(reason="unexpected_eof")]

        eof_engine = _ScriptedEngine(_eof_round)
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: eof_engine)
        agent = Agent(client=MagicMock(), mcp=mock_mcp, model="test-model", provider="openai")

        _, reply, _ = await agent.chat("測試 EOF 不續接")
        assert reply == "部分回覆文字"
        assert eof_engine.call_count == 1

        # 2. length still triggers auto-continuation (control group)
        def _len_round(round_no, _items, _inst, _tools):
            if round_no == 1:
                return [EventText("第一段"), EventIncomplete(reason="length")]
            return [EventText("第二段")]

        len_engine = _ScriptedEngine(_len_round)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: len_engine)
        agent2 = Agent(client=MagicMock(), mcp=mock_mcp, model="test-model", provider="openai")

        _, reply2, _ = await agent2.chat("測試 length 自動續接")
        assert reply2 == "第一段第二段"
        assert len_engine.call_count == 2
        assert any("輸出長度上限被截斷" in str(m.get("content", "")) for m in len_engine.received_messages[1])

        # 3. Completed tool #1 followed by unexpected_eof (e.g. tool #2 truncated) must NOT execute tool #1
        def _partial_multi_tool(_round_no, _items, _inst, _tools):
            return [
                EventToolCallStart("c1", "read_file"),
                EventToolCallDone("c1", "read_file", '{"path": "a.txt"}'),
                EventToolCallStart("c2", "read_file"),
                EventIncomplete(reason="unexpected_eof"),
            ]

        tool_engine = _ScriptedEngine(_partial_multi_tool)
        fs_spy = MagicMock(return_value="should not run")
        monkeypatch.setattr("pocket_agent.core.agent.call_fs_tool", fs_spy)
        monkeypatch.setattr(EngineFactory, "create", lambda *args, **kwargs: tool_engine)
        agent3 = Agent(client=MagicMock(), mcp=mock_mcp, model="test-model", provider="openai")

        await agent3.chat("測試多工具中斷阻斷")
        fs_spy.assert_not_called()

    asyncio.run(_test())


def test_agent_stream_retry_skips_system_error_for_transient_transport_errors(monkeypatch):
    """TimeoutError / httpx.ReadTimeout / ConnectionError / 503 重試時不應注入 [System Error] 破壞 Prompt Cache。"""
    import httpx

    class _Fake503Error(Exception):
        status_code = 503

    for transient_exc in (
        TimeoutError("LLM stream idle timeout: no meaningful event received within 120s"),
        httpx.ReadTimeout("timed out"),
        ConnectionError("connection reset"),
        _Fake503Error("service unavailable"),
    ):

        def _round_fn(round_no, _items, _inst, _tools, exc=transient_exc):
            if round_no == 1:
                raise exc
            return [EventText("重試成功。")]

        engine = _ScriptedEngine(_round_fn, model="test-transport-retry")
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []
        agent = Agent(
            client=MagicMock(),
            mcp=mock_mcp,
            model="test-model",
            max_tool_rounds=3,
            provider="openai",
        )
        agent.stream_retry_base_sec = 0.0
        monkeypatch.setattr(Agent, "engine", property(lambda self: engine))

        _thinking, reply, _usage = asyncio.run(agent.chat("測試傳輸重試"))
        assert reply == "重試成功。"
        assert engine.call_count == 2
        second_attempt_msgs = engine.received_messages[1]
        assert not any("[System Error]" in str(m.get("content")) for m in second_attempt_msgs)

    # 非暫時性錯誤仍應正常分類為 False（維持現有行為）
    assert BaseEngine.is_transient_transport_error(RuntimeError("generic error")) is False


def test_agent_run_loop_uses_resolved_stream_idle_timeout(monkeypatch):
    """Agent._run_loop 應依有效推理強度與參數呼叫 resolve_stream_idle_timeout。"""

    def _round_fn(_round_no, _items, _inst, _tools):
        return [EventText("ok")]

    engine = _ScriptedEngine(_round_fn, model="gpt-6.3-astra")
    resolve_calls: list[tuple[str | None, object]] = []
    engine.resolve_stream_idle_timeout = lambda reasoning_effort=None, reasoning_param=None: (
        resolve_calls.append((reasoning_effort, reasoning_param)) or 300.0
    )

    recorded_timeouts: list[float | None] = []
    orig_iter = __import__("pocket_agent.engines.base", fromlist=["iter_stream_with_idle_timeout"])

    async def _spy_iter(stream, idle_timeout_sec, **kwargs):
        recorded_timeouts.append(idle_timeout_sec)
        async for ev in orig_iter.iter_stream_with_idle_timeout(stream, idle_timeout_sec, **kwargs):
            yield ev

    monkeypatch.setattr("pocket_agent.core.agent.iter_stream_with_idle_timeout", _spy_iter)

    mock_mcp = MagicMock()
    mock_mcp.openai_tools.return_value = []
    agent = Agent(
        client=MagicMock(),
        mcp=mock_mcp,
        model="gpt-6.3-astra",
        reasoning_effort="high",
        provider="openai",
    )
    monkeypatch.setattr(Agent, "engine", property(lambda self: engine))

    _thinking, reply, _usage = asyncio.run(agent.chat("測試逾時解析"))
    assert reply == "ok"
    assert len(resolve_calls) == 1
    assert resolve_calls[0][0] == "high"
    assert recorded_timeouts == [300.0]


def test_format_error_summary_expands_cause_chain():
    """format_error_summary 應展開 __cause__ 鏈，且 OpenRouterEngine 非 JSON 錯誤亦沿用。"""
    import httpx
    from openai import APIConnectionError

    from pocket_agent.engines.openrouter_engine import OpenRouterEngine

    base_engine = BaseEngine(client=MagicMock(), model="gpt-6.3-astra")
    or_engine = OpenRouterEngine(client=MagicMock(), model="openai/gpt-5")

    plain_exc = RuntimeError("simple failure")
    assert base_engine.format_error_summary(plain_exc) == "simple failure"

    req = httpx.Request("POST", "https://chatgpt.com/backend-api/codex/responses")
    root = RuntimeError("socket reset by peer")
    proto = httpx.RemoteProtocolError("Server disconnected without sending a response.")
    proto.__cause__ = root
    conn_exc = APIConnectionError(request=req)
    conn_exc.__cause__ = proto

    summary = base_engine.format_error_summary(conn_exc)
    assert "Connection error." in summary
    assert "caused by RemoteProtocolError: Server disconnected without sending a response." in summary
    assert "<- RuntimeError: socket reset by peer" in summary
    assert or_engine.format_error_summary(conn_exc) == summary


def test_round_limit_notice_not_duplicated_on_stream_retry(monkeypatch):
    """最後一輪遭遇串流重試時，輪次上限通知僅應注入一次且工具清單維持清空。"""

    def _round_fn(round_no, _items, _inst, _tools):
        if round_no == 1:
            return [
                EventToolCallStart("c1", "read_file"),
                EventToolCallDone("c1", "read_file", '{"path": "a.txt"}'),
            ]
        if round_no == 2:
            raise ConnectionError("transient disconnect")
        return [EventText("最終收斂摘要。")]

    engine = _ScriptedEngine(_round_fn, model="gpt-6.3-astra")
    mock_mcp = MagicMock()
    mock_mcp.openai_tools.return_value = []
    monkeypatch.setattr("pocket_agent.core.agent.call_fs_tool", lambda *args, **kwargs: "file ok")

    agent = Agent(
        client=MagicMock(),
        mcp=mock_mcp,
        model="gpt-6.3-astra",
        max_tool_rounds=2,
        provider="openai",
    )
    agent.stream_retry_base_sec = 0.0
    monkeypatch.setattr(Agent, "engine", property(lambda self: engine))

    _thinking, reply, _usage = asyncio.run(agent.chat("檢視專案"))
    assert reply == "最終收斂摘要。"
    assert engine.call_count == 3
    assert engine.received_tools[1] == []
    assert engine.received_tools[2] == []
    limit_notices = [
        m
        for m in engine.received_messages[2]
        if isinstance(m, dict) and "[系統通知] 本階段已達工具呼叫輪次上限" in str(m.get("content", ""))
    ]
    assert len(limit_notices) == 1
