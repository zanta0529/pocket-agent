"""工作流強化單元測試：Hooks、截斷續接、Failure Capsule、Git Snapshot、/rewind、/fork、/share。"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from pocket_agent.core import sessions
from pocket_agent.core.agent import Agent
from pocket_agent.core.instructions import build_agent_instructions, collect_git_snapshot
from pocket_agent.core.session_share import export_session_html, export_session_json, redact_secrets
from pocket_agent.core.spillover import SpilloverManager
from pocket_agent.engines.base import BaseEngine, EventIncomplete, EventText, EventToolCallDone, EventToolCallStart
from pocket_agent.extensions import hooks as hooks_mod
from pocket_agent.extensions.mcp import MCPManager
from pocket_agent.frontend.cli.commands.core import CommandContext
from pocket_agent.frontend.cli.commands.session_tools import ForkCommand, RewindCommand, ShareCommand
from pocket_agent.frontend.cli.state import CliState


class _ScriptedEngine(BaseEngine):
    def __init__(self, round_fn, model: str = "test-model"):
        super().__init__(client=MagicMock(), model=model)
        self._round_fn = round_fn
        self.call_count = 0
        self.received_instructions: list[str] = []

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
        self.received_instructions.append(instructions)
        for evt in self._round_fn(self.call_count, input_items, instructions, tools):
            yield evt

    def is_context_overflow(self, error):
        return False

    def is_non_retryable_error(self, error):
        return False


# ==============================================================================
# 1. Lifecycle Hooks (過濾、否決、輸出注入、環境截斷)
# ==============================================================================


def test_hooks_filtering_blocking_and_output_injection(tmp_path: Path, monkeypatch):
    hooks_file = tmp_path / "hooks.json"
    monkeypatch.setattr(hooks_mod, "HOOKS_PATH", hooks_file)
    monkeypatch.chdir(tmp_path)

    hooks_file.write_text(
        json.dumps(
            [
                {
                    "name": "block-env",
                    "event": "before_tool",
                    "match_tools": ["write_to_file"],
                    "match_paths": ["**/.env*"],
                    "blocking": True,
                    "command": "check-env",
                },
                {
                    "name": "lint-after",
                    "event": "after_tool",
                    "match_tools": ["write_to_file"],
                    "inject_output": True,
                    "command": "run-lint",
                },
            ]
        ),
        encoding="utf-8",
    )

    executed_cmds: list[str] = []

    def _fake_subproc(command: str, _env: dict[str, str], _timeout: float) -> tuple[int, str, str]:
        executed_cmds.append(command)
        if command == "check-env":
            return 1, "no .env edit\n", ""
        return 0, "lint ok\n", ""

    monkeypatch.setattr(hooks_mod, "_run_hook_subprocess", _fake_subproc)

    # 1. match_paths 不應命中 run_command（無檔案路徑）
    res_cmd = hooks_mod.run_hooks_with_result(
        "before_tool",
        {"tool_name": "run_command", "tool_args": json.dumps({"command": "echo hi"})},
    )
    assert res_cmd.blocked is False
    assert executed_cmds == []

    # 2. match_paths 命中 .env 並透過 blocking=True 否決
    res_env = hooks_mod.run_hooks_with_result(
        "before_tool",
        {"tool_name": "write_to_file", "tool_args": json.dumps({"path": ".env.local", "content": "x"})},
    )
    assert res_env.blocked is True
    assert res_env.blocked_by == "block-env"
    assert "no .env edit" in res_env.block_reason
    assert executed_cmds == ["check-env"]

    # 3. after_tool inject_output=True 收集輸出
    res_after = hooks_mod.run_hooks_with_result(
        "after_tool",
        {"tool_name": "write_to_file", "tool_result": "[SUCCESS]"},
    )
    assert "lint ok" in res_after.format_injected_block("after_tool")
    assert executed_cmds == ["check-env", "run-lint"]


def test_hook_env_truncation_keeps_valid_json(monkeypatch):
    monkeypatch.setattr(hooks_mod, "HOOK_ENV_LIMIT_WINDOWS", 120)
    monkeypatch.setattr(hooks_mod, "HOOK_ENV_LIMIT_POSIX", 120)
    big_args = json.dumps({"path": "a.py", "content": "x" * 500})
    env = hooks_mod._build_hook_env("before_tool", {"tool_name": "write_to_file", "tool_args": big_args})
    assert env.get("POCKETAGENT_HOOK_CONTEXT_TRUNCATED") == "true"
    if "POCKETAGENT_TOOL_ARGS" in env:
        parsed = json.loads(env["POCKETAGENT_TOOL_ARGS"])
        assert parsed["path"] == "a.py"


def test_hook_subprocess_bounded_pipe_drain_and_mid_run_cancel(tmp_path: Path, monkeypatch):
    """Hook 雙管線大量輸出須並行排空且受長度預算限制；執行中取消須終止回收並拋出 OperationCancelled。"""
    import io
    import threading

    from pocket_agent.core.cancellation import CancellationScope, OperationCancelled, current_scope

    hooks_file = tmp_path / "hooks.json"
    monkeypatch.setattr(hooks_mod, "HOOKS_PATH", hooks_file)
    monkeypatch.setattr(hooks_mod, "HOOK_PIPE_CAPTURE_MAX_BYTES", 256)
    monkeypatch.setattr(hooks_mod, "HOOK_OUTPUT_MAX_CHARS", 120)
    monkeypatch.chdir(tmp_path)

    hooks_file.write_text(
        json.dumps(
            [
                {
                    "name": "noisy-veto",
                    "event": "before_tool",
                    "blocking": True,
                    "command": "noisy-cmd",
                },
                {
                    "name": "noisy-inject",
                    "event": "after_tool",
                    "inject_output": True,
                    "command": "noisy-cmd",
                },
            ]
        ),
        encoding="utf-8",
    )

    # 1. 雙管線大量輸出：驗證兩管線皆完全排空且 block_reason 與 injected_outputs 嚴格受限
    class _FakeLargePopen:
        def __init__(self, *_args, **_kwargs):
            self.pid = 4242
            self.returncode = 1
            self.stdout = io.BytesIO(b"A" * 2048)
            self.stderr = io.BytesIO(b"B" * 2048)

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(hooks_mod.subprocess, "Popen", _FakeLargePopen)

    res_veto = hooks_mod.run_hooks_with_result("before_tool", {"tool_name": "read_file"})
    assert res_veto.blocked is True
    assert len(res_veto.block_reason) <= 120

    res_inject = hooks_mod.run_hooks_with_result("after_tool", {"tool_name": "read_file", "tool_result": "ok"})
    assert len(res_inject.injected_outputs) == 1
    assert len(res_inject.injected_outputs[0]) <= 120

    # 2. 執行中取消：驗證終止程序樹、回收 wait() 並立即傳播 OperationCancelled
    class _BlockingStream:
        def __init__(self):
            self.closed = threading.Event()

        def read(self, _n):
            self.closed.wait(timeout=2.0)
            return b""

        def close(self):
            self.closed.set()

    killed_pids: list[int] = []
    waited_calls: list[bool] = []

    class _FakeHangingPopen:
        def __init__(self, *_args, **_kwargs):
            self.pid = 9999
            self.returncode = None
            self.stdout = _BlockingStream()
            self.stderr = _BlockingStream()

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            waited_calls.append(True)
            self.returncode = -9
            return -9

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(hooks_mod.subprocess, "Popen", _FakeHangingPopen)
    monkeypatch.setattr(hooks_mod, "_kill_process_tree", lambda p: killed_pids.append(p.pid))

    scope = CancellationScope()
    token = current_scope.set(scope)
    try:
        timer = threading.Timer(0.08, scope.cancel)
        timer.start()
        try:
            try:
                hooks_mod.run_hooks_with_result("before_tool", {"tool_name": "read_file"})
            except OperationCancelled:
                pass
            else:
                raise AssertionError("Expected OperationCancelled during hook execution")
        finally:
            timer.cancel()
    finally:
        current_scope.reset(token)

    assert killed_pids == [9999]
    assert waited_calls == [True]


def test_agent_before_send_and_before_tool_blocking(monkeypatch):
    def _block_hook(event: str, context: dict):
        if event == "before_send" and "forbidden" in context.get("user_input", ""):
            return hooks_mod.HookExecutionResult(blocked=True, block_reason="policy", blocked_by="guard")
        if event == "before_tool" and context.get("tool_name") == "read_file":
            return hooks_mod.HookExecutionResult(blocked=True, block_reason="denied file", blocked_by="fs-guard")
        return hooks_mod.HookExecutionResult()

    monkeypatch.setattr("pocket_agent.core.agent.run_hooks_with_result", _block_hook)

    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    _t, reply, _u = asyncio.run(agent.chat("this is forbidden"))
    assert "Hook 阻斷" in reply
    assert agent.history == []

    def _round(round_no, input_items, instructions, tools):
        if round_no == 1:
            return [
                EventToolCallStart("c1", "read_file"),
                EventToolCallDone("c1", "read_file", json.dumps({"path": "a.txt"})),
            ]
        return [EventText("Recovered after hook block.")]

    eng = _ScriptedEngine(_round)
    monkeypatch.setattr(Agent, "engine", property(lambda _self: eng))
    _t2, reply2, _u2 = asyncio.run(agent.chat("read file"))
    assert "Recovered after hook block." in reply2
    outputs = [m["output"] for m in agent.history if m.get("type") == "function_call_output"]
    assert any("Blocked by hook" in out and "denied file" in out for out in outputs)


# ==============================================================================
# 2. 串流截斷自動續接 (max_truncated_turns)
# ==============================================================================


def test_agent_continues_truncated_turn_up_to_limit(monkeypatch):
    def _round(round_no, input_items, instructions, tools):
        if round_no == 1:
            return [EventText("Part1 "), EventIncomplete("length")]
        return [EventText("Part2")]

    eng = _ScriptedEngine(_round)
    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    monkeypatch.setattr(Agent, "engine", property(lambda _self: eng))

    _t, reply, _u = asyncio.run(agent.chat("write long answer"))
    assert reply == "Part1 Part2"
    assert eng.call_count == 2

    # 設為 0 時停用自動續接
    monkeypatch.setattr(
        "pocket_agent.system.config.config.get",
        lambda key, default=None: 0 if key == "system.max_truncated_turns" else default,
    )
    eng2 = _ScriptedEngine(_round)
    monkeypatch.setattr(Agent, "engine", property(lambda _self: eng2))
    _t2, reply2, _u2 = asyncio.run(agent.chat("write long answer"))
    assert reply2 == "Part1 "
    assert eng2.call_count == 1


# ==============================================================================
# 3. Spillover Failure Capsule
# ==============================================================================


def test_spillover_extracts_pytest_and_ruff_failure_capsules(tmp_path: Path):
    mgr = SpilloverManager(output_dir=tmp_path)

    pytest_log = (
        "collecting ... \n"
        + ("." * 5000)
        + "\n=== FAILURES ===\n"
        + "___ test_sample ___\n"
        + "E   assert 1 == 2\n"
        + "=== short test summary info ===\n"
        + "FAILED tests/test_demo.py::test_sample - assert 1 == 2\n"
        + "=== 1 failed, 10 passed in 0.5s ===\n"
        + ("=" * 8000)
    )
    out = mgr.spill_or_pass(pytest_log, tool_name="run_command", call_id="c1", max_chars=2000)
    assert "Failure Capsule" in out
    assert "assert 1 == 2" in out
    assert "FAILED tests/test_demo.py::test_sample" in out

    ruff_log = (
        ("checking...\n" * 600)
        + "src/a.py:10:5: F401 `os` imported but unused\n"
        + "src/b.py:22:1: E501 Line too long (125 > 120)\n"
        + "Found 2 errors.\n"
        + ("done\n" * 600)
    )
    ruff_out = mgr.spill_or_pass(ruff_log, tool_name="run_command", call_id="c2", max_chars=2000)
    assert "Failure Capsule" in ruff_out
    assert "F401" in ruff_out

    # 敏感工具仍禁止落盤
    sens_out = mgr.spill_or_pass(pytest_log, tool_name="rhel_cmd", call_id="c3", max_chars=2000, is_sensitive=True)
    assert "禁止落盤保存" in sens_out


# ==============================================================================
# 4. Prompt Lanes ＋ Git Snapshot
# ==============================================================================


def test_git_snapshot_and_prompt_static_prefix_placement(tmp_path: Path, monkeypatch):
    # 模擬 git 倉庫輸出並記錄呼叫次數，驗證非 git 目錄完全不啟動 git 子行程
    responses = {
        ("rev-parse", "--is-inside-work-tree"): "true",
        ("rev-parse", "--abbrev-ref", "HEAD"): "feat/test",
        ("status", "--short"): " M src/app.py\n?? new.txt",
        ("log", "-n", "5", "--oneline"): "abc1234 feat: initial",
    }
    git_calls: list[tuple[str, ...]] = []

    def _fake_git(args, _cwd, _timeout):
        key = tuple(args)
        git_calls.append(key)
        return responses.get(key)

    monkeypatch.setattr("pocket_agent.core.instructions._run_git_readonly", _fake_git)

    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    assert collect_git_snapshot(plain_dir) == ""
    assert git_calls == []

    # 標準 .git 目錄與巢狀子目錄應通過預檢並取得快照
    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True)
    nested_dir = repo_dir / "src" / "pkg"
    nested_dir.mkdir(parents=True)

    snap = collect_git_snapshot(nested_dir)
    assert len(git_calls) > 0
    assert "feat/test" in snap
    assert "M src/app.py" in snap
    assert "abc1234 feat: initial" in snap

    # worktree / submodule 形式的 .git 檔案同樣應通過預檢
    git_calls.clear()
    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    (wt_dir / ".git").write_text("gitdir: ../repo/.git/worktrees/wt\n", encoding="utf-8")
    wt_snap = collect_git_snapshot(wt_dir)
    assert len(git_calls) > 0
    assert "feat/test" in wt_snap

    built = build_agent_instructions(
        system_prompt="SYS_PROMPT",
        git_snapshot=snap,
        repo_map_str="DYNAMIC_REPO_MAP",
        accept_edits=True,
        cwd=nested_dir,
    )
    assert built.index("SYS_PROMPT") < built.index("feat/test") < built.index("DYNAMIC_REPO_MAP")


def test_agent_freezes_git_snapshot_within_session(monkeypatch):
    calls = [0]

    def _fake_snap():
        calls[0] += 1
        return f"[Git 快照 #{calls[0]}]"

    monkeypatch.setattr("pocket_agent.core.agent.collect_git_snapshot", _fake_snap)
    eng = _ScriptedEngine(lambda *_a: [EventText("ok")])
    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    monkeypatch.setattr(Agent, "engine", property(lambda _self: eng))

    asyncio.run(agent.chat("turn 1"))
    asyncio.run(agent.chat("turn 2"))
    assert calls[0] == 1
    assert "[Git 快照 #1]" in eng.received_instructions[0]
    assert "[Git 快照 #1]" in eng.received_instructions[1]

    agent.clear_history()
    asyncio.run(agent.chat("turn 3"))
    assert calls[0] == 2


# ==============================================================================
# 5. Turn /rewind、/fork 與 /share
# ==============================================================================


def test_agent_turn_snapshots_and_rewind(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POCKET_AGENT_USER_DIR", str(tmp_path / ".pa_user"))

    existing = tmp_path / "existing.txt"
    existing.write_text("v1\n", encoding="utf-8")
    created = tmp_path / "created.txt"

    from pocket_agent.tools.fs import call_fs_tool

    def _round(round_no, input_items, instructions, tools):
        if round_no == 1:
            call_fs_tool(
                "write_to_file",
                {"path": str(existing), "content": "v2\n", "overwrite": True},
                on_confirm=lambda _m: True,
                workspace_dirs=[str(tmp_path)],
            )
            call_fs_tool(
                "write_to_file",
                {"path": str(created), "content": "brand new\n"},
                on_confirm=lambda _m: True,
                workspace_dirs=[str(tmp_path)],
            )
        return [EventText("done")]

    eng = _ScriptedEngine(_round)
    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    agent.workspace_dirs = [str(tmp_path)]
    monkeypatch.setattr(Agent, "engine", property(lambda _self: eng))

    asyncio.run(agent.chat("first prompt"))
    assert len(agent.turn_snapshots) == 1
    assert existing.read_text(encoding="utf-8") == "v2\n"
    assert created.exists()

    # 第二輪僅聊天，驗證只回溯第一輪時連同第二輪歷史一併裁除
    asyncio.run(agent.chat("second prompt"))
    assert len(agent.turn_snapshots) == 2
    assert len(agent.history) == 4

    res = agent.rewind_to_turn(0, restore_code=True, restore_conversation=True)
    assert existing.read_text(encoding="utf-8") == "v1\n"
    assert not created.exists()
    assert res["history_len"] == 0
    assert len(agent.turn_snapshots) == 0


def test_rewind_fork_and_share_commands(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(sessions, "SESSION_SALT_PATH", tmp_path / "session_salt")
    sessions._reset_hmac_key_cache()

    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="test-model", provider="openai")
    agent.workspace_dirs = [str(tmp_path)]
    agent.history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "token is ghp_1234567890abcdef1234567890abcdef"},
    ]
    state = CliState("openai", "test-model", session_id="orig-session")
    renderer = MagicMock()
    reader = SimpleNamespace(choose=AsyncMock())
    ctx = CommandContext(agent=agent, state=state, reader=reader, renderer=renderer, tools=[])

    # 1. /fork 建立新分支並保留原會話
    asyncio.run(ForkCommand().execute(ctx, "exp branch"))
    assert state.session_id != "orig-session"
    assert sessions.load_session("orig-session") is not None
    forked = sessions.load_session(state.session_id)
    assert forked is not None and forked["title"] == "exp branch"

    # 2. /share 匯出無 JS 靜態 HTML 並自動去敏
    out_html = tmp_path / "out.html"
    asyncio.run(ShareCommand().execute(ctx, str(out_html)))
    html_text = out_html.read_text(encoding="utf-8")
    assert "<script" not in html_text.lower()
    assert "default-src 'none'" in html_text
    assert "ghp_1234567890abcdef" not in html_text
    assert "[REDACTED]" in html_text

    # 3. 確定性 JSON 與獨立去敏函式
    j1, c1 = export_session_json(agent.history, title="t")
    j2, c2 = export_session_json(agent.history, title="t")
    assert j1 == j2 and c1 == c2 == 1
    redacted, cnt = redact_secrets("sk-proj-abcdefghijklmnopqrstuvwxyz1234")
    assert redacted == "[REDACTED]" and cnt == 1
    html_raw, _ = export_session_html(agent.history, title="<b>XSS</b>")
    assert "&lt;b&gt;XSS&lt;/b&gt;" in html_raw

    # 4. 敏感會話禁止 /fork 與 /share
    agent.is_sensitive_session = True
    prev_sid = state.session_id
    asyncio.run(ForkCommand().execute(ctx, "blocked"))
    assert state.session_id == prev_sid
    blocked_share = tmp_path / "blocked.html"
    asyncio.run(ShareCommand().execute(ctx, str(blocked_share)))
    assert not blocked_share.exists()

    # 5. /rewind 無快照時溫和提示
    asyncio.run(RewindCommand().execute(ctx, ""))
    assert renderer.message.called


def test_hooks_env_scrubs_secrets_and_git_readonly_applies_safe_flags(tmp_path: Path, monkeypatch):
    """驗證 Hook 子行程剝除敏感環境變數，且唯讀 Git 快照套用安全 -c 覆寫與清理後環境。"""
    from pocket_agent.core.instructions import _run_git_readonly
    from pocket_agent.system.constants import SAFE_READONLY_GIT_CONFIG_ARGS

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-hook")
    monkeypatch.setenv("NPM_TOKEN", "npm-secret-hook")
    hook_env = hooks_mod._build_hook_env("before_tool", {"tool_name": "read_file"})
    assert "OPENAI_API_KEY" not in hook_env
    assert "NPM_TOKEN" not in hook_env

    captured: dict = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return SimpleNamespace(returncode=0, stdout="true\n")

    monkeypatch.setattr("pocket_agent.core.instructions.subprocess.run", _fake_run)
    res = _run_git_readonly(["rev-parse", "--is-inside-work-tree"], tmp_path, timeout=1.5)
    assert res == "true"
    assert captured["cmd"] == ["git", *SAFE_READONLY_GIT_CONFIG_ARGS, "rev-parse", "--is-inside-work-tree"]
    assert "OPENAI_API_KEY" not in captured["env"]
    assert "NPM_TOKEN" not in captured["env"]


def test_build_agent_instructions_adapts_test_policy_to_sandbox_mode(monkeypatch):
    """系統指令的自動測試規範應依實際生效之隔離沙盒模式動態切換。"""
    cases = [
        ("none", "win32", False),
        ("wsl", "win32", False),
        ("win-low-il", "win32", True),
        ("win-low-il", "darwin", False),
        ("docker", "win32", True),
    ]
    for mode, fake_platform, expect_sandbox_allowed in cases:
        monkeypatch.setenv("USE_SANDBOX", mode)
        monkeypatch.setattr("pocket_agent.core.instructions.sys.platform", fake_platform)
        built = build_agent_instructions(system_prompt="SYS")
        if expect_sandbox_allowed:
            assert "[安全規範／沙盒驗證]" in built
            assert mode in built
            assert "絕對不要自行透過 run_command 執行測試！" not in built
        else:
            assert "絕對不要自行透過 run_command 執行測試！" in built
            assert "[安全規範／沙盒驗證]" not in built
