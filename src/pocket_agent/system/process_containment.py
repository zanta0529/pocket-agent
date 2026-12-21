"""跨模組子行程圍堵與樹狀終止策略（Windows Job Object / POSIX Process Group）。"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from pocket_agent.system.constants import (
    DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES,
    DEFAULT_LOCAL_JOB_MEMORY_MB,
    DEFAULT_LOCAL_JOB_UI_RESTRICTIONS,
)

log = logging.getLogger("pocket-agent")

# JobObjectBasicUIRestrictions 位元旗標保底常數（相容缺少屬性之精簡測試替身）
_UI_LIMIT_HANDLES = 0x00000001
_UI_LIMIT_READCLIPBOARD = 0x00000002
_UI_LIMIT_WRITECLIPBOARD = 0x00000004
_UI_LIMIT_SYSTEMPARAMETERS = 0x00000008
_UI_LIMIT_DISPLAYSETTINGS = 0x00000010
_UI_LIMIT_GLOBALATOMS = 0x00000020
_UI_LIMIT_DESKTOP = 0x00000040
_UI_LIMIT_EXITWINDOWS = 0x00000080


@dataclass(frozen=True)
class ShellTerminationStatus:
    """子行程終止與程序樹清理結果契約。"""

    exited: bool
    tree_cleanup_confirmed: bool
    output_complete: bool
    backend: str
    detail: str = ""


@dataclass(frozen=True)
class JobContainmentConfig:
    """Windows Job Object 本機圍堵設定（None 代表不限制該項目）。"""

    memory_limit_bytes: int | None = DEFAULT_LOCAL_JOB_MEMORY_MB * 1024 * 1024
    active_process_limit: int | None = DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES
    ui_restrictions: bool = DEFAULT_LOCAL_JOB_UI_RESTRICTIONS


def _parse_optional_positive_int(raw: object, default: int) -> int | None:
    if raw is None or isinstance(raw, bool):
        val = default
    elif isinstance(raw, int):
        val = raw
    else:
        try:
            val = int(str(raw).strip())
        except TypeError, ValueError:
            val = default
    return val if val > 0 else None


def _parse_bool(raw: object, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    if isinstance(raw, (int, float)):
        return bool(raw)
    return default


def load_job_containment_config() -> JobContainmentConfig:
    """從全域 config 讀取可調整之 Windows Job Object 圍堵參數。"""
    try:
        from pocket_agent.system.config import config

        raw_mem = config.get("system.local_job_memory_mb", DEFAULT_LOCAL_JOB_MEMORY_MB)
        raw_procs = config.get("system.local_job_active_processes", DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES)
        raw_ui = config.get("system.local_job_ui_restrictions", DEFAULT_LOCAL_JOB_UI_RESTRICTIONS)
    except Exception:
        raw_mem = DEFAULT_LOCAL_JOB_MEMORY_MB
        raw_procs = DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES
        raw_ui = DEFAULT_LOCAL_JOB_UI_RESTRICTIONS

    mem_mb = _parse_optional_positive_int(raw_mem, DEFAULT_LOCAL_JOB_MEMORY_MB)
    max_procs = _parse_optional_positive_int(raw_procs, DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES)
    ui_restrict = _parse_bool(raw_ui, DEFAULT_LOCAL_JOB_UI_RESTRICTIONS)
    return JobContainmentConfig(
        memory_limit_bytes=mem_mb * 1024 * 1024 if mem_mb is not None else None,
        active_process_limit=max_procs,
        ui_restrictions=ui_restrict,
    )


class ProcessContainmentStrategy(ABC):
    """子行程生命週期圍堵與樹狀終止策略介面。"""

    @abstractmethod
    def attach(self, proc: subprocess.Popen) -> None:
        """將已啟動的子行程綁定至圍堵機制。"""

    @abstractmethod
    def terminate(
        self,
        proc: subprocess.Popen,
        timeout: float = 0.5,
        *,
        output_complete: bool = False,
    ) -> ShellTerminationStatus:
        """終止子行程與其後代，並回傳可驗證的清理狀態。"""

    def cleanup(self) -> None:
        """釋放策略持有的作業系統資源控制代碼。"""


class FallbackTreeContainment(ProcessContainmentStrategy):
    """預設跨平台行程樹終止策略（Windows taskkill / POSIX process group）。"""

    def attach(self, proc: subprocess.Popen) -> None:
        return None

    def terminate(
        self,
        proc: subprocess.Popen,
        timeout: float = 0.5,
        *,
        output_complete: bool = False,
    ) -> ShellTerminationStatus:
        if sys.platform == "win32":
            try:
                res = subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                )
                exited = proc.poll() is not None
                if res.returncode == 0 and exited:
                    return ShellTerminationStatus(
                        exited=True,
                        tree_cleanup_confirmed=True,
                        output_complete=output_complete,
                        backend="taskkill",
                    )
                if not exited:
                    proc.kill()
                    exited = proc.poll() is not None
                return ShellTerminationStatus(
                    exited=exited,
                    tree_cleanup_confirmed=False,
                    output_complete=output_complete,
                    backend="taskkill_fallback",
                    detail=f"taskkill rc={res.returncode}",
                )
            except Exception as e:
                try:
                    proc.kill()
                except Exception:
                    pass
                return ShellTerminationStatus(
                    exited=proc.poll() is not None,
                    tree_cleanup_confirmed=False,
                    output_complete=output_complete,
                    backend="proc_kill_fallback",
                    detail=str(e),
                )

        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            t0 = time.monotonic()
            while time.monotonic() - t0 < timeout:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            if proc.poll() is None:
                os.killpg(pgid, signal.SIGKILL)
            exited = proc.poll() is not None
            return ShellTerminationStatus(
                exited=exited,
                tree_cleanup_confirmed=exited,
                output_complete=output_complete,
                backend="posix_pgid",
            )
        except ProcessLookupError:
            return ShellTerminationStatus(
                exited=True,
                tree_cleanup_confirmed=True,
                output_complete=output_complete,
                backend="posix_pgid",
            )
        except Exception as e:
            try:
                proc.kill()
            except Exception:
                pass
            return ShellTerminationStatus(
                exited=proc.poll() is not None,
                tree_cleanup_confirmed=False,
                output_complete=output_complete,
                backend="proc_kill_fallback",
                detail=str(e),
            )


def _apply_job_extended_limits(win32job: Any, job: Any, cfg: JobContainmentConfig) -> None:
    """套用 Job Object 延伸限制；若記憶體或程序上限遭環境拒絕，降級僅套用 KILL_ON_JOB_CLOSE。"""
    base_info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    basic = base_info["BasicLimitInformation"]
    basic["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

    has_extra_limits = False
    if cfg.active_process_limit is not None:
        flag = getattr(win32job, "JOB_OBJECT_LIMIT_ACTIVE_PROCESS", 0x00000008)
        basic["LimitFlags"] |= flag
        basic["ActiveProcessLimit"] = cfg.active_process_limit
        has_extra_limits = True

    if cfg.memory_limit_bytes is not None:
        flag = getattr(win32job, "JOB_OBJECT_LIMIT_JOB_MEMORY", 0x00000200)
        basic["LimitFlags"] |= flag
        base_info["JobMemoryLimit"] = cfg.memory_limit_bytes
        has_extra_limits = True

    try:
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, base_info)
    except Exception as exc:
        if not has_extra_limits:
            raise
        log.debug("Windows Job Object 延伸資源上限套用失敗，降級僅保留 KILL_ON_JOB_CLOSE：%s", exc)
        fallback_info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        fallback_info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, fallback_info)


def _apply_job_ui_restrictions(win32job: Any, job: Any) -> None:
    """套用 Job Object UI 限制（隔離剪貼簿、桌面、視窗控制代碼與登出操作）。"""
    ui_flags = (
        getattr(win32job, "JOB_OBJECT_UILIMIT_HANDLES", _UI_LIMIT_HANDLES)
        | getattr(win32job, "JOB_OBJECT_UILIMIT_READCLIPBOARD", _UI_LIMIT_READCLIPBOARD)
        | getattr(win32job, "JOB_OBJECT_UILIMIT_WRITECLIPBOARD", _UI_LIMIT_WRITECLIPBOARD)
        | getattr(win32job, "JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS", _UI_LIMIT_SYSTEMPARAMETERS)
        | getattr(win32job, "JOB_OBJECT_UILIMIT_DISPLAYSETTINGS", _UI_LIMIT_DISPLAYSETTINGS)
        | getattr(win32job, "JOB_OBJECT_UILIMIT_GLOBALATOMS", _UI_LIMIT_GLOBALATOMS)
        | getattr(win32job, "JOB_OBJECT_UILIMIT_DESKTOP", _UI_LIMIT_DESKTOP)
        | getattr(win32job, "JOB_OBJECT_UILIMIT_EXITWINDOWS", _UI_LIMIT_EXITWINDOWS)
    )
    info_cls = getattr(win32job, "JobObjectBasicUIRestrictions", 4)
    try:
        win32job.SetInformationJobObject(job, info_cls, ui_flags)
    except Exception as exc:
        log.debug("Windows Job Object UI 隔離套用失敗，略過 UI 限制：%s", exc)


class WindowsJobContainment(ProcessContainmentStrategy):
    """Windows Job Object 行程生命週期、資源與 UI 圍堵策略（非檔案系統或網路沙盒）。"""

    def __init__(self, config: JobContainmentConfig | None = None) -> None:
        self._lock = threading.Lock()
        self._job_handle: Any = None
        self._attached = False
        self._fallback = FallbackTreeContainment()
        self._config = config

    def attach(self, proc: subprocess.Popen) -> None:
        raw_handle = getattr(proc, "_handle", None)
        if not isinstance(raw_handle, int) or raw_handle <= 0:
            return
        cfg = self._config if self._config is not None else load_job_containment_config()
        # shortcut: CREATE_SUSPENDED 與 UpdateProcThreadAttribute(PROC_THREAD_ATTRIBUTE_JOB_LIST)
        # 延至第 3 階段原生行程建立後端實作，以維持 subprocess.Popen 契約與既有測試相容性
        try:
            import win32job

            job = win32job.CreateJobObject(None, "")
            _apply_job_extended_limits(win32job, job, cfg)
            if cfg.ui_restrictions:
                _apply_job_ui_restrictions(win32job, job)
            win32job.AssignProcessToJobObject(job, raw_handle)
            with self._lock:
                self._job_handle = job
                self._attached = True
        except Exception as e:
            log.debug("Windows Job Object 綁定失敗，將降級至 taskkill：%s", e)
            self.cleanup()

    def terminate(
        self,
        proc: subprocess.Popen,
        timeout: float = 0.5,
        *,
        output_complete: bool = False,
    ) -> ShellTerminationStatus:
        with self._lock:
            job_handle = self._job_handle
            attached = self._attached
        if not attached or job_handle is None:
            return self._fallback.terminate(proc, timeout=timeout, output_complete=output_complete)
        try:
            import win32job

            win32job.TerminateJobObject(job_handle, 1)
            t0 = time.monotonic()
            while time.monotonic() - t0 < timeout:
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
            exited = proc.poll() is not None
            return ShellTerminationStatus(
                exited=exited,
                tree_cleanup_confirmed=exited,
                output_complete=output_complete,
                backend="win32_job",
            )
        except Exception as e:
            fb = self._fallback.terminate(proc, timeout=timeout, output_complete=output_complete)
            return ShellTerminationStatus(
                exited=fb.exited,
                tree_cleanup_confirmed=fb.tree_cleanup_confirmed,
                output_complete=output_complete,
                backend=f"win32_job->{fb.backend}",
                detail=str(e),
            )
        finally:
            self.cleanup()

    def cleanup(self) -> None:
        with self._lock:
            handle = self._job_handle
            self._job_handle = None
            self._attached = False
        if handle is not None:
            try:
                import win32api

                win32api.CloseHandle(handle)
            except Exception:
                pass


def create_containment_strategy(job_config: JobContainmentConfig | None = None) -> ProcessContainmentStrategy:
    """依作業系統與 pywin32 可用性建立行程圍堵策略（Factory）。"""
    if sys.platform == "win32":
        try:
            import win32job  # noqa: F401

            return WindowsJobContainment(config=job_config)
        except ImportError:
            pass
    return FallbackTreeContainment()
