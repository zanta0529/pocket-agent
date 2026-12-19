"""CLI 執行工具：依執行政策在本機或受限 Docker 容器執行指令（附使用者確認機制）。

安全設計：
- 預設每次執行前透過 confirm callback 詢問使用者
- 逾時強制終止（預設 60 秒）
- 輸出截斷，避免灌爆 context
"""

import functools
import locale
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from typing import Any, Callable, Literal, Protocol, cast

from pocket_agent.system.constants import (
    DEFAULT_CLI_TIMEOUT_SEC,
    DEFAULT_PROCESS_BUFFER_BYTES,
    DEFAULT_PROCESS_READ_CHUNK_BYTES,
    DEFAULT_SANDBOX_CPU_COUNT,
    DEFAULT_SANDBOX_MEMORY_BYTES,
    DEFAULT_SANDBOX_PIDS_LIMIT,
    DEFAULT_SANDBOX_TMPFS_BYTES,
    DEFAULT_TOOL_OUTPUT_CHARS,
    MAX_CLI_TIMEOUT_SEC,
    SENSITIVE_ENV_EXACT_KEYS,
    SENSITIVE_ENV_PREFIXES,
)
from pocket_agent.system.i18n import t
from pocket_agent.system.permissions import CommandVerdict, classify_command_safety
from pocket_agent.tools.fs_security import escape_external_content_tags, extract_refusal_instruction

log = logging.getLogger("pocket-agent")

# 向後相容別名 (對齊 constants.py)
MAX_OUTPUT = DEFAULT_TOOL_OUTPUT_CHARS  # 回傳給模型的最大字元數 (適合 64k~128k 視窗)
MAX_OUTPUT_BYTES = DEFAULT_PROCESS_BUFFER_BYTES  # 讀取子行程輸出的位元組上限 (1 MB 安全緩衝區)


@functools.lru_cache(maxsize=1)
def _decode_candidates() -> tuple[str, ...]:
    """子行程輸出的候選編碼，依序嘗試（行程生命週期內快取）。

    Windows 上沒有單一正確答案：`type` 一個 UTF-8 檔案吐的是 UTF-8，
    但 dir、ping 這些內建指令吐的是主控台的 OEM 碼頁（正體中文為
    cp950）。先試 UTF-8 是因為誤判風險低——中文的 cp950 位元組序列
    多半不是合法的 UTF-8，會解碼失敗而落到下一個候選。
    """
    candidates = ["utf-8-sig"]  # 同時吃掉 BOM 與無 BOM 的 UTF-8

    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            candidates.append(f"cp{kernel32.GetOEMCP()}")  # 主控台
            candidates.append(f"cp{kernel32.GetACP()}")  # 系統 ANSI
        except Exception:
            pass

    candidates.append(locale.getpreferredencoding(False))

    seen: set[str] = set()
    ordered: list[str] = []
    for enc in candidates:
        key = (enc or "").lower()
        if key and key not in seen:
            seen.add(key)
            ordered.append(enc)
    return tuple(ordered)


def _decode(raw: bytes) -> str:
    """把子行程輸出解成文字；全部失敗才用替代字元硬解。"""
    if not raw:
        return ""
    for enc in _decode_candidates():
        try:
            return raw.decode(enc)
        except (
            UnicodeDecodeError,
            LookupError,
        ):
            continue
    return raw.decode("utf-8", errors="replace")


def _trim_partial_utf8(raw: bytes) -> bytes:
    """截斷輸出時，移除結尾被切斷的 UTF-8 多位元組字元，避免整段被誤判為其他編碼。"""
    for cut in range(4):
        candidate = raw[: len(raw) - cut]
        try:
            candidate.decode("utf-8")
            return candidate
        except UnicodeDecodeError:
            continue
    return raw


SHELL_TOOLS = [
    {
        "type": "function",
        "name": "run_command",
        "description": (
            "依 system.use_sandbox 設定，在本機、WSL 或受限 Docker 容器執行 CLI 指令並回傳輸出。"
            "Docker 模式只掛載目前工作目錄，預設唯讀且停用網路；工作目錄路徑與實際執行政策會在確認時顯示。"
            "適合執行腳本、git 操作、編譯建置或安裝套件等。"
            "【強烈警告】嚴禁使用此工具進行檔案讀寫或目錄搜尋（如 cat、ls、grep、sed、find 等），"
            "若需操作檔案請務必改用原生的 fs 檔案工具。"
            "注意：Windows 本機模式用 cmd.exe 執行（此電腦的群組原則封鎖 PowerShell，"
            "請勿使用 PowerShell 語法）；Docker 模式使用容器內 sh。"
            "危險或不可逆的操作（刪除、覆蓋、對外發送）請先向使用者說明再執行。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要執行的完整指令",
                },
                "cwd": {
                    "type": "string",
                    "description": "工作目錄（省略時用程式目前目錄）",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "逾時秒數（預設 60，最多 600）",
                },
            },
            "required": ["command"],
        },
    },
]


def is_shell_tool(name: str) -> bool:
    return name == "run_command"


def scrub_subprocess_env(
    base_env: dict[str, str] | None = None,
    *,
    extra_allowlist: list[str] | tuple[str, ...] | None = None,
) -> dict[str, str]:
    """複製環境變數並剝除主程序之敏感 API Key／憑證（不分大小寫），避免子行程無意繼承洩漏。"""
    env = dict(base_env if base_env is not None else os.environ)
    allow_upper: set[str] = {str(k).strip().upper() for k in (extra_allowlist or ()) if str(k).strip()}
    try:
        from pocket_agent.system.config import config

        cfg_allow = config.get("system.subprocess_env_allowlist", [])
        if isinstance(cfg_allow, (list, tuple)):
            allow_upper.update(str(k).strip().upper() for k in cfg_allow if str(k).strip())
    except Exception:
        pass

    for key in list(env.keys()):
        key_upper = key.upper()
        if key_upper in allow_upper:
            continue
        if key_upper in SENSITIVE_ENV_EXACT_KEYS or key_upper.startswith(SENSITIVE_ENV_PREFIXES):
            env.pop(key, None)
    return env


@dataclass(frozen=True)
class ShellConfirmationContext:
    """Shell 確認資料：原始命令供權限評估，顯示文字供使用者審閱。"""

    raw_command: str
    display_text: str


class ShellConfirmationHandler(Protocol):
    """同時支援一般命令確認與顯示執行上下文的確認回呼介面。"""

    def __call__(self, prompt: str) -> Any: ...

    def confirm_shell(self, command: str, display_text: str) -> Any: ...


_ShellConfirmCallback = Callable[[str], Any] | ShellConfirmationHandler


@dataclass(frozen=True)
class ShellTerminationStatus:
    """子行程終止與程序樹清理結果契約。"""

    exited: bool
    tree_cleanup_confirmed: bool
    output_complete: bool
    backend: str
    detail: str = ""


class _ProcessContainmentStrategy(ABC):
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


class _FallbackTreeContainment(_ProcessContainmentStrategy):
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


class _WindowsJobContainment(_ProcessContainmentStrategy):
    """Windows Job Object 行程生命週期管理（僅負責行程樹清理，非檔案或網路沙盒）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job_handle: Any = None
        self._attached = False
        self._fallback = _FallbackTreeContainment()

    def attach(self, proc: subprocess.Popen) -> None:
        raw_handle = getattr(proc, "_handle", None)
        if not isinstance(raw_handle, int) or raw_handle <= 0:
            return
        try:
            import win32job

            job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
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


def _create_containment_strategy() -> _ProcessContainmentStrategy:
    """依作業系統與 pywin32 可用性建立行程圍堵策略（Factory）。"""
    if sys.platform == "win32":
        try:
            import win32job  # noqa: F401

            return _WindowsJobContainment()
        except ImportError:
            pass
    return _FallbackTreeContainment()


_active_shell_procs: set[subprocess.Popen] = set()
_active_proc_strategies: dict[subprocess.Popen, _ProcessContainmentStrategy] = {}
_active_sandbox_containers: dict[subprocess.Popen, str] = {}
_sandbox_cleanup_lock = threading.Lock()
_sandbox_cleanup_results: dict[subprocess.Popen, bool] = {}
_shell_proc_lock = threading.Lock()
_shell_cancel_generation: int = 0


def _cleanup_sandbox_container(proc: subprocess.Popen) -> bool | None:
    """終止 Docker CLI 後，明確移除仍在執行的單次容器；非 Docker 工作回傳 None。"""
    with _sandbox_cleanup_lock:
        if proc in _sandbox_cleanup_results:
            return _sandbox_cleanup_results[proc]
        with _shell_proc_lock:
            container_name = _active_sandbox_containers.get(proc)
        if not container_name:
            return None

        kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "timeout": 5,
            "env": scrub_subprocess_env(),
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            result = subprocess.run(["docker", "rm", "--force", container_name], **kwargs)
            cleanup_confirmed = result.returncode == 0
        except Exception as e:
            log.warning("Docker 沙盒容器清理未確認（%s）：%s", container_name, e)
            cleanup_confirmed = False
        _sandbox_cleanup_results[proc] = cleanup_confirmed
        return cleanup_confirmed


def _terminate_process_tree(
    proc: subprocess.Popen,
    strategy: _ProcessContainmentStrategy,
    timeout: float = 0.5,
    *,
    output_complete: bool = False,
) -> ShellTerminationStatus:
    """終止本機行程樹與可能脫離 Docker CLI 的容器，回報完整清理結果。"""
    status = strategy.terminate(proc, timeout=timeout, output_complete=output_complete)
    container_cleanup = _cleanup_sandbox_container(proc)
    if container_cleanup is False:
        return replace(
            status,
            tree_cleanup_confirmed=False,
            backend=f"{status.backend}+docker_cleanup_unconfirmed",
            detail="Docker sandbox container cleanup could not be confirmed",
        )
    return status


def _kill_proc_tree(
    proc: subprocess.Popen,
    timeout: float = 0.5,
    *,
    output_complete: bool = False,
) -> ShellTerminationStatus:
    """終止子行程及其整個行程樹，回傳結構化清理狀態契約。"""
    with _shell_proc_lock:
        strategy = _active_proc_strategies.get(proc)
    if strategy is None:
        strategy = _FallbackTreeContainment()
    return _terminate_process_tree(proc, strategy, timeout=timeout, output_complete=output_complete)


def interrupt_active_shell_processes_with_status() -> tuple[int, list[ShellTerminationStatus]]:
    """強制終止所有目前執行中的 Shell 子行程樹，並回傳各行程的清理狀態契約。"""
    global _shell_cancel_generation
    statuses: list[ShellTerminationStatus] = []
    with _shell_proc_lock:
        _shell_cancel_generation += 1
        items = [(p, _active_proc_strategies.get(p) or _FallbackTreeContainment()) for p in _active_shell_procs]

    for proc, strategy in items:
        try:
            statuses.append(_terminate_process_tree(proc, strategy, output_complete=False))
        except Exception as e:
            statuses.append(
                ShellTerminationStatus(
                    exited=proc.poll() is not None,
                    tree_cleanup_confirmed=False,
                    output_complete=False,
                    backend="error",
                    detail=str(e),
                )
            )

    time.sleep(0.05)
    with _shell_proc_lock:
        for p in list(_active_shell_procs):
            if p.poll() is not None:
                _active_shell_procs.discard(p)
                strat = _active_proc_strategies.pop(p, None)
                _active_sandbox_containers.pop(p, None)
                if strat is not None:
                    strat.cleanup()

    if statuses:
        log.warning("已嘗試終止 %d 個進行中的 Shell 子行程樹", len(statuses))
    return len(statuses), statuses


def interrupt_active_shell_processes() -> int:
    """強制終止所有目前執行中的 Shell 子進程樹，防止取消後背景繼續執行。"""
    count, _ = interrupt_active_shell_processes_with_status()
    return count


def _evaluate_shell_confirmation(
    confirm: _ShellConfirmCallback | None,
    confirm_prompt: str | ShellConfirmationContext,
    start_generation: int,
) -> str | None:
    """執行指令確認回呼，僅當回傳 True 且期間未取消時放行（回傳 None），否則回傳拒絕或取消訊息。"""
    if confirm is not None:
        try:
            if isinstance(confirm_prompt, ShellConfirmationContext):
                confirm_shell = getattr(type(confirm), "confirm_shell", None)
                if callable(confirm_shell):
                    contextual_confirm = cast(ShellConfirmationHandler, confirm)
                    allowed = contextual_confirm.confirm_shell(
                        confirm_prompt.raw_command,
                        confirm_prompt.display_text,
                    )
                else:
                    allowed = confirm(confirm_prompt.raw_command)
            else:
                allowed = confirm(confirm_prompt)
        except Exception:
            log.exception("CLI confirm callback 失敗")
            allowed = False
    else:
        allowed = False

    if _shell_cancel_generation != start_generation:
        return t("shell_tool.cancelled_before_exec")
    if allowed is True:
        return None

    custom_inst = extract_refusal_instruction(allowed)
    if custom_inst:
        return t("shell_tool.refused_with_instruction", instruction=custom_inst)
    return t("shell_tool.refused_generic")


def _resolve_timeout_sec(raw_timeout: Any) -> int:
    """將 timeout_sec 安全轉換並夾限於 [1, MAX_CLI_TIMEOUT_SEC] 區間。"""
    if raw_timeout is None or raw_timeout == "":
        return DEFAULT_CLI_TIMEOUT_SEC
    try:
        val = int(raw_timeout)
    except TypeError, ValueError:
        return DEFAULT_CLI_TIMEOUT_SEC
    if val <= 0:
        return DEFAULT_CLI_TIMEOUT_SEC
    return max(1, min(val, MAX_CLI_TIMEOUT_SEC))


@dataclass(frozen=True)
class ShellExecutionPlan:
    """Shell 執行後端產生的具名命令、工作目錄與確認政策資料。"""

    command: str | list[str]
    use_shell: bool
    container_name: str | None
    backend: Literal["local", "wsl", "docker"]
    access: Literal["unrestricted", "workspace-visible", "read-only", "workspace-write"]
    network: Literal["host", "wsl-network", "none", "bridge"]
    popen_cwd: str | None


_SandboxCommandBuilder = Callable[[str, str | None, Any], ShellExecutionPlan]


def _build_local_execution_plan(command: str, cwd: str | None, _: Any) -> ShellExecutionPlan:
    """建立未隔離的本機 Shell 執行計畫。"""
    return ShellExecutionPlan(
        command=command,
        use_shell=True,
        container_name=None,
        backend="local",
        access="unrestricted",
        network="host",
        popen_cwd=cwd,
    )


def _build_wsl_execution_plan(command: str, cwd: str | None, _: Any) -> ShellExecutionPlan:
    """建立 WSL 相容執行計畫；此模式不視為安全沙盒。"""
    return ShellExecutionPlan(
        command=["wsl", "--", "sh", "-c", command],
        use_shell=False,
        container_name=None,
        backend="wsl",
        access="workspace-visible",
        network="wsl-network",
        popen_cwd=cwd,
    )


def _build_docker_execution_plan(command: str, cwd: str | None, config: Any) -> ShellExecutionPlan:
    """建立含唯讀根目錄、受限掛載與資源上限的單次 Docker 容器執行計畫。"""
    raw_access = config.get("system.sandbox_access", "read-only")
    access = str(raw_access).strip().lower() if isinstance(raw_access, str) else ""
    if access not in {"read-only", "workspace-write"}:
        raise ValueError(t("shell_tool.invalid_sandbox_access", access=raw_access))
    access_policy = cast(Literal["read-only", "workspace-write"], access)

    raw_network = config.get("system.sandbox_network", "none")
    network = str(raw_network).strip().lower() if isinstance(raw_network, str) else ""
    if network not in {"none", "bridge"}:
        raise ValueError(t("shell_tool.invalid_sandbox_network", network=raw_network))
    network_policy = cast(Literal["none", "bridge"], network)

    raw_image = config.get("system.sandbox_image", "pocket-agent-sandbox:python314")
    image = str(raw_image).strip() if isinstance(raw_image, str) else ""
    if not image or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*", image):
        raise ValueError(t("shell_tool.invalid_sandbox_image"))

    host_workspace = os.path.realpath(cwd or os.getcwd())
    if "," in host_workspace:
        raise ValueError(t("shell_tool.invalid_sandbox_workspace", cwd=host_workspace))

    container_name = f"pocket-agent-{uuid.uuid4().hex[:12]}"
    mount = f"type=bind,source={host_workspace},target=/workspace"
    if access_policy == "read-only":
        mount += ",readonly"

    uid = getattr(os, "getuid", lambda: 1000)()
    gid = getattr(os, "getgid", lambda: 1000)()
    if uid == 0:
        uid = 65532
    if gid == 0:
        gid = 65532

    docker_args = [
        "docker",
        "run",
        "--pull=never",
        "--rm",
        "--init",
        "--name",
        container_name,
        "--network",
        network_policy,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit",
        str(DEFAULT_SANDBOX_PIDS_LIMIT),
        "--memory",
        f"{DEFAULT_SANDBOX_MEMORY_BYTES // (1024 * 1024)}m",
        "--cpus",
        str(DEFAULT_SANDBOX_CPU_COUNT),
        "--tmpfs",
        f"/tmp:rw,noexec,nosuid,size={DEFAULT_SANDBOX_TMPFS_BYTES}",
        "--mount",
        mount,
        "--workdir",
        "/workspace",
        "--user",
        f"{uid}:{gid}",
        image,
        "sh",
        "-c",
        command,
    ]
    return ShellExecutionPlan(
        command=docker_args,
        use_shell=False,
        container_name=container_name,
        backend="docker",
        access=access_policy,
        network=network_policy,
        popen_cwd=None,
    )


_SANDBOX_COMMAND_BUILDERS: dict[str, _SandboxCommandBuilder] = {
    "none": _build_local_execution_plan,
    "wsl": _build_wsl_execution_plan,
    "docker": _build_docker_execution_plan,
}


def _create_execution_plan(command: str, cwd: str | None) -> ShellExecutionPlan:
    """依設定透過後端 Strategy 表建立命令執行計畫；無效模式一律拒絕。"""
    from pocket_agent.system.config import config

    raw_mode = config.get("system.use_sandbox", "none")
    if not isinstance(raw_mode, str) or not raw_mode.strip():
        raise ValueError(t("shell_tool.invalid_sandbox_mode", mode=raw_mode))
    sandbox_mode = raw_mode.strip().lower()
    builder = _SANDBOX_COMMAND_BUILDERS.get(sandbox_mode)
    if builder is None:
        raise ValueError(t("shell_tool.invalid_sandbox_mode", mode=sandbox_mode))
    return builder(command, cwd, config)


def call_shell_tool(name: str, args: dict, confirm: _ShellConfirmCallback | None = None) -> str:
    """執行指令並回傳結果字串。confirm(command) 回傳 False 時拒絕執行。

    這是阻塞呼叫，core 端請用 asyncio.to_thread 包起來跑。
    """
    command = str(args.get("command", "")).strip()
    if not command:
        return f"[ERROR] {t('shell_tool.empty_command')}"

    safety = classify_command_safety(command)
    if safety.verdict == CommandVerdict.BLOCKED:
        log.warning("SECURITY BLOCK: 嘗試執行毀滅性指令被系統底線攔截 (%s) -> %s", safety.reason, command)
        return f"[ERROR] {t('shell_tool.security_floor_blocked', reason=safety.reason, command=command)}"

    cwd = args.get("cwd") or None
    if cwd and not os.path.isdir(cwd):
        return f"[ERROR] {t('shell_tool.invalid_cwd', cwd=cwd)}"
    host_cwd = os.path.realpath(cwd or os.getcwd())

    try:
        execution_plan = _create_execution_plan(command, cwd)
    except ValueError as e:
        return f"[ERROR] {e}"

    backend_key = {
        "local": "shell_tool.execution_backend_local",
        "wsl": "shell_tool.execution_backend_wsl",
        "docker": "shell_tool.execution_backend_docker",
    }[execution_plan.backend]
    access_key = {
        "unrestricted": "shell_tool.execution_access_unrestricted",
        "workspace-visible": "shell_tool.execution_access_workspace-visible",
        "read-only": "shell_tool.execution_access_read-only",
        "workspace-write": "shell_tool.execution_access_workspace-write",
    }[execution_plan.access]
    network_key = {
        "host": "shell_tool.execution_network_host",
        "wsl-network": "shell_tool.execution_network_wsl-network",
        "none": "shell_tool.execution_network_none",
        "bridge": "shell_tool.execution_network_bridge",
    }[execution_plan.network]
    context = t(
        "shell_tool.confirm_execution_context",
        backend=t(backend_key),
        cwd=host_cwd,
        access=t(access_key),
        network=t(network_key),
    )
    display_command = command
    if safety.verdict == CommandVerdict.CAUTION:
        localized_reason = t(safety.reason_key) if safety.reason_key else safety.reason
        display_command = t("confirmation.git_caution_banner", reason=localized_reason, command=command)
    confirm_prompt = ShellConfirmationContext(command, f"{context}\n{display_command}")

    start_generation = _shell_cancel_generation
    refusal = _evaluate_shell_confirmation(confirm, confirm_prompt, start_generation)
    if refusal is not None:
        return refusal

    timeout = _resolve_timeout_sec(args.get("timeout_sec"))

    # GUI 程式底下跑 console 指令不要閃出黑視窗
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

    log.debug("CLI run (%s): %s", execution_plan.backend, command)

    try:
        kwargs: dict[str, Any] = {
            "shell": execution_plan.use_shell,
            "cwd": execution_plan.popen_cwd,
            "env": scrub_subprocess_env(),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = creationflags
        else:
            kwargs["start_new_session"] = True

        with _shell_proc_lock:
            if _shell_cancel_generation != start_generation:
                return t("shell_tool.cancelled_before_exec")
            proc = subprocess.Popen(execution_plan.command, **kwargs)
            strategy = _create_containment_strategy()
            strategy.attach(proc)
            _active_shell_procs.add(proc)
            _active_proc_strategies[proc] = strategy
            if execution_plan.container_name:
                _active_sandbox_containers[proc] = execution_plan.container_name

        # 累積原始位元組，結束後一次解碼，避免多位元組字元被分段切斷而誤判編碼
        output_buf = bytearray()
        truncated = [False]
        truncation_termination: list[ShellTerminationStatus | None] = [None]

        def reader_thread() -> None:
            while True:
                try:
                    buf = proc.stdout.read(DEFAULT_PROCESS_READ_CHUNK_BYTES)
                except ValueError, OSError:
                    break  # stdout 已被關閉
                if not buf:
                    break
                output_buf.extend(buf)
                if len(output_buf) > MAX_OUTPUT_BYTES:
                    truncated[0] = True
                    truncation_termination[0] = _kill_proc_tree(proc)
                    break

        t_reader = threading.Thread(target=reader_thread, daemon=True)
        t_reader.start()

        def collect_output() -> str:
            raw = bytes(output_buf[:MAX_OUTPUT_BYTES]) if truncated[0] else bytes(output_buf)
            if truncated[0]:
                raw = _trim_partial_utf8(raw)
            text = escape_external_content_tags(_decode(raw))
            if len(text) > MAX_OUTPUT:
                text = text[:MAX_OUTPUT]
                truncated[0] = True
            if truncated[0]:
                text += t("shell_tool.output_truncated_notice", max_chars=MAX_OUTPUT)
                term_status = truncation_termination[0]
                if term_status is not None and (not term_status.exited or not term_status.tree_cleanup_confirmed):
                    text += t("shell_tool.termination_unconfirmed_notice", backend=term_status.backend)
            return text.strip()

        try:
            proc.wait(timeout=timeout)
            t_reader.join(timeout=1.0)
        except subprocess.TimeoutExpired:
            term_status = _kill_proc_tree(proc, output_complete=False)
            try:
                proc.stdout.close()
            except Exception:
                pass
            t_reader.join(timeout=0.5)
            partial = collect_output()
            if term_status.exited and term_status.tree_cleanup_confirmed:
                err_body = t("shell_tool.timeout_confirmed", timeout=timeout)
            elif term_status.exited:
                err_body = t("shell_tool.timeout_tree_unconfirmed", timeout=timeout, backend=term_status.backend)
            else:
                err_body = t("shell_tool.timeout_exit_unconfirmed", timeout=timeout, backend=term_status.backend)
            message = f"[ERROR] {err_body}"
            if partial:
                message += f"\n{t('shell_tool.partial_output_header')}\n{partial}"
            return message
        finally:
            with _shell_proc_lock:
                _active_shell_procs.discard(proc)
                strat = _active_proc_strategies.pop(proc, None)
                _active_sandbox_containers.pop(proc, None)
            with _sandbox_cleanup_lock:
                _sandbox_cleanup_results.pop(proc, None)
            if strat is not None:
                strat.cleanup()
            try:
                proc.stdout.close()
            except Exception:
                pass
            if t_reader.is_alive():
                t_reader.join(timeout=0.2)
    except Exception as e:
        return f"[ERROR] {e}"

    output = collect_output() or t("shell_tool.no_output")

    return f"exit code: {proc.returncode}\n{output}"
