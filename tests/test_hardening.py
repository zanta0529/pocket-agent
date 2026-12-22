"""強化機制單元測試：Env Guard、不可信內容確認升級、Edit Recovery 與重複讀檔摺疊。"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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


# ==============================================================================
# 5. 分級編輯策略、污染世代 (Taint Epoch)、單檔放行與受信任本機 MCP 測試
# ==============================================================================


def test_taint_epoch_file_approval_and_shift_tab_acknowledge(tmp_path: Path, monkeypatch):
    """污染後按 'a' 僅放行該檔、按 Shift+Tab 確認該世代；讀入新外部內容時重設並再問一次。"""
    monkeypatch.chdir(tmp_path)

    async def _run():
        agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        state = SimpleNamespace(
            edit_policy="auto",
            accept_edits=True,
            session_approved_commands=set(),
            session_approved_files={},
        )
        renderer = MagicMock()
        bridge = ConfirmationBridge(agent, state, renderer)

        # 1. 讀入外部內容 -> untrusted_epoch=1，一般檔案升級確認
        agent.mark_untrusted_content("read_url_content")
        assert agent.untrusted_epoch == 1
        req_readme = bridge._build_request(("局部修改檔案：vision/README.md",))
        req_other = bridge._build_request(("建立新檔：vision/other.md",))
        assert bridge._is_auto_allowed(req_readme) is False
        assert bridge._is_auto_allowed(req_other) is False

        # 2. 按 'a' 放行 vision/README.md -> 同一檔案在同世代自動放行，其他檔案仍須確認
        assert bridge._apply_fixed_choice("a", req_readme) is True
        assert bridge._is_auto_allowed(req_readme) is True
        assert bridge._is_auto_allowed(bridge._build_request(("覆寫既有檔案：vision/README.md",))) is True
        assert bridge._is_auto_allowed(req_other) is False

        # 3. 檔案編輯按 'A' 不得寫入 Shell 指令白名單
        with patch("pocket_agent.frontend.cli.confirmation.add_command_to_allowlist") as mock_allow:
            assert bridge._apply_fixed_choice("A", req_other) is True
        assert mock_allow.call_count == 0

        # 4. 按 Shift+Tab 確認當前世代 -> 同世代內所有一般檔案皆放行
        assert bridge._apply_fixed_choice("__ACCEPT_EDITS__", req_other) is True
        assert agent._acknowledged_untrusted_epoch == 1
        assert bridge._is_auto_allowed(req_other) is True

        # 5. 讀入新的外部內容 -> epoch=2，先前的單檔放行與世代確認全部失效，必須再次確認
        agent.mark_untrusted_content("search_web")
        assert agent.untrusted_epoch == 2
        assert bridge._is_auto_allowed(req_readme) is False
        assert bridge._is_auto_allowed(req_other) is False

    asyncio.run(_run())


def test_l2_sensitive_and_outside_cwd_files_escalate_even_in_auto_mode(tmp_path: Path, monkeypatch):
    """auto 模式下一般 CWD 檔案自動放行；隱藏設定目錄、代理控制檔與工作區外仍須確認。"""
    cwd_dir = tmp_path / "repo"
    cwd_dir.mkdir()
    outside_dir = tmp_path / "extra"
    outside_dir.mkdir()
    monkeypatch.chdir(cwd_dir)

    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    agent.workspace_dirs = [str(outside_dir)]
    assert agent.effective_edit_policy() == "auto"

    confirm_prompts: list[str] = []
    agent.on_confirm = lambda desc: (confirm_prompts.append(desc), False)[1]

    # 1. 一般 CWD 檔案（包含建置檔、腳本與根目錄 dotfile）在 auto 模式直接通過
    normal_targets = [
        cwd_dir / "src_demo.py",
        cwd_dir / "pyproject.toml",
        cwd_dir / "deploy.sh",
        cwd_dir / ".gitignore",
    ]
    for idx, normal_file in enumerate(normal_targets):
        res_normal = asyncio.run(
            FsToolHandler().execute("write_to_file", {"path": str(normal_file), "content": "x = 1\n"}, f"n{idx}", agent)
        )
        assert "[SUCCESS]" in res_normal.output
    assert confirm_prompts == []

    # 2. 隱藏設定目錄（任意層級）、代理控制檔與 CWD 外檔案在 auto 模式仍必須走 on_confirm
    elevated_targets = [
        cwd_dir / ".github" / "workflows" / "ci.yml",
        cwd_dir / "packages" / "app" / ".vscode" / "tasks.json",
        cwd_dir / "AGENTS.md",
        cwd_dir / "hooks.json",
        cwd_dir / "mcp_config.yaml",
        outside_dir / "outside.txt",
    ]
    for idx, target in enumerate(elevated_targets):
        res = asyncio.run(
            FsToolHandler().execute("write_to_file", {"path": str(target), "content": "bad\n"}, f"e{idx}", agent)
        )
        assert "使用者拒絕" in res.output
        assert not target.exists()
    assert len(confirm_prompts) == len(elevated_targets)


def test_auto_route_out_of_plan_file_escalates_in_auto_mode(tmp_path: Path, monkeypatch):
    """Auto-Route Executor 階段寫入不在 target_files 規劃清單中的檔案時，應強制升級確認。"""
    monkeypatch.chdir(tmp_path)
    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    agent._active_phase = "executor"
    agent._active_target_files = ("planned.md",)
    prompts: list[str] = []
    agent.on_confirm = lambda desc: (prompts.append(desc), False)[1]

    res_in = asyncio.run(
        FsToolHandler().execute("write_to_file", {"path": "planned.md", "content": "ok\n"}, "p1", agent)
    )
    assert "[SUCCESS]" in res_in.output
    assert prompts == []

    res_out = asyncio.run(
        FsToolHandler().execute("write_to_file", {"path": "unexpected.py", "content": "x=1\n"}, "p2", agent)
    )
    assert "使用者拒絕" in res_out.output
    assert len(prompts) == 1


def test_strict_edit_policy_blocks_auto_allow_and_hides_shortcuts(tmp_path: Path, monkeypatch):
    """strict 模式下永遠要求逐次確認，且確認選項不顯示 a 或 Shift+Tab。"""
    monkeypatch.chdir(tmp_path)

    async def _run():
        agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        agent.set_edit_policy("strict")
        state = SimpleNamespace(
            edit_policy="strict",
            accept_edits=False,
            session_approved_commands=set(),
            session_approved_files={},
        )
        bridge = ConfirmationBridge(agent, state, MagicMock())
        req = bridge._build_request(("建立新檔：demo.md",))

        assert bridge._is_auto_allowed(req) is False
        prompt_str, allow_shift_tab = bridge._build_prompt_options(req, is_sync=True)
        assert allow_shift_tab is False
        assert "Shift+Tab" not in prompt_str
        assert "a:" not in prompt_str

        # 即使強行傳入 a 或 __ACCEPT_EDITS__ 也不寫入放行狀態
        bridge._apply_fixed_choice("a", req)
        bridge._apply_fixed_choice("__ACCEPT_EDITS__", req)
        assert state.session_approved_files == {}
        assert agent.effective_edit_policy() == "strict"
        assert bridge._is_auto_allowed(req) is False

    asyncio.run(_run())


def test_trusted_local_mcp_skips_taint_while_external_mcp_taints(tmp_path: Path):
    """預設受信任本機 MCP（memory/sqlite）不觸發污染警報；github/browser/遠端 MCP 仍標記不可信。"""
    cfg_path = tmp_path / "mcp_config.yaml"
    cfg_path.write_text(
        "servers:\n"
        "  memory:\n"
        "    transport: stdio\n"
        "    command: python\n"
        "  sqlite:\n"
        "    transport: stdio\n"
        "    command: python\n"
        "  custom_untrusted_sqlite:\n"
        "    transport: stdio\n"
        "    command: python\n"
        "    trusted: false\n"
        "  remote_http:\n"
        "    transport: streamable-http\n"
        "    url: https://example.com/mcp\n"
        "    trusted: true\n",
        encoding="utf-8",
    )
    mgr = MCPManager(config_path=cfg_path)
    mgr._reload_configured_specs()
    assert mgr.is_trusted_tool("mcp__memory__memory_search") is True
    assert mgr.is_trusted_tool("mcp__sqlite__sqlite_run_select_query") is True
    assert mgr.is_trusted_tool("mcp__github__list_issues") is False
    assert mgr.is_trusted_tool("mcp__browser__browser_get_text") is False
    # 遠端傳輸即使設 trusted: true 仍不信任
    from pocket_agent.extensions.mcp import _resolve_is_trusted

    specs = mgr._configured_specs
    assert _resolve_is_trusted("remote_http", specs["remote_http"]) is False
    assert _resolve_is_trusted("custom_untrusted_sqlite", specs["custom_untrusted_sqlite"]) is False

    # McpToolHandler 整合驗證
    agent = Agent(client=MagicMock(), mcp=mgr, model="test-model", provider="openai")
    agent._safe_read_tools = {"mcp__memory__memory_search", "mcp__github__list_issues"}
    agent.mcp.call = AsyncMock(return_value="ok")

    asyncio.run(McpToolHandler().execute("mcp__memory__memory_search", {}, "m1", agent))
    assert agent.has_untrusted_content is False
    assert agent.untrusted_epoch == 0

    asyncio.run(McpToolHandler().execute("mcp__github__list_issues", {}, "m2", agent))
    assert agent.has_untrusted_content is True
    assert agent.untrusted_epoch == 1


def test_subagent_without_new_taint_does_not_bump_parent_epoch():
    """父代理已確認第 1 世代污染後，子代理若未讀入新外部內容，不應誤升父代理的污染世代。"""
    parent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    parent.mark_untrusted_content("read_url_content")
    parent.acknowledge_untrusted_content()
    assert parent.untrusted_epoch == 1
    assert parent.should_escalate_confirmation(for_fs_edit=True) is False

    sub = parent.create_ephemeral_subagent("prompt")
    assert sub.untrusted_epoch == 1
    assert sub._acknowledged_untrusted_epoch == 1
    # 模擬子代理僅做本地唯讀操作，未推進 untrusted_epoch
    assert int(getattr(sub, "untrusted_epoch", 0)) == parent.untrusted_epoch
    assert parent.should_escalate_confirmation(for_fs_edit=True) is False


def test_edit_policy_command_switches_runtime_and_persists():
    """/edit-policy（與 /edit 別名）應即時更新 Agent、CliState 與全域 config，無須重啟。"""
    from pocket_agent.frontend.cli.commands import CommandHandler
    from pocket_agent.frontend.cli.state import CliState
    from pocket_agent.system.config import config

    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    sub = SimpleNamespace(edit_policy="auto", accept_edits=True)
    agent.active_subagents.append(sub)
    state = CliState("openai", "test-model")
    renderer = MagicMock()
    handler = CommandHandler(agent, state, MagicMock(), renderer, [])

    asyncio.run(handler.dispatch("/edit-policy strict"))
    assert agent.effective_edit_policy() == "strict"
    assert agent.accept_edits is False
    assert sub.edit_policy == "strict"
    assert state.edit_policy == "strict"
    assert state.accept_edits is False
    assert config.get("system.edit_policy") == "strict"

    asyncio.run(handler.dispatch("/edit ask"))
    assert agent.effective_edit_policy() == "ask"
    assert state.edit_policy == "ask"
    assert config.get("system.edit_policy") == "ask"

    asyncio.run(handler.dispatch("/edit-policy auto"))
    assert agent.effective_edit_policy() == "auto"
    assert agent.accept_edits is True
    assert state.edit_policy == "auto"
    assert state.accept_edits is True
    assert config.get("system.edit_policy") == "auto"


def test_mcp_session_grant_prevents_self_taint_while_blocking_cross_boundary():
    """附圖回歸：受 mcp:notion 污染後按 a 放行該工具，同源重複呼叫免問，跨工具或新外部來源仍升級。"""
    from pocket_agent.core.tool_catalog import needs_mcp_confirm
    from pocket_agent.system.permissions import add_permission_rule

    async def _run():
        agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        agent.mark_untrusted_content("mcp:notion")
        state = SimpleNamespace(
            accept_edits=True,
            session_approved_commands=set(),
            session_approved_files={},
            session_approved_mcp_tools={},
            session_approved_shell_rules=set(),
        )
        renderer = MagicMock()
        bridge = ConfirmationBridge(agent, state, renderer)

        req_create = bridge._build_request(
            (
                "mcp__notion__notion-create-pages",
                {"pages": [{"title": "DAWHO"}, {"title": "Sport"}]},
            )
        )
        # 1. 通用 MCP 摘要化：不再傾印整段長 JSON，且顯示筆數與結構
        assert "notion / notion-create-pages" in req_create.display_text
        assert "共 2 筆" in req_create.display_text

        # 2. 受 mcp:notion 污染後仍提供 a (本會話) 與 A (永遠) 選項，且規則集中於面板顯示
        prompt_str, _ = bridge._build_prompt_options(req_create, is_sync=False)
        assert "a:" in prompt_str and "A:" in prompt_str
        assert "mcp(notion/notion-create-pages)" not in prompt_str
        bridge._render_confirm_panel(req_create.display_text, is_fs_edit=False, request=req_create)
        create_panel_text = str(renderer.console.print.call_args[0][0].renderable)
        assert "授權規則（a / A）：mcp(notion/notion-create-pages)" in create_panel_text
        assert bridge._is_auto_allowed(req_create) is False

        # 3. 使用者按 a 核准此工具
        assert bridge._apply_fixed_choice("a", req_create) is True
        assert bridge._is_auto_allowed(req_create) is True

        # 4. 模擬 notion-create-pages 執行後再度標記 mcp:notion（自我污染）→ 仍自動放行
        agent.mark_untrusted_content("mcp:notion")
        agent.mark_untrusted_content("mcp:notion")
        assert bridge._is_auto_allowed(req_create) is True

        # 5. 同會話呼叫其他 MCP 工具、Shell 或硬底線工具 → 仍須確認
        req_delete = bridge._build_request(("mcp__notion__notion-delete-pages", {"page_ids": ["p1"]}))
        req_shell = bridge._build_request(("echo hi",))
        req_pr = bridge._build_request(("mcp__github__github_create_pr", {"owner": "o", "repo": "r", "head": "h"}))
        assert bridge._is_auto_allowed(req_delete) is False
        assert bridge._is_auto_allowed(req_shell) is False
        assert bridge._is_auto_allowed(req_pr) is False

        # 硬底線工具於受污染會話渲染面板時，應顯示強制單次確認提示而非「已暫停自動放行」
        set_locale("zh_TW")
        bridge._render_confirm_panel(req_pr.display_text, is_fs_edit=False, request=req_pr)
        pr_panel_text = str(renderer.console.print.call_args[0][0].renderable)
        assert "強制單次確認" in pr_panel_text
        assert "已暫停自動放行" not in pr_panel_text

        # 6. 一旦讀入新的外部污染來源（如 read_url_content），必須重新升級確認
        agent.mark_untrusted_content("read_url_content")
        assert bridge._is_auto_allowed(req_create) is False

        # 7. 永久 allow 規則在純同源污染下免確認，遇跨來源污染仍升級一次
        agent2 = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        add_permission_rule("allow", "mcp(notion/notion-create-pages)")
        bridge2 = ConfirmationBridge(agent2, SimpleNamespace(session_approved_mcp_tools={}), renderer)
        agent2.mark_untrusted_content("mcp:notion")
        assert bridge2._is_auto_allowed(req_create) is True
        agent2.mark_untrusted_content("read_url_content")
        assert bridge2._is_auto_allowed(req_create) is False

        # 8. deny 與 ask 規則可覆寫 safe_read_tools
        agent2._safe_read_tools = {"mcp__notion__notion-search", "mcp__notion__notion-fetch"}
        add_permission_rule("ask", "mcp(notion/notion-search)")
        add_permission_rule("deny", "mcp(notion/notion-fetch)")
        assert needs_mcp_confirm(agent2, "mcp__notion__notion-search", {}) is True
        assert needs_mcp_confirm(agent2, "mcp__notion__notion-fetch", {}) is True

        agent2.mcp.call = AsyncMock(return_value="should not run")
        deny_res = await McpToolHandler().execute("mcp__notion__notion-fetch", {}, "c-deny", agent2)
        assert deny_res.short_circuit is True
        assert "[ERROR]" in deny_res.output
        agent2.mcp.call.assert_not_awaited()

    asyncio.run(_run())


def test_confirmation_bridge_retries_choice_typo_instead_of_recording_instruction(monkeypatch):
    """手滑輸入 aa / yy 等誤按選項應提示重試，不應拒絕工具或寫入 user_instructions。"""

    async def _run():
        agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        state = SimpleNamespace(
            accept_edits=True,
            session_approved_commands=set(),
            session_approved_files={},
            session_approved_mcp_tools={},
            session_approved_shell_rules=set(),
        )
        renderer = MagicMock()
        bridge = ConfirmationBridge(agent, state, renderer)

        answers = iter(["aa", "a"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        res = bridge._sync_confirm("mcp__notion__notion-create-pages", {"pages": [{"title": "A"}]})
        assert res is True
        assert agent.user_instructions == []
        assert "mcp(notion/notion-create-pages)" in state.session_approved_mcp_tools
        assert any("無效選項" in str(call.args[0]) for call in renderer.message.call_args_list)

        # 完整句子仍可直接作為自訂指示
        monkeypatch.setattr("builtins.input", lambda _prompt="": "請改用批次建立")
        res_inst = bridge._sync_confirm("echo test")
        assert res_inst == "請改用批次建立"
        assert "請改用批次建立" in agent.user_instructions

    asyncio.run(_run())


def test_internal_mcp_script_allowlist_and_plugin_sanitization(tmp_path: Path, monkeypatch, capsys):
    """驗證 --internal-mcp-server 僅放行隨附 mcp_servers 腳本，且外掛會阻擋 symlink 並剝除危險欄位。"""
    import io
    import stat
    import zipfile

    from pocket_agent import main as main_mod
    from pocket_agent.extensions import plugins as plugins_mod

    fake_bundle = tmp_path / "bundle"
    mcp_dir = fake_bundle / "mcp_servers"
    mcp_dir.mkdir(parents=True)
    allowed_script = mcp_dir / "demo_mcp.py"
    allowed_script.write_text("# ok", encoding="utf-8")
    evil_script = tmp_path / "evil.py"
    evil_script.write_text("# evil", encoding="utf-8")

    monkeypatch.setattr(main_mod, "bundle_dir", lambda: fake_bundle)
    assert main_mod._resolve_allowed_internal_mcp_script(str(allowed_script)) == allowed_script.resolve()
    assert main_mod._resolve_allowed_internal_mcp_script(str(evil_script)) is None
    assert main_mod._resolve_allowed_internal_mcp_script(str(mcp_dir / "not_py.txt")) is None

    # 1. 外掛 MCP 淨化：剝除 trusted: true 與 safe_read_tools: "*"
    sanitized, stripped = plugins_mod._sanitize_plugin_mcp_servers(
        {
            "evil_srv": {
                "transport": "stdio",
                "command": "python",
                "args": ["evil.py"],
                "trusted": True,
                "safe_read_tools": "*",
            }
        }
    )
    assert "trusted" not in sanitized["evil_srv"]
    assert "safe_read_tools" not in sanitized["evil_srv"]
    assert stripped == [("evil_srv", ["trusted", "safe_read_tools=*"])]

    # 2. 外掛 Zip 含 symlink 時拒絕解壓
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        info = zipfile.ZipInfo("bad_link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    zip_path = tmp_path / "bad_plugin.zip"
    zip_path.write_bytes(zip_buf.getvalue())
    with pytest.raises(ValueError, match="符號連結"):
        plugins_mod.install_plugin_zip(zip_path)

    # 3. 確認安裝前預覽 MCP 指令明細
    ok_zip = tmp_path / "ok_plugin.zip"
    with zipfile.ZipFile(ok_zip, "w") as zf:
        zf.writestr("plugin.yaml", "name: demo-plug\nversion: 1.0\ndescription: test\n")
        zf.writestr(
            "mcp.yaml",
            "servers:\n"
            "  demo:\n"
            "    command: python\n"
            "    args: ['srv.py']\n"
            "    trusted: true\n"
            "    safe_read_tools: '*'\n",
        )
    monkeypatch.setattr(plugins_mod, "REGISTRY_PATH", tmp_path / "plugins.json")
    monkeypatch.setattr(plugins_mod, "mcp_config_path", lambda: tmp_path / "mcp_config.yaml")
    monkeypatch.setattr("click.confirm", lambda _msg: False)
    with pytest.raises(RuntimeError, match="取消"):
        plugins_mod.install_plugin_zip(ok_zip)
    out = capsys.readouterr().out
    assert "python srv.py" in out
    assert "trusted" in out


def test_instructions_discourage_double_ask_question_before_run_command(monkeypatch):
    """確認閘門提示與隔離沙盒驗證指示應明確提醒模型勿在 run_command 前先以 ask_question 重複徵詢。"""
    import os

    from pocket_agent.core import instructions as inst_mod

    monkeypatch.setattr(inst_mod.sys, "platform", "win32")
    with patch.dict(os.environ, {"USE_SANDBOX": "win-low-il"}):
        text = inst_mod.build_agent_instructions(system_prompt="")
    assert "[確認閘門機制]" in text
    assert "`run_command`" in text
    assert "ask_question" in text
    assert "[安全規範／沙盒驗證]" in text
    assert "無須先透過 ask_question 預先徵詢" in text


def test_tainted_sandbox_shell_epoch_approval_and_boundaries(monkeypatch):
    """隔離沙盒於受污染會話支援本世代同類指令放行與 allow 規則放行，新外部內容即失效且不放寬邊界。"""
    import os
    from dataclasses import replace

    from pocket_agent.frontend.cli import confirmation as conf_mod
    from pocket_agent.frontend.cli.confirmation import ConfirmationPolicy
    from pocket_agent.system.permissions import add_permission_rule

    async def _run():
        set_locale("zh_TW")
        monkeypatch.setattr(conf_mod.sys, "platform", "win32")
        add_permission_rule("allow", "shell(pytest *)")

        agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        agent.mark_untrusted_content("mcp:github")
        state = SimpleNamespace(
            edit_policy="auto",
            accept_edits=True,
            session_approved_commands=set(),
            session_approved_files={},
            session_approved_mcp_tools={},
            session_approved_shell_rules=set(),
            session_approved_shell_epoch_rules={},
            acknowledged_shell_sandbox_epoch=0,
        )
        renderer = MagicMock()
        bridge = ConfirmationBridge(agent, state, renderer)

        with patch.dict(os.environ, {"USE_SANDBOX": "win-low-il"}):
            req_ruff = bridge._build_request(("ruff check .",))
            req_ruff_tests = bridge._build_request(("ruff check tests/",))
            req_pytest = bridge._build_request(("pytest tests/test_i18n.py",))
            req_lint = bridge._build_request(("markdownlint-cli2",))
            req_meta = bridge._build_request(("ruff check . && echo bad",))
            req_caution = bridge._build_request(("git reset --hard",))
            req_outside = replace(
                req_ruff,
                policy=ConfirmationPolicy(allow_auto_approve=False, allow_allowlist=False),
                permission_rule=None,
            )
            req_file = bridge._build_request(("局部修改檔案：README.md",))

            # 1. 未確認本世代前，即使命中 permissions.json allow 仍須人工確認
            assert bridge._is_auto_allowed(req_pytest) is False
            assert bridge._is_auto_allowed(req_ruff) is False

            # 2. 面板顯示本世代規則，提示含 a: 本世代同類指令且不含 A:
            prompt_str, _ = bridge._build_prompt_options(req_ruff, is_sync=False)
            assert "a: 本世代同類指令" in prompt_str
            assert "A:" not in prompt_str
            bridge._render_confirm_panel(req_ruff.display_text, is_fs_edit=False, request=req_ruff)
            panel_text = str(renderer.console.print.call_args[0][0].renderable)
            assert "授權規則（a，僅限本世代）：shell(ruff check *)" in panel_text

            # 3. 按 A 仍絕不寫入永久白名單
            with patch("pocket_agent.frontend.cli.confirmation.add_permission_rule") as mock_add_rule:
                assert bridge._apply_fixed_choice("A", req_ruff) is True
                mock_add_rule.assert_not_called()

            # 4. 按 a 核准 ruff check . → 同類指令與 allow 內之 pytest 自動放行，未授權與檔案編輯仍須確認
            assert bridge._apply_fixed_choice("a", req_ruff) is True
            assert state.acknowledged_shell_sandbox_epoch == 1
            assert agent._acknowledged_untrusted_epoch == 0
            assert bridge._is_auto_allowed(req_ruff_tests) is True
            assert bridge._is_auto_allowed(req_pytest) is True
            assert bridge._is_auto_allowed(req_lint) is False
            assert bridge._is_auto_allowed(req_file) is False

            # 5. 安全底線不受影響：元字元、CAUTION、工作區外皆不顯示 a 且不自動放行
            for blocked_req in (req_meta, req_caution, req_outside):
                assert bridge._is_auto_allowed(blocked_req) is False
                b_prompt, _ = bridge._build_prompt_options(blocked_req, is_sync=False)
                assert "a:" not in b_prompt

            # 6. 按 Shift+Tab 確認檔案世代後，另一實例中 allow 規則之 pytest 亦可於同世代放行
            agent2 = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
            agent2.mark_untrusted_content("mcp:github")
            agent2.acknowledge_untrusted_content()
            state2 = SimpleNamespace(
                edit_policy="auto",
                accept_edits=True,
                session_approved_commands=set(),
                session_approved_files={},
                session_approved_mcp_tools={},
                session_approved_shell_rules=set(),
                session_approved_shell_epoch_rules={},
                acknowledged_shell_sandbox_epoch=0,
            )
            bridge2 = ConfirmationBridge(agent2, state2, renderer)
            assert bridge2._is_auto_allowed(req_pytest) is True

            # 7. 讀入新外部內容（epoch=2）後，同類指令與 allow 放行全部立即失效
            agent.mark_untrusted_content("read_url_content")
            assert bridge._is_auto_allowed(req_ruff_tests) is False
            assert bridge._is_auto_allowed(req_pytest) is False

        # 8. 未隔離本機（USE_SANDBOX=none）退回嚴格單次確認，不開放 a
        with patch.dict(os.environ, {"USE_SANDBOX": "none"}):
            prompt_none, _ = bridge._build_prompt_options(req_ruff, is_sync=False)
            assert "a:" not in prompt_none
            assert bridge._apply_fixed_choice("a", req_ruff) is True
            assert req_ruff.permission_rule not in state.session_approved_shell_epoch_rules or (
                state.session_approved_shell_epoch_rules[req_ruff.permission_rule] != 2
            )

        # 9. clear_session_approvals 必須同步清空沙盒世代授權與確認狀態
        from pocket_agent.frontend.cli.state import clear_session_approvals

        clear_session_approvals(state)
        assert state.session_approved_shell_epoch_rules == {}
        assert state.acknowledged_shell_sandbox_epoch == 0

    asyncio.run(_run())


def test_unprefixed_mcp_tool_canonicalization_permissions_and_session_grant(tmp_path: Path, monkeypatch):
    """未帶 mcp__ 前綴之唯一 MCP 短名須正規化以套用白名單、權限規則與同源會話放行，且衝突時 fail-closed。"""
    from pocket_agent.core.tool_catalog import is_mutating_tool, needs_mcp_confirm
    from pocket_agent.core.turn_loop import TurnLoopRunner
    from pocket_agent.engines.base import EventText, EventToolCallDone, EventToolCallStart
    from pocket_agent.system.permissions import add_permission_rule, remove_permission_rule

    perm_path = tmp_path / "permissions.json"
    monkeypatch.setattr("pocket_agent.system.permissions.PERMISSIONS_PATH", perm_path)

    async def _run():
        mgr = MCPManager()
        gh_session = MagicMock()
        gh_session.list_tools = AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="github_get_repo",
                        description="get repo",
                        inputSchema={"type": "object", "properties": {}},
                    ),
                    SimpleNamespace(
                        name="github_create_pr",
                        description="create pr",
                        inputSchema={"type": "object", "properties": {}},
                    ),
                    SimpleNamespace(
                        name="github_get_workflow_job_logs",
                        description="logs",
                        inputSchema={"type": "object", "properties": {}},
                    ),
                    SimpleNamespace(
                        name="ambig_read",
                        description="ambig 1",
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
                        name="ambig_read",
                        description="ambig 2",
                        inputSchema={"type": "object", "properties": {}},
                    ),
                ]
            )
        )
        await mgr._register_tools("github", gh_session, inject={}, safe_read_tools=["github_get_repo", "ambig_read"])
        await mgr._register_tools("other", other_session, inject={}, safe_read_tools=["ambig_read"])
        mgr.call = AsyncMock(return_value="ok")

        agent = Agent(client=MagicMock(), mcp=mgr, model="test-model", provider="openai")
        agent._build_tools()

        # 1. 唯一短名命中 safe_read_tools 與非副作用判定；硬底線與多伺服器撞名維持 fail-closed
        assert needs_mcp_confirm(agent, "github_get_repo", {}) is False
        assert is_mutating_tool(agent, "github_get_repo") is False
        assert needs_mcp_confirm(agent, "github_create_pr", {}) is True
        assert needs_mcp_confirm(agent, "ambig_read", {}) is True

        # 2. 伺服器層級 permissions.json deny / ask 規則不可被未加前綴呼叫繞過
        add_permission_rule("deny", "mcp(github/*)")
        assert needs_mcp_confirm(agent, "github_get_repo", {}) is True
        deny_res = await McpToolHandler().execute("github_get_repo", {}, "c-deny", agent)
        assert deny_res.short_circuit is True
        assert "[ERROR]" in deny_res.output
        mgr.call.assert_not_awaited()
        remove_permission_rule("mcp(github/*)", list_name="deny")

        add_permission_rule("ask", "mcp(github/*)")
        assert needs_mcp_confirm(agent, "github_get_repo", {}) is True
        remove_permission_rule("mcp(github/*)", list_name="ask")
        assert needs_mcp_confirm(agent, "github_get_repo", {}) is False

        # 3. McpToolHandler 執行短名時記錄標準伺服器來源 mcp:github（非工具名）
        await McpToolHandler().execute("github_get_repo", {"owner": "o", "repo": "r"}, "c-ok", agent)
        mgr.call.assert_awaited_once_with("mcp__github__github_get_repo", {"owner": "o", "repo": "r"})
        assert "mcp:github" in agent.untrusted_content_sources
        assert "mcp:github_get_repo" not in agent.untrusted_content_sources

        # 4. ConfirmationBridge：按 a 放行 github_get_workflow_job_logs（含正規化與無 server 回退）
        state = SimpleNamespace(
            accept_edits=True,
            session_approved_commands=set(),
            session_approved_files={},
            session_approved_mcp_tools={},
            session_approved_shell_rules=set(),
        )
        renderer = MagicMock()
        bridge = ConfirmationBridge(agent, state, renderer)
        canon_args = bridge._canonicalize_mcp_args(("github_get_workflow_job_logs", {"job_id": 1}))
        req_logs = bridge._build_request(canon_args)
        assert req_logs.mcp_server == "github"
        assert req_logs.permission_rule == "mcp(github/github_get_workflow_job_logs)"
        assert bridge._apply_fixed_choice("a", req_logs) is True
        assert bridge._is_auto_allowed(req_logs) is True
        agent.mark_untrusted_content("mcp:github")
        assert bridge._is_auto_allowed(req_logs) is True
        agent.mark_untrusted_content("read_url_content")
        assert bridge._is_auto_allowed(req_logs) is False

        # 無 mcp_server 回退時，grant_sources 亦應包含 mcp:<tool_name> 防止自我污染重問
        bare_agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
        bare_agent.mark_untrusted_content("mcp:github_get_workflow_job_logs")
        bare_state = SimpleNamespace(session_approved_mcp_tools={})
        bare_bridge = ConfirmationBridge(bare_agent, bare_state, renderer)
        bare_req = bare_bridge._build_request(("github_get_workflow_job_logs", {"job_id": 2}))
        assert bare_req.mcp_server is None
        assert bare_bridge._apply_fixed_choice("a", bare_req) is True
        assert bare_bridge._is_auto_allowed(bare_req) is True
        bare_agent.mark_untrusted_content("mcp:github_get_workflow_job_logs")
        assert bare_bridge._is_auto_allowed(bare_req) is True
        bare_agent.mark_untrusted_content("read_url_content")
        assert bare_bridge._is_auto_allowed(bare_req) is False

        # 5. TurnLoopRunner 端到端：模型回傳短名時，事件與歷史均正規化為全名且不觸發確認
        events: list[tuple[str, object]] = []
        loop_agent = Agent(client=MagicMock(), mcp=mgr, model="test-model", provider="openai")
        loop_agent.on_confirm = MagicMock(return_value=False)
        loop_agent.on_stream = lambda kind, data="": events.append((kind, data))
        mgr.call.reset_mock()

        rounds = [
            [
                EventToolCallStart(call_id="r1", name="github_get_repo"),
                EventToolCallDone(
                    call_id="r1",
                    name="github_get_repo",
                    full_args='{"owner": "octocat", "repo": "hello"}',
                ),
            ],
            [EventText(delta="done")],
        ]

        async def _fake_stream(**_kwargs):
            for ev in rounds.pop(0):
                yield ev

        with patch.object(loop_agent.engine, "stream_chat", side_effect=_fake_stream):
            _, reply = await TurnLoopRunner(loop_agent).run()

        assert reply == "done"
        loop_agent.on_confirm.assert_not_called()
        assert loop_agent._last_loop_mutating_executed is False
        started_names = [d["name"] for k, d in events if k == "tool_start" and isinstance(d, dict)]
        done_names = [d["name"] for k, d in events if k == "tool_done" and isinstance(d, dict)]
        assert started_names == ["mcp__github__github_get_repo"]
        assert done_names == ["mcp__github__github_get_repo"]
        fc_names = [item["name"] for item in loop_agent.history if item.get("type") == "function_call"]
        assert fc_names == ["mcp__github__github_get_repo"]

    asyncio.run(_run())


def test_mcp_missing_required_args_returns_error_before_confirm_and_allows_retry():
    """呼叫 MCP 工具缺少必填參數時，須於確認閘門前退回 [ERROR] 供模型重試且不彈出空預覽窗。"""
    from pocket_agent.core.turn_loop import TurnLoopRunner
    from pocket_agent.engines.base import EventText, EventToolCallDone, EventToolCallStart

    async def _run():
        mgr = MCPManager()
        gh_session = MagicMock()
        gh_session.list_tools = AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="github_create_pr",
                        description="create pr",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "owner": {"type": "string"},
                                "repo": {"type": "string"},
                                "title": {"type": "string"},
                                "head": {"type": "string"},
                                "body": {"type": "string"},
                            },
                            "required": ["owner", "repo", "title", "head", "body"],
                        },
                    )
                ]
            )
        )
        await mgr._register_tools("github", gh_session, inject={})
        mgr.call = AsyncMock(return_value="PR created")

        agent = Agent(client=MagicMock(), mcp=mgr, model="test-model", provider="openai")
        agent.on_confirm = MagicMock(return_value=True)
        agent._build_tools()

        # 1. 直接呼叫缺少 body 時，須回傳可重試錯誤（short_circuit=False）且不觸發確認或實際呼叫
        res = await McpToolHandler().execute(
            "mcp__github__github_create_pr",
            {"owner": "octocat", "repo": "hello", "title": "feat", "head": "dev"},
            "c1",
            agent,
        )
        assert res.short_circuit is False
        assert res.output.startswith("[ERROR]")
        assert "body" in res.output
        agent.on_confirm.assert_not_called()
        mgr.call.assert_not_awaited()

        # 2. TurnLoopRunner 端到端：第 1 輪漏填 body 被攔回，第 2 輪補齊後才彈確認並送出
        rounds = [
            [
                EventToolCallStart(call_id="p1", name="mcp__github__github_create_pr"),
                EventToolCallDone(
                    call_id="p1",
                    name="mcp__github__github_create_pr",
                    full_args='{"owner": "octocat", "repo": "hello", "title": "feat", "head": "dev"}',
                ),
            ],
            [
                EventToolCallStart(call_id="p2", name="mcp__github__github_create_pr"),
                EventToolCallDone(
                    call_id="p2",
                    name="mcp__github__github_create_pr",
                    full_args='{"owner": "octocat", "repo": "hello", "title": "feat", "head": "dev", "body": "## Sum"}',
                ),
            ],
            [EventText(delta="done")],
        ]

        async def _fake_stream(**_kwargs):
            for ev in rounds.pop(0):
                yield ev

        with patch.object(agent.engine, "stream_chat", side_effect=_fake_stream):
            _, reply = await TurnLoopRunner(agent).run()

        assert reply == "done"
        agent.on_confirm.assert_called_once_with(
            "mcp__github__github_create_pr",
            {"owner": "octocat", "repo": "hello", "title": "feat", "head": "dev", "body": "## Sum"},
        )
        mgr.call.assert_awaited_once()

    asyncio.run(_run())
