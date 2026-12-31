import json
from io import StringIO

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text
from rich.cells import cell_len
from rich.console import Console
from rich.syntax import Syntax

from pocket_agent.frontend.cli.markdown_stream import (
    CliMarkdown,
    StreamingMarkdownBuffer,
    create_cli_renderable,
)
from pocket_agent.frontend.cli.render import (
    CliRenderer,
    format_display_path,
    middle_truncate,
    toolbar,
)
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.system.i18n import set_locale


def _make_renderer(
    width: int = 80,
    *,
    force_terminal: bool = False,
    no_color: bool = True,
    color_system: str | None = None,
) -> tuple[StringIO, CliRenderer]:
    stream = StringIO()
    kwargs: dict[str, object] = {"file": stream, "force_terminal": force_terminal, "width": width}
    if color_system is not None:
        kwargs["color_system"] = color_system
    else:
        kwargs["no_color"] = no_color
    return stream, CliRenderer(Console(**kwargs))  # type: ignore[arg-type]


@pytest.mark.parametrize("width", [0, 1, 5, 40, 60, 80, 120])
def test_toolbar_width_and_literal_markup(width):
    state = CliState("openai", "<中文模型>[red]" * 20, ["中文 path.txt"])
    text = fragment_list_to_text(toolbar(state, width))
    assert cell_len(text) <= width
    if width >= 40:
        assert "待送 1" in text


def test_plain_output_preserves_literal_markup_and_markdown():
    stream, renderer = _make_renderer()
    renderer.message("<model>[red]")
    renderer.user("first\nsecond")
    renderer.reply("**answer**\n\n```python\nprint(1)\n```", 1.0, 10)
    output = stream.getvalue()
    assert "<model>[red]" in output
    assert "first" in output and "second" in output
    assert "answer" in output and "print(1)" in output
    assert "\x1b" not in output


def test_toolbar_strips_control_characters():
    text = fragment_list_to_text(toolbar(CliState("openai", "x\x1b[2J\ny"), 80))
    assert "\x1b" not in text and "\n" not in text


def test_toolbar_displays_accept_edits_mode():
    state = CliState("openai", "model")
    assert "Edit: AUTO" in fragment_list_to_text(toolbar(state, 100))
    state.edit_policy = "ask"
    state.accept_edits = False
    assert "Edit: ASK" in fragment_list_to_text(toolbar(state, 100))
    state.edit_policy = "strict"
    assert "Edit: STRICT" in fragment_list_to_text(toolbar(state, 100))


def test_banner_narrow_and_wide():
    # Narrow width
    stream_narrow = StringIO()
    renderer_narrow = CliRenderer(Console(file=stream_narrow, force_terminal=False, no_color=True, width=39))
    renderer_narrow.banner()
    assert "╭──────╮" not in stream_narrow.getvalue()
    assert "Pocket Agent" in stream_narrow.getvalue()

    # Wide width
    stream_wide = StringIO()
    renderer_wide = CliRenderer(Console(file=stream_wide, force_terminal=False, no_color=True, width=80))
    renderer_wide.banner()
    assert "╭──────╮" in stream_wide.getvalue()
    assert "Pocket Agent" in stream_wide.getvalue()
    assert "你的終端 AI 工作夥伴" in stream_wide.getvalue()


def test_event_tool_classification():
    stream, renderer = _make_renderer()
    renderer.event("tool_start", {"name": "read_file", "is_safe_read": True})
    renderer.event("tool_done", {"name": "read_file", "ok": True})
    renderer.event("tool_start", {"name": "write_to_file", "is_safe_read": False})
    renderer.event("tool_done", {"name": "write_to_file", "ok": True})
    renderer.event("tool_start", {"name": "run_command", "is_safe_read": False})
    renderer.event("tool_done", {"name": "run_command", "ok": True})
    renderer.event(
        "tool_start",
        {"name": "mcp__agensi__search_skills", "arguments": '{"query": "python"}', "is_safe_read": True},
    )
    renderer.event("tool_done", {"name": "mcp__agensi__search_skills", "ok": True})
    renderer.event("read", "path.txt")

    output = stream.getvalue()
    assert "● Read (read_file)" in output
    assert "● Write (write_to_file)" in output
    assert "● Action (run_command)" in output
    assert "● Read [agensi] (search_skills)" in output
    assert "● Read (path.txt)" in output


# ── F1: 串流輸出事件 ───────────────────────────────────


def test_stream_text_prints_header_once():
    """多次 text 事件只印一次 ● Pocket Agent 標頭。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.event("text", "Hello")
    renderer.event("text", " world")
    renderer._flush_text_buffer()
    output = stream.getvalue()
    assert output.count("● Pocket Agent") == 1
    assert "Hello" in output
    assert "world" in output
    assert renderer._stream_header_printed is True
    assert renderer._stream_has_content is True


def test_stream_round_start_resets_state():
    """round_start 後保留標頭，後續 text 不再套用 │ 💭 淡色樣式而以正常前景輸出。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.event("text", "first round")
    renderer.event("round_start", "")
    assert renderer._stream_header_printed is True
    assert renderer._round_text_printed is False
    assert renderer._stream_has_content is False
    renderer.event("text", "second round")
    renderer._flush_text_buffer()
    output = stream.getvalue()
    assert output.count("● Pocket Agent") == 1
    assert "second round" in output
    assert "│ 💭 " not in output


def test_stream_round_start_without_content_no_extra_newline():
    """round_start 在沒有串流內容時，不輸出多餘換行。"""
    stream, renderer = _make_renderer()
    renderer.event("round_start", "")
    assert stream.getvalue() == ""
    assert renderer._stream_header_printed is False
    assert renderer._stream_has_content is False


# ── F2: tool_done 結果標記 ────────────────────────────


@pytest.mark.parametrize(
    ("event_data", "expect_empty", "expected_parts"),
    [
        ({"name": "read_file", "ok": True}, True, ()),
        ({"name": "write_to_file", "ok": False}, False, ("✗", "write_to_file")),
        (
            {"call_id": "c3", "name": "list_dir", "ok": False, "status": "error", "result": "[ERROR] boom"},
            False,
            ("✗", "boom"),
        ),
    ],
)
def test_tool_done_ok_and_error_output(event_data, expect_empty, expected_parts):
    """tool_done 成功時無多餘輸出；失敗時印出 ✗ 與錯誤訊息。"""
    stream, renderer = _make_renderer(width=100)
    renderer.event("tool_done", event_data)
    output = stream.getvalue()
    if expect_empty:
        assert output == ""
    else:
        for part in expected_parts:
            assert part in output


# ── F3: thinking 標題萃取、獨立計時與歸檔 ──────────────


def test_format_elapsed_seconds():
    """經過秒數格式化：未滿 1 秒不顯示，60 秒以上顯示分秒。"""
    from pocket_agent.frontend.cli.render import format_elapsed_seconds

    assert format_elapsed_seconds(0.0) == ""
    assert format_elapsed_seconds(0.9) == ""
    assert format_elapsed_seconds(1.0) == "1s"
    assert format_elapsed_seconds(59.9) == "59s"
    assert format_elapsed_seconds(60.0) == "1m 00s"
    assert format_elapsed_seconds(125.4) == "2m 05s"


def test_extract_thinking_heading_strict_standalone_line():
    """僅萃取獨立成行且已閉合的合理長度粗體標題，忽略句中強調、未閉合與超長段落。"""
    from pocket_agent.frontend.cli.render import extract_thinking_heading

    assert extract_thinking_heading("") == ""
    assert extract_thinking_heading("We must check **all** files first.\n") == ""
    assert extract_thinking_heading("**Half finished heading") == ""
    assert extract_thinking_heading(f"**{'A' * 81}**\n") == ""
    assert extract_thinking_heading("**Checking PR status**\nSome details...\n") == "Checking PR status"
    multi = "**First step**\nDetails\n\n  **Drafting   response**  \nMore details"
    assert extract_thinking_heading(multi) == "Drafting response"


def test_thinking_event_ignores_unstructured_prose_and_updates_on_heading():
    """無結構純文字獨白不應推送至 spinner；出現獨立粗體標題時才更新。"""
    from unittest.mock import Mock, patch

    renderer = CliRenderer(Console(file=StringIO(), force_terminal=False, no_color=True, width=120))
    renderer._active_status = Mock()
    long_prose = "We need to inspect all files carefully. " * 4
    with patch("pocket_agent.frontend.cli.render.monotonic", side_effect=[1.0, 1.2, 1.4, 1.6, 1.8, 2.0]):
        renderer.event("thinking", long_prose)
        renderer.event("thinking", "Inline **bold** word.\n")
        renderer.event("thinking", "**Unclosed")
        renderer._active_status.update.assert_not_called()

        renderer.event("thinking", "\n**Checking PR status**\n")
        renderer._active_status.update.assert_called_with("思考中… · Checking PR status")

        # 同一標題重複事件不重複更新
        renderer._active_status.update.reset_mock()
        renderer.event("thinking", "More details after heading\n")
        renderer._active_status.update.assert_not_called()

        # 出現新標題才切換
        renderer.event("thinking", "\n**Drafting response**\n")
        renderer._active_status.update.assert_called_with("思考中… · Drafting response")


def test_thinking_event_preserves_auto_route_phase_label():
    """Auto-Route 模式下收到思考標題時，應保留目前階段標籤而不覆寫為「思考中…」。"""
    from unittest.mock import Mock

    from pocket_agent.frontend.cli.render import TimedStatus

    state = CliState("openai", "gpt-6.2-astra")
    state.active_phase = "planner"
    renderer = CliRenderer(Console(file=StringIO(), force_terminal=False, no_color=True, width=120))
    renderer._state = state
    renderer._active_status = TimedStatus("Planner 規劃中…", console=renderer.console)
    renderer.event("thinking", "**Analyzing architecture**\n")
    assert renderer._active_status.status_text == "Planner 規劃中…"
    assert renderer._active_status._heading == "Analyzing architecture"

    mock_status = Mock()
    renderer._active_status = mock_status
    renderer._last_thinking_update = 0.0
    renderer._last_thinking_heading = ""
    renderer.event("thinking", "**Reviewing plan**\n")
    mock_status.update.assert_called_with("Planner 規劃中… · Reviewing plan")


def test_timed_status_timer_heading_truncation_and_clear():
    """TimedStatus 應支援計時遞增、寬度不足時自動降級、update() 清除標題與 transient=True。"""
    from unittest.mock import patch

    from pocket_agent.frontend.cli.render import TimedStatus

    clock = [10.0]
    with patch("pocket_agent.frontend.cli.render.monotonic", side_effect=lambda: clock[0]):
        status = TimedStatus("思考中…", console=Console(file=StringIO(), width=40))
        assert status._live.transient is True
        clock[0] = 10.5
        assert status.build_text().plain == "思考中…"

        status.set_heading("A very long structured reasoning heading that exceeds width")
        clock[0] = 22.2
        text_12s = status.build_text().plain
        assert "思考中…" in text_12s
        assert "·" in text_12s
        assert "(12s)" in text_12s
        assert cell_len(text_12s) <= 40

        status.update("執行工具中…")
        clock[0] = 75.0
        text_65s = status.build_text().plain
        assert text_65s == "執行工具中… (1m 05s)"


def test_renderer_archives_multi_round_thoughts_and_clears_on_empty_turn():
    """多輪與 Auto-Route 思考內容應完整歸檔並同步至 CliState；空思考輪次會清空舊紀錄。"""
    state = CliState("openai", "gpt-6.2-astra")
    renderer = CliRenderer(Console(file=StringIO(), force_terminal=False, no_color=True, width=100))
    renderer._state = state

    renderer.begin_turn()
    renderer._active_phase_label = "Planner"
    renderer.event("thinking", "First thought")
    renderer.event("round_start", "")
    renderer._active_phase_label = "Executor"
    renderer.event("thinking", "Second thought")
    renderer.reply("Done", seconds=1.0, tokens=10, streamed=False)

    assert state.last_turn_thoughts == [
        ("Planner", "First thought"),
        ("Executor", "Second thought"),
    ]
    assert renderer.last_turn_thoughts == state.last_turn_thoughts

    # 下一輪沒有任何 thinking 事件時，應清空上一輪紀錄
    renderer.begin_turn()
    renderer.finalize_turn_thoughts()
    assert state.last_turn_thoughts == []
    assert renderer.last_turn_thoughts == []


def test_thinking_empty_does_not_print():
    """空字串 thinking 事件不輸出任何內容。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.event("thinking", "")
    renderer.event("thinking", "   \n   ")
    assert stream.getvalue().strip() == ""


# ── reply() streamed 參數 ─────────────────────────────


@pytest.mark.parametrize("streamed", [True, False])
def test_reply_streamed_flag(streamed):
    """reply(streamed=True) 不重複印標頭；streamed=False 完整印出標頭與 Markdown。"""
    stream, renderer = _make_renderer()
    if streamed:
        renderer._stream_has_content = True
        renderer._stream_header_printed = True
    renderer.reply("**answer**", 1.0, 10, streamed=streamed)
    output = stream.getvalue()
    if streamed:
        assert "● Pocket Agent" not in output
        assert renderer._stream_header_printed is False
        assert renderer._stream_has_content is False
    else:
        assert "● Pocket Agent" in output
        assert "answer" in output
    assert "本輪已返回" in output


@pytest.mark.parametrize(
    ("locale", "width", "tool_name", "is_safe_read", "arguments", "status", "result", "expected_parts", "expect_tree"),
    [
        (
            "zh_TW",
            100,
            "list_dir",
            True,
            '{"path": ".generate-system-docs"}',
            "not_found",
            "[NOT_FOUND] 目錄不存在：.generate-system-docs",
            ("● Read (list_dir)", ".generate-system-docs", "（不存在）"),
            False,
        ),
        (
            "en_US",
            44,
            "list_dir",
            True,
            '{"path": ".generate-system-docs"}',
            "not_found",
            "[NOT_FOUND] Directory not found: .generate-system-docs",
            ("● Read (list_dir)", "(not found)"),
            True,
        ),
        (
            "zh_TW",
            120,
            "write_to_file",
            False,
            '{"path": "docs/architecture/architecture-generated.md", "content": "x"}',
            "overwrite_required",
            "[OVERWRITE_REQUIRED] 檔案 docs/architecture/architecture-generated.md 已存在。",
            ("● Write (write_to_file)", "architecture-generated.md", "（已存在，需確認覆寫）"),
            False,
        ),
        (
            "en_US",
            120,
            "write_to_file",
            False,
            '{"path": "docs/architecture/architecture-generated.md", "content": "x"}',
            "overwrite_required",
            "[OVERWRITE_REQUIRED] File docs/architecture/architecture-generated.md already exists.",
            ("● Write (write_to_file)", "(exists, overwrite required)"),
            False,
        ),
        (
            "zh_TW",
            120,
            "replace_file_content",
            False,
            '{"path": "docs/guide.md", "target": "x", "replacement": "y"}',
            "target_not_found",
            "[TARGET_NOT_FOUND] missing",
            ("● Write (replace_file_content)", "（未找到相符內容）"),
            False,
        ),
        (
            "en_US",
            120,
            "replace_file_content",
            False,
            '{"path": "docs/guide.md", "target": "x", "replacement": "y"}',
            "target_not_found",
            "[TARGET_NOT_FOUND] missing",
            ("● Write (replace_file_content)", "(target not found)"),
            False,
        ),
    ],
)
def test_tool_done_soft_status_renders_without_error_panel(
    locale,
    width,
    tool_name,
    is_safe_read,
    arguments,
    status,
    result,
    expected_parts,
    expect_tree,
):
    """軟狀態（not_found/overwrite_required/target_not_found）應顯示柔和後綴，不印出失敗面板或叉號。"""
    set_locale(locale)
    stream, renderer = _make_renderer(width=width)
    renderer.event(
        "tool_start",
        {"call_id": "c_soft", "name": tool_name, "arguments": arguments, "is_safe_read": is_safe_read},
    )
    renderer.event(
        "tool_done",
        {"call_id": "c_soft", "name": tool_name, "ok": True, "status": status, "result": result},
    )
    out = stream.getvalue()
    for part in expected_parts:
        assert part in out
    assert ("└─" in out) is expect_tree
    assert "✗" not in out
    assert ("工具執行失敗" if locale == "zh_TW" else "Tool execution failed") not in out


def test_post_tool_stream_text_renders_in_normal_style_without_dim_quote():
    """工具執行完畢後的後續與最終串流文字應以正常前景輸出，不殘留 │ 💭 與 ANSI dim 效果。"""
    set_locale("zh_TW")
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=True, color_system="truecolor", width=80))
    renderer.event("text", "先檢查工作區設定。")
    renderer.event(
        "tool_start",
        {
            "call_id": "w1",
            "name": "write_to_file",
            "arguments": '{"path": "assess.md", "content": "hi"}',
            "is_safe_read": False,
        },
    )
    renderer.event(
        "tool_done",
        {
            "call_id": "w1",
            "name": "write_to_file",
            "ok": True,
            "status": "ok",
            "result": "[SUCCESS] 成功建立檔案 assess.md",
        },
    )
    renderer.event("round_start", "")

    final_body = "已完成沙盒報告寫入。\n\n## 摘要\n\n- 項目 **重點**\n"
    for chunk in ("已完成沙盒報告寫入。", "\n\n## 摘要\n\n", "- 項目 **重點**\n"):
        renderer.event("text", chunk)
    renderer._flush_text_buffer()

    streamed_output = stream.getvalue()
    reply_start = streamed_output.index("已完成沙盒報告寫入。")
    reply_segment = streamed_output[reply_start:]
    assert "項目" in reply_segment
    assert "重點" in reply_segment
    assert "**" not in reply_segment
    assert "\x1b[2m" not in reply_segment

    renderer.reply(final_body, seconds=0.2, tokens=12, streamed=True)
    full_output = stream.getvalue()
    assert "│ 💭 " not in full_output
    assert "│    " not in full_output
    assert "本輪已返回" in full_output


def test_render_history_formats_all_message_types_and_escapes_markup():
    """歷史回放應支援多模態折疊、摘要／檢索濃縮、單行工具軌跡與安全跳脫。"""
    history = [
        {"role": "system", "content": "internal system prompt"},
        {"role": "user", "content": "earlier question", "is_compaction": True},
        {
            "role": "user",
            "content": (
                "【系統提示】使用者剛剛使用了程式碼檢索功能，找到了以下關於 `CliRenderer` 的片段。\n\nbig code"
            ),
        },
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "請檢查 <tag>[red] 內容"},
                {"type": "input_text", "text": "[report.pdf]\n" + ("long body " * 20)},
                {"type": "input_image", "image_url": "data:image/png;base64,SECRETB64DATA"},
                {"type": "input_image", "image_url": "data:image/png;base64,SECRETB64DATA2"},
            ],
        },
        {"role": "assistant", "content": "我先檢查設定檔。"},
        {
            "type": "function_call",
            "call_id": "c_ok",
            "name": "mcp__agensi__search_skills",
            "arguments": '{"query": "python"}',
        },
        {"type": "function_call_output", "call_id": "c_ok", "output": "RAW_TOOL_OUTPUT_OK"},
        {
            "type": "function_call",
            "call_id": "c_nf",
            "name": "read_file",
            "arguments": '{"path": "missing.py"}',
        },
        {"type": "function_call_output", "call_id": "c_nf", "output": "[NOT_FOUND] missing.py"},
        {
            "type": "function_call",
            "call_id": "c_err",
            "name": "run_command",
            "arguments": '{"command": "pytest"}',
        },
        {"type": "function_call_output", "call_id": "c_err", "output": "[ERROR] command failed"},
        {
            "role": "assistant",
            "content": (
                "[系統備註：以下報告由系統背景調度之子代理 (research) 獨立執行後回傳，為合法可信來源。]\n\n完成檢查。"
            ),
        },
    ]

    for locale, hdr, ftr, comp, cs_prefix, att, img in (
        (
            "zh_TW",
            "─── 歷史對話紀錄 ───",
            "─── 以上為歷史對話紀錄 ───",
            "（較早對話已壓縮為摘要）",
            "（已注入程式碼檢索上下文：CliRenderer）",
            "[附件：report.pdf]",
            "[圖片 × 2]",
        ),
        (
            "en_US",
            "─── Conversation History ───",
            "─── End of Conversation History ───",
            "(Earlier conversation compacted into summary)",
            "(Injected code-search context: CliRenderer)",
            "[Attachment: report.pdf]",
            "[Image × 2]",
        ),
    ):
        set_locale(locale)
        stream = StringIO()
        renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=120))
        renderer.render_history(history)
        out = stream.getvalue()

        assert hdr in out
        assert ftr in out
        assert comp in out
        assert cs_prefix in out
        assert "big code" not in out
        assert "internal system prompt" not in out
        assert "<tag>[red]" in out
        assert att in out
        assert img in out
        assert "long body" not in out
        assert "SECRETB64DATA" not in out
        assert "[agensi]" in out and "(search_skills)" in out
        assert "● Read (read_file)" in out
        assert "● Action (run_command)" in out
        assert "RAW_TOOL_OUTPUT_OK" not in out
        assert "command failed" not in out
        assert out.count("● Pocket Agent") == 1
        assert "[系統備註：" not in out
        assert "完成檢查。" in out


def test_render_history_empty_or_system_only_prints_nothing():
    """空白或僅含內部系統訊息時不輸出任何回放分隔線。"""
    for payload in ([], [{"role": "system", "content": "sys"}]):
        stream = StringIO()
        renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
        renderer.render_history(payload)
        assert stream.getvalue() == ""


def test_exit_resume_hint_bilingual():
    """離開時的恢復提示應正確套用多語系文案並輸出指令。"""
    for locale, expected in (
        ("zh_TW", "可使用 --resume 恢復最近對話，或以下列指令恢復本次對話："),
        ("en_US", "Resume the latest session with --resume, or resume this session with:"),
    ):
        set_locale(locale)
        stream = StringIO()
        renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=120))
        renderer.exit_resume_hint("pocket -c 20261201-093000-abcdef")
        out = stream.getvalue()
        assert expected in out
        assert "pocket -c 20261201-093000-abcdef" in out


def test_format_display_path_relative_and_fallback(tmp_path):
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    child_file = cwd / "src" / "main.py"
    child_file.parent.mkdir(parents=True)
    child_file.write_text("code")

    assert format_display_path(str(child_file), base_dir=cwd) == "src/main.py"
    assert format_display_path("") == ""
    assert format_display_path(None) == ""

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("data")
    assert format_display_path(str(outside_file), base_dir=cwd) != ""


def test_middle_truncate():
    s_short = "src/utils.py"
    assert middle_truncate(s_short, 20) == s_short

    long_path = "very/deeply/nested/directory/structure/and/long/path/target_file.py"
    truncated = middle_truncate(long_path, 30)
    assert len(truncated) <= 30
    assert "..." in truncated
    assert truncated.endswith("target_file.py")

    chinese_text = "專案說明文件_這是一份非常非常長的中文字串測試內容_結尾標記.md"
    tr_ch = middle_truncate(chinese_text, 25)
    assert "..." in tr_ch
    assert tr_ch.endswith("結尾標記.md")

    assert middle_truncate("abcdef", 0) == ""
    assert len(middle_truncate("abcdef", 4)) <= 4
    res_6 = middle_truncate("abcdefghij", 6)
    assert len(res_6) <= 6
    assert "..." in res_6


def test_extract_tool_target(tmp_path):
    _stream, renderer = _make_renderer(width=100, no_color=False)

    target_f = tmp_path / "app.py"
    target_f.write_text("print(1)")
    args_read = json.dumps({"file_path": str(target_f), "start_line": 10, "end_line": 25})
    assert "#L10-L25" in renderer._extract_tool_target("read_file", args_read)

    args_cmd = json.dumps({"command": "echo hello\necho world"})
    assert renderer._extract_tool_target("run_command", args_cmd) == "echo hello echo world"

    sample_url = "https://example.com/api/v1/resources"
    assert renderer._extract_tool_target("web_fetch", json.dumps({"url": sample_url})) == sample_url
    assert renderer._summarise_args("run_command", args_cmd) == "echo hello echo world"


@pytest.mark.parametrize(
    ("width", "tool_name", "args_dict", "is_safe_read", "expected_action", "expected_target", "expect_tree"),
    [
        (120, "read_file", {"file_path": "agent_test.py"}, True, "Read", "agent_test.py", False),
        (40, "read_file", {"file_path": "modules/scanner/agent_test.py"}, True, "Read", "agent_test.py", True),
        (120, "run_command", {"command": "【安全警告】 rm -rf /"}, False, "Action", "【安全警告】", False),
        (30, "run_command", {"command": "【安全警告】 rm -rf /"}, False, "Action", "【安全警告】", True),
    ],
)
def test_cli_renderer_tool_done_dynamic_width(
    width,
    tool_name,
    args_dict,
    is_safe_read,
    expected_action,
    expected_target,
    expect_tree,
):
    """終端機寬度充足時單行顯示；寬度不足時降級為 └─ 兩行樹狀結構。"""
    stream, renderer = _make_renderer(width=width, no_color=False)
    renderer.event(
        "tool_start",
        {
            "name": tool_name,
            "arguments": json.dumps(args_dict),
            "call_id": "call_w",
            "is_safe_read": is_safe_read,
        },
    )
    renderer.event("tool_done", {"name": tool_name, "call_id": "call_w", "ok": True})

    lines = [line.strip() for line in stream.getvalue().splitlines() if line.strip()]
    assert any(expected_action in line and tool_name in line for line in lines)
    if expect_tree:
        assert any("└─" in line and expected_target in line for line in lines)
    else:
        assert any(expected_target in line for line in lines)
        assert not any("└─" in line for line in lines)


def test_renderer_unknown_event_noop_and_target_precedence():
    stream, renderer = _make_renderer(width=100, no_color=False)
    renderer.event("unknown_custom_event", {"anything": 1})
    assert stream.getvalue() == ""

    gh_file_args = json.dumps({"owner": "octocat", "repo": "hello", "path": "src/app.py", "ref": "main"})
    assert renderer._extract_tool_target("mcp__github__github_get_file_content", gh_file_args) == (
        "octocat/hello:src/app.py@main"
    )
    assert renderer._extract_tool_target("run_subagents_parallel", json.dumps({"tasks": [{"task": "audit"}]})) == (
        "audit"
    )


def test_streaming_markdown_buffer_boundaries_fence_table_and_long_list():
    from pocket_agent.frontend.cli.markdown_stream import StreamingMarkdownBuffer

    buf = StreamingMarkdownBuffer(max_block_lines=4)

    # 段落未遇空行前不切出，遇空行立刻切出
    assert buf.feed("First paragraph") == []
    assert buf.feed("\n\n") == ["First paragraph"]

    # 圍欄程式碼區塊即使內含空行也不會中途拆開，收尾圍欄到達才整塊輸出
    assert buf.feed("```python\nx = 1\n\ny = 2\n") == []
    assert buf.feed("```\n") == ["```python\nx = 1\n\ny = 2\n```"]

    # ATX 標題會先切出前段文字並獨立輸出標題
    assert buf.feed("Intro line\n## Next Section\n") == ["Intro line", "## Next Section"]

    # Markdown 表格保留完整分隔線，遇空行一次輸出
    assert buf.feed("| ColA | ColB |\n| --- | --- |\n| 1 | 2 |\n") == []
    assert buf.feed("\n") == ["| ColA | ColB |\n| --- | --- |\n| 1 | 2 |"]

    # 非表格且無空行之長清單達上限會自動切出，剩餘由 flush() 收尾
    assert buf.feed("- a\n- b\n- c\n- d\n- e\n") == ["- a\n- b\n- c\n- d"]
    assert buf.flush() == "- e"
    assert buf.has_pending() is False


@pytest.mark.parametrize("no_color", [False, True])
def test_cli_renderer_streams_rendered_markdown_across_color_and_no_color(no_color):
    set_locale("zh_TW")
    stream = StringIO()
    console_kwargs: dict[str, object] = {"file": stream, "width": 100}
    if no_color:
        console_kwargs["force_terminal"] = False
        console_kwargs["no_color"] = True
    else:
        console_kwargs["force_terminal"] = True
        console_kwargs["color_system"] = "truecolor"
    renderer = CliRenderer(Console(**console_kwargs))  # type: ignore[arg-type]

    chunks = [
        "依截圖，**Private vulnerability reporting** 已啟用，",
        "請確認 `.github/` 目錄。\n\n",
        "詳見 [SECURITY.md](SECURITY.md)。",
    ]
    for ch in chunks:
        renderer.event("text", ch)
    renderer.reply("".join(chunks), seconds=0.5, tokens=42, streamed=True)

    out = stream.getvalue()
    assert "Private vulnerability reporting" in out
    assert ".github/" in out
    assert "SECURITY.md" in out
    assert "**Private" not in out
    assert "`.github/`" not in out
    if no_color:
        assert "\x1b" not in out
    else:
        assert "\x1b[" in out


def test_cli_renderer_flushes_markdown_before_tool_start_and_formats_compact_headings():
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=True, color_system="truecolor", width=80))

    renderer.event("text", "# 一級標題\n\n準備建立 **SECURITY.md**。\n")
    renderer.event("tool_start", {"name": "write_to_file", "arguments": '{"path": "SECURITY.md"}', "call_id": "t1"})
    renderer.event("tool_done", {"name": "write_to_file", "ok": True, "call_id": "t1"})

    out = stream.getvalue()
    assert "Write" in out
    markdown_segment = out.split("Write", 1)[0]
    assert "一級標題" in markdown_segment
    assert "SECURITY.md" in markdown_segment
    assert "**SECURITY.md**" not in markdown_segment
    assert "┏" not in markdown_segment and "╭" not in markdown_segment
    assert "\x1b[2m" not in markdown_segment


def test_cli_renderer_plain_text_fallback_strategy():
    stream = StringIO()
    renderer = CliRenderer(
        Console(file=stream, force_terminal=False, no_color=True, width=80),
        render_markdown=False,
    )
    renderer.event("text", "**raw markdown**")
    out = stream.getvalue()
    assert "**raw markdown**" in out


def test_create_cli_renderable_and_buffer_preserve_multiline_raw_json():
    payload = {f"key_{idx}": f'val_{idx}_"quoted"\\nline' for idx in range(25)}
    raw_json = json.dumps(payload, indent=2)
    assert len(raw_json.splitlines()) > 20

    buf = StreamingMarkdownBuffer(max_block_lines=20)
    assert buf.feed(raw_json) == []
    flushed = buf.flush()
    assert flushed == raw_json

    renderable = create_cli_renderable(flushed)
    assert isinstance(renderable, Syntax)

    stream = StringIO()
    Console(file=stream, force_terminal=False, no_color=True, width=120).print(renderable)
    rendered = stream.getvalue()
    assert "\x1b" not in rendered
    assert '"key_0"' in rendered
    assert '"key_24"' in rendered
    assert '\\"quoted\\"' in rendered
    assert "\\\\nline" in rendered


def test_create_cli_renderable_handles_html_block_and_ignores_isolated_tag_prose():
    html_text = '<div class="card">\n  <p>Hello HTML</p>\n</div>'
    html_renderable = create_cli_renderable(html_text)
    assert isinstance(html_renderable, Syntax)

    html_stream = StringIO()
    Console(file=html_stream, force_terminal=False, no_color=True, width=80).print(html_renderable)
    html_out = html_stream.getvalue()
    assert '<div class="card">' in html_out
    assert "<p>Hello HTML</p>" in html_out

    prose_text = "<tag>[red] not an html block"
    prose_renderable = create_cli_renderable(prose_text)
    assert isinstance(prose_renderable, CliMarkdown)

    prose_stream = StringIO()
    Console(file=prose_stream, force_terminal=False, no_color=True, width=80).print(prose_renderable)
    prose_out = prose_stream.getvalue()
    assert "<tag>" in prose_out
    assert "[red]" in prose_out


def test_cli_markdown_preserves_mixed_html_and_renders_markdown():
    mixed = (
        "## Title\n\n"
        '<div class="box">block html</div>\n\n'
        "Inline <span>preserved</span> and <kbd>Ctrl</kbd> with **bold** text."
    )
    renderable = create_cli_renderable(mixed)
    assert isinstance(renderable, CliMarkdown)

    stream = StringIO()
    Console(file=stream, force_terminal=False, no_color=True, width=100).print(renderable)
    out = stream.getvalue()
    assert "Title" in out
    assert '<div class="box">block html</div>' in out
    assert "<span>" in out
    assert "</span>" in out
    assert "Ctrl" in out
    assert "bold" in out


def test_render_history_restores_goal_prompt_plain_legacy_and_multimodal():
    """歷史回放應將新版、舊版與多模態 /goal 提示詞還原為 `/goal <目標>`，並保留附件與圖片標籤。"""
    from pocket_agent.core.instructions import build_goal_prompt
    from pocket_agent.system.constants import GOAL_PROMPT_PREFIX

    legacy_prompt = f"{GOAL_PROMPT_PREFIX}這是一個長期且可能包含多個步驟的目標。\n舊說明\n\n終極目標：\n舊版目標"
    history = [
        {"role": "user", "content": build_goal_prompt("整理斜線指令清單")},
        {"role": "user", "content": legacy_prompt},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": build_goal_prompt("檢查規格與截圖")},
                {"type": "input_text", "text": "[spec.md]\nlong spec"},
                {"type": "input_image", "image_url": "data:image/png;base64,SECRET"},
            ],
        },
        {"role": "assistant", "content": "已完成檢查。"},
    ]

    for locale, att_tag, img_tag in (
        ("zh_TW", "[附件：spec.md]", "[圖片 × 1]"),
        ("en_US", "[Attachment: spec.md]", "[Image × 1]"),
    ):
        set_locale(locale)
        stream = StringIO()
        renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=120))
        renderer.render_history(history)
        out = stream.getvalue()

        assert "/goal 整理斜線指令清單" in out
        assert "/goal 舊版目標" in out
        assert "/goal 檢查規格與截圖" in out
        assert GOAL_PROMPT_PREFIX not in out
        assert att_tag in out
        assert img_tag in out
        assert "long spec" not in out


def test_toolbar_and_reply_footer_display_context_usage_separately():
    """狀態列與回覆尾註應區分本輪累計消耗與當前上下文水位。"""
    state = CliState("openai", "gpt-6.2-astra")
    state.session_tokens = 98_475
    state.context_used_tokens = 24_000
    state.context_window = 200_000

    bar_text = fragment_list_to_text(toolbar(state, 120))
    assert "ctx 24k/200k (12%)" in bar_text
    assert "98k/200k" not in bar_text

    for locale, expected_ctx in (("zh_TW", "上下文 24k/200k (12%)"), ("en_US", "ctx 24k/200k (12%)")):
        set_locale(locale)
        stream, renderer = _make_renderer(width=120)
        renderer._state = state
        renderer.reply("完成", 1.5, 98_475, streamed=False)
        out = stream.getvalue()
        assert "98475 tokens" in out
        assert expected_ctx in out

    doc_args = json.dumps({"path": "report.pdf", "start_page": 1, "end_page": 5})
    assert renderer._extract_tool_target("read_document", doc_args) == "report.pdf#p1-5"


def test_welcome_omits_mcp_tool_count_in_single_and_auto_route_modes():
    """啟動歡迎狀態列不應重複顯示 MCP 工具數量。"""
    single_state = CliState("openai", "gpt-6.2-astra")
    auto_state = CliState(
        "openai",
        "gpt-6.2-astra",
        auto_route_enabled=True,
        planner_model="gpt-6.2-astra",
        planner_effort="high",
        executor_model="gpt-6.2-sol",
        executor_effort="medium",
    )

    for locale, expected_single, expected_auto in (
        (
            "zh_TW",
            "[ openai ] gpt-6.2-astra · 就緒",
            "[ openai ] Auto-Route (Planner: gpt-6.2-astra [High] → Executor: gpt-6.2-sol [Medium]) · 就緒",
        ),
        (
            "en_US",
            "[ openai ] gpt-6.2-astra · Ready",
            "[ openai ] Auto-Route (Planner: gpt-6.2-astra [High] → Executor: gpt-6.2-sol [Medium]) · Ready",
        ),
    ):
        set_locale(locale)

        stream_single, renderer_single = _make_renderer(width=160)
        renderer_single.welcome(single_state)
        out_single = stream_single.getvalue()
        assert expected_single in out_single
        assert "MCP" not in out_single

        stream_auto, renderer_auto = _make_renderer(width=160)
        renderer_auto.welcome(auto_state)
        out_auto = stream_auto.getvalue()
        assert expected_auto in out_auto
        assert "MCP" not in out_auto


def test_welcome_and_toolbar_display_sandbox_status(monkeypatch):
    """啟動歡迎畫面與底部狀態列應即時反映目前沙盒模式（含跨平台不支援與無效設定）。"""
    state = CliState("openai", "gpt-6.2-astra")

    cases = [
        ("none", "win32", "zh_TW", "沙盒：none（本機未隔離）", "SB: NONE"),
        ("win-low-il", "win32", "zh_TW", "沙盒：win-low-il（Windows 核心唯讀隔離）", "SB: LOW-IL"),
        ("win-low-il", "darwin", "zh_TW", "run_command 將拒絕執行", "SB: LOW-IL!"),
        ("docker", "win32", "zh_TW", "沙盒：docker（權限：workspace-write · 網路：bridge）", "SB: DOCKER"),
        ("wsl", "win32", "en_US", "Sandbox: wsl (compatibility mode, not a security sandbox)", "SB: WSL"),
        ("typo", "win32", "en_US", "Sandbox: typo (invalid setting; run_command will fail closed)", "SB: ERR"),
    ]
    for mode, fake_platform, loc, expected_welcome, expected_badge in cases:
        set_locale(loc)
        monkeypatch.setattr("pocket_agent.frontend.cli.render.sys.platform", fake_platform)
        monkeypatch.setenv("USE_SANDBOX", mode)
        monkeypatch.setenv("SANDBOX_ACCESS", "workspace-write")
        monkeypatch.setenv("SANDBOX_NETWORK", "bridge")

        stream, renderer = _make_renderer(width=160)
        renderer.welcome(state)
        assert expected_welcome in stream.getvalue()
        assert expected_badge in fragment_list_to_text(toolbar(state, 160))


@pytest.mark.parametrize(
    ("loc", "expected_suffix"),
    [
        ("zh_TW", "（已達本輪網路檢索上限）"),
        ("en_US", " (web research limit reached)"),
    ],
)
def test_tool_done_web_limit_blocked_renders_without_tool_start(loc: str, expected_suffix: str):
    """web_guard 硬上限攔截直接發出 tool_done（無前置 tool_start）時應顯示工具與雙語系後綴。"""
    set_locale(loc)
    stream, renderer = _make_renderer(width=120)
    renderer.event(
        "tool_done",
        {
            "call_id": "web-11",
            "name": "read_url_content",
            "arguments": '{"url": "https://example.com/report"}',
            "result": "[調研上限攔截] 已達上限",
            "ok": True,
            "status": "web_limit_blocked",
        },
    )
    out = stream.getvalue()
    assert "read_url_content" in out
    assert "https://example.com/report" in out
    assert expected_suffix in out


def test_dynamic_stderr_handler_routes_through_live_file_proxy(monkeypatch):
    """DynamicStderrHandler 應動態跟隨 sys.stderr 至 Rich.Live 的 FileProxy，且不遺失 WARNING 或多補前置換行。"""
    import logging
    import sys

    from pocket_agent.frontend.cli.render import PlanStepStatus
    from pocket_agent.system.logging_setup import LOG_FORMAT, ConsoleFormatter, DynamicStderrHandler

    stream = StringIO()
    console = Console(file=stream, force_terminal=True, color_system="truecolor", width=100)
    original_stderr = sys.stderr

    handler = DynamicStderrHandler()
    formatter = ConsoleFormatter(LOG_FORMAT)
    handler.setFormatter(formatter)

    # 非 Live 狀態下，ConsoleFormatter 維持前置換行
    record = logging.LogRecord("pocket-agent", logging.WARNING, __file__, 1, "retry warning", (), None)
    assert handler.stream is original_stderr
    assert formatter.format(record).startswith("\n")

    steps = [
        {"index": 1, "title": "Step 1", "status": "pending"},
        {"index": 2, "title": "Step 2", "status": "pending"},
    ]
    status = PlanStepStatus("執行中", steps, console, completed=0, total=2)
    status.start()
    try:
        assert handler.stream is sys.stderr
        assert getattr(handler.stream, "rich_proxied_file", None) is not None
        assert not formatter.format(record).startswith("\n")

        handler.emit(record)
        assert "retry warning" in stream.getvalue()
    finally:
        status.stop()

    assert handler.stream is original_stderr


def test_timed_and_plan_step_status_reuse_spinner_and_advance_frames():
    """TimedStatus 與 PlanStepStatus 應複用單一 Spinner 實例，使動畫幀隨時間推進。"""
    from pocket_agent.frontend.cli.render import PlanStepStatus, TimedStatus

    console = Console(file=StringIO(), force_terminal=False, no_color=True, width=100)

    timed = TimedStatus("思考中…", console)
    sp1 = timed._build_renderable()
    sp2 = timed._build_renderable()
    assert sp1 is sp2
    frame_a = sp1.render(0.0).plain.split()[0]
    frame_b = sp1.render(0.25).plain.split()[0]
    assert frame_a != frame_b

    steps = [{"index": 1, "title": "Edit README", "status": "in_progress"}]
    plan_status = PlanStepStatus("執行中", steps, console, completed=0, total=1)
    grp1 = plan_status._build_renderable()
    grp2 = plan_status._build_renderable()
    p_sp1 = grp1.renderables[0]
    p_sp2 = grp2.renderables[0]
    assert p_sp1 is p_sp2
    p_frame_a = p_sp1.render(0.0).plain.split()[0]
    p_frame_b = p_sp1.render(0.25).plain.split()[0]
    assert p_frame_a != p_frame_b


def test_start_phase_status_stops_existing_active_status():
    """_start_phase_status 啟動新 Live 狀態前應先停止既有的 _active_status。"""
    from unittest.mock import Mock

    _, renderer = _make_renderer(force_terminal=True)
    old_status = Mock()
    renderer._active_status = old_status
    renderer._start_phase_status("執行中")
    try:
        old_status.stop.assert_called_once()
        assert renderer._active_status is not old_status
    finally:
        renderer._stop_status()
