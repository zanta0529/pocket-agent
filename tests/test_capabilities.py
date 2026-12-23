"""強化功能單元測試：Headless `pocket run`、多語言 PageRank Repo Map、Memory 過期警示、/tune。"""

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from click.testing import CliRunner

from mcp_servers import memory_mcp
from pocket_agent.core.agent import Agent
from pocket_agent.core.tool_profiles import normalize_tool_profile, resolve_tool_profile
from pocket_agent.extensions.mcp import MCPManager
from pocket_agent.frontend.cli.commands.core import CommandContext
from pocket_agent.frontend.cli.commands.system import TuneCommand
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.frontend.headless import (
    HeadlessFrontend,
    HeadlessOptions,
    compose_headless_prompt,
    execute_headless_agent,
    extract_json_payload,
    validate_json_schema,
)
from pocket_agent.main import main as cli_main
from pocket_agent.system import config as config_mod
from pocket_agent.system.constants import (
    HEADLESS_EXIT_APPROVAL_REQUIRED,
    HEADLESS_EXIT_ERROR,
    HEADLESS_EXIT_INTERRUPTED,
    HEADLESS_EXIT_OK,
)
from pocket_agent.tools.repo_map import RepoMapGenerator, extract_file_skeleton

# ==============================================================================
# 1. Headless 非互動執行與 JSON Schema 驗證
# ==============================================================================


def test_json_schema_validator_and_payload_extractor():
    schema = {
        "type": "object",
        "required": ["status", "count"],
        "additionalProperties": False,
        "properties": {
            "status": {"type": "string", "enum": ["ok", "fail"]},
            "count": {"type": "integer", "minimum": 0},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
    }
    assert validate_json_schema({"status": "ok", "count": 2, "tags": ["a"]}, schema) == []
    # bool 在 Python 中是 int 子類，不可誤判為 integer
    errs_bool = validate_json_schema({"status": "ok", "count": True}, schema)
    assert errs_bool
    errs_extra = validate_json_schema({"status": "ok", "count": 1, "extra": 9}, schema)
    assert errs_extra

    fenced = 'Result:\n```json\n{"status": "ok", "count": 3}\n```\nDone.'
    assert extract_json_payload(fenced) == {"status": "ok", "count": 3}

    combined, truncated = compose_headless_prompt("Analyze log", "x" * 200, max_stdin_chars=50)
    assert truncated is True
    assert "[stdin truncated]" in combined
    assert "Analyze log" in combined


def test_execute_headless_agent_schema_retry_and_approval_exit_code():
    # 1. Schema 初次不符時自動重試並成功
    calls: list[str] = []

    class _FakeAgent:
        def __init__(self):
            self.on_confirm = None
            self.accept_edits = False
            self.tool_profile = "auto"

        async def chat(self, prompt: str):
            calls.append(prompt)
            if len(calls) == 1:
                return "", "not json at all", 10
            return "", '{"ok": true}', 20

    schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
    res_ok = asyncio.run(
        execute_headless_agent(
            _FakeAgent(),
            HeadlessOptions(prompt="check", json_schema=schema, max_schema_retries=2),
        )
    )
    assert res_ok.exit_code == HEADLESS_EXIT_OK
    assert res_ok.parsed_json == {"ok": True}
    assert res_ok.schema_attempts == 2

    # 2. 重試用盡仍不符回傳 exit code 1
    class _BadJsonAgent:
        on_confirm = None
        accept_edits = False

        async def chat(self, _prompt: str):
            return "", '{"ok": "wrong_type"}', 5

    res_fail = asyncio.run(
        execute_headless_agent(
            _BadJsonAgent(),
            HeadlessOptions(prompt="check", json_schema=schema, max_schema_retries=1),
        )
    )
    assert res_fail.exit_code == HEADLESS_EXIT_ERROR
    assert "JSON Schema validation failed" in res_fail.error

    # 3. 觸發確認閘門回傳 exit code 2 (approval required)
    class _ConfirmAgent:
        on_confirm = None
        accept_edits = False

        async def chat(self, _prompt: str):
            assert self.on_confirm is not None
            approved = self.on_confirm("run dangerous command")
            assert approved is False
            return "", "denied", 5

    res_approval = asyncio.run(execute_headless_agent(_ConfirmAgent(), HeadlessOptions(prompt="run")))
    assert res_approval.exit_code == HEADLESS_EXIT_APPROVAL_REQUIRED
    assert res_approval.approval_prompts == ["run dangerous command"]


def test_click_run_command_validation_and_dispatch(monkeypatch):
    runner = CliRunner()

    # 空輸入應回傳 exit 1
    empty_res = runner.invoke(cli_main, ["run"])
    assert empty_res.exit_code == HEADLESS_EXIT_ERROR

    # 非法 JSON Schema 應回傳 exit 1
    bad_schema_res = runner.invoke(cli_main, ["run", "hi", "--json-schema", "{bad-json"])
    assert bad_schema_res.exit_code == HEADLESS_EXIT_ERROR

    captured: list[HeadlessOptions] = []

    def _fake_run_once(self, opts: HeadlessOptions, **_kw):
        captured.append(opts)
        return HEADLESS_EXIT_OK

    monkeypatch.setattr(HeadlessFrontend, "run_once", _fake_run_once)
    ok_res = runner.invoke(
        cli_main,
        [
            "run",
            "summarize",
            "--json",
            "--accept-edits",
            "--verbose",
            "--profile",
            "nano",
            "--json-schema",
            '{"type":"object"}',
        ],
        input="piped text",
    )
    assert ok_res.exit_code == HEADLESS_EXIT_OK
    assert len(captured) == 1
    assert captured[0].prompt == "summarize"
    assert captured[0].stdin_text == "piped text"
    assert captured[0].json_output is True
    assert captured[0].accept_edits is True
    assert captured[0].verbose is True
    assert captured[0].tool_profile == "nano"
    assert captured[0].json_schema == {"type": "object"}


def _stub_headless_runtime(
    monkeypatch,
    events: list[str],
    *,
    total_tokens: int = 321,
    mcp_delay: float = 0.0,
    emit_stream: bool = False,
):
    from pocket_agent.core import agent as agent_mod
    from pocket_agent.core import instructions as instr_mod
    from pocket_agent.extensions import mcp as mcp_mod
    from pocket_agent.system import auth as auth_mod

    class _FakeClient:
        async def close(self):
            events.append("client.close")

    class _FakeMCP:
        async def start(self, *, on_start=None):
            events.append("mcp.start")
            if on_start is not None:
                on_start(1)
            if mcp_delay > 0:
                await asyncio.sleep(mcp_delay)
            return SimpleNamespace(
                total_servers=1,
                ready_servers=1,
                failed_servers=0,
                total_tools=2,
                lazy_servers=0,
                disabled_servers=0,
            )

        async def stop(self, timeout: float = 3.0):
            events.append(f"mcp.stop:{timeout}")

    class _FakeAgent:
        def __init__(self, client, **_kw):
            self.client = client
            self.on_confirm = None
            self.on_stream = None
            self.accept_edits = False
            self.tool_profile = "auto"
            self.total_tokens = total_tokens

        async def chat(self, _prompt: str):
            events.append("agent.chat")
            if emit_stream and self.on_stream is not None:
                self.on_stream("thinking", "hmm")
                self.on_stream("tool_start", {"name": "read_file", "arguments": {"path": "README.md"}})
                self.on_stream("text", "ok")
            return "", "summary ok", f"Thought for 1.0s, {self.total_tokens} tokens"

        async def shutdown(self, timeout: float = 3.0):
            events.append(f"agent.shutdown:{timeout}")

    async def _fake_instructions(sys_prompt: str):
        return sys_prompt, []

    monkeypatch.setattr(instr_mod, "load_system_instructions", _fake_instructions)
    monkeypatch.setattr(auth_mod, "get_provider_client", lambda: _FakeClient())
    monkeypatch.setattr(auth_mod, "load_config", lambda: {"active_provider": "openai", "system": {}})
    monkeypatch.setattr(auth_mod, "get_model", lambda: "gpt-test")
    monkeypatch.setattr(mcp_mod, "MCPManager", _FakeMCP)
    monkeypatch.setattr(agent_mod, "Agent", _FakeAgent)


def test_headless_frontend_run_async_lifecycle_and_token_reporting(monkeypatch):
    events: list[str] = []
    _stub_headless_runtime(monkeypatch, events, total_tokens=321)

    out = io.StringIO()
    err = io.StringIO()
    code = HeadlessFrontend().run_once(
        HeadlessOptions(prompt="hi", json_output=True),
        stdout=out,
        stderr=err,
    )

    assert code == HEADLESS_EXIT_OK
    assert err.getvalue() == ""
    assert events == ["mcp.start", "agent.chat", "agent.shutdown:3.0", "mcp.stop:3.0", "client.close"]
    payload = json.loads(out.getvalue())
    assert payload["ok"] is True
    assert payload["total_tokens"] == 321


def test_headless_frontend_nano_profile_skips_mcp_start(monkeypatch):
    events: list[str] = []
    _stub_headless_runtime(monkeypatch, events, total_tokens=42)

    out = io.StringIO()
    err = io.StringIO()
    code = HeadlessFrontend().run_once(
        HeadlessOptions(prompt="hi", tool_profile="nano"),
        stdout=out,
        stderr=err,
    )

    assert code == HEADLESS_EXIT_OK
    assert err.getvalue() == ""
    assert "mcp.start" not in events
    assert events == ["agent.chat", "agent.shutdown:3.0", "mcp.stop:3.0", "client.close"]


def test_headless_frontend_verbose_progress_goes_only_to_stderr(monkeypatch):
    events: list[str] = []
    _stub_headless_runtime(monkeypatch, events, total_tokens=99, emit_stream=True)

    out = io.StringIO()
    err = io.StringIO()
    code = HeadlessFrontend().run_once(
        HeadlessOptions(prompt="hi", json_output=True, verbose=True),
        stdout=out,
        stderr=err,
    )

    assert code == HEADLESS_EXIT_OK
    payload = json.loads(out.getvalue())
    assert payload["ok"] is True
    assert payload["total_tokens"] == 99
    err_text = err.getvalue()
    assert "[headless]" in err_text
    assert "Thinking..." in err_text
    assert "Tool: read_file (README.md)" in err_text
    assert "Generating response..." in err_text
    assert "Done (" in err_text


def test_headless_frontend_mcp_start_timeout_degrades_gracefully(monkeypatch):
    from pocket_agent.frontend import headless as headless_mod

    events: list[str] = []
    _stub_headless_runtime(monkeypatch, events, total_tokens=15, mcp_delay=5.0)
    monkeypatch.setattr(headless_mod, "HEADLESS_MCP_START_TIMEOUT_SEC", 0.05)

    out = io.StringIO()
    err = io.StringIO()
    code = HeadlessFrontend().run_once(
        HeadlessOptions(prompt="hi"),
        stdout=out,
        stderr=err,
    )

    assert code == HEADLESS_EXIT_OK
    assert "timed out" in err.getvalue()
    assert events == ["mcp.start", "agent.chat", "agent.shutdown:3.0", "mcp.stop:3.0", "client.close"]


def test_headless_frontend_keyboard_interrupt_returns_130(monkeypatch):
    async def _raise_kb(_self, _options, _stdout, _stderr):
        raise KeyboardInterrupt

    monkeypatch.setattr(HeadlessFrontend, "_run_async", _raise_kb)
    code = HeadlessFrontend().run_once(HeadlessOptions(prompt="hi"), stdout=io.StringIO(), stderr=io.StringIO())
    assert code == HEADLESS_EXIT_INTERRUPTED


# ==============================================================================
# 2. 多語言 PageRank Repo Map
# ==============================================================================


def test_multilang_skeleton_and_pagerank_prioritization(tmp_path: Path, monkeypatch):
    from pocket_agent.tools import repo_map as repo_map_mod

    proj = tmp_path / "polyglot"
    proj.mkdir()

    # TypeScript 核心型別被多個檔案引用，應透過 PageRank 排在前面
    core_ts = proj / "core_types.ts"
    core_ts.write_text(
        "export interface UserProfile {\n  id: string;\n}\n"
        "export function formatUser(u: UserProfile): string {\n  return u.id;\n}\n",
        encoding="utf-8",
    )
    for idx in range(3):
        (proj / f"consumer_{idx}.ts").write_text(
            f"import {{ formatUser }} from './core_types';\nexport function run_{idx}() {{ return formatUser; }}\n",
            encoding="utf-8",
        )

    # Go 與 Rust 檔案骨架萃取
    go_file = proj / "worker.go"
    go_file.write_text(
        "package main\n\ntype JobRunner struct {\n  ID int\n}\n\n"
        "func (j *JobRunner) Start(name string) error {\n  return nil\n}\n",
        encoding="utf-8",
    )
    rs_file = proj / "engine.rs"
    rs_file.write_text(
        "pub struct Engine {\n  port: u16,\n}\npub fn boot_engine(port: u16) -> Engine {\n  Engine { port }\n}\n",
        encoding="utf-8",
    )

    assert "export interface UserProfile" in extract_file_skeleton(core_ts)
    assert "func (j *JobRunner) Start(name string) error" in extract_file_skeleton(go_file)
    assert "pub fn boot_engine(port: u16) -> Engine" in extract_file_skeleton(rs_file)

    pr_calls = 0
    orig_rank = repo_map_mod._rank_files_with_pagerank

    def _spy_rank(files):
        nonlocal pr_calls
        pr_calls += 1
        return orig_rank(files)

    monkeypatch.setattr(repo_map_mod, "_rank_files_with_pagerank", _spy_rank)

    gen = RepoMapGenerator(db_path=tmp_path / "polyglot_cache.db")
    repo_map = gen.build_repo_map([proj], budget_tokens=1500)
    assert "core_types.ts" in repo_map
    assert "worker.go" in repo_map
    assert "engine.rs" in repo_map
    assert repo_map.index("core_types.ts") < repo_map.index("consumer_0.ts")
    assert pr_calls == 1

    # 檔案未異動時第二次呼叫應直接命中記憶體快取，不再重跑 PageRank
    repo_map_cached = gen.build_repo_map([proj], budget_tokens=1500)
    assert repo_map_cached == repo_map
    assert pr_calls == 1


# ==============================================================================
# 3. memory_mcp 檔案雜湊過期警告
# ==============================================================================


def test_memory_mcp_staleness_warning_and_legacy_compat(tmp_path: Path, monkeypatch):
    ws_dir = tmp_path / "ws_repo"
    ws_dir.mkdir()
    (ws_dir / ".git").mkdir()
    refs_dir = ws_dir / ".git" / "refs" / "heads"
    refs_dir.mkdir(parents=True)
    (ws_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (refs_dir / "main").write_text("1234567890abcdef1234567890abcdef12345678\n", encoding="utf-8")

    src_dir = ws_dir / "src"
    src_dir.mkdir()
    app_file = src_dir / "app.py"
    app_file.write_text("def hello():\n    return 'v1'\n", encoding="utf-8")

    monkeypatch.setenv("MEMORY_BASE_DIR", str(tmp_path / "pa_home"))
    monkeypatch.setenv("MEMORY_WORKSPACE", str(ws_dir))
    monkeypatch.delenv("MEMORY_ENABLED", raising=False)

    stored = memory_mcp.memory_store_fact("entry_point", "src/app.py defines hello()")
    assert "已成功儲存記憶" in stored

    # 檔案未變更前不應出現過期警告
    fresh_search = memory_mcp.memory_search("hello")
    assert "[STALE:" not in fresh_search
    assert "記憶過期提示" not in fresh_search

    # 修改檔案後，檢索與列表皆應標記過期警告
    app_file.write_text("def hello():\n    return 'v2'\n", encoding="utf-8")
    stale_search = memory_mcp.memory_search("hello")
    assert "記憶過期提示" in stale_search
    assert "[STALE: modified: src/app.py]" in stale_search

    stale_ctx = memory_mcp.memory_retrieve_context(scope="workspace")
    assert "記憶過期提示" in stale_ctx
    assert "[STALE: modified: src/app.py]" in stale_ctx

    # 刪除檔案後應標記 missing
    app_file.unlink()
    missing_search = memory_mcp.memory_search("hello")
    assert "[STALE: missing: src/app.py]" in missing_search


# ==============================================================================
# 4. 小模型 ToolProfile 與 /tune 指令
# ==============================================================================


def test_tool_profile_resolution_and_agent_filtering(monkeypatch, tmp_path: Path):
    assert normalize_tool_profile("NANO") == "nano"
    assert normalize_tool_profile("unknown") == "auto"

    assert resolve_tool_profile("auto", context_window=8192).name == "nano"
    assert resolve_tool_profile("auto", context_window=32768).name == "minimal"
    assert resolve_tool_profile("auto", context_window=128000).name == "full"

    monkeypatch.setattr(config_mod.config, "get", lambda _k, default=None: default)
    saved: dict[str, object] = {}
    monkeypatch.setattr(config_mod.config, "set", lambda k, v: saved.__setitem__(k, v))

    agent = Agent(client=MagicMock(), mcp=MCPManager(), model="small-local", provider="ollama")
    agent.workspace_dirs = [str(tmp_path)]

    full_names = {t["name"] for t in agent._build_tools()}
    assert "run_subagents_parallel" in full_names
    assert "web_search" in full_names or "search_web" in full_names

    agent.tool_profile = "nano"
    nano_names = {t["name"] for t in agent._build_tools()}
    assert nano_names == {
        "read_file",
        "write_to_file",
        "replace_file_content",
        "list_dir",
        "search_files",
        "run_command",
    }

    # nano 模式下停用 Repo Map、skills 與 git snapshot
    instr = agent._instructions(
        "hello",
        repo_map_str="REPO_MAP_BODY",
        skills_prompt="SKILLS_BODY",
        git_snapshot="GIT_BODY",
    )
    assert "REPO_MAP_BODY" not in instr
    assert "SKILLS_BODY" not in instr
    assert "GIT_BODY" not in instr

    # /tune 指令參數切換
    messages: list[str] = []
    renderer = SimpleNamespace(
        message=lambda msg, *_a: messages.append(str(msg)),
        console=SimpleNamespace(print=lambda *_: None),
    )
    ctx = CommandContext(
        agent=agent,
        state=CliState("ollama", "small-local"),
        reader=SimpleNamespace(),
        renderer=renderer,
        tools=[],
    )
    asyncio.run(TuneCommand().execute(ctx, "minimal"))
    assert agent.tool_profile == "minimal"
    assert saved.get("system.tool_profile") == "minimal"
    assert any("minimal" in m for m in messages)


def test_package_lazy_exports_contract() -> None:
    """WP-1.0: 確認 pocket_agent.__init__ 採 PEP 562 延遲匯出且維持完整公開符號契約。"""
    import ast
    from pathlib import Path

    import pytest

    import pocket_agent

    init_path = Path(pocket_agent.__file__)
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    eager_modules: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.If):
            continue
        if isinstance(node, ast.ImportFrom) and node.module:
            eager_modules.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                eager_modules.add(alias.name)

    for forbidden in ("pocket_agent.core.agent", "pocket_agent.extensions.mcp", "openai", "mcp"):
        assert forbidden not in eager_modules

    exported_dir = dir(pocket_agent)
    for symbol in pocket_agent.__all__:
        assert symbol in exported_dir
        assert getattr(pocket_agent, symbol) is not None

    with pytest.raises(AttributeError):
        getattr(pocket_agent, "_nonexistent_lazy_symbol_")
