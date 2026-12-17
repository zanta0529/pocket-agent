"""針對 agent 瘦身抽出之 turn_loop、tool_catalog 與 subagents 共用輔助的單元測試。"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

from pocket_agent.core.agent import Agent
from pocket_agent.core.security_state import (
    acknowledge_untrusted_content,
    inherit_security_state,
    mark_untrusted_content,
    reset_untrusted_state,
    set_edit_policy,
)
from pocket_agent.core.subagents import extract_subagent_untrusted_delta, merge_subagent_runtime_state
from pocket_agent.core.tool_catalog import build_agent_tools, is_mutating_tool, needs_mcp_confirm
from pocket_agent.core.turn_loop import extract_latest_user_query, parse_tool_arguments, sanitize_surrogates
from pocket_agent.system.logging_setup import LOG_FORMAT, ConsoleFormatter


def test_turn_loop_pure_helpers() -> None:
    """驗證 sanitize_surrogates、extract_latest_user_query 與 parse_tool_arguments 邊界行為。"""
    bad_text = "ok-\ud800-end"
    cleaned = sanitize_surrogates({"msg": [bad_text, "ascii"]})
    assert isinstance(cleaned["msg"][0], str)
    cleaned["msg"][0].encode("utf-8")
    assert cleaned["msg"][1] == "ascii"

    assert extract_latest_user_query([{"role": "assistant", "content": "hi"}]) == ""
    assert (
        extract_latest_user_query(
            [
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "reply"},
                {"role": "user", "content": [{"type": "image"}, {"type": "input_text", "text": "latest"}]},
            ]
        )
        == "latest"
    )

    parsed_ok, err_ok = parse_tool_arguments('{"a": 1,}')
    assert parsed_ok == {"a": 1}
    assert err_ok is None

    parsed_bad, err_bad = parse_tool_arguments('{"a": ')
    assert parsed_bad is None
    assert err_bad is not None and err_bad.startswith("[ERROR]")


def test_tool_catalog_confirm_gate_and_mutating_classification(tmp_path) -> None:
    """驗證 tool_catalog 相容 Agent.__new__ 替身、UNC 路徑攔截與副作用工具分類。"""
    ws = tmp_path / "ws"
    ws.mkdir()

    agent = Agent.__new__(Agent)
    agent._safe_read_tools = {"mcp__sqlite__sqlite_switch_database", "read_file"}
    agent.workspace_dirs = [str(ws)]

    assert needs_mcp_confirm(agent, "mcp__sqlite__sqlite_switch_database", {"target_db_path": "//evil/share/a.db"})
    args_ok = {"target_db_path": str(ws / "sub" / ".." / "app.db")}
    assert needs_mcp_confirm(agent, "mcp__sqlite__sqlite_switch_database", args_ok) is False
    assert args_ok["target_db_path"] == str((ws / "app.db").resolve())

    assert is_mutating_tool(agent, "write_to_file") is True
    assert is_mutating_tool(agent, "run_command") is True
    assert is_mutating_tool(agent, "write_scratch_note") is False
    assert is_mutating_tool(agent, "read_file") is False
    assert is_mutating_tool(agent, "mcp__github__create_issue") is True


def test_subagent_runtime_state_merge_and_untrusted_delta() -> None:
    """驗證 extract_subagent_untrusted_delta 與 merge_subagent_runtime_state 正確同步狀態。"""
    parent = SimpleNamespace(
        has_untrusted_content=False,
        untrusted_content_sources=[],
        is_sensitive_session=False,
        scratch_note_paths=["a.md"],
        activity=MagicMock(),
        mark_untrusted_content=MagicMock(),
    )
    sub_clean = SimpleNamespace(
        untrusted_epoch=1,
        has_untrusted_content=False,
        untrusted_content_sources=[],
        is_sensitive_session=False,
        scratch_note_paths=["a.md"],
        activity=MagicMock(),
    )
    has_delta, srcs = extract_subagent_untrusted_delta(sub_clean, parent, initial_epoch=1)
    assert has_delta is False
    assert srcs == []

    sub_dirty = SimpleNamespace(
        untrusted_epoch=2,
        has_untrusted_content=True,
        untrusted_content_sources=["read_url_content"],
        is_sensitive_session=True,
        scratch_note_paths=["a.md", "b.md"],
        activity=MagicMock(),
    )
    merge_subagent_runtime_state(parent, sub_dirty, initial_epoch=1, fallback_source="subagent:finder")
    parent.activity.merge_from.assert_called_once_with(sub_dirty.activity)
    assert parent.scratch_note_paths == ["a.md", "b.md"]
    assert parent.is_sensitive_session is True
    parent.mark_untrusted_content.assert_called_once_with("read_url_content")


def test_logging_setup_formatter() -> None:
    """驗證 ConsoleFormatter 輸出格式與日誌層級圖示。"""
    formatter = ConsoleFormatter(LOG_FORMAT)
    warn_rec = logging.LogRecord("pocket-agent", logging.WARNING, __file__, 1, "Context cleared", (), None)
    err_rec = logging.LogRecord("pocket-agent", logging.ERROR, __file__, 1, "Boom", (), None)
    warn_out = formatter.format(warn_rec)
    err_out = formatter.format(err_rec)
    assert warn_out.startswith("\n") and "│ 🧹 " in warn_out
    assert err_out.startswith("\n") and "│ ⚠️ " in err_out


def test_security_state_policy_taint_reset_and_inherit() -> None:
    """驗證 security_state 支援 Agent.__new__ 替身、策略同步、污染世代與繼承。"""
    agent = Agent.__new__(Agent)
    sub = Agent.__new__(Agent)
    agent.active_subagents = [sub]

    assert set_edit_policy(agent, "strict") == "strict"
    assert agent.accept_edits is False
    assert sub.edit_policy == "strict"

    set_edit_policy(agent, "auto")
    mark_untrusted_content(agent, "search_web")
    assert agent.has_untrusted_content is True
    assert agent.untrusted_epoch == 1
    assert agent.should_escalate_confirmation(for_fs_edit=True) is True

    acknowledge_untrusted_content(agent)
    assert sub._acknowledged_untrusted_epoch == 1
    assert agent.should_escalate_confirmation(for_fs_edit=True) is False

    child = Agent.__new__(Agent)
    inherit_security_state(agent, child)
    assert child.edit_policy == "auto"
    assert child.untrusted_epoch == 1
    assert child._acknowledged_untrusted_epoch == 1

    reset_untrusted_state(agent)
    assert agent.has_untrusted_content is False
    assert agent.untrusted_epoch == 0
    assert agent.untrusted_content_sources == []


def test_build_agent_tools_respects_subagents_list_monkeypatch(monkeypatch) -> None:
    """驗證 build_agent_tools 動態解析 subagents.list_subagents，維持 monkeypatch 相容性。"""
    sub_def = {"name": "mock_ro", "description": "ro", "allowed_tools": ["read_file"]}
    monkeypatch.setattr("pocket_agent.core.subagents.list_subagents", lambda: [sub_def])

    agent = Agent.__new__(Agent)
    agent.mcp = SimpleNamespace(openai_tools=lambda: [])
    agent.workspace_dirs = []
    agent.allowed_tools = None
    agent._is_subagent = False
    agent._active_phase = None
    agent.tool_profile = "full"
    agent._lazy_mcp_servers = lambda: []
    agent.effective_tool_profile = lambda **_kw: SimpleNamespace(allowed_tools=None, allow_connected_mcp=True)
    agent.resolve_readonly_subagent_tools = lambda tools: list(tools or [])
    agent.resolve_planner_subagent_tools = lambda tools: list(tools or [])

    tools = build_agent_tools(
        agent,
        engine_override=SimpleNamespace(supports_image_generation=False),
    )
    run_sub = next(t for t in tools if t.get("name") == "run_subagent")
    assert "mock_ro" in run_sub["description"]
    parallel_sub = next(t for t in tools if t.get("name") == "run_subagents_parallel")
    assert parallel_sub["parameters"]["properties"]["tasks"]["items"]["properties"]["name"]["enum"] == ["mock_ro"]
