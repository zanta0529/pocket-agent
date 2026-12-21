"""Hooks：生命週期自動化，在特定事件自動執行 CLI 指令。

設定存 ~/.pocket-agent/hooks.json：
    [
      {"name": "自動commit", "event": "after_response", "command": "git add -A && git commit -m auto"}
    ]

支援的事件：
    before_send    送出使用者訊息前     env: POCKETAGENT_USER_INPUT
    after_response 收到完整回覆後       env: POCKETAGENT_USER_INPUT, POCKETAGENT_REPLY
    before_tool    每次工具呼叫前       env: POCKETAGENT_TOOL_NAME, POCKETAGENT_TOOL_ARGS, POCKETAGENT_FILE
    after_tool     每次工具呼叫後       env: POCKETAGENT_TOOL_NAME, POCKETAGENT_TOOL_RESULT, POCKETAGENT_FILE

可選欄位：
    match_tools    list[str] | str      限符合工具名稱（含剝除 mcp__<server>__ 後之原名）
    match_paths    list[str] | str      限符合檔案路徑 glob（無路徑工具不觸發）
    blocking       bool                 before_tool / before_send 非零結束碼時否決執行並回報原因
    inject_output  bool                 after_tool 將非空輸出包裹於 <hook-output> 回饋給模型
    timeout        int | float          單一 Hook 逾時秒數（預設 30 秒）
"""

import fnmatch
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pocket_agent.core.cancellation import OperationCancelled, check_cancelled, current_scope
from pocket_agent.system import paths
from pocket_agent.system.constants import (
    DEFAULT_HOOK_TIMEOUT_SEC,
    DEFAULT_PROCESS_READ_CHUNK_BYTES,
    HOOK_ENV_LIMIT_POSIX,
    HOOK_ENV_LIMIT_WINDOWS,
    HOOK_OUTPUT_MAX_CHARS,
    HOOK_PIPE_CAPTURE_MAX_BYTES,
)
from pocket_agent.system.env_guard import scrub_subprocess_env
from pocket_agent.system.process_containment import ProcessContainmentStrategy, create_containment_strategy

log = logging.getLogger("pocket-agent")

HOOKS_PATH = Path.home() / ".pocket-agent" / "hooks.json"
_INITIAL_HOOKS_PATH = HOOKS_PATH

EVENTS = ("before_send", "after_response", "before_tool", "after_tool")

_HOOK_TIMEOUT = DEFAULT_HOOK_TIMEOUT_SEC
_ORIG_SUBPROCESS_RUN = subprocess.run


def _resolve_hooks_path() -> Path:
    """動態解析 hooks.json 路徑（保留對 HOOKS_PATH 的測試覆寫相容性）。"""
    if HOOKS_PATH != _INITIAL_HOOKS_PATH:
        return HOOKS_PATH
    return paths.user_dir() / "hooks.json"


@dataclass(frozen=True)
class HookExecutionResult:
    """生命週期 Hook 執行鏈彙整結果（Chain of Responsibility）。"""

    blocked: bool = False
    block_reason: str = ""
    blocked_by: str = ""
    injected_outputs: tuple[str, ...] = ()

    def format_injected_block(self, event: str) -> str:
        """將需回饋給模型的 Hook 輸出格式化為有界 <hook-output> 區塊。"""
        if not self.injected_outputs:
            return ""
        joined = "\n\n".join(self.injected_outputs)
        if len(joined) > HOOK_OUTPUT_MAX_CHARS:
            joined = joined[:HOOK_OUTPUT_MAX_CHARS] + "\n... [hook output truncated]"
        return f'<hook-output event="{event}">\n{joined}\n</hook-output>'


def load_hooks() -> list[dict]:
    hooks_path = _resolve_hooks_path()
    if hooks_path.exists():
        try:
            data = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            log.exception("hooks.json 解析失敗")
    return []


def save_hooks(hooks: list[dict]) -> None:
    hooks_path = _resolve_hooks_path()
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    hooks_path.write_text(
        json.dumps(hooks, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _normalize_str_patterns(raw: Any) -> list[str]:
    if isinstance(raw, str):
        val = raw.strip()
        return [val] if val else []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item or "").strip()]
    return []


def _extract_tool_file_path(context: dict[str, Any]) -> str:
    explicit = str(context.get("file") or "").strip()
    if explicit:
        return explicit
    raw_args = context.get("tool_args")
    if isinstance(raw_args, dict):
        parsed = raw_args
    elif isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
        except Exception:
            return ""
    else:
        return ""
    if not isinstance(parsed, dict):
        return ""
    for key in ("path", "target_file", "file", "filename"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _strip_mcp_prefix(tool_name: str) -> str:
    if tool_name.startswith("mcp__") and "__" in tool_name[5:]:
        return tool_name.split("__", 2)[2]
    return tool_name


def _matches_path_pattern(file_path: str, patterns: list[str]) -> bool:
    raw_norm = file_path.replace("\\", "/")
    candidates = {raw_norm, Path(file_path).name}
    try:
        resolved = Path(file_path).expanduser().resolve(strict=False)
        cwd = Path.cwd().resolve(strict=False)
        if resolved.is_relative_to(cwd):
            candidates.add(resolved.relative_to(cwd).as_posix())
        candidates.add(resolved.as_posix())
    except Exception:
        pass

    for pat in patterns:
        norm_pat = pat.replace("\\", "/")
        alt_pat = norm_pat[3:] if norm_pat.startswith("**/") else None
        for cand in candidates:
            if fnmatch.fnmatch(cand, norm_pat):
                return True
            if alt_pat and fnmatch.fnmatch(cand, alt_pat):
                return True
    return False


def _hook_matches(hook: dict, event: str, context: dict[str, Any]) -> bool:
    if event in ("before_tool", "after_tool"):
        tool_patterns = _normalize_str_patterns(hook.get("match_tools"))
        if tool_patterns:
            t_name = str(context.get("tool_name") or "").strip()
            raw_name = _strip_mcp_prefix(t_name)
            if t_name not in tool_patterns and raw_name not in tool_patterns:
                return False

        path_patterns = _normalize_str_patterns(hook.get("match_paths"))
        if path_patterns:
            file_path = _extract_tool_file_path(context)
            if not file_path or not _matches_path_pattern(file_path, path_patterns):
                return False
    return True


def _truncate_json_leaves(obj: Any, max_str_len: int) -> Any:
    if isinstance(obj, str):
        return obj[:max_str_len] + "…" if len(obj) > max_str_len else obj
    if isinstance(obj, list):
        return [_truncate_json_leaves(item, max_str_len) for item in obj[:20]]
    if isinstance(obj, dict):
        return {k: _truncate_json_leaves(v, max_str_len) for k, v in obj.items()}
    return obj


def _build_hook_env(event: str, context: dict[str, Any] | None) -> dict[str, str]:
    limit = HOOK_ENV_LIMIT_WINDOWS if sys.platform == "win32" else HOOK_ENV_LIMIT_POSIX
    env = scrub_subprocess_env()
    env["POCKETAGENT_HOOK_EVENT"] = event
    env["POCKETAGENT_CWD"] = str(Path.cwd())

    ctx = dict(context or {})
    if "file" not in ctx and event in ("before_tool", "after_tool"):
        inferred_file = _extract_tool_file_path(ctx)
        if inferred_file:
            ctx["file"] = inferred_file

    truncated = False
    for key, value in ctx.items():
        env_key = f"POCKETAGENT_{key.upper()}"
        raw_str = str(value)
        if len(raw_str) <= limit:
            env[env_key] = raw_str
            continue

        truncated = True
        if key == "tool_args":
            try:
                parsed = json.loads(raw_str)
                shrunk = json.dumps(_truncate_json_leaves(parsed, 256), ensure_ascii=False)
                if len(shrunk) <= limit:
                    env[env_key] = shrunk
                    continue
            except Exception:
                pass
            # JSON 結構仍超過平台環境變數上限時略過該鍵，避免損毀 JSON 語法
            continue
        env[env_key] = raw_str[: max(1, limit - 20)] + "... [truncated]"

    if truncated:
        env["POCKETAGENT_HOOK_CONTEXT_TRUNCATED"] = "true"
    return env


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


_DEFAULT_KILL_PROCESS_TREE = _kill_process_tree


def _truncate_hook_text(text: str, max_chars: int | None = None) -> str:
    limit = HOOK_OUTPUT_MAX_CHARS if max_chars is None else max_chars
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    suffix = "\n... [hook output truncated]"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def _drain_hook_pipe(pipe: Any, buf: bytearray, max_bytes: int, truncated_flag: list[bool]) -> None:
    if pipe is None:
        return
    while True:
        try:
            chunk = pipe.read(DEFAULT_PROCESS_READ_CHUNK_BYTES)
        except ValueError, OSError:
            break
        if not chunk:
            break
        raw = chunk.encode("utf-8", "replace") if isinstance(chunk, str) else bytes(chunk)
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(raw[:remaining])
        if len(raw) > max(0, remaining):
            truncated_flag[0] = True


def _cleanup_hook_proc(
    proc: Any,
    threads: tuple[threading.Thread, ...],
    strategy: ProcessContainmentStrategy | None = None,
) -> None:
    if _kill_process_tree is _DEFAULT_KILL_PROCESS_TREE and strategy is not None:
        strategy.terminate(proc)
    else:
        _kill_process_tree(proc)
    for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass
    for th in threads:
        if th.is_alive():
            th.join(timeout=0.5)
    try:
        proc.wait(timeout=1.0)
    except Exception:
        pass


def _run_hook_subprocess(command: str, env: dict[str, str], timeout: float) -> tuple[int, str, str]:
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc_res = subprocess.run(
            command,
            shell=True,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        rc = getattr(proc_res, "returncode", 0)
        out = getattr(proc_res, "stdout", "")
        err = getattr(proc_res, "stderr", "")
        return (
            rc if isinstance(rc, int) else 0,
            out if isinstance(out, str) else "",
            err if isinstance(err, str) else "",
        )

    popen_kwargs: dict[str, Any] = {
        "shell": True,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(command, **popen_kwargs)
    strategy = create_containment_strategy()
    strategy.attach(proc)
    out_buf = bytearray()
    err_buf = bytearray()
    out_trunc = [False]
    err_trunc = [False]
    t_out = threading.Thread(
        target=_drain_hook_pipe,
        args=(proc.stdout, out_buf, HOOK_PIPE_CAPTURE_MAX_BYTES, out_trunc),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_hook_pipe,
        args=(proc.stderr, err_buf, HOOK_PIPE_CAPTURE_MAX_BYTES, err_trunc),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(0.05, float(timeout))
    try:
        while True:
            scope = current_scope.get()
            if scope is not None and scope.cancelled.is_set():
                _cleanup_hook_proc(proc, (t_out, t_err), strategy=strategy)
                raise OperationCancelled("Hook 執行中已取消")
            if proc.poll() is not None:
                break
            if time.monotonic() >= deadline:
                _cleanup_hook_proc(proc, (t_out, t_err), strategy=strategy)
                raise subprocess.TimeoutExpired(command, timeout)
            time.sleep(0.05)

        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
    finally:
        strategy.cleanup()
        for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    stdout_text = bytes(out_buf).decode("utf-8", "replace")
    stderr_text = bytes(err_buf).decode("utf-8", "replace")
    if out_trunc[0]:
        stdout_text += "\n... [hook stdout truncated]"
    if err_trunc[0]:
        stderr_text += "\n... [hook stderr truncated]"
    return proc.returncode or 0, stdout_text, stderr_text


def run_hooks_with_result(event: str, context: dict[str, Any] | None = None) -> HookExecutionResult:
    """執行符合事件與過濾條件之 Hook，支援 blocking 否決與 after_tool 輸出回饋。"""
    ctx = dict(context or {})
    hooks = [h for h in load_hooks() if h.get("event") == event and h.get("command") and _hook_matches(h, event, ctx)]
    if not hooks:
        return HookExecutionResult()

    env = _build_hook_env(event, ctx)
    injected: list[str] = []
    can_veto = event in ("before_tool", "before_send")

    for hook in hooks:
        check_cancelled()
        name = str(hook.get("name") or hook.get("command") or "?")
        is_blocking = bool(hook.get("blocking")) and can_veto
        inject_out = bool(hook.get("inject_output")) and event == "after_tool"
        try:
            timeout = float(hook.get("timeout") or _HOOK_TIMEOUT)
        except TypeError, ValueError:
            timeout = float(_HOOK_TIMEOUT)

        try:
            rc, stdout, stderr = _run_hook_subprocess(str(hook["command"]), env, timeout)
            log.info("hook 執行：%s [%s] rc=%d", name, event, rc)
            if rc != 0 and is_blocking:
                reason = _truncate_hook_text(stdout.strip() or stderr.strip() or f"Hook exited with code {rc}")
                return HookExecutionResult(
                    blocked=True,
                    block_reason=reason,
                    blocked_by=name,
                    injected_outputs=tuple(injected),
                )
            if inject_out:
                combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
                if combined:
                    prefix = f"[{name} exit={rc}]\n" if rc != 0 else f"[{name}]\n"
                    remaining_budget = HOOK_OUTPUT_MAX_CHARS - sum(len(item) for item in injected)
                    bounded = _truncate_hook_text(prefix + combined, max_chars=remaining_budget)
                    if bounded:
                        injected.append(bounded)
        except OperationCancelled:
            raise
        except Exception as e:
            log.error("hook 失敗 %s [%s]: %s", name, event, e)
            if is_blocking:
                return HookExecutionResult(
                    blocked=True,
                    block_reason=_truncate_hook_text(f"Hook execution failed: {e}"),
                    blocked_by=name,
                    injected_outputs=tuple(injected),
                )

    return HookExecutionResult(injected_outputs=tuple(injected))


def run_hooks(event: str, context: dict | None = None) -> None:
    """執行某事件的所有 hook（向下相容介面）。阻塞呼叫，core 端請用 to_thread 包起來。"""
    run_hooks_with_result(event, context)
