#!/bin/sh
# PocketAgent POSIX Installer for Linux & macOS
# Usage: curl -fsSL https://raw.githubusercontent.com/zanta0529/pocket-agent/main/build_scripts/install.sh | sh
set -eu

REPO="${POCKET_AGENT_REPO:-zanta0529/pocket-agent}"
VERSION="${POCKET_AGENT_VERSION:-latest}"
INSTALL_DIR="${POCKET_AGENT_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/pocket-agent}"
BIN_DIR="${POCKET_AGENT_BIN_DIR:-$HOME/.local/bin}"
UNINSTALL="${POCKET_AGENT_UNINSTALL:-0}"

show_help() {
    cat <<'EOF'
PocketAgent Installer (Linux / macOS)

Options:
  --version <tag>   Install a specific release tag or branch (default: latest)
  --dir <path>      Install directory (default: ~/.local/share/pocket-agent)
  --bin-dir <path>  Launcher bin directory (default: ~/.local/bin)
  --uninstall       Remove installed PocketAgent files (preserves ~/.pocket-agent)
  -h, --help        Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        --version)
            [ "$#" -ge 2 ] || { echo "[ERROR] --version requires a value." >&2; exit 1; }
            VERSION="$2"
            shift 2
            ;;
        --dir)
            [ "$#" -ge 2 ] || { echo "[ERROR] --dir requires a value." >&2; exit 1; }
            INSTALL_DIR="$2"
            shift 2
            ;;
        --bin-dir)
            [ "$#" -ge 2 ] || { echo "[ERROR] --bin-dir requires a value." >&2; exit 1; }
            BIN_DIR="$2"
            shift 2
            ;;
        -h|--help)
            show_help
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

# 修正：將 '-' 移至字元集尾端，避免被解讀為範圍運算子
case "$REPO" in
    *[!A-Za-z0-9_./-]*)
        echo "[ERROR] Invalid POCKET_AGENT_REPO: $REPO" >&2
        exit 1
        ;;
    */*) ;;
    *)
        echo "[ERROR] POCKET_AGENT_REPO must be in owner/repo format: $REPO" >&2
        exit 1
        ;;
esac

case "$INSTALL_DIR" in /*) ;; *) INSTALL_DIR="$PWD/$INSTALL_DIR" ;; esac
case "$BIN_DIR" in /*) ;; *) BIN_DIR="$PWD/$BIN_DIR" ;; esac

SHORT_LAUNCHER_PATH="$BIN_DIR/pocket"
LAUNCHER_PATH="$BIN_DIR/pocket-agent"

if [ "$UNINSTALL" = "1" ]; then
    for target_launcher in "$SHORT_LAUNCHER_PATH" "$LAUNCHER_PATH"; do
        if [ -f "$target_launcher" ] && grep -q "POCKET_AGENT_INSTALLER_MANAGED" "$target_launcher" 2>/dev/null; then
            rm -f "$target_launcher"
            echo "[INFO] Removed launcher $target_launcher"
        fi
    done
    if [ -d "$INSTALL_DIR" ]; then
        if [ -f "$INSTALL_DIR/app/PORTABLE" ] || [ -d "$INSTALL_DIR/app/src/pocket_agent" ]; then
            rm -rf "$INSTALL_DIR"
            echo "[OK] Uninstalled PocketAgent from $INSTALL_DIR"
        else
            echo "[ERROR] Refusing to remove $INSTALL_DIR: not a PocketAgent installation." >&2
            exit 1
        fi
    else
        echo "[INFO] PocketAgent is not installed at $INSTALL_DIR"
    fi
    echo "[INFO] User data in $HOME/.pocket-agent was preserved."
    exit 0
fi

for cmd in curl tar; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        echo "[ERROR] Required command '$cmd' was not found in PATH." >&2
        exit 1
    fi
done

find_python314() {
    for candidate in python3.14 python3 python; do
        if command -v "$candidate" >/dev/null 2>&1; then
            if "$candidate" -c "import sys, venv; raise SystemExit(0 if sys.version_info >= (3, 14) else 1)" >/dev/null 2>&1; then
                echo "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

is_commit_sha() {
    case "$1" in
        *[!0-9a-fA-F]*) return 1 ;;
        *) [ "${#1}" -eq 40 ] ;;
    esac
}

USE_UV=0
SYS_PY=""
if command -v uv >/dev/null 2>&1; then
    USE_UV=1
elif SYS_PY="$(find_python314)"; then
    USE_UV=0
else
    echo "[ERROR] Python 3.14+ (with venv) or 'uv' is required." >&2
    echo "Install uv:    curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    echo "Or Python 3.14 via Homebrew (brew install python@3.14) / OS package manager." >&2
    exit 1
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pocket-agent-install.XXXXXX")"
INSTALLING=0
cleanup() {
    if [ "$INSTALLING" = "1" ]; then rollback_install; fi
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

UPDATE_BRANCH="main"
COMMIT_SHA=""

if [ "$VERSION" = "latest" ]; then
    EFFECTIVE_URL="$(curl -fsSL -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest" || true)"
    case "$EFFECTIVE_URL" in
        */releases/tag/*)
            TAG="${EFFECTIVE_URL##*/releases/tag/}"
            ARCHIVE_URL="https://github.com/$REPO/archive/refs/tags/$TAG.tar.gz"
            DISPLAY_VER="$TAG"
            UPDATE_BRANCH="main"
            COMMIT_SHA="$(curl -fsSL -H 'Accept: application/vnd.github.sha' -H 'User-Agent: PocketAgent-Installer' "https://api.github.com/repos/$REPO/commits/$TAG" 2>/dev/null || true)"
            ;;
        *)
            echo "[WARN] Could not resolve latest release tag; falling back to main branch archive."
            ARCHIVE_URL="https://github.com/$REPO/archive/refs/heads/main.tar.gz"
            DISPLAY_VER="main"
            UPDATE_BRANCH="main"
            COMMIT_SHA="$(curl -fsSL -H 'Accept: application/vnd.github.sha' -H 'User-Agent: PocketAgent-Installer' "https://api.github.com/repos/$REPO/commits/main" 2>/dev/null || true)"
            ;;
    esac
else
    # 修正：使用 GitHub 通用 archive 路徑，同時支援 tag、branch 與 commit SHA
    ARCHIVE_URL="https://github.com/$REPO/archive/$VERSION.tar.gz"
    DISPLAY_VER="$VERSION"
    case "$VERSION" in
        v[0-9]*)
            UPDATE_BRANCH="main"
            ;;
        *)
            if is_commit_sha "$VERSION"; then
                UPDATE_BRANCH="main"
                COMMIT_SHA="$VERSION"
            else
                UPDATE_BRANCH="$VERSION"
            fi
            ;;
    esac
    if [ -z "$COMMIT_SHA" ]; then
        COMMIT_SHA="$(curl -fsSL -H 'Accept: application/vnd.github.sha' -H 'User-Agent: PocketAgent-Installer' "https://api.github.com/repos/$REPO/commits/$VERSION" 2>/dev/null || true)"
    fi
fi

if ! is_commit_sha "$COMMIT_SHA"; then
    COMMIT_SHA=""
fi

ARCHIVE_FILE="$TMP_DIR/pocket-agent.tar.gz"
EXTRACT_DIR="$TMP_DIR/extract"
mkdir -p "$EXTRACT_DIR"

echo "[INFO] Downloading PocketAgent ($DISPLAY_VER) from $REPO..."
curl -fsSL "$ARCHIVE_URL" -o "$ARCHIVE_FILE"

echo "[INFO] Extracting source archive..."
# 部分環境未實作 openat2，新版 tar 會失敗，改用 Python 解壓
if ! tar -xzf "$ARCHIVE_FILE" -C "$EXTRACT_DIR" 2>/dev/null; then
    echo "[WARN] tar failed; retrying with Python tarfile..."
    rm -rf "$EXTRACT_DIR"
    mkdir -p "$EXTRACT_DIR"
    python3 -I -m tarfile -e "$ARCHIVE_FILE" "$EXTRACT_DIR"
fi

SRC_ROOT=""
for d in "$EXTRACT_DIR"/*; do
    if [ -d "$d/src/pocket_agent" ] && [ -f "$d/requirements.txt" ]; then
        SRC_ROOT="$d"
        break
    fi
done
if [ -z "$SRC_ROOT" ]; then
    echo "[ERROR] Downloaded archive does not contain a valid PocketAgent source tree." >&2
    exit 1
fi

STAGE_DIR="$TMP_DIR/stage"
STAGE_APP="$STAGE_DIR/app"
mkdir -p "$STAGE_APP"

for item in src mcp_servers commands subagents sandbox mcp_config.example.yaml .env.example requirements.txt; do
    if [ -e "$SRC_ROOT/$item" ]; then
        cp -R "$SRC_ROOT/$item" "$STAGE_APP/$item"
    fi
done

cat > "$STAGE_APP/PORTABLE" <<'EOF'
Packaged installer marker so paths.py stores config and logs in ~/.pocket-agent.
EOF

PARENT_DIR="$(dirname "$INSTALL_DIR")"
mkdir -p "$PARENT_DIR" "$BIN_DIR"

BACKUP_DIR="${INSTALL_DIR}.bak.$$"
MOVED_BACKUP=0
if [ -e "$INSTALL_DIR" ]; then
    if [ ! -f "$INSTALL_DIR/app/PORTABLE" ] && [ ! -d "$INSTALL_DIR/app/src/pocket_agent" ]; then
        echo "[ERROR] Target $INSTALL_DIR exists and is not a PocketAgent directory." >&2
        exit 1
    fi
    mv "$INSTALL_DIR" "$BACKUP_DIR"
    MOVED_BACKUP=1
fi

rollback_install() {
    if [ -e "$INSTALL_DIR" ]; then
        rm -rf "$INSTALL_DIR" || true
    fi
    if [ "$MOVED_BACKUP" = "1" ] && [ -d "$BACKUP_DIR" ]; then
        mv "$BACKUP_DIR" "$INSTALL_DIR" || true
    fi
}

INSTALLING=1

# 修正：先將 app 移至最終目錄，再於目標路徑建立 venv，避免內部 shebang 寫死 /tmp 路徑
if ! mv "$STAGE_DIR" "$INSTALL_DIR"; then
    echo "[ERROR] Failed to finalize installation in $INSTALL_DIR" >&2
    exit 1
fi

echo "[INFO] Creating isolated Python 3.14+ environment and installing dependencies..."
VENV_OK=0
if [ "$USE_UV" = "1" ]; then
    if uv venv --python ">=3.14" "$INSTALL_DIR/venv" && uv pip install --python "$INSTALL_DIR/venv/bin/python" -r "$INSTALL_DIR/app/requirements.txt"; then
        VENV_OK=1
    else
        echo "[WARN] uv failed; falling back to python -m venv + pip..."
        rm -rf "$INSTALL_DIR/venv"
    fi
fi

if [ "$VENV_OK" = "0" ]; then
    if ! SYS_PY="$(find_python314)"; then
        echo "[ERROR] Python 3.14+ (with venv) is required." >&2
        exit 1
    fi
    if ! ("$SYS_PY" -m venv "$INSTALL_DIR/venv" && "$INSTALL_DIR/venv/bin/python" -m pip install --upgrade pip && "$INSTALL_DIR/venv/bin/python" -m pip install -r "$INSTALL_DIR/app/requirements.txt"); then
        echo "[ERROR] Failed to set up Python environment with venv/pip." >&2
        exit 1
    fi
fi

# 寫入 BUILD_INFO.json 供 /update 與 pocket update 追蹤來源與依賴雜湊
PA_BI_REPO="$REPO" \
PA_BI_BRANCH="$UPDATE_BRANCH" \
PA_BI_COMMIT="$COMMIT_SHA" \
PA_BI_VERSION="$DISPLAY_VER" \
PA_BI_APP="$INSTALL_DIR/app" \
PA_BI_PYPROJECT="$SRC_ROOT/pyproject.toml" \
"$INSTALL_DIR/venv/bin/python" -c '
import hashlib, json, os, re, sys, tomllib
from pathlib import Path

app_dir = Path(os.environ["PA_BI_APP"])
req_file = app_dir / "requirements.txt"
deps_sha = hashlib.sha256(req_file.read_bytes()).hexdigest() if req_file.is_file() else ""
commit = os.environ.get("PA_BI_COMMIT", "").strip().lower()
if not re.fullmatch(r"[0-9a-f]{40}", commit):
    commit = ""
ver = os.environ.get("PA_BI_VERSION", "").strip()
if not ver or ver in ("main", "master") or (commit and ver.lower() == commit):
    pyproject = Path(os.environ.get("PA_BI_PYPROJECT", ""))
    ver = "0.1.0"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            parsed = str(data.get("project", {}).get("version") or "").strip()
            if parsed:
                ver = parsed
        except Exception:
            pass
info = {
    "version": ver,
    "commit": commit,
    "repo": os.environ.get("PA_BI_REPO", "").strip(),
    "branch": os.environ.get("PA_BI_BRANCH", "main").strip() or "main",
    "python_version": f"{sys.version_info[0]}.{sys.version_info[1]}",
    "deps_sha256": deps_sha,
}
(app_dir / "BUILD_INFO.json").write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
'

INSTALLING=0
if [ "$MOVED_BACKUP" = "1" ] && [ -d "$BACKUP_DIR" ]; then
    rm -rf "$BACKUP_DIR"
fi

write_launcher() {
    cat > "$1" <<EOF
#!/bin/sh
# POCKET_AGENT_INSTALLER_MANAGED
set -eu
export PYTHONNOUSERSITE=1
export PYTHONPATH="$INSTALL_DIR/app/src"
unset PYTHONHOME
PA_HANDOFF_DIR="\${TMPDIR:-/tmp}"
if [ ! -d "\$PA_HANDOFF_DIR" ]; then
    PA_HANDOFF_DIR="$INSTALL_DIR"
fi
PA_RESUME=0
while true; do
    PA_HANDOFF_FILE="\$PA_HANDOFF_DIR/pocket_agent_handoff_\$\$.sh"
    rm -f "\$PA_HANDOFF_FILE"
    export PA_IN_PLACE_LAUNCHER=1
    export PA_UPDATE_HANDOFF="\$PA_HANDOFF_FILE"
    set +e
    if [ "\$PA_RESUME" = "1" ]; then
        "$INSTALL_DIR/venv/bin/python" -m pocket_agent --resume
    else
        "$INSTALL_DIR/venv/bin/python" -m pocket_agent "\$@"
    fi
    EXIT_CODE=\$?
    set -e
    unset PA_IN_PLACE_LAUNCHER PA_UPDATE_HANDOFF
    if [ "\$EXIT_CODE" -eq 75 ]; then
        if [ ! -f "\$PA_HANDOFF_FILE" ]; then
            exit 1
        fi
        set +e
        /bin/sh "\$PA_HANDOFF_FILE"
        APPLY_EXIT=\$?
        set -e
        rm -f "\$PA_HANDOFF_FILE"
        if [ "\$APPLY_EXIT" -ne 0 ]; then
            exit "\$APPLY_EXIT"
        fi
        PA_RESUME=1
        continue
    elif [ "\$EXIT_CODE" -eq 76 ]; then
        if [ ! -f "\$PA_HANDOFF_FILE" ]; then
            exit 1
        fi
        set +e
        /bin/sh "\$PA_HANDOFF_FILE"
        APPLY_EXIT=\$?
        set -e
        rm -f "\$PA_HANDOFF_FILE"
        exit "\$APPLY_EXIT"
    fi
    rm -f "\$PA_HANDOFF_FILE"
    exit "\$EXIT_CODE"
done
EOF
    chmod +x "$1"
}

write_launcher "$LAUNCHER_PATH"

PRIMARY_CMD="pocket"
if [ -e "$SHORT_LAUNCHER_PATH" ] && { [ ! -f "$SHORT_LAUNCHER_PATH" ] || ! grep -q "POCKET_AGENT_INSTALLER_MANAGED" "$SHORT_LAUNCHER_PATH" 2>/dev/null; }; then
    echo "[WARN] $SHORT_LAUNCHER_PATH already exists and is not managed by PocketAgent; skipping short alias."
    PRIMARY_CMD="pocket-agent"
else
    write_launcher "$SHORT_LAUNCHER_PATH"
fi

echo ""
echo "[OK] PocketAgent ($DISPLAY_VER) installed to $INSTALL_DIR"
if [ "$PRIMARY_CMD" = "pocket" ]; then
    echo "Launchers: $SHORT_LAUNCHER_PATH (and $LAUNCHER_PATH)"
else
    echo "Launcher: $LAUNCHER_PATH"
fi

case ":${PATH:-}:" in
    *":$BIN_DIR:"*)
        echo "Next steps:"
        echo "  1. $PRIMARY_CMD setup"
        echo "  2. $PRIMARY_CMD"
        if [ "$PRIMARY_CMD" = "pocket" ]; then
            echo "  (Alias 'pocket-agent' is also available.)"
        fi
        ;;
    *)
        echo ""
        echo "[WARN] $BIN_DIR is not currently in your PATH."
        echo "Add it to your shell profile (~/.zshrc or ~/.bashrc):"
        echo "  export PATH=\"$BIN_DIR:\$PATH\""
        echo "Then run: $PRIMARY_CMD setup"
        ;;
esac
