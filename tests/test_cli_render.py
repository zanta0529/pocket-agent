from io import StringIO

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text
from rich.cells import cell_len
from rich.console import Console

from pocket_agent.frontend.cli.render import CliRenderer, toolbar
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.system.i18n import set_locale


@pytest.mark.parametrize("width", [0, 1, 5, 40, 60, 80, 120])
def test_toolbar_width_and_literal_markup(width):
    state = CliState("openai", "<中文模型>[red]" * 20, ["中文 path.txt"])
    text = fragment_list_to_text(toolbar(state, width))
    assert cell_len(text) <= width
    if width >= 40:
        assert "待送 1" in text


def test_plain_output_preserves_literal_markup_and_markdown():
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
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
    assert "Accept-edits: OFF" in fragment_list_to_text(toolbar(state, 100))
    state.accept_edits = True
    assert "Accept-edits: ON" in fragment_list_to_text(toolbar(state, 100))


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
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.event("tool_start", {"name": "read_file", "is_safe_read": True})
    renderer.event("tool_done", {"name": "read_file", "ok": True})
    renderer.event("tool_start", {"name": "write_to_file", "is_safe_read": False})
    renderer.event("tool_done", {"name": "write_to_file", "ok": True})
    renderer.event("tool_start", {"name": "run_command", "is_safe_read": False})
    renderer.event("tool_done", {"name": "run_command", "ok": True})
    renderer.event("read", "path.txt")

    output = stream.getvalue()
    assert "● Read (read_file)" in output
    assert "● Write (write_to_file)" in output
    assert "● Action (run_command)" in output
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
    output = stream.getvalue()
    assert output.count("● Pocket Agent") == 1
    assert "second round" in output
    assert "│ 💭 " not in output


def test_stream_round_start_without_content_no_extra_newline():
    """round_start 在沒有串流內容時，不輸出多餘換行。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    # 沒有先輸出 text 就發 round_start
    renderer.event("round_start", "")
    # 狀態應保持重置
    assert renderer._stream_header_printed is False
    assert renderer._stream_has_content is False


# ── F2: tool_done 結果標記 ────────────────────────────


def test_tool_done_ok_prints_nothing():
    """tool_done ok=True 成功時不印出冗餘訊息。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.event("tool_done", {"name": "read_file", "ok": True})
    output = stream.getvalue()
    assert output == ""


def test_tool_done_fail_prints_cross():
    """tool_done ok=False 印 ✗ 工具名。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.event("tool_done", {"name": "write_to_file", "ok": False})
    output = stream.getvalue()
    assert "✗" in output
    assert "write_to_file" in output


# ── F3: thinking 縮排顯示 ─────────────────────────────


def test_thinking_event_buffers_and_updates_spinner():
    """thinking 不再逐行印出，而是動態更新至 spinner。"""
    from unittest.mock import Mock, patch

    renderer = CliRenderer(Console(file=StringIO(), force_terminal=False, no_color=True, width=120))
    renderer._active_status = Mock()
    with patch("pocket_agent.frontend.cli.render.monotonic", side_effect=[1.0, 1.2]):
        renderer.event("thinking", " Line one\n")
        renderer.event("thinking", "Line two ")

    assert renderer._thinking_buffer == " Line one\nLine two "
    renderer._active_status.update.assert_called_with("思考中… Line one Line two")


def test_thinking_event_truncates_long_line():
    """thinking buffer 超過 60 字元時截斷前方，保留最後。"""
    from unittest.mock import Mock

    renderer = CliRenderer(Console(file=StringIO(), force_terminal=False, no_color=True, width=120))
    renderer._active_status = Mock()
    long_line = "A" * 100
    renderer.event("thinking", long_line)

    # "..." (3) + A*57 (57) = 60
    expected = "..." + ("A" * 57)
    renderer._active_status.update.assert_called_with(f"思考中… {expected}")


def test_thinking_empty_does_not_print():
    """空字串 thinking 事件不輸出任何內容。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.event("thinking", "")
    renderer.event("thinking", "   \n   ")
    assert stream.getvalue().strip() == ""


# ── reply() streamed 參數 ─────────────────────────────


def test_reply_streamed_skips_content():
    """reply(streamed=True) 不重複印 Markdown 內容，只印 footer。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    # 模擬已串流文字
    renderer._stream_has_content = True
    renderer._stream_header_printed = True
    renderer.reply("**answer**", 1.0, 10, streamed=True)
    output = stream.getvalue()
    # 不應有 Markdown 渲染（no_color 下 **answer** 渲染為 answer）
    # 但重點是「● Pocket Agent」標頭不應重複
    assert "● Pocket Agent" not in output
    # footer 應存在
    assert "本輪已返回" in output
    # 串流旗標應重置
    assert renderer._stream_header_printed is False
    assert renderer._stream_has_content is False


def test_reply_not_streamed_prints_content():
    """reply(streamed=False) 仍完整印出標頭與 Markdown。"""
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=80))
    renderer.reply("**answer**", 1.0, 10, streamed=False)
    output = stream.getvalue()
    assert "● Pocket Agent" in output
    assert "answer" in output
    assert "本輪已返回" in output


def test_tool_done_not_found_renders_soft_suffix_without_error_panel():
    """status='not_found' 以淡灰附註單行／兩行柔和顯示，不印出紅色失敗面板。"""
    # 1. zh_TW 寬度充足：單行顯示
    set_locale("zh_TW")
    stream_zh = StringIO()
    renderer_zh = CliRenderer(Console(file=stream_zh, force_terminal=False, no_color=True, width=100))
    renderer_zh.event(
        "tool_start",
        {
            "call_id": "c1",
            "name": "list_dir",
            "arguments": '{"path": ".generate-system-docs"}',
            "is_safe_read": True,
        },
    )
    renderer_zh.event(
        "tool_done",
        {
            "call_id": "c1",
            "name": "list_dir",
            "ok": True,
            "status": "not_found",
            "result": "[NOT_FOUND] 目錄不存在：.generate-system-docs",
        },
    )
    out_zh = stream_zh.getvalue()
    assert "● Read (list_dir)" in out_zh
    assert ".generate-system-docs" in out_zh
    assert "（不存在）" in out_zh
    assert "✗" not in out_zh
    assert "工具執行失敗" not in out_zh

    # 2. en_US 寬度狹窄：單行 (51) 超過 43 觸發樹狀降級，第二行 (38 <= 44) 不斷詞折行
    set_locale("en_US")
    stream_en = StringIO()
    renderer_en = CliRenderer(Console(file=stream_en, force_terminal=False, no_color=True, width=44))
    renderer_en.event(
        "tool_start",
        {
            "call_id": "c2",
            "name": "list_dir",
            "arguments": '{"path": ".generate-system-docs"}',
            "is_safe_read": True,
        },
    )
    renderer_en.event(
        "tool_done",
        {
            "call_id": "c2",
            "name": "list_dir",
            "ok": True,
            "status": "not_found",
            "result": "[NOT_FOUND] Directory not found: .generate-system-docs",
        },
    )
    out_en = stream_en.getvalue()
    assert "● Read (list_dir)" in out_en
    assert "└─" in out_en
    assert "(not found)" in out_en
    assert "✗" not in out_en

    # 3. 真正錯誤 (status='error', ok=False) 仍顯示 ✗ 與失敗面板
    stream_err = StringIO()
    renderer_err = CliRenderer(Console(file=stream_err, force_terminal=False, no_color=True, width=100))
    renderer_err.event(
        "tool_done",
        {
            "call_id": "c3",
            "name": "list_dir",
            "ok": False,
            "status": "error",
            "result": "[ERROR] boom",
        },
    )
    out_err = stream_err.getvalue()
    assert "✗" in out_err
    assert "boom" in out_err


def test_tool_done_overwrite_required_renders_soft_suffix_without_error_panel():
    """status='overwrite_required' 以柔和附註顯示，不印出紅色失敗面板。"""
    set_locale("zh_TW")
    stream_zh = StringIO()
    renderer_zh = CliRenderer(Console(file=stream_zh, force_terminal=False, no_color=True, width=120))
    renderer_zh.event(
        "tool_start",
        {
            "call_id": "ow1",
            "name": "write_to_file",
            "arguments": '{"path": "docs/architecture/architecture-generated.md", "content": "x"}',
            "is_safe_read": False,
        },
    )
    renderer_zh.event(
        "tool_done",
        {
            "call_id": "ow1",
            "name": "write_to_file",
            "ok": True,
            "status": "overwrite_required",
            "result": "[OVERWRITE_REQUIRED] 檔案 docs/architecture/architecture-generated.md 已存在。",
        },
    )
    out_zh = stream_zh.getvalue()
    assert "● Write (write_to_file)" in out_zh
    assert "architecture-generated.md" in out_zh
    assert "（已存在，需確認覆寫）" in out_zh
    assert "✗" not in out_zh
    assert "工具執行失敗" not in out_zh

    set_locale("en_US")
    stream_en = StringIO()
    renderer_en = CliRenderer(Console(file=stream_en, force_terminal=False, no_color=True, width=120))
    renderer_en.event(
        "tool_start",
        {
            "call_id": "ow2",
            "name": "write_to_file",
            "arguments": '{"path": "docs/architecture/architecture-generated.md", "content": "x"}',
            "is_safe_read": False,
        },
    )
    renderer_en.event(
        "tool_done",
        {
            "call_id": "ow2",
            "name": "write_to_file",
            "ok": True,
            "status": "overwrite_required",
            "result": "[OVERWRITE_REQUIRED] File docs/architecture/architecture-generated.md already exists.",
        },
    )
    out_en = stream_en.getvalue()
    assert "● Write (write_to_file)" in out_en
    assert "(exists, overwrite required)" in out_en
    assert "✗" not in out_en
    assert "Tool execution failed" not in out_en


def test_tool_done_target_not_found_renders_soft_suffix_without_error_panel():
    """replace_file_content 回傳 target_not_found 狀態時應顯示柔和後綴，不印出失敗紅框或叉號。"""
    for locale, suffix, err_word in (
        ("zh_TW", "（未找到相符內容）", "工具執行失敗"),
        ("en_US", "(target not found)", "Tool execution failed"),
    ):
        set_locale(locale)
        stream = StringIO()
        renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=120))
        renderer.event(
            "tool_start",
            {
                "call_id": "tnf1",
                "name": "replace_file_content",
                "arguments": '{"path": "docs/guide.md", "target": "x", "replacement": "y"}',
                "is_safe_read": False,
            },
        )
        renderer.event(
            "tool_done",
            {
                "call_id": "tnf1",
                "name": "replace_file_content",
                "ok": True,
                "status": "target_not_found",
                "result": "[TARGET_NOT_FOUND] missing",
            },
        )
        out = stream.getvalue()
        assert "● Write (replace_file_content)" in out
        assert suffix in out
        assert "✗" not in out
        assert err_word not in out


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
