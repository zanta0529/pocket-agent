import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import DummyOutput

from pocket_agent.core.agent import Agent
from pocket_agent.frontend.cli.input import SlashCommandCompleter, file_argument, key_bindings, references
from pocket_agent.frontend.cli.state import CliState


def test_windows_quoted_references():
    path = r"C:\中文 folder\test.txt"
    quoted = chr(34) + path + chr(34)
    assert file_argument(quoted) == path
    assert references("read @" + quoted + " now") == [path]
    assert references(r"@C:\temp\a.txt") == [r"C:\temp\a.txt"]
    with pytest.raises(ValueError):
        references("@" + chr(34) + path)


def test_completion_tracks_provider():
    state = CliState("openai", "model")
    completer = SlashCommandCompleter(state)
    with patch("pocket_agent.system.commands.list_commands", return_value=[]):
        assert list(completer.get_completions(Document("/im"), CompleteEvent()))
        state.provider = "ollama"
        assert not list(completer.get_completions(Document("/im"), CompleteEvent()))


@pytest.fixture
def isolated_slash_completer() -> Iterator[SlashCommandCompleter]:
    with (
        patch("pocket_agent.system.commands.list_commands", return_value=[]),
        patch("pocket_agent.extensions.skills.list_skills", return_value=[]),
        patch("pocket_agent.core.subagents.list_subagents", return_value=[]),
        patch("pocket_agent.system.paths.is_portable", return_value=False),
    ):
        yield SlashCommandCompleter(CliState("ollama", "model"))


@pytest.mark.parametrize(
    ("prefix", "expected_pairs"),
    [
        ("/clean", [("clean", "clean (gc)")]),
        ("/gc", [("clean", "clean (gc)")]),
        ("/code-", [("code-search", "code-search (cs)")]),
        ("/cs", [("code-search", "code-search (cs)")]),
        ("/mcp", [("mcp", "mcp (tools)")]),
        ("/tools", [("mcp", "mcp (tools)")]),
    ],
)
def test_slash_command_alias_completions(
    isolated_slash_completer: SlashCommandCompleter, prefix: str, expected_pairs: list[tuple[str, str]]
) -> None:
    completions = list(isolated_slash_completer.get_completions(Document(prefix), CompleteEvent()))
    assert [(c.text, c.display_text) for c in completions] == expected_pairs


@pytest.mark.parametrize("prefix", ["/", "/model", "/no-such-command", "/m"])
def test_slash_command_completion_refilters_without_pages(
    isolated_slash_completer: SlashCommandCompleter, prefix: str
) -> None:
    from pocket_agent.frontend.cli.input import BUILTINS

    all_completions = list(isolated_slash_completer.get_completions(Document("/"), CompleteEvent()))
    assert len(all_completions) > 20
    assert all(c.style != "class:completion-menu.more" for c in all_completions)

    completions = list(isolated_slash_completer.get_completions(Document(prefix), CompleteEvent()))
    assert [completion.text for completion in completions] == [name for name in BUILTINS if name.startswith(prefix[1:])]


@pytest.mark.parametrize(("up_count", "target_index"), [(0, 23), (14, 9)])
@pytest.mark.parametrize(("confirm", "suffix"), [("\r", ""), ("\t", " ")])
def test_slash_navigation_crosses_old_page_boundaries(
    isolated_slash_completer: SlashCommandCompleter, up_count: int, target_index: int, confirm: str, suffix: str
) -> None:
    completions = list(isolated_slash_completer.get_completions(Document("/"), CompleteEvent()))
    confirmed = []

    async def scenario() -> str:
        with create_pipe_input() as pipe:
            bindings = key_bindings(lambda: False, state=None, agent=None, completer=isolated_slash_completer)

            @bindings.add("c-g")
            def finish(event: KeyPressEvent) -> None:
                confirmed.append(event.current_buffer.complete_state is None)
                event.app.exit(result=event.current_buffer.text)

            session = PromptSession(
                input=pipe,
                output=DummyOutput(),
                multiline=True,
                completer=isolated_slash_completer,
                complete_while_typing=False,
                key_bindings=bindings,
            )

            def pre_run() -> None:
                buffer = session.app.current_buffer
                buffer.document = Document("/")
                buffer.complete_state = CompletionState(buffer.document, completions=completions)
                buffer.go_to_completion(0)
                pipe.send_text("\x1b[B" * 23 + "\x1b[A" * up_count + confirm + "\x07")

            return await asyncio.wait_for(session.prompt_async(pre_run=pre_run), timeout=3)

    assert asyncio.run(scenario()) == "/" + completions[target_index].text + suffix
    # Enter／Tab 只確認補齊；必須由後續 Ctrl+G 才結束 prompt。
    assert confirmed == [True]


@pytest.mark.parametrize(("confirm", "expected"), [("\r", "/more-before"), ("\t", "/more-before ")])
def test_completion_names_containing_old_paging_words(
    isolated_slash_completer: SlashCommandCompleter, confirm: str, expected: str
) -> None:
    commands = [{"name": "more-before", "description": "正常指令"}]
    with patch("pocket_agent.system.commands.list_commands", return_value=commands):
        document = Document("/more-")
        completions = list(isolated_slash_completer.get_completions(document, CompleteEvent()))
    buffer = Buffer(document=document)
    buffer.complete_state = CompletionState(document, completions=completions)
    bindings = key_bindings(lambda: False, state=None, agent=None, completer=isolated_slash_completer)
    event = SimpleNamespace(current_buffer=buffer)
    key = Keys.ControlM if confirm == "\r" else Keys.ControlI
    bindings.get_bindings_for_keys((key,))[-1].handler(event)
    assert buffer.text == expected
    assert buffer.complete_state is None


def test_up_without_completion_preserves_history_navigation() -> None:
    async def scenario() -> str:
        with create_pipe_input() as pipe:
            session = PromptSession(
                input=pipe,
                output=DummyOutput(),
                history=InMemoryHistory(["previous input"]),
                multiline=True,
                key_bindings=key_bindings(lambda: False, state=None, agent=None),
            )

            async def drive() -> str:
                prompt_task = asyncio.create_task(session.prompt_async())
                try:
                    while session.default_buffer._load_history_task is None:
                        await asyncio.sleep(0)
                    await session.default_buffer._load_history_task
                    pipe.send_text("\x1b[A\r")
                    return await prompt_task
                finally:
                    if not prompt_task.done():
                        prompt_task.cancel()
                        await asyncio.gather(prompt_task, return_exceptions=True)

            return await asyncio.wait_for(drive(), timeout=3)

    assert asyncio.run(scenario()) == "previous input"


def test_path_completion_and_parser_agree(tmp_path):
    path = tmp_path / "中文 file.txt"
    path.write_text("data")
    completer = SlashCommandCompleter(CliState("openai", "model"))
    prefix = str(tmp_path) + "/"
    completions = list(completer.paths(prefix))
    assert len(completions) == 1
    assert "\\" not in completions[0].text
    assert Path(references("@" + completions[0].text)[0]) == path


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("hello\r", "hello"),
        ("a\x1b\rb\r", "a\nb"),
        ("\x1b[200~a\nb\x1b[201~\r", "a\nb"),
    ],
)
def test_keyboard_input(keys, expected):
    async def scenario():
        with create_pipe_input() as pipe:
            session = PromptSession(
                input=pipe,
                output=DummyOutput(),
                multiline=True,
                key_bindings=key_bindings(lambda: False, state=None, agent=None),
            )
            pipe.send_text(keys)
            return await asyncio.wait_for(session.prompt_async(), timeout=3)

    assert asyncio.run(scenario()) == expected


@pytest.mark.parametrize(("keys", "exception"), [("\x03", KeyboardInterrupt), ("\x04", EOFError)])
def test_empty_input_interrupts(keys, exception):
    async def scenario():
        with create_pipe_input() as pipe:
            session = PromptSession(
                input=pipe,
                output=DummyOutput(),
                multiline=True,
                key_bindings=key_bindings(lambda: False, state=None, agent=None),
            )
            pipe.send_text(keys)
            await asyncio.wait_for(session.prompt_async(), timeout=3)

    with pytest.raises(exception):
        asyncio.run(scenario())


def test_selection_restores_chat_prompt_options():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pocket_agent.frontend.cli.input import CliInput

    async def scenario():
        reader = CliInput.__new__(CliInput)
        reader.selecting = False
        reader.completer = SlashCommandCompleter(CliState("openai", "model"))
        reader.session = SimpleNamespace(prompt_async=AsyncMock(side_effect=["model", "chat"]))
        assert await reader.choose("Model", ["model"]) == "model"
        assert not reader.selecting
        assert await reader.read() == "chat"
        assert reader.session.prompt_async.call_args.kwargs["multiline"] is True
        assert reader.session.prompt_async.call_args.kwargs["completer"] is reader.completer

    asyncio.run(scenario())


def test_shift_tab_toggles_accept_edits():
    state = CliState("openai", "model")
    sub = SimpleNamespace(edit_policy="auto", accept_edits=True)
    agent = SimpleNamespace(edit_policy="auto", accept_edits=True, active_subagents=[sub])
    bindings = key_bindings(lambda: False, state=state, agent=agent)
    event = SimpleNamespace(app=SimpleNamespace(invalidate=lambda: None))
    handler = bindings.get_bindings_for_keys((Keys.BackTab,))[-1].handler

    assert state.edit_policy == "auto"
    assert state.accept_edits is True
    assert agent.accept_edits is True
    assert sub.accept_edits is True

    # auto -> ask
    handler(event)
    assert state.edit_policy == "ask"
    assert state.accept_edits is False
    assert agent.edit_policy == "ask"
    assert agent.accept_edits is False
    assert sub.accept_edits is False

    # ask -> strict
    handler(event)
    assert state.edit_policy == "strict"
    assert state.accept_edits is False
    assert agent.edit_policy == "strict"
    assert agent.accept_edits is False
    assert sub.accept_edits is False

    # strict -> auto
    handler(event)
    assert state.edit_policy == "auto"
    assert state.accept_edits is True
    assert agent.edit_policy == "auto"
    assert agent.accept_edits is True
    assert sub.accept_edits is True


def test_slash_command_arg_completions_jobs_and_other_commands(monkeypatch) -> None:
    """/jobs 兩階段空白補全、其他斜線指令參數補全，以及 Enter 未高亮直接送出行為。"""
    from unittest.mock import MagicMock

    async def _scenario() -> None:
        mock_mcp = MagicMock()
        mock_mcp.openai_tools.return_value = []
        mock_mcp.get_grouped_tools.return_value = {"sqlite": [{"name": "query"}], "github": [{"name": "get_issue"}]}

        started = asyncio.Event()
        release = asyncio.Event()

        async def _chat_mock(self_sub, task: str) -> tuple[str, str, str]:
            if task.startswith("slow"):
                started.set()
                await release.wait()
            return "", f"done: {task}", "0s"

        ro_def = {"name": "researcher", "description": "ro", "allowed_tools": ["read_file"], "system_prompt": "SP"}
        rw_def = {"name": "coder", "description": "rw", "allowed_tools": ["write_to_file"], "system_prompt": "SP"}
        monkeypatch.setattr(
            "pocket_agent.core.subagents.get_subagent",
            lambda n: {"researcher": ro_def, "coder": rw_def}.get(n),
        )
        monkeypatch.setattr("pocket_agent.core.subagents.list_subagents", lambda: [ro_def, rw_def])
        monkeypatch.setattr(Agent, "chat", _chat_mock)

        agent = Agent(client=MagicMock(), mcp=mock_mcp, model="m", provider="openai")
        state = CliState("openai", "m")
        state.pending_files = ["/tmp/report.pdf", "/tmp/notes.md"]
        completer = SlashCommandCompleter(state, agent=agent)
        ev = CompleteEvent()

        def _complete(text: str):
            return list(completer.get_completions(Document(text, len(text)), ev))

        stage1 = [c.text for c in _complete("/jobs ")]
        assert stage1 == ["show", "collect", "all", "clear", "cancel", "list"]
        assert [c.text for c in _complete("/jobs sh")] == ["show"]
        assert _complete("/jobs xyz") == []

        j1 = agent.start_background_subagent("researcher", "研究文字生圖")
        j2 = agent.start_background_subagent("researcher", "研究零知識證明")
        await agent.wait_background_job(j1.job_id, timeout=1.0)
        await agent.wait_background_job(j2.job_id, timeout=1.0)
        j3 = agent.start_background_subagent("researcher", "slow monitor")
        await asyncio.wait_for(started.wait(), timeout=1.0)

        show_items = _complete("/jobs show ")
        assert [c.text for c in show_items] == [j1.job_id, j2.job_id, j3.job_id]
        assert "研究文字生圖" in str(show_items[0].display_meta)
        assert [c.text for c in _complete("/jobs collect ")] == [j1.job_id, j2.job_id, "all"]
        assert [c.text for c in _complete("/jobs cancel ")] == [j3.job_id]

        assert [c.text for c in _complete("/reasoning ")] == ["auto", "high", "medium", "low", "none"]
        assert [c.text for c in _complete("/effort h")] == ["high"]
        assert [c.text for c in _complete("/session ")] == ["list", "load", "save", "delete", "prune"]
        assert [c.text for c in _complete("/bg ")] == ["researcher"]
        assert [c.text for c in _complete("/subagent ")] == ["researcher", "coder"]
        assert [c.text for c in _complete("/attachments ")] == ["clear", "remove"]
        assert [c.text for c in _complete("/attachments remove ")] == ["1", "2"]
        assert [c.text for c in _complete("/rm-file ")] == ["1", "2"]
        expected_mcp = ["enable", "disable", "toggle", "sqlite", "github"]
        assert [c.text for c in _complete("/mcp ")] == expected_mcp
        assert [c.text for c in _complete("/tools ")] == expected_mcp
        assert _complete("/model ") == []

        from pocket_agent.frontend.cli.arg_completers import _DEFAULT_REGISTRY, ArgCompleterStrategy

        assert isinstance(_DEFAULT_REGISTRY.get("jobs"), ArgCompleterStrategy)
        assert _DEFAULT_REGISTRY.get("reasoning") is _DEFAULT_REGISTRY.get("effort")
        assert _DEFAULT_REGISTRY.get("mcp") is _DEFAULT_REGISTRY.get("tools")

        kb = key_bindings(lambda: False, state=state, agent=agent, completer=completer)
        enter_handler = next(b.handler for b in kb.get_bindings_for_keys(("c-m",)))

        first_comp = _complete("/jobs ")[0]
        buf_unselected = SimpleNamespace(
            document=Document("/jobs ", 6),
            complete_state=SimpleNamespace(current_completion=None, completions=[first_comp]),
            apply_completion=MagicMock(),
            validate_and_handle=MagicMock(),
        )
        enter_handler(SimpleNamespace(current_buffer=buf_unselected))
        buf_unselected.apply_completion.assert_not_called()
        buf_unselected.validate_and_handle.assert_called_once()

        buf_selected = SimpleNamespace(
            document=Document("/jobs ", 6),
            complete_state=SimpleNamespace(current_completion=first_comp, completions=[first_comp]),
            apply_completion=MagicMock(),
            validate_and_handle=MagicMock(),
        )
        enter_handler(SimpleNamespace(current_buffer=buf_selected))
        buf_selected.apply_completion.assert_called_once_with(first_comp)
        buf_selected.validate_and_handle.assert_not_called()

        release.set()
        await agent.shutdown(timeout=1.0)

    asyncio.run(_scenario())


def test_at_recursive_fuzzy_completion_and_backslash_normalization(tmp_path: Path, monkeypatch) -> None:
    """@ 支援跨層級模糊檔名／路徑比對、統一正斜線與 Windows 反斜線查詢正規化。"""
    from pocket_agent.tools.fs import score_fuzzy_filename

    (tmp_path / "a" / "b").mkdir(parents=True)
    target = tmp_path / "a" / "b" / "q.txt"
    target.write_text("hello", encoding="utf-8")
    (tmp_path / "top.txt").write_text("top", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    completer = SlashCommandCompleter(CliState("openai", "model"))
    ev = CompleteEvent()

    by_name = list(completer.get_completions(Document("@q"), ev))
    assert [c.text for c in by_name] == ["a/b/q.txt"]
    assert Path(references("@" + by_name[0].text)[0]).resolve() == target.resolve()

    by_slash = list(completer.get_completions(Document("@b/q"), ev))
    assert [c.text for c in by_slash] == ["a/b/q.txt"]

    by_backslash = list(completer.get_completions(Document("@b\\q"), ev))
    assert [c.text for c in by_backslash] == ["a/b/q.txt"]
    assert score_fuzzy_filename("a/b/q.txt", "q.txt", r"a\b\q") is not None


def test_at_deep_directory_and_empty_shallow_listing(tmp_path: Path, monkeypatch) -> None:
    """空 @ 僅列目前目錄（目錄在前、檔案在後），輸入關鍵字可帶出深層目錄並依深度排序。"""
    from pocket_agent.system.i18n import t

    (tmp_path / "a" / "target_dir").mkdir(parents=True)
    (tmp_path / "a" / "target_dir" / "nested.txt").write_text("n", encoding="utf-8")
    (tmp_path / "alpha.txt").write_text("a", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    completer = SlashCommandCompleter(CliState("openai", "model"))
    ev = CompleteEvent()

    shallow = list(completer.get_completions(Document("@"), ev))
    assert [c.text for c in shallow] == ["a/", "alpha.txt"]

    deep_dirs = list(completer.get_completions(Document("@target_dir"), ev))
    assert deep_dirs
    assert deep_dirs[0].text == "a/target_dir/"
    assert deep_dirs[0].display_meta_text == t("cli.completion_dir")


def test_at_gitignore_sensitive_and_explicit_escape_hatch(tmp_path: Path, monkeypatch) -> None:
    """遵守 .gitignore／巢狀 .gitignore 與敏感檔過濾，並支援顯式路徑進入被忽略目錄。"""
    (tmp_path / ".gitignore").write_text("logs/\n*.tmp\n", encoding="utf-8")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "app.log").write_text("log", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".gitignore").write_text("secret.dat\n", encoding="utf-8")
    (tmp_path / "sub" / "secret.dat").write_text("sec", encoding="utf-8")
    (tmp_path / "sub" / "keep.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "cache.tmp").write_text("tmp", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    completer = SlashCommandCompleter(CliState("openai", "model"))
    ev = CompleteEvent()

    assert list(completer.get_completions(Document("@app"), ev)) == []
    assert list(completer.get_completions(Document("@secret"), ev)) == []
    assert list(completer.get_completions(Document("@cache"), ev)) == []
    assert list(completer.get_completions(Document("@.env"), ev)) == []
    assert list(completer.get_completions(Document("@HEAD"), ev)) == []
    assert [c.text for c in completer.get_completions(Document("@keep"), ev)] == ["sub/keep.txt"]

    # 顯式路徑逃生門：輸入 @logs/、@logs/ap 或 @sub/ 可穿透 .gitignore
    assert [c.text for c in completer.get_completions(Document("@logs/"), ev)] == ["logs/app.log"]
    assert [c.text for c in completer.get_completions(Document("@logs/ap"), ev)] == ["logs/app.log"]
    assert "sub/secret.dat" in [c.text for c in completer.get_completions(Document("@sub/"), ev)]


def test_at_includes_extra_workspace_dirs_and_invalidates_on_change(tmp_path: Path, monkeypatch) -> None:
    """@ 一併納入 /add-dir 額外工作區（正斜線絕對路徑），並在移除後即時失效。"""
    cwd_dir = tmp_path / "cwd_proj"
    ext_dir = tmp_path / "ext_proj"
    cwd_dir.mkdir()
    (ext_dir / "deep").mkdir(parents=True)
    ext_file = ext_dir / "deep" / "ext_only.py"
    ext_file.write_text("# ext", encoding="utf-8")
    monkeypatch.chdir(cwd_dir)

    agent = SimpleNamespace(workspace_dirs=[str(ext_dir)])
    completer = SlashCommandCompleter(CliState("openai", "model"), agent=agent)
    ev = CompleteEvent()

    items = list(completer.get_completions(Document("@ext_only"), ev))
    assert len(items) == 1
    assert "\\" not in items[0].text
    assert items[0].text == ext_file.resolve().as_posix()
    assert Path(references("@" + items[0].text)[0]).resolve() == ext_file.resolve()

    # 模擬 /rm-dir 移除額外工作區後，cache_key 改變應立即排除該檔案
    agent.workspace_dirs = []
    assert list(completer.get_completions(Document("@ext_only"), ev)) == []


def test_at_deep_spaces_quoting_and_command_scope(tmp_path: Path, monkeypatch) -> None:
    """含空白深層路徑自動加雙引號，且 /file、/mcp sqlite 與 /add-dir 符合方案 A 範圍。"""
    (tmp_path / "my folder" / "sub dir").mkdir(parents=True)
    note = tmp_path / "my folder" / "sub dir" / "my note.txt"
    note.write_text("note", encoding="utf-8")
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "q.txt").write_text("q", encoding="utf-8")
    (tmp_path / "data" / "nested").mkdir(parents=True)
    (tmp_path / "data" / "nested" / "app.db").write_text("db", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    completer = SlashCommandCompleter(CliState("openai", "model"))
    ev = CompleteEvent()

    note_items = list(completer.get_completions(Document("@note"), ev))
    assert [c.text for c in note_items] == ['"my folder/sub dir/my note.txt"']
    assert Path(references("@" + note_items[0].text)[0]).resolve() == note.resolve()

    dir_items = list(completer.get_completions(Document("@sub"), ev))
    assert dir_items[0].text == '"my folder/sub dir/'

    # 方案 A：/file 與 /mcp sqlite 啟用深層模糊；/add-dir 維持單層 dirs_only
    assert [c.text for c in completer.get_completions(Document("/file q"), ev)] == ["a/b/q.txt"]
    assert [c.text for c in completer.get_completions(Document("/mcp sqlite app"), ev)] == ["data/nested/app.db"]
    assert list(completer.get_completions(Document("/add-dir q"), ev)) == []
    assert [c.text for c in completer.get_completions(Document("/add-dir a"), ev)] == ["a/"]


def test_path_completer_orthogonal_dirs_only_and_global_user_dir_policy(tmp_path: Path, monkeypatch) -> None:
    """驗證 dirs_only 與 fuzzy 正交，且 ~/.pocket-agent 僅放行白名單子目錄。"""
    proj = tmp_path / "proj"
    global_dir = tmp_path / ".pocket-agent"
    (proj / "a" / "target_dir").mkdir(parents=True)
    (proj / "a" / "target_dir" / "nested_file.txt").write_text("n", encoding="utf-8")
    (global_dir / "skills" / "demo").mkdir(parents=True)
    skill_md = global_dir / "skills" / "demo" / "SKILL.md"
    skill_md.write_text("# skill", encoding="utf-8")
    (global_dir / "sessions").mkdir(parents=True)
    (global_dir / "sessions" / "s1.json").write_text("{}", encoding="utf-8")
    (global_dir / "config.json").write_text("{}", encoding="utf-8")

    monkeypatch.chdir(proj)
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: global_dir)

    agent = SimpleNamespace(workspace_dirs=[str(global_dir)])
    completer = SlashCommandCompleter(CliState("openai", "model"), agent=agent)
    ev = CompleteEvent()

    # dirs_only=True, fuzzy=True：可模糊匹配深層目錄，但排除檔案
    assert [c.text for c in completer.paths("target_dir", dirs_only=True, fuzzy=True)] == ["a/target_dir/"]
    assert list(completer.paths("nested_file", dirs_only=True, fuzzy=True)) == []

    # 全域目錄僅放行 skills/ 等安全子目錄，阻擋 config.json 與 sessions/
    skill_items = list(completer.get_completions(Document("@SKILL.md"), ev))
    assert [c.text for c in skill_items] == [skill_md.resolve().as_posix()]
    assert list(completer.get_completions(Document("@config"), ev)) == []
    assert list(completer.get_completions(Document("@s1"), ev)) == []
