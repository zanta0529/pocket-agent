"""Windows RDP Layer A 視覺截圖與滑鼠鍵盤互動工具群組（Command / Registrar Pattern）。"""

import ctypes
import re
import time
import uuid
from typing import Any

from mcp_servers._shared import ConnAuthError, t
from mcp_servers.win_rdp import security, session, win32_api


def _assert_mouse_target_safe(hwnd: int, screen_x: int, screen_y: int) -> None:
    """點擊前再次確認視窗工作階段有效、仍在前景且目標座標未被本機視窗遮擋。"""
    if not session.verify_active_session(hwnd):
        raise RuntimeError(t("win_rdp_mcp.mouse_focus_lost"))
    user32 = ctypes.windll.user32
    if int(user32.GetForegroundWindow()) != int(hwnd):
        raise RuntimeError(t("win_rdp_mcp.mouse_focus_lost"))
    if not win32_api.is_point_in_window(hwnd, screen_x, screen_y):
        raise RuntimeError(t("win_rdp_mcp.mouse_focus_lost"))


def win_rdp_screenshot(
    monitor_wait_sec: float = 0.5,
    rdp_host: str = "",
    rdp_port: str = "",
    rdp_user: str = "",
    rdp_password: str = "",
) -> str:
    """擷取目前 Windows 遠端桌面（mstsc.exe）視窗客戶區畫面並儲存為 PNG 圖檔。"""
    host = ""
    img: Any = None
    try:
        wait_s = max(0.0, min(float(monitor_wait_sec), 5.0))
        with session.SESSION_LOCK:
            hwnd, host = session.ensure_rdp_session(rdp_host, rdp_port, rdp_user, rdp_password)
            if wait_s > 0:
                time.sleep(wait_s)

            if not session.verify_active_session(hwnd):
                return f"[ERROR] {t('win_rdp_mcp.screenshot_session_invalid')}"
            if not session.focus_rdp_window(hwnd):
                return f"[ERROR] {t('win_rdp_mcp.screenshot_focus_failed')}"
            if not session.verify_active_session(hwnd):
                return f"[ERROR] {t('win_rdp_mcp.screenshot_focus_invalid')}"

            left, top, width, height = win32_api.get_client_rect_screen(hwnd)

            from PIL import ImageGrab

            img = ImageGrab.grab(bbox=(left, top, left + width, top + height), window=hwnd)
            if img is None:
                raise RuntimeError(t("win_rdp_mcp.screenshot_empty_image"))
            if not session.verify_active_session(hwnd):
                return f"[ERROR] {t('win_rdp_mcp.screenshot_state_changed')}"

            out_dir = session.resolve_screenshot_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_host = re.sub(r"[^a-zA-Z0-9_.\-]+", "_", host).strip("_") or "host"
            out_path = out_dir / f"rdp_{safe_host}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png"
            img.save(out_path, format="PNG")
            security.AUDIT.log(
                "win_rdp_screenshot", f"{width}x{height}", target=host, status="OK", detail=str(out_path)
            )
            return t(
                "win_rdp_mcp.screenshot_ok",
                host=host,
                path=out_path,
                width=width,
                height=height,
                max_x=width - 1,
                max_y=height - 1,
            )
    except ConnAuthError as exc:
        session.CREDS_CACHE.clear()
        security.AUDIT.log("win_rdp_screenshot", "connect", target=host, status="AUTH_ERROR", detail=str(exc))
        return f"[ERROR] [CONN_AUTH] {exc}"
    except ValueError as exc:
        security.AUDIT.log("win_rdp_screenshot", "validate", target=host, status="REJECTED", detail=str(exc))
        return f"[ERROR] {t('win_rdp_mcp.param_validation_failed', error=exc)}"
    except Exception as exc:
        security.AUDIT.log("win_rdp_screenshot", "capture", target=host, status="ERROR", detail=str(exc))
        return f"[ERROR] {t('win_rdp_mcp.screenshot_failed', error=exc)}"
    finally:
        close_fn = getattr(img, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def win_rdp_mouse_action(
    action: str,
    x: int,
    y: int,
    button: str = "left",
    scroll_delta: int = 0,
    rdp_host: str = "",
    rdp_port: str = "",
    rdp_user: str = "",
    rdp_password: str = "",
) -> str:
    """在 Windows 遠端桌面視窗內指定相對座標 (x, y) 執行滑鼠操作（click, double_click, right_click, move, scroll）。"""
    host = ""
    try:
        act = action.strip().lower()
        if act not in ("click", "double_click", "right_click", "move", "scroll"):
            raise ValueError(t("win_rdp_mcp.mouse_unsupported_action", action=repr(action)))
        ix = int(x)
        iy = int(y)
        delta = int(scroll_delta)

        with session.SESSION_LOCK:
            hwnd, host = session.ensure_rdp_session(rdp_host, rdp_port, rdp_user, rdp_password)
            if not session.focus_rdp_window(hwnd):
                return f"[ERROR] {t('win_rdp_mcp.mouse_focus_failed')}"

            left, top, width, height = win32_api.get_client_rect_screen(hwnd)
            security.validate_mouse_bounds(ix, iy, width, height)

            screen_x = left + ix
            screen_y = top + iy
            user32 = ctypes.windll.user32
            user32.SetCursorPos(screen_x, screen_y)
            time.sleep(0.05)

            MOUSEEVENTF_LEFTDOWN = 0x0002
            MOUSEEVENTF_LEFTUP = 0x0004
            MOUSEEVENTF_RIGHTDOWN = 0x0008
            MOUSEEVENTF_RIGHTUP = 0x0010
            MOUSEEVENTF_WHEEL = 0x0800

            _assert_mouse_target_safe(hwnd, screen_x, screen_y)

            if act == "click":
                if button.strip().lower() == "right":
                    user32.mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
                    user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
                else:
                    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            elif act == "right_click":
                user32.mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
                user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
            elif act == "double_click":
                for idx in range(2):
                    if idx > 0:
                        _assert_mouse_target_safe(hwnd, screen_x, screen_y)
                    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                    time.sleep(0.06)
            elif act == "scroll":
                user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta & 0xFFFFFFFF, 0)

            security.AUDIT.log("win_rdp_mouse_action", f"{act} ({ix},{iy})", target=host, status="OK")
            return f"[OK] {t('win_rdp_mcp.mouse_ok', host=host, x=ix, y=iy, action=act)}"
    except ConnAuthError as exc:
        session.CREDS_CACHE.clear()
        security.AUDIT.log("win_rdp_mouse_action", "connect", target=host, status="AUTH_ERROR", detail=str(exc))
        return f"[ERROR] [CONN_AUTH] {exc}"
    except ValueError as exc:
        security.AUDIT.log("win_rdp_mouse_action", action, target=host, status="REJECTED", detail=str(exc))
        return f"[ERROR] {t('win_rdp_mcp.param_validation_failed', error=exc)}"
    except Exception as exc:
        security.AUDIT.log("win_rdp_mouse_action", action, target=host, status="ERROR", detail=str(exc))
        return f"[ERROR] {t('win_rdp_mcp.mouse_failed', error=exc)}"


def win_rdp_keyboard_action(
    action: str,
    text: str = "",
    keys: str = "",
    rdp_host: str = "",
    rdp_port: str = "",
    rdp_user: str = "",
    rdp_password: str = "",
) -> str:
    """在 Windows 遠端桌面視窗內輸入文字（type_text）或發送按鍵／組合鍵（key_press，如 enter、esc、win+r）。"""
    host = ""
    try:
        act = action.strip().lower()
        if act not in ("type_text", "key_press", "hotkey"):
            raise ValueError(t("win_rdp_mcp.keyboard_unsupported_action", action=repr(action)))
        if act == "type_text" and not text:
            raise ValueError(t("win_rdp_mcp.keyboard_empty_text"))
        if act != "type_text" and not keys:
            raise ValueError(t("win_rdp_mcp.keyboard_empty_keys", action=act))

        with session.SESSION_LOCK:
            hwnd, host = session.ensure_rdp_session(rdp_host, rdp_port, rdp_user, rdp_password)
            if act == "type_text":
                session.send_unicode_text(hwnd, text)
                security.AUDIT.log("win_rdp_keyboard_action", f"type_text len={len(text)}", target=host, status="OK")
                return f"[OK] {t('win_rdp_mcp.keyboard_type_ok', host=host, length=len(text))}"

            session.send_vk_combo(hwnd, keys)
            security.AUDIT.log("win_rdp_keyboard_action", f"{act} {keys}", target=host, status="OK")
            return f"[OK] {t('win_rdp_mcp.keyboard_keys_ok', host=host, keys=repr(keys))}"
    except ConnAuthError as exc:
        session.CREDS_CACHE.clear()
        security.AUDIT.log("win_rdp_keyboard_action", "connect", target=host, status="AUTH_ERROR", detail=str(exc))
        return f"[ERROR] [CONN_AUTH] {exc}"
    except ValueError as exc:
        security.AUDIT.log("win_rdp_keyboard_action", action, target=host, status="REJECTED", detail=str(exc))
        return f"[ERROR] {t('win_rdp_mcp.param_validation_failed', error=exc)}"
    except Exception as exc:
        security.AUDIT.log("win_rdp_keyboard_action", action, target=host, status="ERROR", detail=str(exc))
        return f"[ERROR] {t('win_rdp_mcp.keyboard_failed', error=exc)}"


def win_rdp_disconnect() -> str:
    """關閉目前由 MCP 管理的 Windows 遠端桌面（mstsc.exe）視窗並清除連線快取。"""
    return session.disconnect_session()


def register(mcp: Any) -> None:
    """註冊 Windows RDP Layer A 視覺與輸入工具至 MCPServer。"""
    for fn in (win_rdp_screenshot, win_rdp_mouse_action, win_rdp_keyboard_action, win_rdp_disconnect):
        mcp.tool()(fn)
