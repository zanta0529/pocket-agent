"""一鍵安裝腳本與發布校驗流程靜態回歸測試。"""

import importlib.util
import tomllib
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALLER_DIR = REPO_ROOT / "build_scripts"


def test_windows_installers_are_pure_ascii_and_verify_checksums():
    for name in ("install.ps1", "install.cmd"):
        path = INSTALLER_DIR / name
        assert path.is_file(), f"Missing {name}"
        text = path.read_text(encoding="utf-8")
        assert text.isascii(), f"{name} must stay pure ASCII to avoid Windows OEM codepage corruption"
        assert "PocketAgent-portable.zip" in text
        assert "SHA256SUMS.txt" in text
        assert "POCKET_AGENT_REQUIRE_CHECKSUM" in text
        assert "POCKET_AGENT_HOME" in text
        assert "POCKET_AGENT_VERSION" in text
        assert "PORTABLE" in text

    cmd_text = (INSTALLER_DIR / "install.cmd").read_text(encoding="ascii")
    assert "setx" not in cmd_text.lower()
    assert "--uninstall" in cmd_text
    assert "%PA_HOME%.staging." in cmd_text
    assert "PA_NO_PAUSE=1" in cmd_text
    assert 'endlocal & set "PATH=' in cmd_text
    assert "echo ;%CUR_USER_PATH%;" not in cmd_text
    assert '"%PA_HOME%\\bin\\pocket-agent.cmd" or run' not in cmd_text
    assert "pocket.cmd" in cmd_text
    assert "pocket-agent.cmd" in cmd_text

    ps1_text = (INSTALLER_DIR / "install.ps1").read_text(encoding="ascii")
    assert "[switch]$Uninstall" in ps1_text
    assert "POCKET_AGENT_UNINSTALL" in ps1_text
    assert '$ProgressPreference = "SilentlyContinue"' in ps1_text
    assert "$InstallDir.staging." in ps1_text
    assert "PA_NO_PAUSE=1" in ps1_text
    assert "pocket.cmd" in ps1_text
    assert "pocket-agent.cmd" in ps1_text


def test_portable_launcher_matches_updater_and_respects_no_pause():
    import build_scripts.build_portable as bp
    from pocket_agent.system import updater

    assert updater.PORTABLE_LAUNCHER_BAT.isascii()
    assert bp.POCKET_BAT == updater.PORTABLE_LAUNCHER_BAT
    assert "PA_NO_PAUSE" in bp.POCKET_BAT


def test_posix_installer_is_portable_sh_and_enforces_python314():
    sh_path = INSTALLER_DIR / "install.sh"
    assert sh_path.is_file()
    text = sh_path.read_text(encoding="utf-8")
    assert "\r" not in text
    first_line = text.splitlines()[0]
    assert first_line == "#!/bin/sh"
    assert "set -eu" in text
    assert "[[" not in text
    assert "(3, 14)" in text
    assert "uv venv" in text
    assert "PORTABLE" in text
    assert "commands" in text
    assert "sandbox" in text
    assert "BUILD_INFO.json" in text
    assert "PA_IN_PLACE_LAUNCHER=1" in text
    assert "PA_UPDATE_HANDOFF" in text
    assert "-eq 75" in text
    assert "-eq 76" in text
    assert "POCKET_AGENT_INSTALLER_MANAGED" in text
    assert '"$BIN_DIR/pocket"' in text
    assert '"$BIN_DIR/pocket-agent"' in text
    assert "--uninstall" in text


def test_pyproject_registers_short_and_full_cli_aliases():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = data["project"]["scripts"]
    assert scripts["pocket"] == "pocket_agent.main:main"
    assert scripts["pocket-agent"] == "pocket_agent.main:main"


def test_release_workflow_generates_and_uploads_sha256sums():
    for wf_name in ("release.yml", "standard-ci.yml"):
        wf_text = (REPO_ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
        assert "SHA256SUMS.txt" in wf_text
        assert "PocketAgent-portable.zip" in wf_text
    ci_text = (REPO_ROOT / ".github" / "workflows" / "standard-ci.yml").read_text(encoding="utf-8")
    assert "gh release create" in ci_text
    assert "$sums" in ci_text


def test_legacy_launchers_require_python_314():
    for name in ("run.bat", "run.sh", "run.command"):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert "3.11+" not in text
        assert "3.14+" in text


def test_pyproject_and_manifest_support_git_pip_install():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "setuptools>=64.0.0" in data["build-system"]["requires"]
    assert data["tool"]["setuptools"]["dynamic"]["dependencies"] == {"file": ["requirements.in"]}
    package_data = data["tool"]["setuptools"]["package-data"]["pocket_agent"]
    assert "locales/**/*.json" in package_data

    manifest_path = REPO_ROOT / "MANIFEST.in"
    assert manifest_path.is_file()
    manifest_text = manifest_path.read_text(encoding="utf-8")
    for expected in (
        "requirements.in",
        "src/pocket_agent/locales",
        "subagents",
        "mcp_servers",
        "mcp_config.example.yaml",
        ".env.example",
        "sandbox",
    ):
        assert expected in manifest_text


def test_setup_py_bundles_runtime_assets_and_skips_editable(tmp_path: Path):
    spec = importlib.util.spec_from_file_location("pocket_agent_setup", REPO_ROOT / "setup.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    bundled_dir = tmp_path / "_bundled"
    copied = mod.copy_bundled_assets(REPO_ROOT, bundled_dir)
    assert copied

    assert (bundled_dir / "subagents" / "finder.md").is_file()
    assert (bundled_dir / "subagents" / "researcher.md").is_file()
    assert (bundled_dir / "subagents" / "verifier.md").is_file()
    assert not (bundled_dir / "subagents" / ".gitkeep").exists()

    assert (bundled_dir / "mcp_servers" / "github_mcp.py").is_file()
    assert (bundled_dir / "mcp_servers" / "_shared" / "bootstrap.py").is_file()
    assert (bundled_dir / "mcp_servers" / "rhel" / "ssh_client.py").is_file()
    assert not (bundled_dir / "mcp_servers" / "README.md").exists()
    assert not any("__pycache__" in p.parts for p in bundled_dir.rglob("*"))

    assert (bundled_dir / "mcp_config.example.yaml").is_file()
    assert (bundled_dir / ".env.example").is_file()
    assert (bundled_dir / "sandbox" / "Dockerfile").is_file()

    # editable 模式不應複製 _bundled 資源，避免污染 src/
    cmd = mod._BuildPyWithBundledAssets.__new__(mod._BuildPyWithBundledAssets)
    cmd.initialize_options()
    cmd.editable_mode = True
    cmd.build_lib = str(tmp_path / "editable_lib")
    with patch.object(mod.build_py, "run"):
        cmd.run()
    assert cmd._bundled_outputs == []
    assert not (tmp_path / "editable_lib" / "pocket_agent" / "_bundled").exists()
