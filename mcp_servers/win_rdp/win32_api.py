"""Windows Win32 Credential、HWND 身分綁定、剪貼簿與前景保護輸入轉接器（Adapter Pattern）。"""

import ctypes
import os
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from mcp_servers._shared import t
from mcp_servers.win_rdp import security

_VK_MAP = {
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "ctrl": 0x11,
    "control": 0x11,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "alt": 0x12,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "shift": 0x10,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM) if os.name == "nt" else None


def configure_win32_prototypes() -> None:
    """為 64 位元 Win32 API 明確宣告 argtypes 與 restype，避免控制代碼截斷或溢位。"""
    if os.name != "nt":
        return
    advapi32 = ctypes.windll.advapi32
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL
    advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi32.CredDeleteW.restype = wintypes.BOOL

    kernel32 = ctypes.windll.kernel32
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32 = ctypes.windll.user32
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.mouse_event.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    user32.mouse_event.restype = None
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    user32.keybd_event.restype = None
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    if _WNDENUMPROC is not None:
        user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL


configure_win32_prototypes()


def set_ephemeral_rdp_credential(host: str, user: str, password: str) -> None:
    """在 Windows 記憶體工作階段（CRED_PERSIST_SESSION）寫入短暫 TERMSRV 憑證供 mstsc 握手讀取。"""
    if os.name != "nt":
        return
    advapi32 = ctypes.windll.advapi32
    target_name = f"TERMSRV/{host}"
    pw_bytes = password.encode("utf-16-le")
    blob_buf = (ctypes.c_byte * len(pw_bytes)).from_buffer_copy(pw_bytes)
    target_buf = ctypes.create_unicode_buffer(target_name)
    user_buf = ctypes.create_unicode_buffer(user)

    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = 2
    cred.TargetName = ctypes.cast(target_buf, wintypes.LPWSTR)
    cred.CredentialBlobSize = len(pw_bytes)
    cred.CredentialBlob = ctypes.cast(blob_buf, ctypes.POINTER(ctypes.c_byte))
    cred.Persist = 1
    cred.UserName = ctypes.cast(user_buf, wintypes.LPWSTR)

    ok = advapi32.CredWriteW(ctypes.byref(cred), 0)
    if not ok:
        err_code = int(ctypes.windll.kernel32.GetLastError())
        raise RuntimeError(t("win_rdp_mcp.cred_write_failed", code=err_code))


def delete_ephemeral_rdp_credential(host: str) -> None:
    """握手結束後立即從 Windows Credential Manager 移除本工具寫入的 TERMSRV 憑證（僅 Type=2）。"""
    if os.name != "nt":
        return
    advapi32 = ctypes.windll.advapi32
    target_name = f"TERMSRV/{host}"
    advapi32.CredDeleteW(ctypes.create_unicode_buffer(target_name), 2, 0)


def get_trusted_mstsc_path() -> str:
    """僅綁定 Windows 系統目錄下的可信 mstsc.exe，不信任 PATH 中的同名執行檔。"""
    sys_root = (os.environ.get("SystemRoot") or r"C:\Windows").strip()
    mstsc_candidate = Path(sys_root) / "System32" / "mstsc.exe"
    if not mstsc_candidate.is_file():
        raise RuntimeError(t("win_rdp_mcp.mstsc_not_found"))
    return os.path.normpath(str(mstsc_candidate))


def get_window_pid(hwnd: int) -> int:
    if os.name != "nt" or not hwnd:
        return 0
    user32 = ctypes.windll.user32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def get_process_image_path(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h_proc:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        ok = kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size))
        return buf.value if ok else ""
    finally:
        kernel32.CloseHandle(h_proc)


def get_window_class_name(hwnd: int) -> str:
    if os.name != "nt" or not hwnd:
        return ""
    user32 = ctypes.windll.user32
    class_buf = ctypes.create_unicode_buffer(128)
    length = user32.GetClassNameW(hwnd, class_buf, 128)
    return class_buf.value if length > 0 else ""


def verify_rdp_hwnd_identity(hwnd: int, expected_pid: int, expected_exe: str, proc: Any = None) -> bool:
    """驗證 HWND 是否屬於本工具啟動之 mstsc.exe 且類別為 TscShellContainerClass。"""
    if os.name != "nt" or not hwnd or expected_pid <= 0 or not expected_exe:
        return False
    if proc is not None and proc.poll() is not None:
        return False
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return False
    if get_window_class_name(hwnd) != "TscShellContainerClass":
        return False
    win_pid = get_window_pid(hwnd)
    if win_pid != int(expected_pid):
        return False
    actual_exe = get_process_image_path(win_pid)
    if not actual_exe:
        return False
    return os.path.normcase(os.path.normpath(actual_exe)) == os.path.normcase(os.path.normpath(expected_exe))


def find_rdp_hwnd_for_process(expected_pid: int, expected_exe: str, proc: Any = None) -> int:
    """尋找屬於指定 mstsc.exe PID、可信路徑且類別為 TscShellContainerClass 之 HWND。"""
    if os.name != "nt" or expected_pid <= 0 or not expected_exe or _WNDENUMPROC is None:
        return 0
    user32 = ctypes.windll.user32
    found_hwnd = 0

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        nonlocal found_hwnd
        if verify_rdp_hwnd_identity(hwnd, expected_pid, expected_exe, proc):
            found_hwnd = hwnd
            return False
        return True

    user32.EnumWindows(_WNDENUMPROC(_enum_cb), 0)
    return found_hwnd


def get_client_rect_screen(hwnd: int) -> tuple[int, int, int, int]:
    """取得視窗 Client 區域在螢幕上的 (left, top, width, height)。"""
    user32 = ctypes.windll.user32
    rect = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rect))
    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x, pt.y, max(1, rect.right - rect.left), max(1, rect.bottom - rect.top)


def is_point_in_window(hwnd: int, screen_x: int, screen_y: int) -> bool:
    """檢查指定螢幕座標是否未被其他本機置頂視窗遮擋且落於目標 RDP 視窗內。"""
    if os.name != "nt" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    GA_ROOT = 2
    hit_hwnd = user32.WindowFromPoint(wintypes.POINT(int(screen_x), int(screen_y)))
    if not hit_hwnd:
        return False
    root_hwnd = user32.GetAncestor(hit_hwnd, GA_ROOT) or hit_hwnd
    return int(root_hwnd) == int(hwnd) or int(hit_hwnd) == int(hwnd)


def get_clipboard_text() -> str | None:
    """讀取本機剪貼簿 Unicode 文字；非文字格式或無法開啟時回傳 None 以免覆蓋原內容。"""
    if os.name != "nt":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    if not user32.OpenClipboard(0):
        return None
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str) -> bool:
    """寫入 Unicode 文字至本機剪貼簿；若配置後未成功交棒作業系統則釋放記憶體。"""
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    if not user32.OpenClipboard(0):
        return False
    try:
        user32.EmptyClipboard()
        data = (text + "\0").encode("utf-16-le")
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h_mem:
            return False
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            kernel32.GlobalFree(h_mem)
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(h_mem)
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            return False
        return True
    finally:
        user32.CloseClipboard()


def send_vk_combo(hwnd: int, combo_str: str, *, focus_fn: Any) -> None:
    """解析並驗證組合鍵後，於前景保護下發送虛擬按鍵。"""
    norm = combo_str.strip().lower().replace(" ", "")
    if not norm:
        raise ValueError(t("win_rdp_mcp.missing_key_name"))

    raw_parts = norm.split("+")
    if any(not part for part in raw_parts):
        raise ValueError(t("win_rdp_mcp.invalid_hotkey_format", combo=repr(combo_str)))

    vks: list[int] = []
    for part in raw_parts:
        if part in _VK_MAP:
            vks.append(_VK_MAP[part])
        elif len(part) == 1 and part.isascii() and part.isalnum():
            vks.append(ord(part.upper()))
        else:
            raise ValueError(t("win_rdp_mcp.unsupported_key_name", key=repr(part)))

    if len(set(vks)) != len(vks):
        raise ValueError(t("win_rdp_mcp.invalid_hotkey_format", combo=repr(combo_str)))

    security.validate_hotkey_vks(vks, combo_str)

    if not focus_fn(hwnd):
        raise RuntimeError(t("win_rdp_mcp.focus_failed_keys"))

    user32 = ctypes.windll.user32
    if int(user32.GetForegroundWindow()) != int(hwnd):
        raise RuntimeError(t("win_rdp_mcp.focus_lost_keys"))

    KEYEVENTF_KEYUP = 0x0002
    pressed_vks: list[int] = []
    try:
        for vk in vks:
            if int(user32.GetForegroundWindow()) != int(hwnd):
                raise RuntimeError(t("win_rdp_mcp.focus_shift_keys"))
            user32.keybd_event(vk, 0, 0, 0)
            pressed_vks.append(vk)
            time.sleep(0.03)
    finally:
        for vk in reversed(pressed_vks):
            try:
                user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            except Exception:
                pass
            time.sleep(0.03)


def send_unicode_text(hwnd: int, text: str, *, focus_fn: Any) -> None:
    """於前景保護下透過 UTF-16LE code unit 發送 Unicode 文字（含代理對字元）。"""
    if not focus_fn(hwnd):
        raise RuntimeError(t("win_rdp_mcp.focus_failed_text"))

    user32 = ctypes.windll.user32
    if int(user32.GetForegroundWindow()) != int(hwnd):
        raise RuntimeError(t("win_rdp_mcp.focus_lost_text"))

    KEYEVENTF_UNICODE = 0x0004
    KEYEVENTF_KEYUP = 0x0002

    utf16_bytes = text.encode("utf-16-le")
    for idx in range(0, len(utf16_bytes), 2):
        if int(user32.GetForegroundWindow()) != int(hwnd):
            raise RuntimeError(t("win_rdp_mcp.focus_shift_text"))
        code = int.from_bytes(utf16_bytes[idx : idx + 2], "little")
        inp_down = _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0)))
        inp_up = _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)))
        user32.SendInput(1, ctypes.byref(inp_down), ctypes.sizeof(_INPUT))
        user32.SendInput(1, ctypes.byref(inp_up), ctypes.sizeof(_INPUT))
        time.sleep(0.005)
