"""Windows RDP 工作階段管理、.rdp 生成與剪貼簿 Enveloped Sentinel 通道（Adapter Pattern）。"""

import ctypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from mcp_servers._shared import (
    CONSTANTS,
    ConnAuthError,
    CredentialCache,
    clean_param,
    t,
    tty_prompt_secret,
    tty_prompt_text,
)
from mcp_servers.win_rdp import security, win32_api

CREDS_CACHE = CredentialCache(ttl_seconds=CONSTANTS.win_rdp_creds_cache_ttl_sec)
SESSION_LOCK = threading.RLock()
ACTIVE_SESSION: dict[str, Any] = {
    "process": None,
    "pid": 0,
    "exe_path": "",
    "hwnd": 0,
    "target": "",
}


def resolve_screenshot_dir() -> Path:
    """解析 RDP 截圖輸出目錄（集中於 ~/.pocket-agent/artifacts/rdp_shots/，避免污染共用暫存區）。"""
    try:
        from pocket_agent.system.paths import user_dir

        base = user_dir()
    except ImportError:
        base = Path.home() / ".pocket-agent"
    return base / "artifacts" / "rdp_shots"


def resolve_timeout_sec() -> int:
    """解析並夾限 WIN_RDP_TIMEOUT 秒數。"""
    try:
        raw = int(clean_param(os.getenv("WIN_RDP_TIMEOUT")) or CONSTANTS.win_rdp_default_timeout_sec)
    except ValueError:
        raw = CONSTANTS.win_rdp_default_timeout_sec
    return max(CONSTANTS.win_rdp_min_timeout_sec, min(raw, CONSTANTS.win_rdp_max_timeout_sec))


def resolve_auth_level(auth_level: str | None = None) -> int:
    """解析 RDP 伺服器憑證驗證層級（WIN_RDP_AUTH_LEVEL：0=忽略, 1=嚴格拒絕, 2=警示）。"""
    raw = clean_param(auth_level) or clean_param(os.getenv("WIN_RDP_AUTH_LEVEL"))
    low = raw.lower()
    if low in ("0", "none", "ignore"):
        return 0
    if low in ("1", "strict", "require"):
        return 1
    if low in ("2", "warn"):
        return 2
    return CONSTANTS.win_rdp_default_auth_level


def resolve_connection_params(
    rdp_host: str = "",
    rdp_port: str = "",
    rdp_user: str = "",
    rdp_password: str = "",
) -> tuple[str, str, str, str]:
    """依「注入參數 → 記憶體快取 → 環境變數 → 終端機互動詢問」順序取得 RDP 連線四要素。"""
    with CREDS_CACHE.lock:
        cached_host = CREDS_CACHE.get("WIN_HOST")
        cached_port = CREDS_CACHE.get("WIN_RDP_PORT")
        cached_user = CREDS_CACHE.get("WIN_RDP_USER")

        host = clean_param(rdp_host) or cached_host or clean_param(os.getenv("WIN_HOST"))
        port = clean_param(rdp_port) or cached_port or clean_param(os.getenv("WIN_RDP_PORT"))
        user = clean_param(rdp_user) or cached_user or clean_param(os.getenv("WIN_RDP_USER"))

        if not host:
            host = clean_param(tty_prompt_text(t("win_rdp_mcp.prompt_host")))
        if not port:
            port = clean_param(tty_prompt_text(t("win_rdp_mcp.prompt_port"))) or "3389"
        if not user:
            user = clean_param(tty_prompt_text(t("win_rdp_mcp.prompt_user", host=host)))

        if not host:
            raise ValueError(t("win_rdp_mcp.missing_host"))
        if not user:
            raise ValueError(t("win_rdp_mcp.missing_user"))

        host = security.validate_host(host)
        user = security.validate_user(user)
        port = security.validate_port(port)

        target = (host, port, user)
        cached_target = (cached_host, cached_port, cached_user)
        env_host = clean_param(os.getenv("WIN_HOST"))
        env_port = clean_param(os.getenv("WIN_RDP_PORT")) or "3389"
        env_user = clean_param(os.getenv("WIN_RDP_USER"))
        env_target = (env_host, env_port, env_user)

        password = rdp_password
        if not password and target == cached_target:
            password = CREDS_CACHE.get_secret("WIN_RDP_PASSWORD")
        if not password and target == env_target:
            password = os.getenv("WIN_RDP_PASSWORD") or ""

        if not password:
            password = tty_prompt_secret(t("win_rdp_mcp.prompt_password", user=user, host=host))
        if not password:
            raise ValueError(t("win_rdp_mcp.missing_password"))

        CREDS_CACHE.update(
            {
                "WIN_HOST": host,
                "WIN_RDP_PORT": port,
                "WIN_RDP_USER": user,
            }
        )
        CREDS_CACHE.set_secret("WIN_RDP_PASSWORD", password)
        return host, port, user, password


def parse_resolution(res_str: str | None = None) -> tuple[int, int]:
    """解析並夾限 RDP 視窗解析度。"""
    default_w = CONSTANTS.win_rdp_default_width
    default_h = CONSTANTS.win_rdp_default_height
    raw = (clean_param(res_str) or clean_param(os.getenv("WIN_RDP_RESOLUTION")) or f"{default_w}x{default_h}").lower()
    match = re.match(r"^(\d{3,4})x(\d{3,4})$", raw)
    if not match:
        return default_w, default_h
    w = max(CONSTANTS.win_rdp_min_width, min(int(match.group(1)), CONSTANTS.win_rdp_max_width))
    h = max(CONSTANTS.win_rdp_min_height, min(int(match.group(2)), CONSTANTS.win_rdp_max_height))
    return w, h


def build_rdp_file_content(
    host: str,
    port: str,
    resolution: str | None = None,
    auth_level: str | None = None,
) -> str:
    """產生強制關閉智慧卡／WebAuthn／磁碟掛載、僅開啟剪貼簿通道且零帳密落盤之 .rdp 設定內容。"""
    w, h = parse_resolution(resolution)
    level = resolve_auth_level(auth_level)
    if port == "3389":
        full_addr = host
    elif ":" in host and not host.startswith("["):
        full_addr = f"[{host}]:{port}"
    else:
        full_addr = f"{host}:{port}"
    lines = [
        "screen mode id:i:1",
        "use multimon:i:0",
        f"desktopwidth:i:{w}",
        f"desktopheight:i:{h}",
        "session bpp:i:32",
        "compression:i:1",
        "keyboardhook:i:2",
        "audiocapturemode:i:0",
        "videoplaybackmode:i:1",
        "connection type:i:7",
        "networkautodetect:i:1",
        "bandwidthautodetect:i:1",
        "displayconnectionbar:i:1",
        "enableworkspacereconnect:i:0",
        "disable wallpaper:i:1",
        "allow font smoothing:i:0",
        "allow desktop composition:i:0",
        "disable full window drag:i:1",
        "disable menu anims:i:1",
        "disable themes:i:0",
        "disable cursor setting:i:0",
        "bitmapcachepersistenable:i:1",
        f"full address:s:{full_addr}",
        "audiomode:i:2",
        "redirectprinters:i:0",
        "redirectcomports:i:0",
        "redirectsmartcards:i:0",
        "redirectwebauthn:i:0",
        "redirectclipboard:i:1",
        "redirectposdevices:i:0",
        "redirectdirectx:i:1",
        "redirectdrives:i:0",
        "autoreconnection enabled:i:0",
        f"authentication level:i:{level}",
        "prompt for credentials:i:0",
        "negotiate security layer:i:1",
        "enablecredsspsupport:i:1",
        "remoteapplicationmode:i:0",
    ]
    return "\r\n".join(lines) + "\r\n"


def verify_active_session(hwnd: int, expected_target: str | None = None) -> bool:
    """驗證當前 ACTIVE_SESSION 的視窗、行程、映像路徑與目標鍵是否有效且一致。"""
    active_hwnd = int(ACTIVE_SESSION.get("hwnd") or 0)
    active_pid = int(ACTIVE_SESSION.get("pid") or 0)
    active_exe = str(ACTIVE_SESSION.get("exe_path") or "")
    active_proc = ACTIVE_SESSION.get("process")
    active_target = str(ACTIVE_SESSION.get("target") or "")
    if not active_hwnd or int(hwnd) != active_hwnd:
        return False
    if expected_target is not None and active_target != expected_target:
        return False
    if active_proc is None or active_proc.poll() is not None:
        return False
    return win32_api.verify_rdp_hwnd_identity(hwnd, active_pid, active_exe, active_proc)


def focus_rdp_window(hwnd: int) -> bool:
    """嘗試將已驗證之 RDP 視窗還原並置於前景。"""
    if os.name != "nt" or not hwnd:
        return False
    if not verify_active_session(hwnd):
        return False
    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.25)
    if user32.IsIconic(hwnd):
        return False
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.15)
    if int(user32.GetForegroundWindow()) != int(hwnd):
        return False
    return verify_active_session(hwnd)


def send_vk_combo(hwnd: int, combo_str: str) -> None:
    """發送虛擬按鍵組合至 RDP 視窗。"""
    win32_api.send_vk_combo(hwnd, combo_str, focus_fn=focus_rdp_window)


def send_unicode_text(hwnd: int, text: str) -> None:
    """發送 Unicode 文字至 RDP 視窗。"""
    win32_api.send_unicode_text(hwnd, text, focus_fn=focus_rdp_window)


def disconnect_session() -> str:
    """關閉目前由 MCP 管理的 Windows 遠端桌面（mstsc.exe）視窗、回收行程並清除快取。"""
    with SESSION_LOCK:
        proc = ACTIVE_SESSION.get("process")
        hwnd = ACTIVE_SESSION.get("hwnd") or 0
        prev_target = str(ACTIVE_SESSION.get("target") or "")
        if os.name == "nt" and hwnd and ctypes.windll.user32.IsWindow(hwnd):
            WM_CLOSE = 0x0010
            ctypes.windll.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                wait_fn = getattr(proc, "wait", None)
                if callable(wait_fn):
                    try:
                        wait_fn(timeout=3)
                    except subprocess.TimeoutExpired:
                        kill_fn = getattr(proc, "kill", None)
                        if callable(kill_fn):
                            kill_fn()
                            wait_fn(timeout=2)
            except Exception:
                pass
        ACTIVE_SESSION.update({"process": None, "pid": 0, "exe_path": "", "hwnd": 0, "target": ""})
        CREDS_CACHE.clear()
        security.AUDIT.log("win_rdp_disconnect", "disconnect", target=prev_target, status="OK")
        return f"[OK] {t('win_rdp_mcp.disconnect_ok')}"


def ensure_rdp_session(
    rdp_host: str = "",
    rdp_port: str = "",
    rdp_user: str = "",
    rdp_password: str = "",
) -> tuple[int, str]:
    """確保目標 Windows 主機的 mstsc.exe 遠端桌面視窗已啟動並通過行程身分驗證。"""
    with SESSION_LOCK:
        try:
            host, port, user, password = resolve_connection_params(rdp_host, rdp_port, rdp_user, rdp_password)
        except ValueError as exc:
            CREDS_CACHE.clear()
            security.AUDIT.log("win_rdp_connect", "resolve_params", status="AUTH_ERROR", detail=str(exc))
            raise ConnAuthError(str(exc)) from exc

        if os.name != "nt":
            raise RuntimeError(t("win_rdp_mcp.windows_only_mode"))

        mstsc_path = win32_api.get_trusted_mstsc_path()
        target_key = f"{user}@{host}:{port}"
        existing_hwnd = int(ACTIVE_SESSION.get("hwnd") or 0)
        if existing_hwnd and verify_active_session(existing_hwnd, expected_target=target_key):
            return existing_hwnd, host

        if ACTIVE_SESSION.get("process") is not None or ACTIVE_SESSION.get("hwnd"):
            disconnect_session()

        timeout = resolve_timeout_sec()
        rdp_content = build_rdp_file_content(host, port)
        tmp_dir = Path(tempfile.mkdtemp(prefix="pocket_rdp_"))
        rdp_file = tmp_dir / "session.rdp"
        rdp_file.write_text(rdp_content, encoding="utf-8")

        cred_written = False
        try:
            win32_api.set_ephemeral_rdp_credential(host, user, password)
            cred_written = True
            proc = subprocess.Popen([mstsc_path, str(rdp_file)])
            proc_pid = int(getattr(proc, "pid", 0) or 0)
            ACTIVE_SESSION.update(
                {
                    "process": proc,
                    "pid": proc_pid,
                    "exe_path": mstsc_path,
                    "hwnd": 0,
                    "target": target_key,
                }
            )

            deadline = time.time() + timeout
            hwnd = 0
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                hwnd = win32_api.find_rdp_hwnd_for_process(proc_pid, mstsc_path, proc)
                if hwnd:
                    break
                time.sleep(0.4)

            if not hwnd:
                disconnect_session()
                CREDS_CACHE.clear()
                err_msg = t("win_rdp_mcp.connect_timeout", pid=proc_pid, host=host, port=port, timeout=timeout)
                security.AUDIT.log(
                    "win_rdp_connect",
                    "mstsc",
                    target=f"{host}:{port}",
                    status="AUTH_ERROR",
                    detail=err_msg,
                    extra_secret=password,
                )
                raise ConnAuthError(err_msg)

            time.sleep(2.0)
            if not win32_api.verify_rdp_hwnd_identity(hwnd, proc_pid, mstsc_path, proc):
                disconnect_session()
                CREDS_CACHE.clear()
                err_msg = t("win_rdp_mcp.handshake_invalid")
                security.AUDIT.log(
                    "win_rdp_connect",
                    "mstsc",
                    target=f"{host}:{port}",
                    status="AUTH_ERROR",
                    detail=err_msg,
                    extra_secret=password,
                )
                raise ConnAuthError(err_msg)
            ACTIVE_SESSION["hwnd"] = hwnd
            security.AUDIT.log("win_rdp_connect", "mstsc", target=f"{host}:{port}", status="OK")
            return hwnd, host
        finally:
            if cred_written:
                win32_api.delete_ephemeral_rdp_credential(host)
            shutil.rmtree(tmp_dir, ignore_errors=True)


def run_rdp_clip_command(
    remote_cmd: str,
    rdp_host: str = "",
    rdp_port: str = "",
    rdp_user: str = "",
    rdp_password: str = "",
    *,
    tool_name: str = "win_rdp_clip",
) -> str:
    """透過 RDP 兩階段開啟 cmd.exe 與剪貼簿 Enveloped Sentinel 通道取回唯讀巡檢文字。"""
    with SESSION_LOCK:
        orig_clipboard: str | None = None
        clipboard_modified = False
        extra_secret = ""
        host = ""
        try:
            hwnd, host = ensure_rdp_session(rdp_host, rdp_port, rdp_user, rdp_password)
            extra_secret = rdp_password or CREDS_CACHE.get_secret("WIN_RDP_PASSWORD")
            timeout = resolve_timeout_sec()

            orig_clipboard = win32_api.get_clipboard_text()
            token = uuid.uuid4().hex[:16]
            start_tag = f"__PKT_CLIP_START_{token}__"
            end_tag = f"__PKT_CLIP_END_{token}__"
            wait_marker = f"__PKT_WAIT_{token}__"
            win32_api.set_clipboard_text(wait_marker)
            clipboard_modified = True

            # 先以極短指令於 Win+R 啟動 cmd.exe，再於主控台送入完整命令，避開 RunFileDlg 259 字元上限
            send_vk_combo(hwnd, "win+r")
            time.sleep(0.45)
            send_unicode_text(hwnd, "cmd.exe")
            time.sleep(0.15)
            send_vk_combo(hwnd, "enter")
            time.sleep(0.6)

            console_cmd = f"(echo {start_tag} & {remote_cmd} & echo {end_tag}) 2>&1 | clip & exit"
            send_unicode_text(hwnd, console_cmd)
            time.sleep(0.15)
            send_vk_combo(hwnd, "enter")

            deadline = time.time() + timeout
            result_text: str | None = None
            while time.time() < deadline:
                time.sleep(0.4)
                current = win32_api.get_clipboard_text()
                if current and start_tag in current:
                    s_idx = current.find(start_tag) + len(start_tag)
                    e_idx = current.find(end_tag, s_idx)
                    if e_idx != -1:
                        result_text = current[s_idx:e_idx].strip()
                        break

            if result_text is None:
                security.AUDIT.log(tool_name, remote_cmd, target=host, status="TIMEOUT", extra_secret=extra_secret)
                return f"[ERROR] {t('win_rdp_mcp.clip_timeout', host=host, timeout=timeout)}"
            security.AUDIT.log(tool_name, remote_cmd, target=host, status="OK", extra_secret=extra_secret)
            return security.redact_and_truncate(result_text, extra_secret=extra_secret)
        except ConnAuthError as exc:
            CREDS_CACHE.clear()
            security.AUDIT.log(
                tool_name,
                remote_cmd,
                target=host,
                status="AUTH_ERROR",
                detail=str(exc),
                extra_secret=extra_secret,
            )
            return f"[ERROR] [CONN_AUTH] {exc}"
        except ValueError as exc:
            security.AUDIT.log(
                tool_name,
                remote_cmd,
                target=host,
                status="REJECTED",
                detail=str(exc),
                extra_secret=extra_secret,
            )
            return f"[ERROR] {t('win_rdp_mcp.param_validation_failed', error=exc)}"
        except Exception as exc:
            security.AUDIT.log(
                tool_name,
                remote_cmd,
                target=host,
                status="ERROR",
                detail=str(exc),
                extra_secret=extra_secret,
            )
            return f"[ERROR] {t('win_rdp_mcp.clip_exec_error', error=exc)}"
        finally:
            if clipboard_modified and orig_clipboard is not None:
                win32_api.set_clipboard_text(orig_clipboard)
