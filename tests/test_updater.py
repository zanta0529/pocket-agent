import asyncio
import hashlib
import io
import json
import os
import zipfile
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from click.testing import CliRunner
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from rich.console import Console

from pocket_agent.frontend.cli.commands.core import CommandContext
from pocket_agent.frontend.cli.commands.misc import UpdateCommand
from pocket_agent.frontend.cli.input import SlashCommandCompleter
from pocket_agent.frontend.cli.render import CliRenderer
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.main import main as cli_main
from pocket_agent.system import updater
from pocket_agent.system.updater import UpdateManager, is_same_commit

_OLD_SHA = "1" * 40
_NEW_SHA = "a1b2c3d" + ("2" * 33)


def _make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, content in files.items():
            zf.writestr(arcname, content)
    return buf.getvalue()


def _setup_fake_portable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commit: str = _OLD_SHA,
    deps_content: bytes = b"httpx==0.28.1\n",
) -> Path:
    root = tmp_path / "PocketAgent"
    app_dir = root / "app"
    py_dir = root / "python"
    app_dir.mkdir(parents=True)
    py_dir.mkdir(parents=True)
    (app_dir / "PORTABLE").write_text("portable-marker", encoding="utf-8")
    (app_dir / "requirements.txt").write_bytes(deps_content)
    deps_sha = hashlib.sha256(deps_content).hexdigest()

    build_info = {
        "version": "0.1.0",
        "commit": commit,
        "repo": "example/pocket-agent",
        "branch": "main",
        "python_version": "3.14",
        "deps_sha256": deps_sha,
    }
    info_file = app_dir / "BUILD_INFO.json"
    info_file.write_text(json.dumps(build_info), encoding="utf-8")

    monkeypatch.setattr(updater, "sys", SimpleNamespace(platform="win32", version_info=(3, 14, 0)))
    monkeypatch.setattr(updater, "is_portable", lambda: True)
    monkeypatch.setattr(updater, "portable_root", lambda: root)
    monkeypatch.setattr(updater, "bundle_dir", lambda: app_dir)
    monkeypatch.setattr(updater, "build_info_path", lambda: info_file)
    monkeypatch.setattr(updater.config, "get", lambda key, default=None: default)
    return root


@pytest.mark.parametrize(
    ("local_sha", "remote_sha", "expected"),
    [
        (_OLD_SHA, _OLD_SHA, True),
        (_NEW_SHA.upper(), _NEW_SHA.lower(), True),
        ("a1b2c3d", _NEW_SHA, True),
        (_OLD_SHA, _NEW_SHA, False),
        ("", _NEW_SHA, False),
        ("123", _NEW_SHA, False),
    ],
)
def test_is_same_commit(local_sha: str, remote_sha: str, expected: bool) -> None:
    assert is_same_commit(local_sha, remote_sha) is expected


def test_dev_mode_disables_all_update_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pocket_agent.system.paths.is_portable", lambda: False)
    monkeypatch.setattr(updater, "is_portable", lambda: False)

    mgr = UpdateManager()
    assert mgr.is_supported() is False
    assert asyncio.run(mgr.download_and_stage()) is None

    # 1. 補全選單在開發模式下不列出 /update
    state = CliState("openai", "gpt-6-astra")
    completer = SlashCommandCompleter(state)
    completions = list(completer.get_completions(Document("/up"), CompleteEvent()))
    assert all(c.text != "update" for c in completions)

    # 2. /update 指令在開發模式下僅提示且不退出
    out = StringIO()
    renderer = CliRenderer(Console(file=out, force_terminal=False))
    ctx = CommandContext(agent=SimpleNamespace(), state=state, reader=Mock(), renderer=renderer, tools=[])
    res = asyncio.run(UpdateCommand().execute(ctx, ""))
    assert res.action == "handled"
    assert state.pending_update_restart is False
    assert "git pull" in out.getvalue()

    # 3. CLI `pocket-agent update` 在開發模式下安全提示並返回 0
    runner = CliRunner()
    cli_res = runner.invoke(cli_main, ["update"])
    assert cli_res.exit_code == 0
    assert "git pull" in cli_res.output


def _mock_updater_http(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        updater.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(handler)),
    )


def test_up_to_date_commit_skips_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_fake_portable(tmp_path, monkeypatch, commit=_NEW_SHA)
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": _NEW_SHA, "commit": {"message": "same commit"}})
        raise AssertionError(f"Unexpected download URL: {url}")

    _mock_updater_http(monkeypatch, handler)
    mgr = UpdateManager()
    assert asyncio.run(mgr.download_and_stage()) is None
    assert len(requested_urls) == 1


@pytest.mark.parametrize(
    ("new_deps", "expected_install_deps"),
    [
        (b"httpx==0.28.1\n", False),
        (b"httpx==0.28.1\nrich==14.0.0\n", True),
    ],
)
def test_commit_update_stages_app_items_and_checks_deps_diff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_deps: bytes,
    expected_install_deps: bool,
) -> None:
    _setup_fake_portable(tmp_path, monkeypatch, commit=_OLD_SHA, deps_content=b"httpx==0.28.1\n")

    prefix = f"pocket-agent-{_NEW_SHA}"
    repo_zip = _make_zip_bytes(
        {
            f"{prefix}/src/pocket_agent/__init__.py": b"__version__ = '0.2.0'\n",
            f"{prefix}/mcp_servers/demo.py": b"# mcp\n",
            f"{prefix}/requirements.txt": new_deps,
            f"{prefix}/pyproject.toml": b'[project]\nname = "pocket-agent"\nversion = "0.2.0"\n',
            f"{prefix}/tests/test_dummy.py": b"# dev-only test\n",
            f"{prefix}/.github/workflows/ci.yml": b"name: CI\n",
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": _NEW_SHA, "commit": {"message": "feat: auto update\ndetails"}})
        if url == f"https://codeload.github.com/example/pocket-agent/zip/{_NEW_SHA}":
            return httpx.Response(200, content=repo_zip)
        raise AssertionError(f"Unexpected URL: {url}")

    _mock_updater_http(monkeypatch, handler)

    mgr = UpdateManager()
    staged = asyncio.run(mgr.download_and_stage())
    assert staged is not None
    assert staged.commit == _NEW_SHA
    assert staged.short_sha == "a1b2c3d"
    assert staged.message == "feat: auto update"
    assert staged.install_deps is expected_install_deps

    staged_app = staged.payload_dir / "app"
    assert (staged_app / "PORTABLE").read_text(encoding="utf-8") == "portable-marker"
    assert (staged_app / "src" / "pocket_agent" / "__init__.py").is_file()
    assert not (staged_app / "tests").exists()
    assert not (staged_app / ".github").exists()

    saved_info = json.loads((staged_app / "BUILD_INFO.json").read_text(encoding="utf-8"))
    assert saved_info["commit"] == _NEW_SHA
    assert saved_info["version"] == "0.2.0"
    assert (staged.payload_dir / "pocket.bat").read_bytes().isascii()


def test_assemble_payload_copy_failure_aborts_without_version_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """驗證檔案複製拋出 PermissionError 時，_assemble_payload_sync 中止更新且不寫入 VERSION_FILE。"""
    _setup_fake_portable(tmp_path, monkeypatch, commit=_OLD_SHA)
    prefix = f"pocket-agent-{_NEW_SHA}"
    zip_path = tmp_path / "update.zip"
    zip_path.write_bytes(
        _make_zip_bytes(
            {
                f"{prefix}/src/pocket_agent/good.py": b"ok = True\n",
                f"{prefix}/src/pocket_agent/locked.py": b"locked = True\n",
            }
        )
    )

    real_copy2 = updater.shutil.copy2

    def fake_copy2(src, dst):
        if Path(src).name == "locked.py":
            raise PermissionError("Access is denied (File in use)")
        return real_copy2(src, dst)

    monkeypatch.setattr(updater.shutil, "copy2", fake_copy2)

    staging_dir = tmp_path / "staging"
    remote = updater.CommitUpdateInfo(
        sha=_NEW_SHA,
        short_sha="a1b2c3d",
        message="feat: test",
        zip_url=f"https://codeload.github.com/example/pocket-agent/zip/{_NEW_SHA}",
    )
    with pytest.raises(RuntimeError, match="檔案更新未完整套用，為避免版本混合損壞已中止更新"):
        UpdateManager()._assemble_payload_sync(
            zip_path,
            staging_dir,
            updater.get_current_build_info(),
            remote,
            "example/pocket-agent",
            "main",
        )

    assert not (staging_dir / "payload" / "app" / updater.VERSION_FILE).exists()


def test_zip_slip_traversal_rejected(tmp_path: Path) -> None:
    evil_bytes = _make_zip_bytes({"../../evil.py": b"print('pwned')"})
    zip_file = tmp_path / "evil.zip"
    zip_file.write_bytes(evil_bytes)
    with pytest.raises(ValueError, match="不安全的壓縮檔路徑"):
        updater._safe_extract_zip(zip_file, tmp_path / "extract")


def test_manual_update_command_and_apply_script_unicode_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unicode_dir = tmp_path / "繁體中文目錄 測試"
    root = _setup_fake_portable(unicode_dir, monkeypatch, commit=_OLD_SHA)

    payload = root / ".update_staging" / "payload"
    (payload / "app").mkdir(parents=True)
    ready_file = root / ".update_staging" / "READY.json"
    ready_file.write_text(
        json.dumps(
            {
                "commit": _NEW_SHA,
                "short_sha": "a1b2c3d",
                "message": "feat: update",
                "install_deps": True,
                "payload_dir": str(payload),
            }
        ),
        encoding="utf-8",
    )

    # 1. 驗證 /update 無須互動確認即可設定 pending_update_restart 並請求退出重啟
    monkeypatch.setattr(
        updater.update_manager,
        "download_and_stage",
        lambda on_status=None: asyncio.sleep(0, result=updater.update_manager.get_staged_update()),
    )
    monkeypatch.setattr(updater.update_manager, "is_supported", lambda: True)

    state = CliState("openai", "gpt-6-astra")
    out = StringIO()
    renderer = CliRenderer(Console(file=out, force_terminal=False))
    ctx = CommandContext(agent=SimpleNamespace(), state=state, reader=Mock(), renderer=renderer, tools=[])
    res = asyncio.run(UpdateCommand().execute(ctx, ""))
    assert res.action == "quit"
    assert state.pending_update_restart is True
    assert state.staged_update_version == "a1b2c3d"

    # 2. 驗證 apply_staged_update 以純 ASCII 批次檔搭配環境變數傳遞中文路徑與套件更新旗標
    popen_calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(updater, "tempfile", SimpleNamespace(gettempdir=lambda: str(tmp_path)))

    def fake_popen(cmd: list[str], env: dict[str, str], **kwargs: object) -> Mock:
        popen_calls.append((cmd, env))
        return Mock()

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)

    project_cwd = unicode_dir / "我的工作區"
    project_cwd.mkdir(parents=True)
    ok = UpdateManager().apply_staged_update(restart=True, cwd=project_cwd)
    assert ok is True
    assert len(popen_calls) == 1
    cmd, passed_env = popen_calls[0]
    bat_file = Path(cmd[2])
    assert bat_file.read_bytes().isascii()
    assert passed_env["PA_ROOT"] == str(root.resolve())
    assert passed_env["PA_CWD"] == str(project_cwd.resolve())
    assert passed_env["PA_INSTALL_DEPS"] == "1"
    assert passed_env["PA_VERSION"] == "a1b2c3d"
    assert passed_env["PA_RESTART"] == "1"


def test_in_place_update_handoff_stays_in_current_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unicode_dir = tmp_path / "繁體中文目錄 原視窗測試"
    root = _setup_fake_portable(unicode_dir, monkeypatch, commit=_OLD_SHA)
    monkeypatch.setattr(updater, "tempfile", SimpleNamespace(gettempdir=lambda: str(tmp_path)))

    payload = root / ".update_staging" / "payload"
    (payload / "app").mkdir(parents=True)
    ready_file = root / ".update_staging" / "READY.json"
    ready_file.write_text(
        json.dumps(
            {
                "commit": _NEW_SHA,
                "short_sha": "a1b2c3d",
                "message": "feat: in-place update",
                "install_deps": True,
                "payload_dir": str(payload),
            }
        ),
        encoding="utf-8",
    )

    popen_calls: list[object] = []
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *a, **kw: popen_calls.append((a, kw)))

    handoff_bat = tmp_path / "pocket_agent_handoff_test.bat"
    project_cwd = unicode_dir / "工作目錄"
    project_cwd.mkdir(parents=True)
    monkeypatch.chdir(project_cwd)

    # 1. 互動式 /update：擷取並清除環境變數後，寫入純 ASCII 原視窗交接腳本且不開啟新視窗
    monkeypatch.setenv(updater.IN_PLACE_LAUNCHER_ENV, "1")
    monkeypatch.setenv(updater.IN_PLACE_HANDOFF_ENV, str(handoff_bat))

    mgr = UpdateManager()
    mgr.consume_launcher_env()
    assert updater.IN_PLACE_LAUNCHER_ENV not in os.environ
    assert updater.IN_PLACE_HANDOFF_ENV not in os.environ

    applied, exit_code = mgr.apply_staged_update_for_cli(restart=True, cwd=project_cwd, foreground=True)
    assert applied is True
    assert exit_code == updater.EXIT_CODE_UPDATE_RESTART
    assert popen_calls == []
    raw_bytes = handoff_bat.read_bytes()
    assert raw_bytes.isascii()
    assert b"\r\n" in raw_bytes
    script_text = raw_bytes.decode("ascii")
    assert 'set "PA_SHOW_PROGRESS=1"' in script_text
    assert 'set "PA_SPAWN_RESUME=0"' in script_text
    assert 'set "PA_PAUSE_ON_ABORT=0"' in script_text
    assert 'set "PA_ANNOUNCE_COMPLETE=0"' in script_text

    # 2. 單次子命令 `pocket.bat update`：同樣於原視窗同步交接並回傳專用退出碼 76
    handoff_bat.unlink()
    monkeypatch.setattr(
        updater.update_manager,
        "download_and_stage",
        lambda on_status=None: asyncio.sleep(0, result=updater.update_manager.get_staged_update()),
    )
    monkeypatch.setenv(updater.IN_PLACE_LAUNCHER_ENV, "1")
    monkeypatch.setenv(updater.IN_PLACE_HANDOFF_ENV, str(handoff_bat))

    runner = CliRunner()
    cli_res = runner.invoke(cli_main, ["update"])
    assert cli_res.exit_code == updater.EXIT_CODE_UPDATE_APPLY_ONLY
    assert popen_calls == []
    assert 'set "PA_ANNOUNCE_COMPLETE=1"' in handoff_bat.read_text(encoding="ascii")

    # 3. 若後續呼叫未帶入啟動器變數，單例狀態會自動重設並回退背景 Popen
    cli_res_fallback = runner.invoke(cli_main, ["update"])
    assert cli_res_fallback.exit_code == 0
    assert len(popen_calls) == 1


def test_update_backfills_short_cli_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert updater._APPLY_BAT_BODY.isascii()
    assert ":ENSURE_SHORT_ALIAS" in updater._APPLY_BAT_BODY
    assert 'if not "%PA_UPGRADE_LAUNCHER%"=="1" goto ENSURE_SHORT_ALIAS' in updater._APPLY_BAT_BODY

    root = _setup_fake_portable(tmp_path, monkeypatch, commit=_OLD_SHA)
    mgr = UpdateManager()

    # 1. 手動解壓可攜版無 bin/pocket-agent.cmd 時，不應建立 bin/ 或 pocket.cmd
    assert mgr.ensure_short_cli_alias() is False
    assert not (root / "bin").exists()

    # 2. 舊版一行安裝存在 bin/pocket-agent.cmd 時，啟動流程應自動補齊 bin/pocket.cmd
    bin_dir = root / "bin"
    bin_dir.mkdir()
    full_cmd = bin_dir / "pocket-agent.cmd"
    short_cmd = bin_dir / "pocket.cmd"
    launcher_body = b'@echo off\r\ncall "%~dp0..\\pocket.bat" %*\r\n'
    full_cmd.write_bytes(launcher_body)

    mgr.consume_launcher_env()
    assert short_cmd.is_file()
    assert short_cmd.read_bytes() == launcher_body

    # 3. 若 bin/pocket.cmd 已存在，不應覆寫既有內容
    short_cmd.write_bytes(b"@echo off\r\nrem custom\r\n")
    assert mgr.ensure_short_cli_alias() is False
    assert b"rem custom" in short_cmd.read_bytes()


def test_updater_rollback_clears_staged_and_404_never_reports_latest_or_reuses_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """遠端回退 A -> B -> A 須清除舊預備包；HTTP 404 不得誤報最新或重用舊預備包；repo/branch 不符須重下。"""
    root = _setup_fake_portable(tmp_path, monkeypatch, commit=_OLD_SHA)
    prefix = f"pocket-agent-{_NEW_SHA}"
    repo_zip = _make_zip_bytes(
        {
            f"{prefix}/src/pocket_agent/__init__.py": b"__version__ = '0.2.0'\n",
            f"{prefix}/requirements.txt": b"httpx==0.28.1\n",
            f"{prefix}/pyproject.toml": b'[project]\nname = "pocket-agent"\nversion = "0.2.0"\n',
        }
    )

    remote_state = {"status": 200, "sha": _NEW_SHA}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/commits/" in url:
            if remote_state["status"] == 404:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"sha": remote_state["sha"], "commit": {"message": "msg"}})
        if url.startswith("https://codeload.github.com/"):
            return httpx.Response(200, content=repo_zip)
        raise AssertionError(f"Unexpected URL: {url}")

    _mock_updater_http(monkeypatch, handler)
    mgr = UpdateManager()

    # 1. A -> B：先預備 B
    staged_b = asyncio.run(mgr.download_and_stage())
    assert staged_b is not None
    assert staged_b.commit == _NEW_SHA
    assert staged_b.repo == "example/pocket-agent"
    assert staged_b.branch == "main"

    # 2. HTTP 404（有預備檔 B 時）：須失敗且絕不重用 B
    remote_state["status"] = 404
    with pytest.raises(updater.UpdateLookupError):
        asyncio.run(mgr.download_and_stage())

    # 3. HTTP 404（無預備檔時）：CLI 與 /update 皆不可誤報最新
    mgr.clear_staged_update()
    monkeypatch.setattr(updater, "update_manager", mgr)
    runner = CliRunner()
    cli_res = runner.invoke(cli_main, ["update"])
    assert cli_res.exit_code == 1
    assert "目前已是最新版本" not in cli_res.output

    state = CliState("openai", "gpt-6-astra")
    out = StringIO()
    renderer = CliRenderer(Console(file=out, force_terminal=False))
    ctx = CommandContext(agent=SimpleNamespace(), state=state, reader=Mock(), renderer=renderer, tools=[])
    cmd_res = asyncio.run(UpdateCommand().execute(ctx, ""))
    assert cmd_res.action == "handled"
    assert state.pending_update_restart is False
    assert "失敗" in out.getvalue()

    # 4. A -> B -> A：預備 B 後遠端回退為 A，須清除 .update_staging 並回傳 None
    remote_state["status"] = 200
    remote_state["sha"] = _NEW_SHA
    assert asyncio.run(mgr.download_and_stage()) is not None
    assert mgr.get_staged_update() is not None

    remote_state["sha"] = _OLD_SHA
    assert asyncio.run(mgr.download_and_stage()) is None
    assert mgr.get_staged_update() is None
    assert not (root / ".update_staging").exists()

    # 5. repo 或 branch 不吻合時，不可重用舊預備包
    remote_state["sha"] = _NEW_SHA
    assert asyncio.run(mgr.download_and_stage()) is not None
    monkeypatch.setattr(
        updater.config,
        "get",
        lambda key, default=None: "other-branch" if key == "system.update_branch" else default,
    )
    restaged = asyncio.run(mgr.download_and_stage())
    assert restaged is not None
    assert restaged.branch == "other-branch"


def test_apply_script_stages_deps_and_rolls_back_pair_on_failure(tmp_path: Path) -> None:
    """依賴更新須於隔離暫存環境安裝並驗證可啟動後才成對切換；失敗時原程式與環境須保持一致。"""
    import subprocess
    import sys

    assert updater._APPLY_BAT_BODY.isascii()
    assert ":PREP_DEPS_FAILED" in updater._APPLY_BAT_BODY
    assert ":ROLLBACK_PAIR" in updater._APPLY_BAT_BODY

    if sys.platform != "win32":
        return

    def _prepare_case(case_name: str, *, pip_exit: int, import_exit: int) -> tuple[Path, Path]:
        root = tmp_path / case_name
        app_dir = root / "app"
        py_dir = root / "python"
        sp_dir = py_dir / "Lib" / "site-packages"
        payload_app = root / ".update_staging" / "payload" / "app"
        (app_dir / "src" / "pocket_agent").mkdir(parents=True)
        sp_dir.mkdir(parents=True)
        (payload_app / "src" / "pocket_agent").mkdir(parents=True)

        (app_dir / "src" / "pocket_agent" / "__init__.py").write_text("VER = 'old'\n", encoding="utf-8")
        (app_dir / "requirements.txt").write_text("dep==1.0\n", encoding="utf-8")
        (sp_dir / "pkg.txt").write_text("old-dep", encoding="utf-8")

        (payload_app / "src" / "pocket_agent" / "__init__.py").write_text("VER = 'new'\n", encoding="utf-8")
        (payload_app / "requirements.txt").write_text("dep==2.0\n", encoding="utf-8")

        pkg_text = "new-dep" if pip_exit == 0 else "partial-dep"
        stub_cmd = (
            "@echo off\r\n"
            'if "%~1"=="-m" if "%~2"=="pip" (\r\n'
            f'  echo {pkg_text}> "%~dp0Lib\\site-packages\\pkg.txt"\r\n'
            f"  exit /b {pip_exit}\r\n"
            ")\r\n"
            'if "%~1"=="-c" (\r\n'
            f"  exit /b {import_exit}\r\n"
            ")\r\n"
            "exit /b 0\r\n"
        )
        (py_dir / "python.cmd").write_text(stub_cmd, encoding="ascii")

        bat_path = tmp_path / f"{case_name}_apply.bat"
        bat_path.write_text(updater._APPLY_BAT, encoding="ascii", newline="\r\n")
        return root, bat_path

    def _run_apply(root: Path, bat_path: Path) -> int:
        env = dict(os.environ)
        env["PA_ROOT"] = str(root.resolve())
        env["PA_PAYLOAD"] = str((root / ".update_staging" / "payload").resolve())
        env["PA_STAGING"] = str((root / ".update_staging").resolve())
        env["PA_CWD"] = str(root.resolve())
        env["PA_PID"] = "999999999"
        env["PA_INSTALL_DEPS"] = "1"
        env["PA_VERSION"] = "newsha1"
        env["PA_RESTART"] = "0"
        env["PA_SHOW_PROGRESS"] = "0"
        env["PA_SPAWN_RESUME"] = "0"
        env["PA_PAUSE_ON_ABORT"] = "0"
        env["PA_UPGRADE_LAUNCHER"] = "0"
        env["PA_PYTHON_BIN"] = "python.cmd"
        res = subprocess.run(["cmd.exe", "/c", str(bat_path)], env=env, capture_output=True, text=True, timeout=30)
        return res.returncode

    # 1. pip 安裝部分依賴後失敗：原 app 與原 python/site-packages 皆未遭破壞
    r1, b1 = _prepare_case("pip_fail", pip_exit=1, import_exit=0)
    assert _run_apply(r1, b1) == 1
    assert "VER = 'old'" in (r1 / "app" / "src" / "pocket_agent" / "__init__.py").read_text(encoding="utf-8")
    assert (r1 / "python" / "Lib" / "site-packages" / "pkg.txt").read_text(encoding="utf-8").strip() == "old-dep"

    # 2. pip 成功但新環境無法啟動：原 app 與原 python 保持一致
    r2, b2 = _prepare_case("import_fail", pip_exit=0, import_exit=1)
    assert _run_apply(r2, b2) == 1
    assert "VER = 'old'" in (r2 / "app" / "src" / "pocket_agent" / "__init__.py").read_text(encoding="utf-8")
    assert (r2 / "python" / "Lib" / "site-packages" / "pkg.txt").read_text(encoding="utf-8").strip() == "old-dep"

    # 3. 依賴與啟動皆成功：app 與 python 成對切換並清理暫存
    r3, b3 = _prepare_case("pair_ok", pip_exit=0, import_exit=0)
    assert _run_apply(r3, b3) == 0
    assert "VER = 'new'" in (r3 / "app" / "src" / "pocket_agent" / "__init__.py").read_text(encoding="utf-8")
    assert (r3 / "python" / "Lib" / "site-packages" / "pkg.txt").read_text(encoding="utf-8").strip() == "new-dep"
    assert not (r3 / "app.bak").exists()
    assert not (r3 / "python.bak").exists()
    assert not (r3 / ".update_staging").exists()


def _setup_fake_posix_portable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    create_venv: bool = True,
    commit: str = _OLD_SHA,
) -> Path:
    root = tmp_path / "pocket-agent"
    app_dir = root / "app"
    app_dir.mkdir(parents=True)
    (app_dir / "PORTABLE").write_text("portable-marker\n", encoding="utf-8")
    (app_dir / "requirements.txt").write_text("httpx==0.28.1\n", encoding="utf-8")
    info_file = app_dir / "BUILD_INFO.json"
    info_file.write_text(
        json.dumps(
            {
                "version": "0.1.0",
                "commit": commit,
                "repo": "example/pocket-agent",
                "branch": "main",
                "python_version": "3.14",
                "deps_sha256": hashlib.sha256(b"httpx==0.28.1\n").hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    if create_venv:
        venv_py = root / "venv" / "bin" / "python"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    monkeypatch.setattr(updater, "sys", SimpleNamespace(platform="linux", version_info=(3, 14, 0)))
    monkeypatch.setattr(updater, "is_portable", lambda: True)
    monkeypatch.setattr(updater, "portable_root", lambda: root)
    monkeypatch.setattr(updater, "bundle_dir", lambda: app_dir)
    monkeypatch.setattr(updater, "build_info_path", lambda: info_file)
    monkeypatch.setattr(updater.config, "get", lambda key, default=None: default)
    return root


def test_posix_is_supported_requires_portable_and_venv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_fake_posix_portable(tmp_path / "no_venv", monkeypatch, create_venv=False)
    assert UpdateManager().is_supported() is False

    _setup_fake_posix_portable(tmp_path / "with_venv", monkeypatch, create_venv=True)
    assert UpdateManager().is_supported() is True
    assert UpdateManager().ensure_short_cli_alias() is False


def test_posix_in_place_handoff_and_background_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shlex

    root = _setup_fake_posix_portable(tmp_path / "posix_home", monkeypatch, create_venv=True)
    monkeypatch.setattr(updater, "tempfile", SimpleNamespace(gettempdir=lambda: str(tmp_path)))

    # 1. _assemble_payload_sync 在 Linux 下不應寫入 pocket.bat
    prefix = f"pocket-agent-{_NEW_SHA}"
    zip_path = tmp_path / "posix_update.zip"
    zip_path.write_bytes(
        _make_zip_bytes(
            {
                f"{prefix}/src/pocket_agent/__init__.py": b"__version__ = '0.2.0'\n",
                f"{prefix}/requirements.txt": b"httpx==0.28.1\n",
                f"{prefix}/pyproject.toml": b'[project]\nname = "pocket-agent"\nversion = "0.2.0"\n',
            }
        )
    )
    staging_dir = root / ".update_staging"
    remote = updater.CommitUpdateInfo(
        sha=_NEW_SHA,
        short_sha="a1b2c3d",
        message="feat: posix",
        zip_url=f"https://codeload.github.com/example/pocket-agent/zip/{_NEW_SHA}",
    )
    payload, _ = UpdateManager()._assemble_payload_sync(
        zip_path,
        staging_dir,
        updater.get_current_build_info(),
        remote,
        "example/pocket-agent",
        "main",
    )
    assert not (payload / "pocket.bat").exists()

    (staging_dir / "READY.json").write_text(
        json.dumps(
            {
                "commit": _NEW_SHA,
                "short_sha": "a1b2c3d",
                "message": "feat: posix",
                "install_deps": True,
                "payload_dir": str(payload),
            }
        ),
        encoding="utf-8",
    )

    popen_calls: list[tuple[list[str], dict[str, str], dict[str, object]]] = []

    def fake_popen(cmd: list[str], env: dict[str, str], **kwargs: object) -> Mock:
        popen_calls.append((cmd, env, kwargs))
        return Mock()

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)

    project_cwd = tmp_path / "my workspace"
    project_cwd.mkdir(parents=True)
    monkeypatch.chdir(project_cwd)

    # 2. 拒絕 .bat 交接檔，回退背景 /bin/sh
    monkeypatch.setenv(updater.IN_PLACE_LAUNCHER_ENV, "1")
    monkeypatch.setenv(updater.IN_PLACE_HANDOFF_ENV, str(tmp_path / "bad.bat"))
    mgr = UpdateManager()
    mgr.consume_launcher_env()
    applied_bg, code_bg = mgr.apply_staged_update_for_cli(restart=True, cwd=project_cwd, foreground=True)
    assert applied_bg is True
    assert code_bg == 0
    assert len(popen_calls) == 1
    assert popen_calls[0][0][0] == "/bin/sh"
    assert popen_calls[0][2].get("start_new_session") is True
    bg_script = Path(popen_calls[0][0][1]).read_bytes()
    assert b"\r" not in bg_script

    # 3. 合法 .sh 交接檔：回傳退出碼 75/76、純 LF 且路徑經 shlex 安全轉義
    popen_calls.clear()
    handoff_sh = tmp_path / "pocket_agent_handoff_test.sh"
    monkeypatch.setenv(updater.IN_PLACE_LAUNCHER_ENV, "1")
    monkeypatch.setenv(updater.IN_PLACE_HANDOFF_ENV, str(handoff_sh))
    mgr.consume_launcher_env()

    applied_75, code_75 = mgr.apply_staged_update_for_cli(restart=True, cwd=project_cwd, foreground=True)
    assert applied_75 is True
    assert code_75 == updater.EXIT_CODE_UPDATE_RESTART
    assert popen_calls == []
    raw_75 = handoff_sh.read_bytes()
    assert b"\r" not in raw_75
    text_75 = raw_75.decode("utf-8")
    assert f"PA_CWD={shlex.quote(str(project_cwd.resolve()))}" in text_75
    assert "PA_ANNOUNCE_COMPLETE=0" in text_75

    applied_76, code_76 = mgr.apply_staged_update_for_cli(restart=False, cwd=project_cwd, foreground=True)
    assert applied_76 is True
    assert code_76 == updater.EXIT_CODE_UPDATE_APPLY_ONLY
    assert "PA_ANNOUNCE_COMPLETE=1" in handoff_sh.read_text(encoding="utf-8")


def test_posix_apply_script_static_contract_and_rollback(tmp_path: Path) -> None:
    import subprocess
    import sys

    assert "\r" not in updater._APPLY_SH_BODY
    assert "[[" not in updater._APPLY_SH_BODY
    assert "cp -RP" in updater._APPLY_SH_BODY
    assert "uv pip install" in updater._APPLY_SH_BODY
    assert "import pocket_agent" in updater._APPLY_SH_BODY
    assert "rollback_pair" in updater._APPLY_SH_BODY

    if sys.platform == "win32":
        return

    def _prepare_posix_case(case_name: str, *, pip_exit: int, import_exit: int) -> tuple[Path, Path]:
        root = tmp_path / case_name
        app_dir = root / "app"
        venv_bin = root / "venv" / "bin"
        sp_dir = root / "venv" / "site-packages"
        payload_app = root / ".update_staging" / "payload" / "app"
        (app_dir / "src" / "pocket_agent").mkdir(parents=True)
        venv_bin.mkdir(parents=True)
        sp_dir.mkdir(parents=True)
        (payload_app / "src" / "pocket_agent").mkdir(parents=True)

        (app_dir / "src" / "pocket_agent" / "__init__.py").write_text("VER = 'old'\n", encoding="utf-8")
        (app_dir / "requirements.txt").write_text("dep==1.0\n", encoding="utf-8")
        (sp_dir / "pkg.txt").write_text("old-dep", encoding="utf-8")

        (payload_app / "src" / "pocket_agent" / "__init__.py").write_text("VER = 'new'\n", encoding="utf-8")
        (payload_app / "requirements.txt").write_text("dep==2.0\n", encoding="utf-8")

        pkg_text = "new-dep" if pip_exit == 0 else "partial-dep"
        stub_py = venv_bin / "python"
        stub_py.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then\n'
            f'  printf "%s" "{pkg_text}" > "$(dirname "$0")/../site-packages/pkg.txt"\n'
            f"  exit {pip_exit}\n"
            "fi\n"
            'if [ "$1" = "-c" ]; then\n'
            f"  exit {import_exit}\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        stub_py.chmod(0o755)
        sh_path = tmp_path / f"{case_name}_apply.sh"
        sh_path.write_text(updater._APPLY_SH, encoding="utf-8", newline="\n")
        return root, sh_path

    def _run_posix_apply(root: Path, sh_path: Path) -> int:
        env = dict(os.environ)
        env["PA_ROOT"] = str(root.resolve())
        env["PA_PAYLOAD"] = str((root / ".update_staging" / "payload").resolve())
        env["PA_STAGING"] = str((root / ".update_staging").resolve())
        env["PA_CWD"] = str(root.resolve())
        env["PA_PID"] = "999999999"
        env["PA_INSTALL_DEPS"] = "1"
        env["PA_USE_UV"] = "0"
        env["PA_VERSION"] = "newsha1"
        env["PA_SHOW_PROGRESS"] = "0"
        env["PA_ANNOUNCE_COMPLETE"] = "0"
        res = subprocess.run(["/bin/sh", str(sh_path)], env=env, capture_output=True, text=True, timeout=30)
        return res.returncode

    r1, s1 = _prepare_posix_case("posix_pip_fail", pip_exit=1, import_exit=0)
    assert _run_posix_apply(r1, s1) == 1
    assert "VER = 'old'" in (r1 / "app" / "src" / "pocket_agent" / "__init__.py").read_text(encoding="utf-8")
    assert (r1 / "venv" / "site-packages" / "pkg.txt").read_text(encoding="utf-8") == "old-dep"

    r2, s2 = _prepare_posix_case("posix_import_fail", pip_exit=0, import_exit=1)
    assert _run_posix_apply(r2, s2) == 1
    assert "VER = 'old'" in (r2 / "app" / "src" / "pocket_agent" / "__init__.py").read_text(encoding="utf-8")
    assert (r2 / "venv" / "site-packages" / "pkg.txt").read_text(encoding="utf-8") == "old-dep"

    r3, s3 = _prepare_posix_case("posix_pair_ok", pip_exit=0, import_exit=0)
    assert _run_posix_apply(r3, s3) == 0
    assert "VER = 'new'" in (r3 / "app" / "src" / "pocket_agent" / "__init__.py").read_text(encoding="utf-8")
    assert (r3 / "venv" / "site-packages" / "pkg.txt").read_text(encoding="utf-8") == "new-dep"
    assert not (r3 / "app.bak").exists()
    assert not (r3 / ".update_staging").exists()
