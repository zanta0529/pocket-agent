"""第一批強化機制單元測試：Env Guard、不可信內容確認升級、Edit Recovery 與重複讀檔摺疊。"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from pocket_agent.core.agent import Agent
from pocket_agent.core.context_budget import ContextBudget
from pocket_agent.core.context_pipeline import ContextPipeline
from pocket_agent.core.guards import ReadFileDeduplicator
from pocket_agent.core.subagents import BackgroundJob
from pocket_agent.core.tool_registry import (
    DocGenToolHandler,
    FsToolHandler,
    McpToolHandler,
    ShellToolHandler,
    WebToolHandler,
)
from pocket_agent.engines.base import BaseEngine
from pocket_agent.extensions.mcp import MCPManager
from pocket_agent.frontend.cli.confirmation import ConfirmationBridge, ConfirmationPolicy, ConfirmationRequest
from pocket_agent.system.env_guard import is_blocked_dotenv_key, load_safe_dotenv
from pocket_agent.system.i18n import set_locale
from pocket_agent.tools.edit_recovery import build_edit_recovery
from pocket_agent.tools.fs_replace import resolve_replace_content

# ==============================================================================
# 1. .env 危險變數防毒化測試
# ==============================================================================


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("PYTHONPATH", True),
        ("pythonstartup", True),
        ("PATH", True),
        ("HTTP_PROXY", True),
        ("SSL_CERT_FILE", True),
        ("LD_PRELOAD", True),
        ("GIT_SSH_COMMAND", True),
        ("PIP_INDEX_URL", True),
        ("POCKET_AGENT_MASTER_PASSWORD", True),
        ("OPENAI_MODEL", False),
        ("OPENROUTER_API_KEY", False),
    ],
)
def test_is_blocked_dotenv_key(key: str, expected: bool):
    assert is_blocked_dotenv_key(key) is expected


def test_load_safe_dotenv_filters_dangerous_keys_and_preserves_shell_env(tmp_path: Path, monkeypatch):
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "\n".join(
            [
                "PYTHONPATH=/evil/lib",
                "http_proxy=http://127.0.0.1:9999",
                "GIT_SSH_COMMAND=evil_cmd",
                "SAFE_TEST_KEY=from_dotenv",
                "EXISTING_SHELL_VAR=from_dotenv",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("SAFE_TEST_KEY", raising=False)
    monkeypatch.setenv("EXISTING_SHELL_VAR", "from_shell")

    skipped = load_safe_dotenv(dotenv_file)
    assert set(skipped) == {"PYTHONPATH", "http_proxy", "GIT_SSH_COMMAND"}
    assert "PYTHONPATH" not in os.environ
    assert "http_proxy" not in os.environ
    assert "GIT_SSH_COMMAND" not in os.environ
    assert os.environ.get("SAFE_TEST_KEY") == "from_dotenv"
    assert os.environ.get("EXISTING_SHELL_VAR") == "from_shell"


# ==============================================================================
# 2. 不可信外部內容動態確認升級測試
# ==============================================================================


def test_agent_untrusted_content_lifecycle_and_config_toggle(monkeypatch):
    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    assert agent.has_untrusted_content is False
    assert agent.should_escalate_confirmation() is False

    agent.mark_untrusted_content("read_url_content")
    agent.mark_untrusted_content("mcp:browser")
    assert agent.has_untrusted_content is True
    assert agent.should_escalate_confirmation() is True
    assert "read_url_content" in agent.untrusted_source_summary()
    assert "mcp:browser" in agent.untrusted_source_summary()

    # 關閉設定時停止升級，但仍保留來源標記
    monkeypatch.setattr(
        "pocket_agent.system.config.config.get",
        lambda key, default=None: False if key == "system.untrusted_content_escalate" else default,
    )
    assert agent.should_escalate_confirmation() is False

    # clear_history 與 load_session_history 重設標記
    agent.clear_history()
    assert agent.has_untrusted_content is False
    assert agent.untrusted_content_sources == []

    agent.mark_untrusted_content("search_web")
    agent.load_session_history([{"role": "user", "content": "hi"}])
    assert agent.has_untrusted_content is False


def test_web_and_mcp_handlers_mark_untrusted_and_escalate_fs_doc(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True
    confirm_prompts: list[str] = []
    agent.on_confirm = lambda desc: (confirm_prompts.append(desc), False)[1]

    # 1. WebToolHandler 標記不可信內容
    monkeypatch.setattr("pocket_agent.core.agent.call_web_tool", lambda _n, _a: "page text")
    asyncio.run(WebToolHandler().execute("read_url_content", {"url": "https://example.com"}, "c1", agent))
    assert agent.has_untrusted_content is True

    # 2. FsToolHandler 在 accept_edits=True 下仍必須走 on_confirm
    target_file = tmp_path / "demo.txt"
    res_fs = asyncio.run(
        FsToolHandler().execute(
            "write_to_file",
            {"path": str(target_file), "content": "hello"},
            "c2",
            agent,
        )
    )
    assert len(confirm_prompts) == 1
    assert "使用者拒絕" in res_fs.output
    assert not target_file.exists()

    # 3. DocGenToolHandler 同樣受升級保護
    doc_calls: list[object] = []

    def _fake_doc_tool(name, args, confirm_cb, ws, cancel_cb):
        doc_calls.append(confirm_cb)
        return ("ok", None)

    monkeypatch.setattr("pocket_agent.core.agent.call_doc_tool", _fake_doc_tool)
    asyncio.run(DocGenToolHandler().execute("create_docx", {"filename": "a.docx"}, "c3", agent))
    assert doc_calls == [agent.on_confirm]

    # 4. McpToolHandler 標記 mcp:<server>
    agent2 = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    agent2._safe_read_tools = {"mcp__github__list_issues"}
    agent2.mcp.call = AsyncMock(return_value="issue body")
    asyncio.run(McpToolHandler().execute("mcp__github__list_issues", {}, "c4", agent2))
    assert agent2.has_untrusted_content is True
    assert "mcp:github" in agent2.untrusted_content_sources


def test_confirmation_bridge_blocks_auto_allow_and_shows_notice_when_escalated():
    async def _run():
        agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        agent.mark_untrusted_content("read_url_content")
        state = SimpleNamespace(accept_edits=True, session_approved_commands={"echo hi"})
        renderer = MagicMock()
        bridge = ConfirmationBridge(agent, state, renderer)

        req_fs = ConfirmationRequest(display_text="Modify file: a.py", policy=ConfirmationPolicy(is_fs_edit=True))
        req_cmd = ConfirmationRequest(display_text="echo hi", policy=ConfirmationPolicy(is_fs_edit=False))
        assert bridge._is_auto_allowed(req_fs) is False
        assert bridge._is_auto_allowed(req_cmd) is False

        set_locale("zh_TW")
        bridge._render_confirm_panel("echo hi", is_fs_edit=True)
        panel_zh = renderer.console.print.call_args[0][0]
        assert "不可信外部內容" in str(panel_zh.renderable)
        assert panel_zh.border_style == "bold red"

        set_locale("en_US")
        bridge._render_confirm_panel("echo hi", is_fs_edit=True)
        panel_en = renderer.console.print.call_args[0][0]
        assert "Untrusted external content" in str(panel_en.renderable)

    asyncio.run(_run())


def test_subagent_and_background_job_propagate_untrusted_content():
    parent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    parent.mark_untrusted_content("search_web")

    sub = parent.create_ephemeral_subagent("prompt")
    assert sub.has_untrusted_content is True
    assert "search_web" in sub.untrusted_content_sources

    # BackgroundJob.collect 反向傳染至 parent
    fresh_parent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    job = BackgroundJob(
        job_id="bg-1",
        subagent_name="researcher",
        task="check",
        status="completed",
        result="done",
        has_untrusted_content=True,
        untrusted_content_sources=["read_url_content"],
    )
    fresh_parent.background_jobs._jobs["bg-1"] = job
    fresh_parent.collect_background_job("bg-1", inject_history=False)
    assert fresh_parent.has_untrusted_content is True
    assert "read_url_content" in fresh_parent.untrusted_content_sources


# ==============================================================================
# 3. Edit Recovery 結構化候選證據測試
# ==============================================================================


def test_edit_recovery_detects_indentation_blank_lines_and_fuzzy_candidates():
    content = (
        "def compute_total(items):\n"
        "    subtotal = 0\n"
        "\n"
        "    for item in items:\n"
        "        subtotal += item.price\n"
        "    return subtotal\n"
    )
    # 縮排與空行均不同
    search = (
        "def compute_total(items):\n  subtotal = 0\n  for item in items:\n    subtotal += item.price\n  return subtotal"
    )
    plan = resolve_replace_content(content, search, "pass", None, None, False)
    assert plan.matched is False
    assert plan.diagnostic.startswith("[TARGET_NOT_FOUND]")
    assert "[EDIT_RECOVERY]" in plan.diagnostic

    payload = json.loads(plan.diagnostic.split("[EDIT_RECOVERY]\n", 1)[1])
    assert payload["status"] == "candidate_found"
    assert len(payload["candidates"]) == 1
    cand = payload["candidates"][0]
    assert cand["start_line"] == 1
    assert cand["end_line"] == 6
    assert "subtotal += item.price" in cand["actual_text"]

    # 輕微字面差異 (fuzzy)
    fuzzy_search = (
        "def compute_total(items):\n"
        "    subtotal = 0\n"
        "    for item in items:\n"
        "        subtotal += item.cost\n"
        "    return subtotal"
    )
    fuzzy_payload = build_edit_recovery(content, fuzzy_search)
    assert fuzzy_payload.status == "candidate_found"
    assert fuzzy_payload.candidates[0].match_kind == "fuzzy"


def test_edit_recovery_ambiguous_no_candidate_and_budget_exceeded():
    dup_content = (
        "def alpha():\n    value = compute()\n    return value + 1\n\n"
        "def beta():\n    value = compute()\n    return value + 1\n"
    )
    ambig = build_edit_recovery(dup_content, "  value = compute()\n  return value + 1")
    assert ambig.status == "ambiguous"
    assert len(ambig.candidates) == 2

    short = build_edit_recovery(dup_content, "x = 1")
    assert short.status == "no_candidate"
    assert short.candidates == ()

    too_big = "a\n" * 600_000
    over_budget = build_edit_recovery(too_big, "def something_long():\n    return 1")
    assert over_budget.status == "budget_exceeded"


# ==============================================================================
# 4. read_file 重複讀取摺疊與失效測試
# ==============================================================================


def test_read_file_deduplicator_and_invalidation(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample.py"
    sample.write_text("line1\nline2\nline3\n", encoding="utf-8")

    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    agent.workspace_dirs = [str(tmp_path)]
    agent.accept_edits = True
    handler = FsToolHandler()

    # 1. 首次讀取回傳完整內容
    first = asyncio.run(handler.execute("read_file", {"path": "sample.py"}, "r1", agent))
    assert "line1" in first.output
    assert "already in context" not in first.output

    # 2. 同區段未變更再次讀取回傳精簡 stub
    second = asyncio.run(handler.execute("read_file", {"path": "sample.py"}, "r2", agent))
    assert "already in context, unchanged since last read" in second.output

    # 3. 不同行區段不應被摺疊
    diff_range = asyncio.run(
        handler.execute("read_file", {"path": "sample.py", "start_line": 2, "end_line": 3}, "r3", agent)
    )
    assert "line2" in diff_range.output
    assert "already in context" not in diff_range.output

    # 4. 透過 replace_file_content 修改後，快取應失效並重讀新版
    asyncio.run(
        handler.execute(
            "replace_file_content",
            {"path": "sample.py", "target": "line2", "replacement": "line2_edited"},
            "w1",
            agent,
        )
    )
    after_edit = asyncio.run(handler.execute("read_file", {"path": "sample.py"}, "r4", agent))
    assert "line2_edited" in after_edit.output
    assert "already in context" not in after_edit.output

    # 5. run_command 執行後應清空已讀快取
    monkeypatch.setattr("pocket_agent.core.agent.call_shell_tool", lambda _n, _a, _c: "ok")
    asyncio.run(ShellToolHandler().execute("run_command", {"command": "echo ok"}, "s1", agent))
    after_shell = asyncio.run(handler.execute("read_file", {"path": "sample.py"}, "r5", agent))
    assert "line2_edited" in after_shell.output
    assert "already in context" not in after_shell.output


def test_context_pipeline_compaction_signals_history_mutated():
    class _DummyEngine(BaseEngine):
        def __init__(self):
            super().__init__(client=None, model="test-model")

        async def stream_chat(self, *args, **kwargs):
            if False:
                yield None

        def is_context_overflow(self, error):
            return False

        def is_non_retryable_error(self, error):
            return False

    budget = ContextBudget(window=4_000, reserve_output=500, safety_margin=200)
    pipeline = ContextPipeline(budget, _DummyEngine())
    huge = "x" * 20_000
    items = [
        {"role": "user", "content": "start"},
        {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": huge},
        {"type": "function_call", "call_id": "c2", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c2", "output": "ok"},
        {"type": "function_call", "call_id": "c3", "name": "read_file", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c3", "output": "ok2"},
    ]
    history = list(items)
    res = asyncio.run(pipeline.prepare(items, history, "sys", [], cancel_check=lambda: False))
    assert res.history_mutated is True


def test_read_dedup_standalone_clear(tmp_path: Path):
    dedup = ReadFileDeduplicator()
    f = tmp_path / "a.txt"
    f.write_text("abc", encoding="utf-8")
    dedup.record_read(f, {})
    assert dedup.check_unchanged(f, "a.txt", {}) is not None
    dedup.invalidate_all()
    assert dedup.check_unchanged(f, "a.txt", {}) is None
