"""ContextBudget 與 SpilloverManager 單元測試：視窗解析、截斷、舊結果清除、落盤與使用量快照（不連網）。"""

import logging
import time

import pytest

from pocket_agent.core.agent import _LOG_FORMAT, _ConsoleFormatter
from pocket_agent.core.context_budget import (
    DEFAULT_CONTEXT_WINDOW,
    SOURCE_CONFIG,
    SOURCE_DEFAULT,
    SOURCE_ENGINE,
    ContextBudget,
    ContextUsage,
    resolve_context_window,
)
from pocket_agent.core.spillover import SpilloverManager
from pocket_agent.engines.base import BaseEngine, EventUsage, usage_field
from pocket_agent.system.paths import session_scope


def _pair(call_id: str, output: str) -> list[dict]:
    return [
        {"type": "function_call", "call_id": call_id, "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": call_id, "output": output},
    ]


@pytest.mark.parametrize(
    ("cfg_val", "engine_val", "expected"),
    [
        (64000, 128000, (64000, SOURCE_CONFIG)),
        (None, 128000, (128000, SOURCE_ENGINE)),
        (None, None, (DEFAULT_CONTEXT_WINDOW, SOURCE_DEFAULT)),
        ("abc", 0, (DEFAULT_CONTEXT_WINDOW, SOURCE_DEFAULT)),
        (-1, 4096, (4096, SOURCE_ENGINE)),
    ],
)
def test_resolve_context_window_priority_and_invalid_values(cfg_val, engine_val, expected):
    assert resolve_context_window(cfg_val, engine_val) == expected


def test_truncate_tool_output_only_when_over_limit():
    budget = ContextBudget(32000)
    limit = budget.max_tool_output_chars
    assert budget.truncate_tool_output("x" * limit) == "x" * limit
    truncated = budget.truncate_tool_output("x" * (limit + 1000))
    assert "[系統日誌虛擬化]" in truncated
    assert "完整日誌路徑" in truncated
    assert budget.truncate_tool_output(None) is None


def test_compact_keeps_pairs_and_recent_outputs():
    budget = ContextBudget(1000)  # 門檻 700 tokens
    big = "資料" * 800
    items: list = []
    for i in range(5):
        items += _pair(f"c{i}", big)

    cleared = budget.compact(items)

    assert cleared > 0
    outputs = [m for m in items if m["type"] == "function_call_output"]
    assert len([m for m in items if m["type"] == "function_call"]) == len(outputs) == 5
    assert outputs[-1]["output"] == big
    assert outputs[-2]["output"] == big
    assert "[舊工具輸出已清除" in outputs[0]["output"]
    assert "read_file" in outputs[0]["output"]


def test_compact_placeholder_includes_tool_context_and_prevents_retrigger():
    budget = ContextBudget(1000)
    items = [
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "search_web",
            "arguments": '{"query": "RHEL 9.8 podman"}',
        },
        {"type": "function_call_output", "call_id": "c1", "output": "大量搜尋結果 " * 200},
        {"type": "function_call", "call_id": "c_recent1", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c_recent1", "output": "最近結果 1 " * 200},
        {"type": "function_call", "call_id": "c_recent2", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c_recent2", "output": "最近結果 2 " * 200},
        {"role": "user", "content": "next prompt"},
    ]
    cleared = budget.compact(items)
    assert cleared == 1
    output = items[1]["output"]
    assert "search_web" in output
    assert "RHEL 9.8 podman" in output
    assert "避免重複發起相同檢索" in output
    assert "如仍需要，請重新以精準範圍讀取" not in output


def test_compact_noop_under_threshold():
    budget = ContextBudget(32000)
    items = _pair("c0", "small")
    assert budget.compact(items) == 0
    assert items[1]["output"] == "small"


def test_snapshot_prefers_actual_tokens():
    budget = ContextBudget(32000, SOURCE_CONFIG)
    estimated = budget.snapshot(_pair("c0", "hello"))
    assert estimated.is_estimate is True
    actual = budget.snapshot([], actual_input_tokens=1234)
    assert actual.is_estimate is False
    assert actual.used_tokens == 1234


def test_usage_level_and_display_lines():
    assert ContextUsage(100, 1000, SOURCE_CONFIG, False).level == "ok"
    assert ContextUsage(750, 1000, SOURCE_CONFIG, False).level == "warn"
    assert ContextUsage(900, 1000, SOURCE_CONFIG, True).level == "critical"
    lines = ContextUsage(900, 1000, SOURCE_DEFAULT, True).display_lines()
    assert "估算" in lines[0] and "90%" in lines[0]
    assert SOURCE_DEFAULT in lines[1]

    eff_lines = ContextUsage(500, 1000, SOURCE_CONFIG, False, effective_budget=800).display_lines()
    assert any("有效輸入預算" in line for line in eff_lines)
    assert "62%" in eff_lines[1]


def test_engine_defaults_and_usage_field():
    assert BaseEngine(client=None, model="m").context_window() is None
    assert EventUsage(10).input_tokens == 0
    assert usage_field({"prompt_tokens": 7}, "input_tokens", "prompt_tokens") == 7
    assert usage_field(object(), "input_tokens") == 0


@pytest.mark.parametrize(
    ("window", "reserve_output", "safety_margin", "expected_effective", "expected_threshold"),
    [
        (32000, 4000, 1000, 27000, int(27000 * 0.7)),
        (4000, 4000, 1000, 1000, int(1000 * 0.7)),
    ],
)
def test_effective_input_budget_reserves_and_minimum_floor(
    window, reserve_output, safety_margin, expected_effective, expected_threshold
):
    budget = ContextBudget(window=window, reserve_output=reserve_output, safety_margin=safety_margin)
    assert budget.effective_input_budget == expected_effective
    assert budget.compact_threshold == expected_threshold


def test_read_file_char_limit(tmp_path):
    from pocket_agent.tools.fs import call_fs_tool

    # 建立一個包含超長單行（超過 12000 字元）的檔案
    long_file = tmp_path / "minified.js"
    long_content = "const data = '" + ("A" * 15000) + "';\nconsole.log(data);\n"
    long_file.write_text(long_content, encoding="utf-8")

    result = call_fs_tool("read_file", {"path": str(long_file)}, on_confirm=None, workspace_dirs=[str(tmp_path)])
    assert "單次讀取上限 12000 字元" in result
    assert "start_line=" in result


def test_compact_clears_down_to_target_tokens():
    # 預算 1000 tokens，門檻 700 tokens，目標水位 600 tokens
    budget = ContextBudget(1000, reserve_output=0, safety_margin=0, compact_target_ratio=0.6)
    assert budget.compact_threshold == 700
    assert budget.compact_target_tokens == 600

    big = "資料" * 200
    items: list = []
    for i in range(5):
        items += _pair(f"c{i}", big)

    cleared = budget.compact(items)
    assert cleared > 0
    est = budget.estimate_items(items)
    assert est <= budget.compact_threshold


def test_engine_context_window_cache(monkeypatch):
    engine = BaseEngine(client=None, model="test-model")
    key = engine._cache_key()
    monkeypatch.setitem(BaseEngine._context_window_cache, key, (16000, time.time() + 100))
    assert engine.context_window() == 16000

    # 模擬過期
    monkeypatch.setitem(BaseEngine._context_window_cache, key, (16000, time.time() - 1))
    assert engine.context_window() is None


def test_is_context_overflow_detection():
    engine = BaseEngine(client=None, model="test-model")

    class FakeOverflowError(Exception):
        status_code = 400

        def __str__(self):
            return "context_length_exceeded: maximum context length is 8192"

    assert engine.is_context_overflow(FakeOverflowError()) is True

    class FakeOtherError(Exception):
        status_code = 400

        def __str__(self):
            return "invalid_parameter"

    assert engine.is_context_overflow(FakeOtherError()) is False


def test_read_file_single_long_line_notice(tmp_path):
    from pocket_agent.tools.fs import call_fs_tool

    long_file = tmp_path / "single_long.txt"
    long_file.write_text("A" * 15000, encoding="utf-8")

    result = call_fs_tool("read_file", {"path": str(long_file)}, on_confirm=None, workspace_dirs=[str(tmp_path)])
    assert "超長單行，已被字元截斷" in result
    assert "search_files" in result


def test_console_formatter_warning_indent_and_color():
    formatter = _ConsoleFormatter(_LOG_FORMAT)
    record = logging.LogRecord(
        name="pocket-agent",
        level=logging.WARNING,
        pathname=__file__,
        lineno=10,
        msg="Context compaction: cleared 3 old tool outputs.",
        args=(),
        exc_info=None,
    )
    output = formatter.format(record)
    assert output.startswith("\n")
    assert "│ 🧹 " in output
    assert "\033[38;5;245m" in output
    assert "Context compaction: cleared 3 old tool outputs." in output

    record_trunc = logging.LogRecord(
        name="pocket-agent",
        level=logging.WARNING,
        pathname=__file__,
        lineno=10,
        msg="Tool output truncated on append (from 100 to 50 chars).",
        args=(),
        exc_info=None,
    )
    output_trunc = formatter.format(record_trunc)
    assert output_trunc.startswith("\n")
    assert "│ ✂️ " in output_trunc
    assert "\033[38;5;245m" in output_trunc


def test_read_file_char_offset_continuation(tmp_path):
    from pocket_agent.tools.fs import call_fs_tool

    long_file = tmp_path / "stream_code.js"
    content = ("A" * 5000) + ("B" * 5000)
    long_file.write_text(content, encoding="utf-8")

    result = call_fs_tool(
        "read_file",
        {"path": str(long_file), "start_line": 1, "char_offset": 5000},
        on_confirm=None,
        workspace_dirs=[str(tmp_path)],
    )
    assert "[+5000]" in result
    assert "B" * 100 in result
    assert "A" not in result


def test_compact_preserves_whitelisted_skills_and_guidelines():
    budget = ContextBudget(1000)  # 門檻 700 tokens
    big = "資料" * 800
    items = [
        {"type": "function_call", "call_id": "c_skill", "name": "use_skill", "arguments": '{"name": "review"}'},
        {"type": "function_call_output", "call_id": "c_skill", "output": big},
        {
            "type": "function_call",
            "call_id": "c_doc",
            "name": "read_file",
            "arguments": '{"path": "docs/PROJECT_INSTRUCTIONS.md"}',
        },
        {"type": "function_call_output", "call_id": "c_doc", "output": big},
        {"type": "function_call", "call_id": "c_normal", "name": "read_file", "arguments": '{"path": "src/app.py"}'},
        {"type": "function_call_output", "call_id": "c_normal", "output": big},
        {"type": "function_call", "call_id": "c_recent1", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c_recent1", "output": big},
        {"type": "function_call", "call_id": "c_recent2", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c_recent2", "output": big},
    ]

    cleared = budget.compact(items)
    assert cleared == 1  # 只有 c_normal 被清除
    outputs = {m["call_id"]: m["output"] for m in items if m["type"] == "function_call_output"}
    assert outputs["c_skill"] == big  # 白名單保護未被清除
    assert "[舊工具輸出已清除" in outputs["c_normal"]
    assert "src/app.py" in outputs["c_normal"]


@pytest.mark.parametrize("payload", ["This is a normal output from tool.", None, 12345])
def test_spillover_passthrough_for_short_and_non_string(tmp_path, payload):
    mgr = SpilloverManager(output_dir=tmp_path)
    res = mgr.spill_or_pass(payload, tool_name="read_file", call_id="c1", max_chars=1000)
    assert res == payload
    assert list(tmp_path.glob("*.log")) == []


def test_spillover_dumps_large_text_and_formats_preview(tmp_path):
    mgr = SpilloverManager(output_dir=tmp_path)

    head = "HEADER_START\n" + ("padding_head_line\n" * 40)
    middle = "MIDDLE_SECRET\n" * 200
    tail = ("padding_tail_line\n" * 40) + "\nFOOTER_CONCLUSION"
    large_text = head + middle + tail

    res = mgr.spill_or_pass(
        large_text,
        tool_name="run_command",
        call_id="call_9999",
        max_chars=1000,
    )

    assert "[系統日誌虛擬化]" in res
    assert "HEADER_START" in res
    assert "FOOTER_CONCLUSION" in res
    assert "MIDDLE_SECRET" not in res
    assert "完整日誌路徑" in res

    log_files = list(tmp_path.glob("run_command_call_999_*.log"))
    assert len(log_files) == 1
    disk_content = log_files[0].read_text(encoding="utf-8")
    assert disk_content == large_text
    assert "MIDDLE_SECRET" in disk_content


def test_spillover_default_manager_follows_session_scope_lazily(tmp_path, monkeypatch):
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: tmp_path)
    mgr = SpilloverManager()

    with session_scope("sess-1"):
        assert mgr.spill_or_pass("short", tool_name="read_file", call_id="c1", max_chars=100) == "short"
        assert not (tmp_path / "scratch" / "sess-1").exists()

        res1 = mgr.spill_or_pass("A" * 500, tool_name="read_file", call_id="c2", max_chars=100)
        assert "[系統日誌虛擬化]" in res1
        assert len(list((tmp_path / "scratch" / "sess-1" / "outputs").glob("*.log"))) == 1

    with session_scope("sess-2"):
        res2 = mgr.spill_or_pass("B" * 500, tool_name="read_file", call_id="c3", max_chars=100)
        assert "[系統日誌虛擬化]" in res2
        assert len(list((tmp_path / "scratch" / "sess-2" / "outputs").glob("*.log"))) == 1


def test_compact_protects_custom_keep_recent_outputs_batch():
    budget = ContextBudget(1000)  # 門檻 700 tokens
    big = "資料" * 800
    items: list = []
    for i in range(6):
        items += _pair(f"c{i}", big)

    cleared = budget.compact(items, keep_recent_outputs=4)
    assert cleared == 2
    outputs = [m for m in items if m["type"] == "function_call_output"]
    assert all("[舊工具輸出已清除" in m["output"] for m in outputs[:2])
    assert all(m["output"] == big for m in outputs[2:])


def test_compact_prioritizes_superseded_overlapping_reads_before_unique_files():
    budget = ContextBudget(1000, reserve_output=0, safety_margin=0, compact_target_ratio=0.6)
    chunk_unique = "b" * 150
    chunk_old_a = "x" * 1200  # 清除此筆即可降到 600 tokens 以下
    chunk_new_a = "a" * 150
    chunk_c = "c" * 150

    items = [
        {"type": "function_call", "call_id": "c0", "name": "read_file", "arguments": '{"path": "b.py"}'},
        {"type": "function_call_output", "call_id": "c0", "output": chunk_unique},
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "read_file",
            "arguments": '{"path": "a.py", "start_line": 1, "end_line": 100}',
        },
        {"type": "function_call_output", "call_id": "c1", "output": chunk_old_a},
        {
            "type": "function_call",
            "call_id": "c2",
            "name": "read_file",
            "arguments": '{"path": "a.py", "start_line": 1, "end_line": 110}',
        },
        {"type": "function_call_output", "call_id": "c2", "output": chunk_new_a},
        {"type": "function_call", "call_id": "c3", "name": "read_file", "arguments": '{"path": "c.py"}'},
        {"type": "function_call_output", "call_id": "c3", "output": chunk_c},
    ]

    cleared = budget.compact(items)
    assert cleared == 1
    outputs = {m["call_id"]: m["output"] for m in items if m["type"] == "function_call_output"}
    assert outputs["c0"] == chunk_unique
    assert "[舊工具輸出已清除" in outputs["c1"]
    assert outputs["c2"] == chunk_new_a
    assert outputs["c3"] == chunk_c
