import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from pocket_agent.system import config as config_mod
from pocket_agent.system import paths as paths_mod
from pocket_agent.system.paths import (
    DEFAULT_SCRATCH_SESSION_ID,
    delete_session_scratch,
    get_active_session_id,
    get_session_scratch_size,
    log_dir,
    scratch_dir,
    scratch_root,
    session_scope,
    validate_session_id,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_centralized_log_and_session_scratch_dirs(tmp_path):
    with patch("pocket_agent.system.paths.user_dir", return_value=tmp_path):
        l_dir_a = log_dir(Path("/fake/repo_a"))
        l_dir_b = log_dir(Path("/fake/repo_b"))
        assert l_dir_a == tmp_path / "logs"
        assert l_dir_b == tmp_path / "logs"
        assert l_dir_a.is_dir()

        # scratch_dir 採延遲建立：未傳 create=True 時不主動建資料夾
        s_default = scratch_dir()
        assert s_default == scratch_root() / DEFAULT_SCRATCH_SESSION_ID
        assert not s_default.exists()

        s_created = scratch_dir("20261125-090000-abc123", create=True)
        assert s_created == tmp_path / "scratch" / "20261125-090000-abc123"
        assert s_created.is_dir()


def test_session_scope_and_invalid_session_id(tmp_path):
    with patch("pocket_agent.system.paths.user_dir", return_value=tmp_path):
        assert get_active_session_id() is None
        with session_scope("sess-a"):
            assert get_active_session_id() == "sess-a"
            assert scratch_dir() == tmp_path / "scratch" / "sess-a"
            with session_scope("sess-b"):
                assert get_active_session_id() == "sess-b"
                assert scratch_dir() == tmp_path / "scratch" / "sess-b"
            assert scratch_dir() == tmp_path / "scratch" / "sess-a"
        assert get_active_session_id() is None
        assert scratch_dir() == tmp_path / "scratch" / DEFAULT_SCRATCH_SESSION_ID

    for bad_id in ("", "   ", "../escape", "a/b", "a\\b", "bad id"):
        with pytest.raises(ValueError, match="無效的 Session ID 格式"):
            validate_session_id(bad_id)


def test_delete_session_scratch_and_protects_default(tmp_path):
    with patch("pocket_agent.system.paths.user_dir", return_value=tmp_path):
        default_dir = scratch_dir(DEFAULT_SCRATCH_SESSION_ID, create=True)
        (default_dir / "keep.txt").write_text("keep", encoding="utf-8")
        assert delete_session_scratch(DEFAULT_SCRATCH_SESSION_ID) == 0
        assert default_dir.exists()

        sess_dir = scratch_dir("sess-del-1", create=True)
        (sess_dir / "notes.md").write_text("hello", encoding="utf-8")
        assert get_session_scratch_size("sess-del-1") == 5

        freed = delete_session_scratch("sess-del-1")
        assert freed == 5
        assert not sess_dir.exists()
        assert delete_session_scratch("sess-del-1") == 0


def test_pytest_collect_only_does_not_touch_home_config(tmp_path: Path) -> None:
    """僅執行測試收集時（含頂層讀取 config 的 auth.py），不得建立或寫入真實家目錄設定。"""
    fake_home = tmp_path / "clean_home"
    fake_home.mkdir()

    env = os.environ.copy()
    env.pop("POCKET_AGENT_USER_DIR", None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    if fake_home.drive:
        env["HOMEDRIVE"] = fake_home.drive
        env["HOMEPATH"] = str(fake_home)[len(fake_home.drive) :]

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/test_auth.py"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert not (fake_home / ".pocket-agent").exists()


def test_config_singleton_isolated_per_test_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """單一測試寫入全域 config 單例時，僅寫入該測試暫存目錄而不觸及真實家目錄。"""
    monkeypatch.delenv("POCKET_AGENT_LOG_LEVEL", raising=False)
    real_pocket_dir = Path.home() / ".pocket-agent"
    cfg_path = config_mod.config.json_provider.path
    enc_path = config_mod.config.encrypted_provider.path

    assert not cfg_path.is_relative_to(real_pocket_dir)
    assert not enc_path.is_relative_to(real_pocket_dir)

    config_mod.config.set("system.log_level", "DEBUG")
    assert config_mod.config.get("system.log_level") == "DEBUG"
    assert cfg_path.is_file()


def test_config_singleton_state_does_not_leak_across_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """前一測試對全域 config 單例的寫入不得外洩至後續測試。"""
    monkeypatch.delenv("POCKET_AGENT_LOG_LEVEL", raising=False)
    assert config_mod.config.get("system.log_level") == "WARNING"


def test_installed_package_paths_and_mode_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """驗證開發模式、wheel 安裝模式、可攜版與 PyInstaller 的路徑與優先序判定。"""
    assert paths_mod.is_installed_package() is False
    assert paths_mod.is_packaged() is False
    assert paths_mod.bundle_dir() == REPO_ROOT

    bundled = tmp_path / "_bundled"
    bundled.mkdir()
    user_home = tmp_path / "user"

    monkeypatch.setattr(paths_mod, "_bundled_assets_dir", lambda: bundled)
    monkeypatch.setattr(paths_mod, "is_frozen", lambda: False)
    monkeypatch.setattr(paths_mod, "is_portable", lambda: False)
    monkeypatch.setattr(paths_mod, "user_dir", lambda: user_home)

    assert paths_mod.is_installed_package() is True
    assert paths_mod.is_packaged() is True
    assert paths_mod.bundle_dir() == bundled
    assert paths_mod.mcp_config_path() == user_home / "mcp_config.yaml"
    assert paths_mod.env_path() == user_home / ".env"
    assert paths_mod.mcp_example_path() == bundled / "mcp_config.example.yaml"

    # 可攜版優先於 wheel 安裝判定
    monkeypatch.setattr(paths_mod, "is_portable", lambda: True)
    assert paths_mod.is_installed_package() is False
    assert paths_mod.is_packaged() is True

    # PyInstaller (frozen) 優先於其餘模式
    meipass_dir = tmp_path / "meipass"
    monkeypatch.setattr(paths_mod, "is_portable", lambda: False)
    monkeypatch.setattr(paths_mod, "is_frozen", lambda: True)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    assert paths_mod.is_installed_package() is False
    assert paths_mod.is_packaged() is True
    assert paths_mod.bundle_dir() == meipass_dir


def test_scan_workspace_paths_boundary_and_case_insensitive_global_dirs(tmp_path: Path, monkeypatch) -> None:
    """CR-012: .gitignore 向上探索止於授權工作區邊界，且全域白名單子目錄比對不分大小寫。"""
    from pocket_agent.tools.workspace_paths import _is_global_root_allowed, scan_workspace_paths

    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    # 外層 .gitignore 忽略 target.py，但 inner 為獨立授權工作區根
    (outer / ".gitignore").write_text("target.py\n", encoding="utf-8")
    (inner / "target.py").write_text("ok = True\n", encoding="utf-8")

    monkeypatch.chdir(inner)
    res = scan_workspace_paths(inner.resolve(), [str(inner)])
    assert any(entry.name == "target.py" for entry in res.entries)

    fake_global = tmp_path / ".pocket-agent"
    assert _is_global_root_allowed(fake_global / "Scratch", fake_global) == (True, False)
    assert _is_global_root_allowed(fake_global / "sessions", fake_global) == (False, False)
