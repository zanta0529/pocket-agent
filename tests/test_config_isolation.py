"""驗證 pytest 收集階段與執行階段皆完全隔離真實家目錄的 ~/.pocket-agent 設定。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from pocket_agent.system import config as config_mod

REPO_ROOT = Path(__file__).resolve().parent.parent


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
