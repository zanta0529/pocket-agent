"""HistoryCompactor 單元測試：安全切點檢查、原子性替換與無效益降級。"""

import asyncio
from copy import deepcopy
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from pocket_agent.core.agent import Agent
from pocket_agent.core.compaction import CompactionStatus, HistoryCompactor
from pocket_agent.core.context_budget import ContextBudget
from pocket_agent.core.context_pipeline import ContextPipeline
from pocket_agent.engines.base import BaseEngine, EventIncomplete, EventText


class MockSummaryEngine(BaseEngine):
    def __init__(self, summary_output: str = "這是摘要內容", fail: bool = False, incomplete: bool = False):
        super().__init__(client=None, model="mock-model")
        self.summary_output = summary_output
        self.fail = fail
        self.incomplete = incomplete
        self.stream_called = False

    async def stream_chat(self, input_items, instructions, tools, reasoning_param=None, cancel_check=None):
        self.stream_called = True
        if self.fail:
            raise RuntimeError("API 連線失敗")
        yield EventText(self.summary_output)
        if self.incomplete:
            yield EventIncomplete(reason="length")


def _sample_long_history(keep_idx: int = 1) -> list[dict]:
    return [
        {"role": "user", "content": "長篇大論 " * 200},
        {"role": "assistant", "content": "詳細解答 " * 200},
        {"role": "user", "content": "更多資訊 " * 200},
        {"role": "assistant", "content": "更多解答 " * 200},
        {"role": "user", "content": f"保留問題 {keep_idx}"},
        {"role": "assistant", "content": f"保留回答 {keep_idx}"},
    ]


def test_find_safe_split_point_preserves_pairs():
    engine = MockSummaryEngine()
    compactor = HistoryCompactor(engine, keep_recent_messages=2)

    # 構造歷史：2 個 pairs (4 則) + 2 則 user/assistant，共 6 則
    history = [
        {"role": "user", "content": "hello 1"},
        {"role": "assistant", "content": "reply 1"},
        {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "content 1"},
        {"role": "user", "content": "hello 2"},
        {"role": "assistant", "content": "reply 2"},
        {"role": "user", "content": "hello 3"},
        {"role": "assistant", "content": "reply 3"},
    ]

    split_idx = compactor.find_safe_split_point(history)
    assert split_idx > 0

    to_summarize = history[:split_idx]
    # 確保切點前段的 calls 與 outputs 成對
    c_ids = [m["call_id"] for m in to_summarize if m.get("type") == "function_call"]
    o_ids = [m["call_id"] for m in to_summarize if m.get("type") == "function_call_output"]
    assert c_ids == o_ids


def test_compact_history_success():
    async def _test():
        engine = MockSummaryEngine(summary_output="客觀摘要：使用者要求修復 Bug，已完成。")
        compactor = HistoryCompactor(engine, keep_recent_messages=2)
        history = _sample_long_history()

        new_hist, status = await compactor.compact_history(history)
        assert status is CompactionStatus.SUCCESS
        assert len(new_hist) == 3  # 1 則摘要 + 2 則保留
        assert "高密度摘要" in new_hist[0]["content"]
        assert new_hist[0].get("is_compaction") is True
        assert "compacted_range" in new_hist[0]
        assert "original_tokens" in new_hist[0]
        assert new_hist[1]["content"] == "保留問題 1"
        assert new_hist[2]["content"] == "保留回答 1"

    asyncio.run(_test())


@pytest.mark.parametrize(
    ("summary_output", "fail", "expected_status"),
    [
        ("這是摘要內容", True, CompactionStatus.FAILED),
        ("長篇摘要 " * 760, False, CompactionStatus.SKIPPED),
        ("", False, CompactionStatus.FAILED),
    ],
)
def test_compact_history_fallback_preserves_history(summary_output: str, fail: bool, expected_status: CompactionStatus):
    """串流失敗、壓縮效益不足或空摘要時，應保持原始歷史並區分原因。"""

    async def _test():
        engine = MockSummaryEngine(summary_output=summary_output, fail=fail)
        compactor = HistoryCompactor(engine, keep_recent_messages=2)
        history = _sample_long_history()
        orig_snapshot = [dict(m) for m in history]

        new_hist, status = await compactor.compact_history(history)
        assert engine.stream_called is True
        assert status is expected_status
        assert new_hist is history
        assert new_hist == orig_snapshot

    asyncio.run(_test())


def test_compact_history_mid_stream_cancel_aborts_cleanly():
    """串流途中收到部分文字後若取消，不得提交半截摘要且必須關閉串流。"""

    async def _test():
        history = _sample_long_history()
        orig_snapshot = [dict(m) for m in history]
        cancelled = False
        stream_entered = False
        stream_closed = False

        class MidStreamCancelEngine(BaseEngine):
            def __init__(self):
                super().__init__(client=None, model="mock-cancel")

            async def stream_chat(self, input_items, instructions, tools, reasoning_param=None, cancel_check=None):
                nonlocal cancelled, stream_entered, stream_closed
                stream_entered = True
                try:
                    yield EventText("這是尚未完成的部分摘要內容")
                    cancelled = True
                    if cancel_check and cancel_check():
                        return
                    yield EventText("後續內容")
                finally:
                    stream_closed = True

        engine_mid_cancel = MidStreamCancelEngine()
        compactor_cancel = HistoryCompactor(engine_mid_cancel, keep_recent_messages=2)
        new_hist, status = await compactor_cancel.compact_history(history, cancel_check=lambda: cancelled)
        assert stream_entered is True
        assert stream_closed is True
        assert status is CompactionStatus.CANCELLED
        assert new_hist is history
        assert new_hist == orig_snapshot

    asyncio.run(_test())


def test_compact_history_session_persistence(tmp_path, monkeypatch):
    from pocket_agent.core import sessions

    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path)
    session_id = "test-compaction-session"
    history = [
        {
            "role": "user",
            "content": "[系統紀錄：較早歷史對話之高密度摘要]\n摘要",
            "is_compaction": True,
            "compacted_range": [0, 4],
            "original_tokens": 1200,
            "compacted_tokens": 150,
        },
        {"role": "user", "content": "保留問題 1"},
        {"role": "assistant", "content": "保留回答 1"},
    ]
    sessions.save_session(session_id, history)
    loaded = sessions.load_session(session_id)
    assert loaded is not None
    loaded_history = loaded["history"]
    assert len(loaded_history) == 3
    assert loaded_history[0]["is_compaction"] is True
    assert loaded_history[0]["compacted_range"] == [0, 4]
    assert loaded_history[0]["original_tokens"] == 1200
    assert loaded_history[0]["compacted_tokens"] == 150


def test_ensure_paired_tool_calls():
    from pocket_agent.core.compaction import ensure_paired_tool_calls

    items = [
        {"role": "user", "content": "hello"},
        # 成對的 call 1
        {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "ok"},
        # 孤立的 call 2 (無 output)
        {"type": "function_call", "call_id": "c2", "name": "read_file", "arguments": "{}"},
        # 孤立的 output 3 (無 call)
        {"type": "function_call_output", "call_id": "c3", "output": "orphan output"},
        {"role": "assistant", "content": "done"},
    ]

    cleaned = ensure_paired_tool_calls(items)
    assert len(cleaned) == 4
    assert cleaned[0]["role"] == "user"
    assert cleaned[1]["call_id"] == "c1"
    assert cleaned[2]["call_id"] == "c1"
    assert cleaned[3]["role"] == "assistant"


@pytest.mark.parametrize("locale", ["zh_TW", "en_US"])
def test_agent_compact_history_and_cli_command(locale: str):
    from pocket_agent.system.i18n import get_locale, set_locale

    async def _test():
        from pocket_agent.frontend.cli.commands.core import CommandContext
        from pocket_agent.frontend.cli.commands.session import CompactCommand

        agent = Agent(client=MagicMock(), mcp=MagicMock(), model="mock-model")
        mock_engine = MockSummaryEngine(summary_output="高密度重點摘要：已完成規劃。")

        with patch.object(Agent, "engine", new_callable=PropertyMock(return_value=mock_engine)):
            agent.history = _sample_long_history(1)

            # 1. 測試 Agent.compact_history 直接更新 agent.history
            status, orig, comp = await agent.compact_history(keep_recent=2)
            assert status is CompactionStatus.SUCCESS
            assert orig > comp
            assert len(agent.history) == 3
            assert "高密度" in agent.history[0]["content"]

            # 2. 測試 CLI CompactCommand 呼叫
            agent.history = _sample_long_history(2)
            renderer = MagicMock()
            ctx = CommandContext(
                agent=agent,
                state=MagicMock(),
                reader=MagicMock(),
                renderer=renderer,
                tools=[],
            )
            cmd = CompactCommand()
            res = await cmd.execute(ctx, "")
            assert res.action == "handled"
            assert len(agent.history) == 3
            summary_item = agent.history[0]
            old_tokens = summary_item["original_tokens"]
            summary_tokens = summary_item["compacted_tokens"]
            saved = old_tokens - summary_tokens
            assert old_tokens == orig and summary_tokens == comp
            last_msg, color = renderer.message.call_args.args
            assert color == "green"
            if locale == "zh_TW":
                assert "整段對話：6 則 → 3 則" in last_msg
                assert f"舊區段（約 {old_tokens:,} tokens）→ 摘要（約 {summary_tokens:,} tokens）" in last_msg
                assert f"釋放約 {saved:,} tokens" in last_msg
            else:
                assert "Whole conversation: 6 → 3 messages" in last_msg
                assert f"older messages (~{old_tokens:,} tokens) → summary (~{summary_tokens:,} tokens)" in last_msg
                assert f"saved ~{saved:,} tokens" in last_msg

            # 3. 測試歷程不足 6 則時提示無需壓縮
            agent.history = [
                {"role": "user", "content": "問題"},
                {"role": "assistant", "content": "回答"},
            ]
            await cmd.execute(ctx, "")
            assert len(agent.history) == 2

    previous_locale = get_locale()
    try:
        set_locale(locale)
        asyncio.run(_test())
    finally:
        set_locale(previous_locale)


@pytest.mark.parametrize(
    ("fail", "expected_key", "expected_color"),
    [
        (True, "session_cmd.compact_generation_failed", "red"),
        (False, "session_cmd.compact_no_gain", "yellow"),
    ],
)
def test_compact_command_distinguishes_generation_failure_from_low_gain(
    fail: bool,
    expected_key: str,
    expected_color: str,
):
    from pocket_agent.frontend.cli.commands.core import CommandContext
    from pocket_agent.frontend.cli.commands.session import CompactCommand
    from pocket_agent.system.i18n import t

    async def _test():
        agent = Agent(client=MagicMock(), mcp=MagicMock(), model="mock-model")
        history = _sample_long_history()
        agent.history = history
        engine = MockSummaryEngine(summary_output="長篇摘要 " * 760, fail=fail)
        renderer = MagicMock()
        ctx = CommandContext(agent=agent, state=MagicMock(), reader=MagicMock(), renderer=renderer, tools=[])

        with patch.object(Agent, "engine", new_callable=PropertyMock, return_value=engine):
            result = await CompactCommand().execute(ctx, "")

        assert result.action == "handled"
        assert engine.stream_called
        assert agent.history is history
        assert t("session_cmd.compact_generation_failed") != t("session_cmd.compact_no_gain")
        renderer.message.assert_called_with(t(expected_key), expected_color)

    asyncio.run(_test())


def test_context_pipeline_discards_incomplete_summary_and_uses_sliding_window():
    async def _test():
        partial_summary = "不應保留的半截摘要"
        engine = MockSummaryEngine(summary_output=partial_summary, incomplete=True)
        pipeline = ContextPipeline(ContextBudget(window=1000, reserve_output=0, safety_margin=0), engine)
        history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"訊息 {i}：" + "背景資料" * 125}
            for i in range(6)
        ] + [{"role": "user" if i % 2 == 0 else "assistant", "content": f"最近訊息 {i}"} for i in range(10)]
        original = list(history)

        result = await pipeline.prepare(list(history), history, instructions="", tools=[], cancel_check=lambda: False)

        assert engine.stream_called
        assert result.overflow_error is None
        assert result.input_items == history
        assert len(history) == 12
        assert history[0] == original[0]
        assert history[1]["role"] == "system"
        assert "對話歷史已被系統自動截斷" in history[1]["content"]
        assert history[2:] == original[-10:]
        assert not any(item.get("is_compaction") or partial_summary in item["content"] for item in history)

    asyncio.run(_test())


def test_agent_run_loop_persists_tool_compact_to_history():
    async def _test():
        agent = Agent(client=MagicMock(), mcp=MagicMock(), model="mock-model")
        mock_engine = MockSummaryEngine(summary_output="摘要")
        big_output = "很長的工具輸出 " * 500
        agent.history = [
            {"role": "user", "content": "查詢檔案"},
            {"type": "function_call", "call_id": "call_old", "name": "read_file", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_old", "output": big_output},
            {"type": "function_call", "call_id": "call_rec1", "name": "read_file", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_rec1", "output": "最近結果 1"},
            {"type": "function_call", "call_id": "call_rec2", "name": "read_file", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_rec2", "output": "最近結果 2"},
        ]

        pipeline = ContextPipeline(ContextBudget(window=1000), mock_engine)
        prep = await pipeline.prepare(
            list(agent.history),
            agent.history,
            instructions="",
            tools=[],
            cancel_check=lambda: False,
        )
        assert prep.overflow_error is None
        assert "[舊工具輸出已清除" in agent.history[2]["output"]

    asyncio.run(_test())


def test_build_operation_ledger_distinguishes_outcomes():
    """驗證結構化操作紀錄能區分成功寫入、使用者拒絕與失敗嘗試，並遵守字元上限。"""
    from pocket_agent.core.compaction import build_operation_ledger

    history = [
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "read_file",
            "arguments": '{"path": "a.py", "start_line": 1, "end_line": 20}',
        },
        {"type": "function_call_output", "call_id": "c1", "output": "content"},
        {
            "type": "function_call",
            "call_id": "c2",
            "name": "write_to_file",
            "arguments": '{"path": "b.py", "overwrite": false}',
        },
        {"type": "function_call_output", "call_id": "c2", "output": "[SUCCESS] 成功寫入檔案 b.py"},
        {"type": "function_call", "call_id": "c3", "name": "run_command", "arguments": '{"command": "pytest"}'},
        {"type": "function_call_output", "call_id": "c3", "output": "[使用者拒絕執行此指令]"},
        {"type": "function_call", "call_id": "c4", "name": "replace_file_content", "arguments": '{"path": "a.py"}'},
        {"type": "function_call_output", "call_id": "c4", "output": "[ERROR] 找不到指定的 target 字串"},
    ]
    ledger = build_operation_ledger(history, max_chars=500)
    assert "b.py" in ledger
    assert "a.py" in ledger
    assert "使用者拒絕" in ledger
    assert "失敗之工具" in ledger
    assert len(ledger) <= 500


def test_context_pipeline_rescues_short_history_with_old_images_and_long_text():
    """少於 14 則訊息但單則舊訊息過大時，Stage 3.5 應剝除舊圖／截斷舊文解除死鎖。"""

    async def _test():
        engine = MockSummaryEngine()
        # effective_input_budget = 2000
        pipeline = ContextPipeline(ContextBudget(window=2000, reserve_output=0, safety_margin=0), engine)
        history = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "舊問題 " * 500},
                    {"type": "input_image", "image_url": "data:image/png;base64,OLDIMG"},
                    {"type": "input_image", "image_url": "data:image/png;base64,OLDIMG2"},
                ],
            },
            {"role": "assistant", "content": "舊回答 " * 1_500},
            {"role": "user", "content": "最新精簡提問"},
        ]

        res = await pipeline.prepare(list(history), history, instructions="", tools=[], cancel_check=lambda: False)
        assert res.overflow_error is None
        assert res.estimated_tokens <= 2000
        assert history[-1]["content"] == "最新精簡提問"

    asyncio.run(_test())


def test_agent_budget_overflow_rolls_back_input_without_stopped_marker(monkeypatch):
    """不可縮減超限時，應回滾失敗提問、不寫入錯誤回覆進 history，且不得誤報已由使用者停止。"""

    async def _test():
        agent = Agent(client=MagicMock(), mcp=MagicMock(), model="test-model")
        agent._budget = ContextBudget(window=1000, reserve_output=0, safety_margin=0)
        monkeypatch.setattr(agent, "_resolve_budget", lambda **_kw: agent._budget)
        agent.history = [{"role": "user", "content": "先前問題"}, {"role": "assistant", "content": "先前回答"}]
        hist_snapshot = list(agent.history)

        giant_prompt = "超長單次提問 " * 2_000
        _, reply, usage_str = await agent.chat(giant_prompt)

        assert "上下文預算防護" in reply
        assert "⏹ 已由使用者停止" not in reply
        assert usage_str == ""
        assert agent.history == hist_snapshot

    asyncio.run(_test())


def test_auto_route_syncs_initial_compaction_to_agent_history(monkeypatch):
    """Auto-Route Planner 第一輪觸發工具輸出壓縮時，結果應同步至 agent.history 避免下輪繼續累積。"""
    from pocket_agent.core.routing import AutoRouteConfig, RoleModelConfig
    from pocket_agent.system.constants import PROVIDER_GEMINI

    async def _test():
        class _MiniEngine(BaseEngine):
            def context_window(self) -> int:
                return 12_000

            async def stream_chat(
                self, input_items, instructions, tools, reasoning_param=None, cancel_check=None, **_kw
            ):
                yield EventText("ok")

        eng = _MiniEngine(client=None, model="gemini-4-neon")
        agent = Agent(client=MagicMock(), mcp=MagicMock(), model="gemini-4-neon", provider=PROVIDER_GEMINI)
        agent.auto_route = AutoRouteConfig(
            provider=PROVIDER_GEMINI,
            planner=RoleModelConfig("gemini-4-neon", "high"),
            executor=RoleModelConfig("gemini-4-neon", "low"),
        )
        monkeypatch.setattr(agent, "get_engine_for_model", lambda _m=None: eng)
        big = "資料內容 " * 3_500
        agent.history = [
            {"role": "user", "content": "問題 1"},
            {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": big},
            {"type": "function_call", "call_id": "c2", "name": "read_file", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c2", "output": "recent1"},
            {"type": "function_call", "call_id": "c3", "name": "read_file", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c3", "output": "recent2"},
        ]

        _, reply, _ = await agent.chat("繼續")
        assert reply == "ok"
        assert "[舊工具輸出已清除" in agent.history[2]["output"]

    asyncio.run(_test())


def test_context_pipeline_rescue_truncates_long_text_before_dropping_messages():
    """Stage 3.5 應先截斷超長純文字（Pass B）並保留訊息脈絡，而非直接跳過並由 Pass C 整則刪除。"""

    async def _test():
        engine = MockSummaryEngine()
        pipeline = ContextPipeline(ContextBudget(window=3_000, reserve_output=0, safety_margin=0), engine)
        history = [
            {"role": "user", "content": "開頭問題"},
            {"role": "assistant", "content": "X" * 12_000},
            {"role": "user", "content": "最新提問"},
        ]

        res = await pipeline.prepare(list(history), history, instructions="", tools=[], cancel_check=lambda: False)
        assert res.overflow_error is None
        assert res.estimated_tokens <= 3_000
        assert len(history) == 3
        assert history[0]["content"] == "開頭問題"
        assert "[中間已截斷" in history[1]["content"]
        assert history[2]["content"] == "最新提問"

    asyncio.run(_test())


def test_agent_budget_overflow_rolls_back_even_after_stage3_sliding_window(monkeypatch):
    """即使 Stage 3 已先縮減訊息數，Stage 4 仍超限攔截時也應完整回滾至本輪送出前的 history，並支援多語系。"""
    from pocket_agent.system.i18n import get_locale, set_locale

    async def _test():
        agent = Agent(client=MagicMock(), mcp=MagicMock(), model="test-model")
        agent._budget = ContextBudget(window=1_000, reserve_output=0, safety_margin=0)
        monkeypatch.setattr(agent, "_resolve_budget", lambda **_kw: agent._budget)
        agent.history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(16)]
        hist_snapshot = [dict(m) for m in agent.history]

        prev_locale = get_locale()
        try:
            set_locale("en_US")
            _, reply, usage_str = await agent.chat("超長單次提問 " * 2_000)
        finally:
            set_locale(prev_locale)

        assert "Context Budget Guard" in reply
        assert usage_str == ""
        assert agent.history == hist_snapshot

    asyncio.run(_test())


def test_build_operation_ledger_includes_only_successful_fetched_urls_and_respects_cap():
    """操作帳本僅列入實際讀取成功的網頁 URL，排除 search_web 查詢網址與失敗 URL，並遵守筆數／字元上限。"""
    from pocket_agent.core.compaction import build_operation_ledger
    from pocket_agent.system.constants import COMPACTION_LEDGER_MAX_URLS

    history = [
        {
            "type": "function_call",
            "call_id": "s1",
            "name": "search_web",
            "arguments": '{"query": "pour over coffee recipe very long search query"}',
        },
        {"type": "function_call_output", "call_id": "s1", "output": "搜尋結果摘要"},
        {
            "type": "function_call",
            "call_id": "u_ok",
            "name": "read_url_content",
            "arguments": '{"url": "https://example.com/guide"}',
        },
        {"type": "function_call_output", "call_id": "u_ok", "output": "指南全文"},
        {
            "type": "function_call",
            "call_id": "u_fail",
            "name": "read_url_content",
            "arguments": '{"url": "https://example.com/missing"}',
        },
        {"type": "function_call_output", "call_id": "u_fail", "output": "[ERROR] HTTP 404"},
        {
            "type": "function_call",
            "call_id": "b_ok",
            "name": "mcp__browser__browser_navigate",
            "arguments": '{"url": "ablebrewing.com/kone"}',
        },
        {"type": "function_call_output", "call_id": "b_ok", "output": "已開啟頁面"},
    ]
    ledger = build_operation_ledger(
        history,
        extra_fetched_urls=["https://example.com/guide", "https://extra.example.org/notes"],
    )
    assert "- 已讀取網頁：" in ledger
    assert "https://example.com/guide" in ledger
    assert "https://ablebrewing.com/kone" in ledger
    assert "https://extra.example.org/notes" in ledger
    assert "duckduckgo.com" not in ledger
    assert "https://example.com/missing" not in ledger
    assert ledger.count("https://example.com/guide") == 1

    many_urls = [f"https://example.com/page-{i}" for i in range(COMPACTION_LEDGER_MAX_URLS + 5)]
    capped_ledger = build_operation_ledger([], extra_fetched_urls=many_urls, max_chars=200)
    assert "https://example.com/page-0" not in capped_ledger
    assert len(capped_ledger) <= 200


@pytest.mark.parametrize("protocol", ["chat", "responses"])
@pytest.mark.parametrize("with_usage_tail", [False, True])
def test_compaction_rejects_stream_without_terminal_signal(protocol: str, with_usage_tail: bool):
    """兩種協定送出符合比例的部分摘要後自然結束且無終止訊號（含僅 usage 尾包）時，應保留原歷史。"""
    from copy import deepcopy
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
    from pocket_agent.engines.openai_engine import OpenAIResponsesEngine

    class _Stream:
        def __init__(self, items):
            self._items = items

        def __aiter__(self):
            async def _g():
                for item in self._items:
                    yield item

            return _g()

        async def close(self):
            pass

    async def _test():
        summary_text = "符合壓縮比例的半截摘要。"
        if protocol == "chat":
            chunks = [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(tool_calls=None, content=summary_text, reasoning_content=None),
                            finish_reason=None,
                        )
                    ],
                    usage=None,
                )
            ]
            if with_usage_tail:
                chunks.append(SimpleNamespace(choices=[], usage={"total_tokens": 20, "prompt_tokens": 10}))
            client = MagicMock()
            client.chat.completions.create = AsyncMock(return_value=_Stream(chunks))
            engine = StandardChatCompletionsEngine(client=client, model="gemini-pro")
        else:
            events = [SimpleNamespace(type="response.output_text.delta", delta=summary_text)]
            if with_usage_tail:
                events.append(
                    SimpleNamespace(
                        type="response.usage",
                        response=SimpleNamespace(usage={"total_tokens": 20, "input_tokens": 10, "output_tokens": 10}),
                    )
                )
            client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=_Stream(events))))
            engine = OpenAIResponsesEngine(client=client, model="gpt-5-codex")

        history = _sample_long_history()
        orig_snapshot = deepcopy(history)
        compactor = HistoryCompactor(engine, keep_recent_messages=2)
        new_hist, status = await compactor.compact_history(history)
        assert status is CompactionStatus.INCOMPLETE
        assert new_hist is history
        assert new_hist == orig_snapshot

    asyncio.run(_test())


@pytest.mark.parametrize("protocol", ["chat", "responses"])
@pytest.mark.parametrize("oversized", [False, True])
def test_compaction_explicit_terminal_without_usage_checks_ratio(protocol: str, oversized: bool):
    """明確完成但無 usage 時，符合壓縮比例才更新歷史，不符合比例則保留原歷史。"""
    from copy import deepcopy
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
    from pocket_agent.engines.openai_engine import OpenAIResponsesEngine

    class _Stream:
        def __init__(self, items):
            self._items = items

        def __aiter__(self):
            async def _g():
                for item in self._items:
                    yield item

            return _g()

        async def close(self):
            pass

    async def _test():
        summary_text = "長篇摘要 " * 760 if oversized else "精煉完成摘要。"
        if protocol == "chat":
            chunks = [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(tool_calls=None, content=summary_text, reasoning_content=None),
                            finish_reason="stop",
                        )
                    ],
                    usage=None,
                )
            ]
            client = MagicMock()
            client.chat.completions.create = AsyncMock(return_value=_Stream(chunks))
            engine = StandardChatCompletionsEngine(client=client, model="gemini-pro")
        else:
            events = [
                SimpleNamespace(type="response.output_text.delta", delta=summary_text),
                SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None)),
            ]
            client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=_Stream(events))))
            engine = OpenAIResponsesEngine(client=client, model="gpt-5-codex")

        history = _sample_long_history()
        orig_snapshot = deepcopy(history)
        compactor = HistoryCompactor(engine, keep_recent_messages=2)
        new_hist, status = await compactor.compact_history(history)
        if oversized:
            assert status is CompactionStatus.SKIPPED
            assert new_hist is history
            assert new_hist == orig_snapshot
        else:
            assert status is CompactionStatus.SUCCESS
            assert len(new_hist) == 3
            assert summary_text in new_hist[0]["content"]

    asyncio.run(_test())


def test_compaction_preserves_history_on_responses_failure_and_pre_commit_cancel():
    """Responses 失敗事件走 FAILED 路徑，提交前取消則維持 CANCELLED 且原歷史不變。"""
    from copy import deepcopy
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pocket_agent.engines.openai_engine import OpenAIResponsesEngine

    class _Stream:
        def __init__(self, items):
            self._items = items

        def __aiter__(self):
            async def _g():
                for item in self._items:
                    yield item

            return _g()

        async def close(self):
            pass

    async def _test():
        history = _sample_long_history()
        orig_snapshot = deepcopy(history)

        fail_stream = _Stream(
            [
                SimpleNamespace(type="response.output_text.delta", delta="部分"),
                SimpleNamespace(type="response.failed", error=SimpleNamespace(message="err")),
            ]
        )
        client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=fail_stream)))
        engine = OpenAIResponsesEngine(client=client, model="gpt-5-codex")
        new_hist, status = await HistoryCompactor(engine, keep_recent_messages=2).compact_history(history)
        assert status is CompactionStatus.FAILED
        assert new_hist is history
        assert new_hist == orig_snapshot

        # Pre-commit cancel: cancel becomes True on last yielded event before commit check
        class _PreCommitCancelEngine(BaseEngine):
            def __init__(self):
                super().__init__(client=None, model="mock")
                self.cancel_flag = False

            async def stream_chat(self, input_items, instructions, tools, reasoning_param=None, cancel_check=None):
                yield EventText("精煉摘要")
                self.cancel_flag = True

        eng_cancel = _PreCommitCancelEngine()
        new_hist2, status2 = await HistoryCompactor(eng_cancel, keep_recent_messages=2).compact_history(
            history,
            cancel_check=lambda: eng_cancel.cancel_flag,
        )
        assert status2 is CompactionStatus.CANCELLED
        assert new_hist2 is history
        assert new_hist2 == orig_snapshot

    asyncio.run(_test())


def test_compact_history_stream_idle_timeout_closes_stream_and_degrades():
    """摘要串流於部分輸出後停止送出模型事件時，應觸發閒置逾時、關閉串流並進入降級流程。"""

    class _IdleStallEngine(BaseEngine):
        stream_idle_timeout_sec = 0.05

        def __init__(self):
            super().__init__(client=None, model="mock-idle")
            self.stream_closed = False

        async def stream_chat(self, input_items, instructions, tools, reasoning_param=None, cancel_check=None):
            try:
                yield EventText("尚未完成的部分摘要")
                await asyncio.sleep(5.0)
            finally:
                self.stream_closed = True

    async def _test():
        history = _sample_long_history()
        orig_snapshot = deepcopy(history)
        engine = _IdleStallEngine()

        # 1. HistoryCompactor 應逾時失敗、關閉串流且不改動原歷史
        new_hist, status = await HistoryCompactor(engine, keep_recent_messages=2).compact_history(history)
        assert engine.stream_closed is True
        assert status is CompactionStatus.FAILED
        assert new_hist is history
        assert new_hist == orig_snapshot

        # 2. ContextPipeline 應在摘要逾時後自動進入滑動視窗降級，而不提交半截摘要
        big_history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg-{i} " + ("內容 " * 300)} for i in range(16)
        ]
        engine2 = _IdleStallEngine()
        pipeline = ContextPipeline(ContextBudget(window=4_000, reserve_output=200, safety_margin=100), engine2)
        res = await pipeline.prepare(list(big_history), big_history, "sys", [], cancel_check=lambda: False)
        assert engine2.stream_closed is True
        assert res.history_mutated is True
        assert all(not m.get("is_compaction") for m in res.input_items if isinstance(m, dict))
        assert len(res.input_items) < 16

    asyncio.run(_test())
