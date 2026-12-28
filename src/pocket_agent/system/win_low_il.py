"""Windows Restricted Token + Low Integrity Level (S-1-16-4096) 唯讀沙盒。

純標準庫 ctypes 實作，不需系統管理員權限、不需 PowerShell，也不修改專案 ACL：
- 僅對 <system_temp>/pocket_agent_sandbox_tmp/<run_id> 套用 Low IL（避免路徑含
  .pocket-agent 隱藏目錄與檔案安全規則或掃描工具衝突）。
- 自動重導向 TEMP、TMP、PYTHONDONTWRITEBYTECODE、RUFF_CACHE_DIR、MYPY_CACHE_DIR
  與 PYTEST_ADDOPTS，使 pytest 可在核心唯讀隔離中開箱執行。
- 透過 CREATE_SUSPENDED 啟動，供外層先綁定 Windows Job Object 後再 Resume。
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger("pocket-agent")

LOW_IL_SANDBOX_TMP_DIR_NAME = "pocket_agent_sandbox_tmp"

TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TOKEN_ADJUST_DEFAULT = 0x0080
DISABLE_MAX_PRIVILEGE = 0x1
SE_GROUP_INTEGRITY = 0x00000020
TOKEN_INTEGRITY_LEVEL = 25

LOW_INTEGRITY_SID = "S-1-16-4096"
SECURITY_MANDATORY_LOW_RID = 0x00001000
LOW_IL_SDDL = "S:(ML;OICI;NW;;;LW)"
SDDL_REVISION_1 = 1
SE_FILE_OBJECT = 1
LABEL_SECURITY_INFORMATION = 0x00000010

HANDLE_FLAG_INHERIT = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_SUSPENDED = 0x00000004

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF

GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x00000003
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


if sys.platform == "win32":
    from ctypes import wintypes

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", _SID_AND_ATTRIBUTES)]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]
else:
    wintypes = None  # type: ignore[assignment]


@functools.lru_cache(maxsize=1)
def _load_win32_apis() -> tuple[Any, Any]:
    """延遲載入並設定 64 位元安全之 kernel32 / advapi32 Win32 API 簽章。"""
    if sys.platform != "win32":
        raise OSError("win-low-il is only supported on Windows")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    pvoid_p = ctypes.POINTER(ctypes.c_void_p)
    handle_p = ctypes.POINTER(wintypes.HANDLE)

    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p
    k32.CreatePipe.argtypes = [handle_p, handle_p, ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD]
    k32.CreatePipe.restype = wintypes.BOOL
    k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    k32.SetHandleInformation.restype = wintypes.BOOL
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    k32.ResumeThread.restype = wintypes.DWORD
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL

    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, handle_p]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.CreateRestrictedToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        handle_p,
    ]
    adv.CreateRestrictedToken.restype = wintypes.BOOL
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, pvoid_p]
    adv.ConvertStringSidToSidW.restype = wintypes.BOOL
    adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    adv.GetLengthSid.restype = wintypes.DWORD
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    adv.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    adv.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    adv.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    adv.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    adv.SetTokenInformation.restype = wintypes.BOOL
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        pvoid_p,
        ctypes.POINTER(wintypes.ULONG),
    ]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    adv.GetSecurityDescriptorSacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        pvoid_p,
        ctypes.POINTER(wintypes.BOOL),
    ]
    adv.GetSecurityDescriptorSacl.restype = wintypes.BOOL
    adv.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    adv.CreateProcessAsUserW.restype = wintypes.BOOL
    return k32, adv


def _win_error(prefix: str, code: int | None = None) -> OSError:
    err = ctypes.get_last_error() if code is None else code
    return OSError(err, f"{prefix} (WinError {err})")


def build_cmd_command_line(command: str, comspec: str | None = None) -> tuple[str, str]:
    """建置停用 AutoRun 且安全包覆引號的 cmd.exe 命令列。"""
    exe = (comspec or os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe").strip()
    return exe, f'"{exe}" /d /s /c "{command}"'


def build_low_il_env(base_env: dict[str, str], sandbox_tmp: Path) -> dict[str, str]:
    """導向暫存目錄與 Python/pytest/ruff/mypy 快取至 Low-IL 沙盒暫存區。"""
    env = dict(base_env)
    tmp_str = str(sandbox_tmp)
    env["TEMP"] = tmp_str
    env["TMP"] = tmp_str
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["RUFF_CACHE_DIR"] = str(sandbox_tmp / "ruff_cache")
    env["MYPY_CACHE_DIR"] = str(sandbox_tmp / "mypy_cache")
    env["npm_config_cache"] = str(sandbox_tmp / "npm_cache")
    env["npm_config_logs_dir"] = str(sandbox_tmp / "npm_logs")
    env["XDG_CACHE_HOME"] = str(sandbox_tmp / "xdg_cache")

    cache_posix = (sandbox_tmp / "pytest_cache").as_posix()
    basetemp_posix = (sandbox_tmp / "basetemp").as_posix()
    pytest_opts = f'-o "cache_dir={cache_posix}" "--basetemp={basetemp_posix}"'
    existing_key = next((k for k in env if k.upper() == "PYTEST_ADDOPTS"), "PYTEST_ADDOPTS")
    existing_val = env.get(existing_key, "").strip()
    env[existing_key] = f"{existing_val} {pytest_opts}".strip() if existing_val else pytest_opts
    return env


def _build_unicode_env_block(env: dict[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    entries = [f"{k}={v}" for k, v in env.items() if k and "\x00" not in k and "\x00" not in v]
    entries.sort(key=lambda item: item.split("=", 1)[0].upper())
    return ctypes.create_unicode_buffer("\x00".join(entries) + "\x00\x00")


def apply_low_integrity_label(target_dir: Path) -> None:
    """僅對指定之沙盒暫存目錄套用 Low Integrity Label（S:(ML;OICI;NW;;;LW)）。"""
    k32, adv = _load_win32_apis()
    p_sd = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        LOW_IL_SDDL,
        SDDL_REVISION_1,
        ctypes.byref(p_sd),
        None,
    ):
        raise _win_error("ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        p_sacl = ctypes.c_void_p()
        if not adv.GetSecurityDescriptorSacl(
            p_sd, ctypes.byref(present), ctypes.byref(p_sacl), ctypes.byref(defaulted)
        ):
            raise _win_error("GetSecurityDescriptorSacl failed")
        if not present.value or not p_sacl.value:
            raise OSError("Low Integrity SACL missing from security descriptor")
        rc = adv.SetNamedSecurityInfoW(
            str(target_dir),
            SE_FILE_OBJECT,
            LABEL_SECURITY_INFORMATION,
            None,
            None,
            None,
            p_sacl,
        )
        if rc != 0:
            raise _win_error("SetNamedSecurityInfoW failed", code=rc)
    finally:
        if p_sd.value:
            k32.LocalFree(p_sd)


def is_current_process_low_integrity() -> bool:
    """檢查目前行程是否已處於 Windows Low Integrity Level（或更低）；非 Windows 回傳 False。"""
    if sys.platform != "win32":
        return False
    try:
        k32, adv = _load_win32_apis()
        h_token = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(h_token)):
            return False
        try:
            needed = wintypes.DWORD(0)
            adv.GetTokenInformation(h_token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
            if needed.value == 0:
                return False
            buf = ctypes.create_string_buffer(needed.value)
            if not adv.GetTokenInformation(h_token, TOKEN_INTEGRITY_LEVEL, buf, needed.value, ctypes.byref(needed)):
                return False
            tml = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
            sid = tml.Label.Sid
            if not sid:
                return False
            count_ptr = adv.GetSidSubAuthorityCount(sid)
            if not count_ptr or count_ptr[0] == 0:
                return False
            rid_ptr = adv.GetSidSubAuthority(sid, count_ptr[0] - 1)
            if not rid_ptr:
                return False
            return int(rid_ptr[0]) <= SECURITY_MANDATORY_LOW_RID
        finally:
            if h_token.value:
                k32.CloseHandle(h_token)
    except Exception:
        return False


def get_low_il_sandbox_tmp_root() -> Path:
    """回傳 win-low-il 沙盒暫存根目錄（位於系統暫存區，避免路徑含隱藏目錄 .pocket-agent）。"""
    return Path(tempfile.gettempdir()) / LOW_IL_SANDBOX_TMP_DIR_NAME


def prepare_low_il_sandbox_tmp() -> Path:
    """在系統暫存區建立獨立 Low-IL 暫存目錄，並先套用標籤再建立子目錄以確保繼承。"""
    root = get_low_il_sandbox_tmp_root()
    if root.is_symlink():
        raise OSError(f"Refusing to use symlink sandbox temp root: {root}")
    root.mkdir(parents=True, exist_ok=True)
    base = root / uuid.uuid4().hex[:12]
    try:
        base.mkdir(parents=False, exist_ok=False)
        apply_low_integrity_label(base)
        (base / "pytest_cache").mkdir(parents=True, exist_ok=True)
        (base / "basetemp").mkdir(parents=True, exist_ok=True)
        return base
    except Exception:
        shutil.rmtree(base, ignore_errors=True)
        raise


def cleanup_low_il_sandbox_tmp(sandbox_tmp: Path | None) -> None:
    """安全清除單次 Low-IL 執行暫存目錄，若受管父目錄已空則一併移除。"""
    if sandbox_tmp is None:
        return
    shutil.rmtree(sandbox_tmp, ignore_errors=True)
    parent = sandbox_tmp.parent
    if parent.name in ("sandbox_tmp", LOW_IL_SANDBOX_TMP_DIR_NAME):
        try:
            parent.rmdir()
        except OSError:
            pass


def _create_low_integrity_token() -> int:
    """建立已剝除特權且降至 Low Integrity Level (S-1-16-4096) 之 Restricted Token。"""
    k32, adv = _load_win32_apis()
    access = TOKEN_ASSIGN_PRIMARY | TOKEN_DUPLICATE | TOKEN_QUERY | TOKEN_ADJUST_DEFAULT
    h_token = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), access, ctypes.byref(h_token)):
        raise _win_error("OpenProcessToken failed")

    h_restricted = wintypes.HANDLE()
    p_sid = ctypes.c_void_p()
    try:
        if not adv.CreateRestrictedToken(
            h_token,
            DISABLE_MAX_PRIVILEGE,
            0,
            None,
            0,
            None,
            0,
            None,
            ctypes.byref(h_restricted),
        ):
            raise _win_error("CreateRestrictedToken failed")
        if not adv.ConvertStringSidToSidW(LOW_INTEGRITY_SID, ctypes.byref(p_sid)):
            raise _win_error("ConvertStringSidToSidW failed")

        tml = _TOKEN_MANDATORY_LABEL()
        tml.Label.Attributes = SE_GROUP_INTEGRITY
        tml.Label.Sid = p_sid
        sid_len = adv.GetLengthSid(p_sid)
        if not adv.SetTokenInformation(
            h_restricted,
            TOKEN_INTEGRITY_LEVEL,
            ctypes.byref(tml),
            ctypes.sizeof(_TOKEN_MANDATORY_LABEL) + sid_len,
        ):
            raise _win_error("SetTokenInformation(TokenIntegrityLevel) failed")
        result = int(h_restricted.value)
        h_restricted = wintypes.HANDLE()
        return result
    finally:
        if p_sid.value:
            k32.LocalFree(p_sid)
        if h_restricted.value:
            k32.CloseHandle(h_restricted)
        if h_token.value:
            k32.CloseHandle(h_token)


class LowIntegrityProcess:
    """與 subprocess.Popen 介面相容的 Windows Low-IL 子行程包裝器。"""

    def __init__(self, h_process: int, h_thread: int, pid: int, stdout: Any, cmd_desc: str) -> None:
        self._lock = threading.Lock()
        self._h_process: int | None = h_process
        self._h_thread: int | None = h_thread
        self.pid = pid
        self.stdout = stdout
        self.returncode: int | None = None
        self._cmd_desc = cmd_desc
        self._k32, _ = _load_win32_apis()

    @property
    def _handle(self) -> int:
        with self._lock:
            return self._h_process or 0

    def resume(self) -> None:
        """恢復 CREATE_SUSPENDED 啟動之主執行緒並釋放控制代碼。"""
        with self._lock:
            th = self._h_thread
            self._h_thread = None
        if th is None:
            return
        try:
            rc = self._k32.ResumeThread(th)
            if rc == 0xFFFFFFFF:
                raise _win_error("ResumeThread failed")
        finally:
            self._k32.CloseHandle(th)

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        with self._lock:
            hp = self._h_process
        if hp is None:
            return self.returncode
        if self._k32.WaitForSingleObject(hp, 0) == WAIT_OBJECT_0:
            code = wintypes.DWORD()
            if self._k32.GetExitCodeProcess(hp, ctypes.byref(code)):
                self.returncode = int(code.value)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        with self._lock:
            hp = self._h_process
        if hp is None:
            return self.returncode or 0
        ms = INFINITE if timeout is None else max(0, int(timeout * 1000))
        res = self._k32.WaitForSingleObject(hp, ms)
        if res == WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(self._cmd_desc, timeout or 0)
        if res != WAIT_OBJECT_0:
            raise _win_error("WaitForSingleObject failed")
        code = wintypes.DWORD()
        if self._k32.GetExitCodeProcess(hp, ctypes.byref(code)):
            self.returncode = int(code.value)
        else:
            self.returncode = 0
        return self.returncode

    def kill(self) -> None:
        with self._lock:
            hp = self._h_process
        if hp is not None:
            self._k32.TerminateProcess(hp, 1)

    def close(self) -> None:
        """冪等釋放 Win32 行程與執行緒控制代碼。"""
        with self._lock:
            th = self._h_thread
            hp = self._h_process
            self._h_thread = None
            self._h_process = None
        if th is not None:
            self._k32.CloseHandle(th)
        if hp is not None:
            self._k32.CloseHandle(hp)


def spawn_low_il_process(
    command: str,
    *,
    cwd: str,
    env: dict[str, str],
    suspended: bool = True,
) -> LowIntegrityProcess:
    """以 Restricted Low-IL Token 啟動 cmd.exe 子行程並回傳 Popen 相容包裝器。"""
    import msvcrt

    k32, adv = _load_win32_apis()
    sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    h_read = wintypes.HANDLE()
    h_write = wintypes.HANDLE()
    if not k32.CreatePipe(ctypes.byref(h_read), ctypes.byref(h_write), ctypes.byref(sa), 0):
        raise _win_error("CreatePipe failed")

    h_nul = None
    h_token = None
    stdout_obj = None
    read_owned_by_fd = False
    proc_info = _PROCESS_INFORMATION()
    try:
        if not k32.SetHandleInformation(h_read, HANDLE_FLAG_INHERIT, 0):
            raise _win_error("SetHandleInformation failed")
        nul_handle = k32.CreateFileW(
            "NUL", GENERIC_READ, FILE_SHARE_READ_WRITE, ctypes.byref(sa), OPEN_EXISTING, 0, None
        )
        if nul_handle == INVALID_HANDLE_VALUE or not nul_handle:
            raise _win_error("CreateFileW(NUL) failed")
        h_nul = nul_handle

        h_token = _create_low_integrity_token()
        exe, cmdline = build_cmd_command_line(command, comspec=env.get("COMSPEC"))
        cmdline_buf = ctypes.create_unicode_buffer(cmdline)
        env_block = _build_unicode_env_block(env)

        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.dwFlags = STARTF_USESTDHANDLES
        si.hStdInput = h_nul
        si.hStdOutput = h_write
        si.hStdError = h_write

        flags = CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
        if suspended:
            flags |= CREATE_SUSPENDED

        ok = adv.CreateProcessAsUserW(
            h_token,
            exe,
            cmdline_buf,
            None,
            None,
            True,
            flags,
            env_block,
            cwd,
            ctypes.byref(si),
            ctypes.byref(proc_info),
        )
        if not ok:
            raise _win_error("CreateProcessAsUserW failed")

        fd = msvcrt.open_osfhandle(int(h_read.value), os.O_RDONLY | os.O_BINARY)
        read_owned_by_fd = True
        stdout_obj = os.fdopen(fd, "rb", closefd=True)

        proc = LowIntegrityProcess(
            h_process=int(proc_info.hProcess),
            h_thread=int(proc_info.hThread),
            pid=int(proc_info.dwProcessId),
            stdout=stdout_obj,
            cmd_desc=command,
        )
        proc_info = _PROCESS_INFORMATION()
        return proc
    except Exception:
        if proc_info.hProcess:
            k32.TerminateProcess(proc_info.hProcess, 1)
            k32.CloseHandle(proc_info.hProcess)
        if proc_info.hThread:
            k32.CloseHandle(proc_info.hThread)
        if stdout_obj is not None:
            try:
                stdout_obj.close()
            except Exception:
                pass
        elif not read_owned_by_fd and h_read.value:
            k32.CloseHandle(h_read)
        raise
    finally:
        if h_write.value:
            k32.CloseHandle(h_write)
        if h_nul:
            k32.CloseHandle(h_nul)
        if h_token:
            k32.CloseHandle(h_token)
