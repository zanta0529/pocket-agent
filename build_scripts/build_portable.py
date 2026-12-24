r"""Build the portable Windows distribution: signed CPython + app sources + trimmed deps.

Ships the official signed CPython runtime instead of an unsigned PyInstaller binary to
avoid reputation-based antivirus false positives (e.g., Symantec Unproven.LowPrevalence).

Output layout:
    PocketAgent/
    ├── pocket.bat   Launcher script (CLI or double-click)
    ├── python/      Trimmed CPython runtime with merged site-packages
    └── app/         Application sources, assets, PORTABLE marker, and BUILD_INFO.json

Usage: venv\Scripts\python.exe build_scripts\build_portable.py
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

# Resolve repository root relative to build_scripts/.
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "dist" / "PocketAgent"

# Use base_prefix to locate the base CPython installation rather than the active venv.
BASE_PYTHON = Path(sys.base_prefix)
VENV_SITE_PACKAGES = ROOT / "venv" / "Lib" / "site-packages"

# Stdlib modules and directories unneeded at runtime (also skip global site-packages).
PYTHON_EXCLUDES = {
    "Doc",
    "Tools",
    "include",
    "libs",
    "Scripts",
    "test",
    "idlelib",
    "tkinter",
    "tcl",
    "turtle",
    "turtledemo",
    "unittest",
    "ensurepip",
    "pydoc_data",
    "site-packages",
}

# Exclude dev/test/build tooling and heavy optional packages from the release bundle.
# Keep pip/setuptools/wheel so online updates can install changed requirements in place.
# Drop pymupdf_layout/onnxruntime/numpy/networkx; pymupdf4llm falls back to pure pymupdf.
DEV_PACKAGES = {
    "pytest",
    "_pytest",
    "ruff",
    "coverage",
    "piptools",
    "pip_tools",
    "build",
    "pyproject_hooks",
    "iniconfig",
    "pluggy",
    "pytest_cov",
    "flit_core",
    "pyinstaller",
    "_pyinstaller_hooks_contrib",
    "pyinstaller_hooks_contrib",
    "altgraph",
    "pefile",
    "playwright",
    "greenlet",
    "pyee",
    "pymupdf_layout",
    "onnxruntime",
    "numpy",
    "numpy.libs",
    "networkx",
    "flatbuffers",
    "protobuf",
    "google",
}

# Non-runtime package subdirectories stripped during staging.
UNWANTED_DIR_NAMES = {
    "__pycache__",
    "tests",
    "test",
    "testing",
    "examples",
    "demos",
    "benchmarks",
    "docs",
    "mupdf-devel",
}

# Optional pymupdf-layout components stripped so pymupdf runs standalone.
PYMUPDF_LAYOUT_ITEMS = {
    "layout",
    "_features.pyd",
    "_tgif.pyd",
    "features.py",
    "tgif.py",
}

# Debug symbols, static libraries, C/C++/Cython sources, bytecode, and type stubs to omit.
UNWANTED_EXTENSIONS = {
    ".pdb",
    ".lib",
    ".a",
    ".chm",
    ".h",
    ".c",
    ".cpp",
    ".cxx",
    ".pyc",
    ".pyo",
    ".pyi",
    ".pxd",
    ".pyx",
}

# Project sources and runtime assets copied into app/.
APP_ITEMS = [
    "src",
    "mcp_servers",
    "commands",
    "subagents",
    "sandbox",
    "mcp_config.example.yaml",
    ".env.example",
    "requirements.txt",  # Retained for dependency diffing during online updates
]

POCKET_BAT = r"""@echo off
REM Launcher for the portable build.
REM
REM ASCII-only on purpose: cmd.exe parses .bat with the OEM codepage
REM (Big5 on zh-TW), which mangles UTF-8 Chinese into garbage commands.
setlocal


REM Isolate from whatever Python the user already has. Without this the
REM bundled interpreter still picks up %APPDATA%\Python\PythonXY\site-packages
REM and %PYTHONPATH%, so a colleague with a different uvicorn or httpx
REM installed gets different behaviour from what we shipped and tested.
REM PYTHONHOME would be worse still: it repoints at another installation.
set "PYTHONNOUSERSITE=1"
set "PYTHONPATH=%~dp0app\src"
set "PYTHONHOME="
for %%I in ("%~dp0.") do set "PA_ROOT=%%~fI"
set "PA_HANDOFF_DIR=%PA_ROOT%"
if defined TEMP for %%T in ("%TEMP%\.") do if exist "%%~fT\." set "PA_HANDOFF_DIR=%%~fT"

REM Run directly in current console window
set "PA_IN_PLACE_LAUNCHER=1"
set "PA_UPDATE_HANDOFF=%PA_HANDOFF_DIR%\pocket_agent_handoff_%RANDOM%_%RANDOM%.bat"
if exist "%PA_UPDATE_HANDOFF%" del /f /q "%PA_UPDATE_HANDOFF%" >nul 2>&1
"%~dp0python\python.exe" -m pocket_agent %*
set "EXIT_CODE=%ERRORLEVEL%"
goto POST_RUN

:RUN_RESUME
set "PA_IN_PLACE_LAUNCHER=1"
set "PA_UPDATE_HANDOFF=%PA_HANDOFF_DIR%\pocket_agent_handoff_%RANDOM%_%RANDOM%.bat"
if exist "%PA_UPDATE_HANDOFF%" del /f /q "%PA_UPDATE_HANDOFF%" >nul 2>&1
set "PYTHONNOUSERSITE=1"
set "PYTHONPATH=%~dp0app\src"
set "PYTHONHOME="
"%~dp0python\python.exe" -m pocket_agent --resume
set "EXIT_CODE=%ERRORLEVEL%"

:POST_RUN
if "%EXIT_CODE%"=="75" goto APPLY_AND_RESUME
if "%EXIT_CODE%"=="76" goto APPLY_ONLY
goto FINISH

:APPLY_AND_RESUME
if not exist "%PA_UPDATE_HANDOFF%" goto HANDOFF_MISSING
call "%PA_UPDATE_HANDOFF%"
set "APPLY_EXIT=%ERRORLEVEL%"
if exist "%PA_UPDATE_HANDOFF%" del /f /q "%PA_UPDATE_HANDOFF%" >nul 2>&1
if not "%APPLY_EXIT%"=="0" goto APPLY_FAILED
goto RUN_RESUME

:APPLY_ONLY
if not exist "%PA_UPDATE_HANDOFF%" goto HANDOFF_MISSING
call "%PA_UPDATE_HANDOFF%"
set "EXIT_CODE=%ERRORLEVEL%"
if exist "%PA_UPDATE_HANDOFF%" del /f /q "%PA_UPDATE_HANDOFF%" >nul 2>&1
goto FINISH

:HANDOFF_MISSING
set "EXIT_CODE=1"
goto FINISH

:APPLY_FAILED
set "EXIT_CODE=%APPLY_EXIT%"
goto FINISH

:FINISH
if exist "%PA_UPDATE_HANDOFF%" del /f /q "%PA_UPDATE_HANDOFF%" >nul 2>&1
if "%PA_NO_PAUSE%"=="1" goto DONE_EXIT
REM If launched from Explorer (double-clicked), keep window open on error
echo %cmdcmdline% | find /i "/c" >nul
if not errorlevel 1 (
    if not "%EXIT_CODE%"=="0" (
        echo.
        echo [ERROR] PocketAgent exited with code %EXIT_CODE%.
        pause
    )
)

:DONE_EXIT
endlocal & exit /b %EXIT_CODE%
"""


def _ignore(path, names):
    """shutil.copytree ignore callback that filters non-runtime files and directories."""
    skip = set()
    is_pymupdf_root = Path(path).name.lower() == "pymupdf"
    for n in names:
        if n in PYTHON_EXCLUDES or n in UNWANTED_DIR_NAMES:
            skip.add(n)
        elif is_pymupdf_root and n in PYMUPDF_LAYOUT_ITEMS:
            skip.add(n)
        elif Path(n).suffix.lower() in UNWANTED_EXTENSIONS:
            skip.add(n)
    return skip


def _remove_readonly(func, path, _):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_output(args: list[str]) -> str:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return res.stdout.strip()
    except Exception:
        return ""


def _detect_repo() -> str:
    gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    if gh_repo:
        return gh_repo
    remote = _git_output(["remote", "get-url", "origin"])
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", remote)
    return m.group(1) if m else ""


def _detect_version() -> str:
    ref_name = os.getenv("GITHUB_REF_NAME", "").strip()
    if os.getenv("GITHUB_REF_TYPE") == "tag" or ref_name.startswith("v"):
        if ref_name:
            return ref_name
    tag = _git_output(["describe", "--tags", "--exact-match"])
    if tag:
        return tag
    pyproject = ROOT / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            ver = str(data.get("project", {}).get("version") or "").strip()
            if ver:
                return ver
        except Exception:
            pass
    return "0.1.0"


def _collect_build_info() -> dict[str, str]:
    req_path = ROOT / "requirements.txt"
    deps_sha = _sha256_file(req_path) if req_path.is_file() else ""
    commit = (os.getenv("GITHUB_SHA", "").strip() or _git_output(["rev-parse", "HEAD"])).lower()
    return {
        "version": _detect_version(),
        "commit": commit,
        "repo": _detect_repo(),
        "branch": "main",
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "deps_sha256": deps_sha,
    }


def main() -> int:
    if not VENV_SITE_PACKAGES.is_dir():
        print(f"[錯誤] 找不到 {VENV_SITE_PACKAGES}")
        print("      請先執行： py -m venv venv")
        print("                venv\\Scripts\\python.exe -m pip install -r requirements.txt")
        return 1

    print(f"基礎 Python： {BASE_PYTHON}")
    if OUT.exists():
        print("清除舊的 dist/PocketAgent ...")
        try:
            shutil.rmtree(OUT, onerror=_remove_readonly)
        except PermissionError as e:
            print(f"\n[錯誤] 無法清除舊的目錄：{e}")
            print("       這通常是因為你目前有開啟（或背景仍在執行）發布版目錄內的 Python。")
            print("       請先關閉所有執行中的 Pocket Agent（或從工作管理員強制結束 pythonw.exe），再重新執行。")
            return 1
    OUT.mkdir(parents=True)

    # 1. Bundle base CPython runtime
    print("[1/6] 複製 Python 執行環境 ...")
    shutil.copytree(BASE_PYTHON, OUT / "python", ignore=_ignore)

    # 2. Merge venv dependencies into python/Lib/site-packages
    print("[2/6] 複製已安裝套件 ...")
    target_sp = OUT / "python" / "Lib" / "site-packages"
    target_sp.mkdir(parents=True, exist_ok=True)
    for item in VENV_SITE_PACKAGES.iterdir():
        item_lower = item.name.lower()
        if item_lower in {"__pycache__", "pyinstaller"} or item_lower.startswith("pyinstaller"):
            continue
        # Skip dev/test/excluded distributions
        if any(
            item_lower == dev or item_lower.startswith(f"{dev}-") or item_lower.startswith(f"{dev}_")
            for dev in DEV_PACKAGES
        ):
            continue
        if item_lower in UNWANTED_DIR_NAMES:
            continue
        if item.is_file() and item.suffix.lower() in UNWANTED_EXTENSIONS:
            continue

        dest = target_sp / item.name
        if item.is_dir():
            shutil.copytree(item, dest, ignore=_ignore, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dest)

    # 3. Stage application sources and assets
    print("[3/6] 複製程式碼 ...")
    app = OUT / "app"
    app.mkdir()
    for name in APP_ITEMS:
        src = ROOT / name
        if not src.exists():
            print(f"      ! 略過不存在的 {name}")
            continue
        if src.is_dir():
            shutil.copytree(src, app / name, ignore=_ignore)
        else:
            shutil.copy2(src, app / name)

    # 4. Write launcher, portable marker, and build metadata
    print("[4/5] 產生啟動器與建置資訊 ...")
    build_info = _collect_build_info()
    (OUT / "pocket.bat").write_text(POCKET_BAT, encoding="ascii", newline="\r\n")
    (app / "PORTABLE").write_text(
        "可攜式發佈版標記。pocket_agent/system/paths.py 靠這個檔判斷要把設定與 log\n"
        "寫到 ~/.pocket-agent 而非程式目錄。請勿刪除。\n",
        encoding="utf-8",
    )
    (app / "BUILD_INFO.json").write_text(
        json.dumps(build_info, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # 5. Package distributable zip archive
    print("[5/5] 壓縮可攜式發佈包 ...")
    zip_path = ROOT / "dist" / "PocketAgent-portable.zip"
    zip_path.unlink(missing_ok=True)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in OUT.rglob("*"):
            if f.is_file():
                zf.write(f, Path("PocketAgent") / f.relative_to(OUT))

    size_mb = zip_path.stat().st_size / 1024 / 1024
    print()
    print(f"完成： {zip_path}  （{size_mb:.0f} MB）")
    print("使用者解壓縮後直接執行 PocketAgent\\pocket.bat（或雙擊 pocket.bat）即可。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
