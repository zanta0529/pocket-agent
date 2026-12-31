import asyncio
import logging
import shutil
import sys
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Callable

from pocket_agent.extensions.mcp_secrets import ConnPromptResult, SecretPersistResult
from pocket_agent.frontend.base import FrontendStrategy

log = logging.getLogger("pocket-agent")

if TYPE_CHECKING:
    from pocket_agent.core.agent import Agent
    from pocket_agent.frontend.cli.commands import CommandResult
    from pocket_agent.frontend.cli.input import CliInput
    from pocket_agent.frontend.cli.render import CliRenderer
    from pocket_agent.frontend.cli.state import CliState


def _prompt_mcp_conn_params(
    renderer: "CliRenderer",
    server_name: str,
    missing_keys: list[str],
) -> ConnPromptResult:
    """依核心註冊之 ConnParamSpec 規格向使用者收集缺少的 MCP 連線參數。"""
    from rich.prompt import Confirm, Prompt

    from pocket_agent.extensions.mcp import get_conn_param_spec
    from pocket_agent.frontend.cli.render import reset_live_render_shape
    from pocket_agent.system.i18n import t

    status = renderer._active_status
    if status:
        status.stop()
        reset_live_render_shape(status)

    has_keyring_param = any(get_conn_param_spec(k).supports_keyring for k in missing_keys)
    header_key = "cli.mcp_conn_prompt_keyring" if has_keyring_param else "cli.mcp_conn_prompt"

    renderer._ensure_newline()
    renderer.console.print()
    renderer.message(
        t(header_key, server_name=server_name),
        "bold cyan",
    )
    collected: dict[str, str] = {}
    save_keys: set[str] = set()
    try:
        for key in missing_keys:
            spec = get_conn_param_spec(key)
            ask_kwargs: dict = {"password": spec.is_secret, "console": renderer.console}
            if spec.default is not None:
                ask_kwargs["default"] = spec.default
            val = Prompt.ask(f"[bold yellow]  {spec.label}[/bold yellow]", **ask_kwargs)
            clean_val = val if spec.is_secret else val.strip()
            collected[key] = clean_val
            if spec.supports_keyring and clean_val.strip():
                should_save = Confirm.ask(
                    f"[bold yellow]  {t('cli.mcp_save_to_keyring_prompt', label=spec.label)}[/bold yellow]",
                    default=False,
                    console=renderer.console,
                )
                if should_save:
                    save_keys.add(key)
        return ConnPromptResult(values=collected, save_to_keyring=frozenset(save_keys))
    except EOFError, KeyboardInterrupt:
        return ConnPromptResult(values=collected, save_to_keyring=frozenset(save_keys))
    finally:
        if status:
            reset_live_render_shape(status)
            status.start()


def _prompt_mcp_vault_unlock(
    renderer: "CliRenderer",
    _server_name: str,
    unlock_fn: Callable[[str], bool],
) -> bool:
    """暫停 Spinner 並引導使用者輸入主密碼以解鎖既有 JWE 加密庫。"""
    from rich.prompt import Prompt

    from pocket_agent.frontend.cli.render import reset_live_render_shape
    from pocket_agent.system.constants import CLI_MAX_AUTH_RETRIES
    from pocket_agent.system.i18n import t

    status = getattr(renderer, "_active_status", None)
    if status:
        status.stop()
        reset_live_render_shape(status)
    renderer._ensure_newline()
    try:
        renderer.message(t("provider_setup.vault_locked"), "yellow")
        for _ in range(CLI_MAX_AUTH_RETRIES):
            pwd = Prompt.ask(
                t("provider_setup.master_password_prompt"),
                password=True,
                console=renderer.console,
            )
            if unlock_fn(pwd):
                renderer.message(t("provider_setup.unlock_success"), "green")
                return True
            renderer.message(t("provider_setup.unlock_failed"), "red")
        return False
    except EOFError, KeyboardInterrupt:
        return False
    finally:
        if status:
            reset_live_render_shape(status)
            status.start()


def _prompt_mcp_vault_create(renderer: "CliRenderer", _server_name: str) -> str | None:
    """暫停 Spinner 並引導使用者建立 JWE 加密庫主密碼（原生 Keyring 不可用時）。"""
    from rich.prompt import Prompt

    from pocket_agent.frontend.cli.render import reset_live_render_shape
    from pocket_agent.system.i18n import t

    status = getattr(renderer, "_active_status", None)
    if status:
        status.stop()
        reset_live_render_shape(status)
    renderer._ensure_newline()
    try:
        renderer.message(t("provider_setup.vault_creating"), "yellow")
        while True:
            pwd1 = Prompt.ask(
                t("provider_setup.set_master_password"),
                password=True,
                console=renderer.console,
            )
            pwd2 = Prompt.ask(
                t("provider_setup.confirm_master_password"),
                password=True,
                console=renderer.console,
            )
            if pwd1 and pwd1 == pwd2:
                renderer.message(t("provider_setup.vault_created"), "green")
                return pwd1
            renderer.message(t("provider_setup.password_mismatch"), "red")
    except EOFError, KeyboardInterrupt:
        return None
    finally:
        if status:
            reset_live_render_shape(status)
            status.start()


def _render_mcp_secret_persist(renderer: "CliRenderer", result: SecretPersistResult) -> None:
    """顯示 MCP 憑證持久化與設定檔回寫結果。"""
    from pocket_agent.frontend.cli.render import reset_live_render_shape
    from pocket_agent.system.constants import SECRET_PLACEHOLDER_KEYRING
    from pocket_agent.system.i18n import t

    status = getattr(renderer, "_active_status", None)
    if status:
        status.stop()
        reset_live_render_shape(status)
    renderer._ensure_newline()
    try:
        if result.saved and result.placeholder:
            if not result.yaml_updated:
                renderer.message(
                    t(
                        "cli.mcp_secret_yaml_update_failed",
                        server_name=result.server_name,
                        env_key=result.env_key,
                        placeholder=result.placeholder,
                    ),
                    "yellow",
                )
            elif result.placeholder == SECRET_PLACEHOLDER_KEYRING:
                renderer.message(
                    t(
                        "cli.mcp_secret_saved_keyring",
                        server_name=result.server_name,
                        env_key=result.env_key,
                        placeholder=result.placeholder,
                    ),
                    "green",
                )
            else:
                renderer.message(
                    t(
                        "cli.mcp_secret_saved_encrypted",
                        server_name=result.server_name,
                        env_key=result.env_key,
                        placeholder=result.placeholder,
                    ),
                    "green",
                )
        elif result.reason == "auth_error":
            renderer.message(
                t(
                    "cli.mcp_secret_save_skipped_auth",
                    server_name=result.server_name,
                    env_key=result.env_key,
                ),
                "yellow",
            )
        elif result.reason == "cancelled":
            renderer.message(
                t(
                    "cli.mcp_secret_save_cancelled",
                    server_name=result.server_name,
                    env_key=result.env_key,
                ),
                "dim",
            )
        else:
            renderer.message(
                t(
                    "cli.mcp_secret_save_failed",
                    server_name=result.server_name,
                    env_key=result.env_key,
                ),
                "yellow",
            )
    finally:
        if status:
            reset_live_render_shape(status)
            status.start()


def _sync_bg_state(agent: "Agent", state: "CliState", reader: "CliInput | None" = None) -> None:
    """同步背景子代理計數與摘要至 CliState，並觸發輸入區重繪。"""
    from pocket_agent.core.subagents import BackgroundSubagentManager

    bg_mgr = getattr(agent, "background_jobs", None)
    if not isinstance(bg_mgr, BackgroundSubagentManager):
        return
    state.bg_jobs_running, state.bg_jobs_done = bg_mgr.counts()
    state.bg_job_summaries = bg_mgr.summarize_active_jobs()
    if reader is not None and callable(getattr(reader, "invalidate", None)):
        reader.invalidate()


def _sync_schedule_state(agent: "Agent", state: "CliState", reader: "CliInput | None" = None) -> None:
    """同步會話內排程計數與下次觸發時間至 CliState，並觸發輸入區重繪。"""
    from datetime import datetime

    from pocket_agent.core.scheduler import ScheduleManager

    sched_mgr = getattr(agent, "scheduler", None)
    if not isinstance(sched_mgr, ScheduleManager):
        return
    active, paused = sched_mgr.counts()
    state.active_schedules_count = active + paused
    nearest = sched_mgr.next_active_summary()
    if nearest and nearest.get("next_run_at") is not None:
        state.next_schedule_time = (
            datetime.fromtimestamp(float(nearest["next_run_at"])).astimezone().strftime("%H:%M:%S")
        )
    else:
        state.next_schedule_time = ""
    if reader is not None and callable(getattr(reader, "invalidate", None)):
        reader.invalidate()


def _autosave_session(agent: "Agent", state: "CliState", renderer: "CliRenderer", silent: bool = False) -> bool:
    """對話結束或每輪完成時自動存檔（失敗不中斷流程，回傳是否成功落盤）。"""
    from pocket_agent.core.sessions import save_session
    from pocket_agent.system.i18n import t

    if not getattr(agent, "history", None):
        return False
    if getattr(agent, "is_sensitive_session", False) is True:
        if not silent:
            renderer.message(t("cli.sensitive_session_warning"), "yellow")
        return False
    try:
        save_session(state.session_id, agent.history)
        return True
    except Exception:
        return False  # 存檔失敗不中斷退出


def resolve_resume_command(session_id: str) -> str:
    """依目前執行環境推導最簡潔可執行的快速恢復指令。"""
    from pocket_agent.system.paths import is_frozen, is_portable

    argv0_stem = Path(sys.argv[0]).stem.lower() if sys.argv and sys.argv[0] else ""
    if argv0_stem in ("pocket", "pocket-agent"):
        cmd = argv0_stem
    elif is_frozen():
        cmd = "pocket" if shutil.which("pocket") else (Path(sys.executable).name or "PocketAgent-cli.exe")
    elif is_portable():
        if shutil.which("pocket"):
            cmd = "pocket"
        elif shutil.which("pocket-agent"):
            cmd = "pocket-agent"
        else:
            cmd = "pocket.bat"
    else:
        if shutil.which("pocket"):
            cmd = "pocket"
        elif shutil.which("pocket-agent"):
            cmd = "pocket-agent"
        else:
            cmd = "python -m pocket_agent"
    return f"{cmd} -c {session_id}"


def _restore_session_to_cli(
    agent: "Agent",
    state: "CliState",
    renderer: "CliRenderer",
    data: dict,
) -> None:
    """將已驗證的會話資料載入 Agent、同步狀態並回放歷史紀錄。"""
    from pocket_agent.frontend.cli.state import sync_session_context
    from pocket_agent.system.i18n import t

    history = list(data.get("history") or [])
    if callable(getattr(type(agent), "load_session_history", None)):
        agent.load_session_history(history)
    else:
        agent.history = history
    sync_session_context(state, agent, data["id"])
    state.context_used_tokens = 0
    if isinstance(getattr(state, "last_turn_thoughts", None), list):
        state.last_turn_thoughts.clear()
    if callable(getattr(renderer, "clear_last_thoughts", None)):
        renderer.clear_last_thoughts()
    renderer.message(
        t(
            "cli.session_resumed",
            title=data.get("title", t("cli.session_untitled")),
            count=len(agent.history),
        ),
        "green",
    )
    if hasattr(renderer, "render_history"):
        renderer.render_history(agent.history)


async def send_turn(
    agent: "Agent",
    state: "CliState",
    renderer: "CliRenderer",
    raw: str,
    result: "CommandResult",
) -> None:
    from pocket_agent.frontend.cli.input import references
    from pocket_agent.frontend.cli.interrupts import OperationInterrupted, run_operation
    from pocket_agent.system.i18n import t

    try:
        agent.on_stream = renderer.event
        state.add_files(references(result.prompt))
        snapshot = state.snapshot()

        display = result.display_text if getattr(result, "display_text", None) else raw
        renderer.user(display)

        started = monotonic()

        def stopping() -> None:
            agent.request_stop()
            renderer._stop_status()
            renderer.message(t("cli.stopping"), "yellow")

        if result.action == "image":
            from rich.status import Status

            status = Status(
                t("cli.generating_image"),
                spinner="dots",
                console=renderer.console,
            )
            renderer._active_status = status
            status.start()
            try:
                out_path = Path("generated_images") / "image.png"
                if hasattr(agent, "generate_image"):
                    coro = agent.generate_image(result.prompt, output_path=out_path, input_images=snapshot or None)
                else:
                    from pocket_agent.tools.image import generate_image

                    coro = generate_image(result.prompt, output_path=out_path, input_images=snapshot or None)
                reply = await run_operation(coro, stopping)
            finally:
                renderer._stop_status()
        else:
            # 串流模式：啟動暫態計時 spinner，等第一個 text 事件或結束時自動清除
            if callable(getattr(renderer, "begin_turn", None)):
                renderer.begin_turn()
            elif getattr(getattr(renderer, "console", None), "is_terminal", False):
                from pocket_agent.frontend.cli.render import TimedStatus

                status = TimedStatus(t("cli.status_thinking"), console=renderer.console)
                renderer._active_status = status
                status.start()

            try:
                _, reply, _ = await run_operation(agent.chat(result.prompt, attachments=snapshot), stopping)
            finally:
                # 確保串流狀態停止、定案思考紀錄，並卸載回呼防止殘餘事件
                agent.on_stream = None
                renderer._stop_status()
                if callable(getattr(renderer, "finalize_turn_thoughts", None)):
                    renderer.finalize_turn_thoughts()
                state.active_phase = None

    except OperationInterrupted, asyncio.CancelledError:
        agent.request_stop()
        agent.on_stream = None
        renderer._stop_status()
        state.active_phase = None
        state.last_failed_input = raw
        renderer.message(t("cli.stopped_main"), "yellow")
        return
    except Exception as exc:
        agent.on_stream = None
        renderer._stop_status()
        state.active_phase = None
        state.last_failed_input = raw
        renderer._ensure_newline()

        from rich.markdown import Markdown
        from rich.panel import Panel

        err_text = str(exc)

        panel = Panel(
            Markdown(err_text),
            title=t("subagent_cmd.error_title"),
            title_align="left",
            border_style="bold red",
            expand=False,
        )
        renderer.console.print()
        renderer.console.print(panel)
        renderer.message(t("subagent_cmd.partial_warning"), "yellow")
        await asyncio.to_thread(_autosave_session, agent, state, renderer, True)
        return

    # Normal return is the boundary; the core may return error text normally.
    state.consume(snapshot)
    await asyncio.to_thread(_autosave_session, agent, state, renderer, True)
    if result.action == "image":
        if not hasattr(agent, "generate_image") and hasattr(agent, "activity") and getattr(agent, "activity", None):
            agent.activity.record_file_change(reply, "added", existed_before=False)
        renderer.message(t("session_cmd.saved", id=reply), "green")
    else:
        turn_tokens = getattr(agent, "total_tokens", 0)
        state.session_tokens += turn_tokens
        ctx_usage = getattr(agent, "context_usage", None)
        if ctx_usage is not None and isinstance(getattr(ctx_usage, "used_tokens", None), int):
            state.context_used_tokens = max(0, ctx_usage.used_tokens)
        ctx_window = getattr(ctx_usage, "window", 0) if ctx_usage is not None else 0
        if isinstance(ctx_window, int) and not isinstance(ctx_window, bool) and ctx_window > 0:
            state.context_window = ctx_window
        else:
            budget_obj = getattr(agent, "_budget", None)
            if budget_obj is not None and getattr(budget_obj, "window", 0) > 0:
                state.context_window = budget_obj.window

        _sync_bg_state(agent, state)
        state.last_turn_route_summary = getattr(agent, "last_turn_route_summary", "")
        if hasattr(state, "record_turn_role_usage"):
            state.record_turn_role_usage(getattr(agent, "last_turn_role_usage", None))
        renderer.reply(reply, monotonic() - started, turn_tokens, streamed=True)

        # 背景非同步更新額度資訊，避免網路請求阻塞本輪結算與耗時計算
        if hasattr(agent, "get_quota"):

            async def _refresh_quota() -> None:
                try:
                    quota = await agent.get_quota()
                    if quota:
                        state.quota_supported = quota.is_supported
                        state.quota_limit = quota.limit
                        state.quota_remaining = quota.remaining
                except Exception:
                    pass

            if hasattr(agent, "spawn_background_task"):
                agent.spawn_background_task(_refresh_quota())
            else:
                bg_task = asyncio.create_task(_refresh_quota())
                bg_tasks = getattr(agent, "_bg_tasks", None)
                if isinstance(bg_tasks, set):
                    bg_tasks.add(bg_task)
                    bg_task.add_done_callback(bg_tasks.discard)


async def conversation(
    agent: "Agent",
    state: "CliState",
    reader: "CliInput",
    renderer: "CliRenderer",
    tools: list[str],
) -> bool:
    from pocket_agent.frontend.cli.commands import CommandHandler
    from pocket_agent.frontend.cli.interrupts import OperationInterrupted, run_operation

    def stopping() -> None:
        from pocket_agent.system.i18n import t

        agent.request_stop()
        renderer._stop_status()
        renderer._flush_text_buffer()
        renderer.message(t("cli.stopping"), "yellow")

    from pocket_agent.core.scheduler import ScheduleManager
    from pocket_agent.core.subagents import BackgroundSubagentManager

    pending_bg_notices: list[tuple[str, str]] = []
    bg_mgr = getattr(agent, "background_jobs", None)
    sched_mgr = getattr(agent, "scheduler", None)
    if isinstance(bg_mgr, BackgroundSubagentManager):

        def _on_bg_state_change() -> None:
            _sync_bg_state(agent, state, reader)

        def _on_bg_finished(job) -> None:
            from pocket_agent.system.i18n import t

            _sync_bg_state(agent, state, reader)
            _sync_schedule_state(agent, state, reader)
            if job.status == "cancelled":
                return

            if job.status == "completed":
                msg = t(
                    "subagent_cmd.bg_toast_completed",
                    job_id=job.job_id,
                    name=job.subagent_name,
                    seconds=job.elapsed_seconds(),
                )
                style = "bold green"
            else:
                msg = t(
                    "subagent_cmd.bg_toast_failed",
                    job_id=job.job_id,
                    name=job.subagent_name,
                    seconds=job.elapsed_seconds(),
                )
                style = "bold red"

            notifier = getattr(reader, "notify_in_terminal", None)
            if callable(notifier) and notifier(lambda: renderer.message(msg, style)):
                return
            pending_bg_notices.append((msg, style))

        bg_mgr.on_state_change = _on_bg_state_change
        bg_mgr.on_job_finished = _on_bg_finished

    if isinstance(sched_mgr, ScheduleManager):

        def _on_sched_state_change() -> None:
            _sync_schedule_state(agent, state, reader)

        def _on_sched_triggered(event) -> None:
            from pocket_agent.system.i18n import t

            if event.mode == "subagent":
                if event.skipped:
                    msg = t(
                        "schedule_cmd.toast_subagent_skipped",
                        schedule_id=event.schedule_id,
                        name=event.subagent_name or "",
                        reason=event.error or event.skip_reason,
                    )
                    style = "yellow"
                else:
                    msg = t(
                        "schedule_cmd.toast_subagent_started",
                        schedule_id=event.schedule_id,
                        name=event.subagent_name or "",
                        job_id=event.job_id or "",
                    )
                    style = "bold cyan"
            else:
                msg = t(
                    "schedule_cmd.toast_notify",
                    schedule_id=event.schedule_id,
                    prompt=event.prompt,
                )
                style = "bold yellow"

            _sync_schedule_state(agent, state, reader)
            notifier = getattr(reader, "notify_in_terminal", None)
            if callable(notifier) and notifier(lambda: renderer.message(msg, style)):
                return
            pending_bg_notices.append((msg, style))

        sched_mgr.on_state_change = _on_sched_state_change
        sched_mgr.on_triggered = _on_sched_triggered
        _sync_schedule_state(agent, state, reader)

    handler = CommandHandler(agent, state, reader, renderer, tools)
    agent.on_stream = renderer.event
    last_sigint_time = 0.0
    try:
        while True:
            if pending_bg_notices:
                for msg, style in pending_bg_notices:
                    renderer.message(msg, style)
                pending_bg_notices.clear()
            _sync_bg_state(agent, state, reader)
            _sync_schedule_state(agent, state, reader)
            try:
                raw = await reader.read(default=state.last_failed_input)
            except EOFError:
                break
            except KeyboardInterrupt:
                now = monotonic()
                if now - last_sigint_time < 1.5:
                    from pocket_agent.system.i18n import t

                    renderer.message(t("cli.exiting_on_sigint"), "yellow")
                    break
                last_sigint_time = now
                state.last_failed_input = ""
                from pocket_agent.system.i18n import t

                renderer.message(t("cli.ctrl_c_exit_hint"), "yellow")
                continue
            state.last_failed_input = ""
            last_sigint_time = 0.0
            if not raw.strip():
                continue
            try:
                result = await run_operation(handler.dispatch(raw), stopping)
            except OperationInterrupted:
                renderer._stop_status()
                from pocket_agent.system.i18n import t

                renderer.message(t("cli.operation_interrupted"), "yellow")
                continue
            except Exception as exc:
                from pocket_agent.system.i18n import t

                renderer.message(t("cli.command_not_executed", error=exc), "red")
                continue
            if result.action == "quit":
                break
            elif result.action in ("chat", "image"):
                try:
                    await run_operation(send_turn(agent, state, renderer, raw, result), stopping)
                except OperationInterrupted:
                    # Ctrl+C 在 send_turn 等待期間：中止當前輪次，不退出
                    agent.request_stop()
                    agent.on_stream = None
                    renderer._stop_status()
                    state.last_failed_input = raw
                    from pocket_agent.system.i18n import t

                    renderer.message(t("cli.stopped"), "yellow")
    finally:
        if isinstance(bg_mgr, BackgroundSubagentManager):
            bg_mgr.on_job_finished = None
        if isinstance(sched_mgr, ScheduleManager):
            sched_mgr.on_state_change = None
            sched_mgr.on_triggered = None

    # 對話結束，自動存檔
    return _autosave_session(agent, state, renderer)


def _resolve_startup_model_state(
    provider: str,
    configured_model: str,
    available: list[str],
    renderer: "CliRenderer",
) -> tuple[str, object | None]:
    """依 Auto-Route 狀態與可用模型清單決定啟動時之模型與路由組態。"""
    from pocket_agent.core.routing import is_auto_route_enabled, load_auto_route_profile
    from pocket_agent.system.config import config
    from pocket_agent.system.i18n import t

    startup_auto_route = load_auto_route_profile(provider) if is_auto_route_enabled() else None
    if startup_auto_route is not None:
        if available:
            missing_model = next(
                (
                    m
                    for m in (startup_auto_route.planner.model, startup_auto_route.executor.model)
                    if m not in available
                ),
                None,
            )
            if missing_model is not None:
                renderer.message(
                    t("cli.model_not_in_list", current=missing_model, fallback=available[0]),
                    "yellow",
                )
                return available[0], None
        else:
            renderer.message(t("cli.model_list_unavailable"), "yellow")

        if configured_model != startup_auto_route.planner.model:
            config.set("active_model", startup_auto_route.planner.model)
        return startup_auto_route.planner.model, startup_auto_route

    selected_model = configured_model
    if available and selected_model not in available:
        renderer.message(
            t("cli.model_not_in_list", current=selected_model, fallback=available[0]),
            "yellow",
        )
        selected_model = available[0]
    elif not available:
        renderer.message(t("cli.model_list_unavailable"), "yellow")
    return selected_model, None


def _format_mcp_startup_summary(startup: object) -> tuple[str, str]:
    """將 MCP 啟動結果格式化為單行精簡摘要與對應 Rich 樣式。"""
    from pocket_agent.system.i18n import t

    configured = int(getattr(startup, "configured_servers", 0) or 0)
    ready = int(getattr(startup, "ready_servers", 0) or 0)
    failed = int(getattr(startup, "failed_servers", 0) or 0)
    tools = int(getattr(startup, "tool_count", 0) or 0)
    lazy = int(getattr(startup, "lazy_servers", 0) or 0)
    disabled = int(getattr(startup, "disabled_servers", 0) or 0)

    segments: list[str] = []
    if configured == 0:
        if lazy > 0:
            segments.append(t("cli.mcp_seg_lazy", lazy=lazy))
            if disabled > 0:
                segments.append(t("cli.mcp_seg_disabled", disabled=disabled))
            return t("cli.mcp_summary_standby", detail=" · ".join(segments)), "cyan"
        if disabled > 0:
            return t("cli.mcp_summary_skipped", detail=t("cli.mcp_seg_disabled", disabled=disabled)), "dim"
        return t("cli.mcp_skipped"), "dim"

    if ready > 0:
        segments.append(t("cli.mcp_seg_connected", ready=ready, tools=tools))
    if failed > 0:
        segments.append(t("cli.mcp_seg_failed", failed=failed))
    if lazy > 0:
        segments.append(t("cli.mcp_seg_lazy", lazy=lazy))
    if disabled > 0:
        segments.append(t("cli.mcp_seg_disabled", disabled=disabled))

    if not segments:
        return t("cli.mcp_skipped"), "dim"

    detail = " · ".join(segments)
    if failed == 0:
        return t("cli.mcp_summary_ready", detail=detail), "dim"
    if ready > 0:
        return t("cli.mcp_summary_partial", detail=detail), "yellow"
    return t("cli.mcp_summary_failed", detail=detail), "red"


async def _start_mcp_with_spinner(mcp: object, renderer: "CliRenderer") -> object:
    """啟動 MCP 連線；於互動終端機顯示暫態 Spinner，完成後自動清除不佔用行數。"""
    from pocket_agent.system.i18n import t

    started_status = False

    def _on_mcp_start(_count: int) -> None:
        nonlocal started_status
        console = getattr(renderer, "console", None)
        if getattr(console, "is_terminal", False) is not True:
            return
        from rich.status import Status

        status = Status(t("cli.mcp_initializing"), spinner="dots", console=console)
        renderer._active_status = status
        status.start()
        started_status = True

    try:
        return await mcp.start(on_start=_on_mcp_start)  # type: ignore[attr-defined]
    finally:
        if started_status:
            renderer._stop_status()


class CliFrontend(FrontendStrategy):
    """Scrollback-first CLI with separate input and rendering phases."""

    def run(
        self,
        system_prompt: str = "You are a helpful assistant.",
        resume: bool = False,
        session_id: str | None = None,
    ) -> None:
        exit_code = asyncio.run(self._run_cli(system_prompt, resume=resume, session_id=session_id))
        if exit_code:
            raise SystemExit(exit_code)

    async def _run_cli(
        self,
        system_prompt: str,
        resume: bool = False,
        session_id: str | None = None,
    ) -> int:
        import pathlib

        from pocket_agent.system.compat import setup_win_sigint_workaround

        sigint_task = setup_win_sigint_workaround()
        update_task = None
        housekeeping_task = None

        from rich.console import Console

        from pocket_agent.core.agent import Agent
        from pocket_agent.core.cancellation import run_sync
        from pocket_agent.extensions.mcp import MCPManager
        from pocket_agent.frontend.cli.input import CliInput
        from pocket_agent.frontend.cli.render import CliRenderer
        from pocket_agent.frontend.cli.state import CliState
        from pocket_agent.system.auth import fetch_available_models, get_model, get_provider_client, load_config
        from pocket_agent.system.paths import set_active_session_id

        renderer = CliRenderer(Console())

        # CLI 模式：抑制 StreamHandler INFO，避免 log 訊息干擾 terminal 輸出
        # 若開發者明確設定 DEBUG 等級則尊重，不抑制
        from pocket_agent.system.config import config

        _lvl = config.get("system.log_level", "WARNING").upper()
        if _lvl == "WARNING":
            for target_logger in (logging.getLogger(), logging.getLogger("pocket-agent")):
                for h in target_logger.handlers:
                    if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                        h.setLevel(logging.WARNING)

        # F1.5 / F2：由核心統一載入全域規範 (instructions.md) 與工作區規範 (AGENTS.md)
        from pocket_agent.core.instructions import load_system_instructions

        system_prompt, loaded_sources = await load_system_instructions(system_prompt)

        client = None
        mcp = None
        agent = None
        state = None
        preloaded_session: dict | None = None
        resume_hint_session_id: str | None = None
        update_task: asyncio.Task | None = None
        update_exit_code = 0
        try:
            from pocket_agent.system.i18n import t

            renderer.banner()

            label_map = {
                "全域規範": t("cli.instruction_label_global"),
                "工作區規範": t("cli.instruction_label_workspace"),
            }
            for label, src_path in loaded_sources:
                display_label = label_map.get(label, label)
                renderer.message(t("cli.loaded_instruction", label=display_label, path=src_path))

            from rich.prompt import Prompt

            from pocket_agent.system.config import AuthException, MissingKeyException, config
            from pocket_agent.system.constants import CLI_MAX_AUTH_RETRIES

            max_retries = max(1, int(config.get("cli.max_retries", CLI_MAX_AUTH_RETRIES)))
            unlock_attempts = 0
            startup_auto_route = None
            while True:
                try:
                    client = get_provider_client()
                    active_provider = load_config().get("active_provider", "openai")
                    try:
                        available = await asyncio.to_thread(fetch_available_models, active_provider)
                    except Exception:
                        available = []

                    resolved_model, startup_auto_route = _resolve_startup_model_state(
                        active_provider,
                        get_model(),
                        available,
                        renderer,
                    )
                    state = CliState(active_provider, resolved_model)
                    set_active_session_id(state.session_id)
                    break  # 成功取得 client 與模型，跳出重試迴圈
                except MissingKeyException as e:
                    renderer.message(t("cli.missing_key_title", error=e), "yellow")
                    renderer.message(t("cli.missing_key_hint"))
                    return 0
                except AuthException as e:
                    if unlock_attempts >= max_retries:
                        renderer.message(t("cli.unlock_too_many_retries"), "red")
                        return 1
                    unlock_attempts += 1
                    renderer.message(t("cli.auth_locked", error=e), "yellow")
                    password = Prompt.ask(f"[bold cyan]{t('cli.master_password_prompt')}[/bold cyan]", password=True)
                    if config.unlock(password):
                        renderer.message(t("cli.unlock_success"), "green")
                        continue
                    renderer.message(
                        t("cli.unlock_failed", remaining=max_retries - unlock_attempts),
                        "red",
                    )
                    if unlock_attempts >= max_retries:
                        renderer.message(t("cli.unlock_too_many_retries"), "red")
                        return 1

            if session_id is not None:
                from pocket_agent.core.sessions import load_session

                target_id = session_id.strip()
                try:
                    preloaded_session = load_session(target_id)
                except ValueError:
                    renderer.message(t("cli.session_invalid_id", id=session_id), "red")
                    return 1
                if preloaded_session is None:
                    renderer.message(t("cli.session_id_not_found", id=target_id), "red")
                    return 1

            mcp = MCPManager()
            startup = await _start_mcp_with_spinner(mcp, renderer)
            mcp_summary, mcp_style = _format_mcp_startup_summary(startup)
            renderer.message(mcp_summary, mcp_style)

            agent = Agent(
                client=client,
                mcp=mcp,
                model=state.model,
                system_prompt=system_prompt,
                provider=state.provider,
                session_id=state.session_id,
            )
            state.reasoning_effort = getattr(agent, "reasoning_effort", "auto")
            state.edit_policy = getattr(agent, "edit_policy", state.edit_policy)
            state.accept_edits = bool(getattr(agent, "accept_edits", state.edit_policy == "auto"))

            if startup_auto_route is not None:
                agent.set_auto_route(startup_auto_route)
                state.auto_route_enabled = True
                state.planner_model = startup_auto_route.planner.model
                state.planner_effort = startup_auto_route.planner.reasoning_effort
                state.executor_model = startup_auto_route.executor.model
                state.executor_effort = startup_auto_route.executor.reasoning_effort
                state.model = startup_auto_route.planner.model
                state.reasoning_effort = startup_auto_route.planner.reasoning_effort

            from pocket_agent.core.subagents import BackgroundSubagentManager

            bg_mgr = getattr(agent, "background_jobs", None)
            if isinstance(bg_mgr, BackgroundSubagentManager):

                def _on_bg_state_change() -> None:
                    state.bg_jobs_running, state.bg_jobs_done = bg_mgr.counts()

                bg_mgr.on_state_change = _on_bg_state_change
                _on_bg_state_change()

            # F3：讓 renderer 能取得 model 名稱顯示在標頭
            renderer._state = state

            from pocket_agent.frontend.cli.confirmation import ConfirmationBridge

            agent.on_confirm = ConfirmationBridge(agent, state, renderer)

            mcp.on_prompt_conn = lambda server_name, missing_keys: _prompt_mcp_conn_params(
                renderer, server_name, missing_keys
            )
            mcp.on_vault_unlock = lambda server_name, unlock_fn: _prompt_mcp_vault_unlock(
                renderer, server_name, unlock_fn
            )
            mcp.on_vault_create = lambda server_name: _prompt_mcp_vault_create(renderer, server_name)
            mcp.on_secret_persisted = lambda result: _render_mcp_secret_persist(renderer, result)

            tools = list(mcp.list_tools())
            renderer.welcome(state)

            # F7：-c <id> 或 --resume 自動恢復 session 並回放歷史對話
            if preloaded_session is not None:
                _restore_session_to_cli(agent, state, renderer, preloaded_session)
            elif resume:
                from pocket_agent.core.sessions import list_sessions, load_session

                sessions = list_sessions()
                if sessions:
                    latest = load_session(sessions[0]["id"])
                    if latest and latest.get("history"):
                        _restore_session_to_cli(agent, state, renderer, latest)
                else:
                    renderer.message(t("cli.session_not_found"), "dim")

            # 啟動時背景執行自動 Housekeeping (具備 24 小時冷卻期，無感執行)
            from pocket_agent.system.housekeeping import default_housekeeper
            from pocket_agent.system.updater import update_manager

            housekeeping_task = asyncio.create_task(run_sync(default_housekeeper.run_cleanup, force=False))

            if update_manager.is_auto_update_enabled():

                async def _bg_auto_update() -> None:
                    try:
                        staged = await update_manager.download_and_stage()
                        if state is not None:
                            state.staged_update_version = staged.short_sha if staged is not None else None
                    except asyncio.CancelledError:
                        raise
                    except Exception as bg_exc:
                        log.debug("背景自動更新略過：%s", bg_exc)

                update_task = asyncio.create_task(_bg_auto_update())

            # F6：Ctrl+L 清屏後重印 banner
            saved_on_exit = await conversation(
                agent, state, CliInput(state, agent=agent, on_clear_screen=renderer.banner), renderer, tools
            )
            if (
                saved_on_exit is True
                and state is not None
                and not state.pending_update_restart
                and not state.logged_out
                and getattr(agent, "is_sensitive_session", False) is not True
            ):
                resume_hint_session_id = state.session_id
        except Exception as exc:
            from pocket_agent.system.i18n import t

            renderer.message(t("cli.cli_failed", error=exc), "red")
        finally:
            for bg_t in (sigint_task, update_task, housekeeping_task):
                if bg_t is not None and not bg_t.done():
                    bg_t.cancel()
                    try:
                        await bg_t
                    except asyncio.CancelledError, Exception:
                        pass

            # 收斂 Agent（停止子代理、收斂背景任務，避免 client 關閉後呼叫）
            if agent is not None and hasattr(agent, "shutdown"):
                try:
                    await asyncio.wait_for(agent.shutdown(timeout=3.0), timeout=3.5)
                except Exception as agent_err:
                    log.warning("Agent 關閉逾時或失敗：%s", agent_err)

            # MCP 關閉失敗不阻礙關閉 Client
            try:
                if mcp is not None:
                    await asyncio.wait_for(mcp.stop(timeout=3.0), timeout=3.5)
            except (asyncio.TimeoutError, Exception) as mcp_err:
                log.warning("MCP 服務停止逾時或失敗：%s", mcp_err)
            finally:
                active = agent.client if agent is not None else client
                if active is not None:
                    try:
                        await asyncio.wait_for(active.close(), timeout=2.0)
                    except Exception:
                        from pocket_agent.system.i18n import t

                        renderer.message(t("cli.client_close_failed"), "yellow")

            from pocket_agent.system.updater import update_manager as _updater

            restart_after_update = bool(state and state.pending_update_restart)
            if _updater.is_supported() and (restart_after_update or _updater.is_auto_update_enabled()):
                try:
                    _, update_exit_code = _updater.apply_staged_update_for_cli(
                        restart=restart_after_update,
                        cwd=pathlib.Path.cwd(),
                        foreground=restart_after_update,
                    )
                except Exception as apply_exc:
                    log.warning("啟動更新套用腳本失敗：%s", apply_exc)
            set_active_session_id(None)
            if resume_hint_session_id and update_exit_code == 0 and hasattr(renderer, "exit_resume_hint"):
                renderer.exit_resume_hint(resolve_resume_command(resume_hint_session_id))
        return update_exit_code
