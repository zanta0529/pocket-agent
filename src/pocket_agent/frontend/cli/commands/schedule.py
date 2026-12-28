"""CLI /schedule 指令：支援零 Token 結構化語法與自然語言排程。"""

from datetime import datetime

from pocket_agent.core.scheduler import ScheduleManager, parse_duration_seconds
from pocket_agent.core.subagents import list_subagents
from pocket_agent.frontend.cli.commands.core import CliCommand, CommandContext, CommandResult
from pocket_agent.system.constants import SCHEDULE_PROMPT_PREVIEW_CHARS
from pocket_agent.system.i18n import t


def _summarize_schedule_prompt(prompt: str, max_chars: int = SCHEDULE_PROMPT_PREVIEW_CHARS) -> str:
    clean = " ".join((prompt or "").split())
    if not clean or len(clean) <= max_chars:
        return clean
    return f"{clean[: max(1, max_chars - 1)].rstrip()}…"


def _schedule_status_meta(status: str) -> tuple[str, str]:
    meta = {
        "active": ("⏰", t("schedule_cmd.status_active")),
        "paused": ("⏸", t("schedule_cmd.status_paused")),
        "completed": ("✓", t("schedule_cmd.status_completed")),
        "cancelled": ("⏹", t("schedule_cmd.status_cancelled")),
        "failed": ("✗", t("schedule_cmd.status_failed")),
    }
    return meta.get(status, ("•", status))


def _format_next_time(next_run_at: float | None) -> str:
    if next_run_at is None:
        return "—"
    return datetime.fromtimestamp(next_run_at).astimezone().strftime("%H:%M:%S")


def _format_mode_label(job) -> str:
    if job.mode == "subagent":
        return t("schedule_cmd.mode_subagent", name=job.subagent_name or "")
    return t("schedule_cmd.mode_notify")


def _format_schedule_choice(job) -> str:
    icon, status_label = _schedule_status_meta(job.status)
    mode_label = _format_mode_label(job)
    snippet = _summarize_schedule_prompt(getattr(job, "prompt", ""))
    return f'{icon} {job.schedule_id} [{mode_label}] {status_label} — "{snippet}"'


def _format_schedule_line(job) -> tuple[str, str | None]:
    icon, status_label = _schedule_status_meta(job.status)
    mode_label = _format_mode_label(job)
    spec = f"{job.duration_seconds}s" if job.kind == "once" else f'"{job.cron_expression}"'
    next_tag = ""
    if job.status == "active" and job.next_run_at is not None:
        next_tag = " " + t("schedule_cmd.next_run_tag", time=_format_next_time(job.next_run_at))
    snippet = _summarize_schedule_prompt(getattr(job, "prompt", ""))
    line = (
        f"  {icon} {job.schedule_id} [{mode_label}] {spec} · "
        f'{status_label} ({job.run_count}/{job.max_iterations}){next_tag} — "{snippet}"'
    )
    if job.status == "paused":
        return line, "yellow"
    if job.status == "failed":
        return line, "red"
    if job.status == "completed":
        return line, "dim"
    if job.status == "cancelled":
        return line, "dim"
    return line, "cyan"


def _build_schedule_hint(
    *,
    has_active: bool,
    has_paused: bool,
    has_finished: bool,
    has_archived_hidden: bool,
) -> str:
    parts: list[str] = []
    if has_active:
        parts.append(t("schedule_cmd.hint_pause"))
    if has_paused:
        parts.append(t("schedule_cmd.hint_resume"))
    if has_active or has_paused:
        parts.append(t("schedule_cmd.hint_cancel"))
    if has_archived_hidden:
        parts.append(t("schedule_cmd.hint_all"))
    if has_finished:
        parts.append(t("schedule_cmd.hint_clear"))
    if not parts:
        return t("schedule_cmd.hint_default")
    return t("schedule_cmd.hint_prefix") + " · ".join(parts)


def sync_schedule_state(ctx: CommandContext) -> None:
    """將排程數量與下次觸發時間同步至 CliState。"""
    sched_mgr = getattr(ctx.agent, "scheduler", None)
    if not isinstance(sched_mgr, ScheduleManager):
        return
    active, paused = sched_mgr.counts()
    ctx.state.active_schedules_count = active + paused
    nearest = sched_mgr.next_active_summary()
    if nearest and nearest.get("next_run_at") is not None:
        ctx.state.next_schedule_time = _format_next_time(float(nearest["next_run_at"]))
    else:
        ctx.state.next_schedule_time = ""


def _parse_in_args(rest: str) -> tuple[int, str, str | None, str]:
    """解析 `/schedule in <duration> [--bg <subagent>] <prompt>`。"""
    parts = rest.strip().split(maxsplit=1)
    if len(parts) < 2:
        raise ValueError(t("schedule_cmd.usage_in"))
    duration_sec = parse_duration_seconds(parts[0])
    tail = parts[1].strip()
    if tail.startswith(("--bg ", "--bg\t")):
        bg_parts = tail[4:].strip().split(maxsplit=1)
        if len(bg_parts) < 2 or not bg_parts[1].strip():
            raise ValueError(t("schedule_cmd.usage_in"))
        return duration_sec, "subagent", bg_parts[0].strip(), bg_parts[1].strip()
    if not tail:
        raise ValueError(t("schedule_cmd.usage_in"))
    return duration_sec, "notify", None, tail


def _parse_every_args(rest: str) -> tuple[str, str, str | None, int | None, bool, str]:
    """解析 `/schedule every "<cron>" [--bg <subagent>] [--max <n>] [--exact] <prompt>`。"""
    raw = rest.strip()
    if not raw:
        raise ValueError(t("schedule_cmd.usage_every"))

    if raw[0] in ('"', "'"):
        quote = raw[0]
        end_idx = raw.find(quote, 1)
        if end_idx == -1:
            raise ValueError(t("schedule_cmd.usage_every"))
        cron_expr = raw[1:end_idx].strip()
        remainder = raw[end_idx + 1 :].strip()
    else:
        fields = raw.split(None, 5)
        if len(fields) < 6:
            raise ValueError(t("schedule_cmd.usage_every"))
        cron_expr = " ".join(fields[:5])
        remainder = fields[5].strip()

    mode = "notify"
    subagent_name: str | None = None
    max_iter: int | None = None
    exact_timing = False

    while remainder:
        if remainder.startswith(("--bg ", "--bg\t")):
            tokens = remainder[4:].strip().split(maxsplit=1)
            if len(tokens) < 2:
                raise ValueError(t("schedule_cmd.usage_every"))
            mode = "subagent"
            subagent_name = tokens[0].strip()
            remainder = tokens[1].strip()
        elif remainder.startswith(("--max ", "--max\t")):
            tokens = remainder[5:].strip().split(maxsplit=1)
            if len(tokens) < 2 or not tokens[0].isdigit():
                raise ValueError(t("schedule_cmd.usage_every"))
            max_iter = int(tokens[0])
            remainder = tokens[1].strip()
        elif remainder == "--exact" or remainder.startswith(("--exact ", "--exact\t")):
            exact_timing = True
            remainder = remainder[7:].strip()
        else:
            break

    if not cron_expr or not remainder:
        raise ValueError(t("schedule_cmd.usage_every"))
    return cron_expr, mode, subagent_name, max_iter, exact_timing, remainder


def _build_nl_schedule_prompt(ctx: CommandContext, raw_request: str) -> str:
    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    ro_subs: list[str] = []
    resolver = getattr(ctx.agent, "resolve_readonly_subagent_tools", None)
    for sa in list_subagents():
        if callable(resolver):
            if resolver(sa.get("allowed_tools")):
                ro_subs.append(sa["name"])
        else:
            ro_subs.append(sa["name"])
    subs_str = "、".join(ro_subs) if ro_subs else "（無可用唯讀子代理）"
    return (
        "[System] 使用者透過 `/schedule` 提出背景排程需求。\n"
        f"目前本機時間：{now_str}\n"
        f"可用的唯讀背景子代理：{subs_str}\n\n"
        "請判斷使用者的意圖並立即呼叫 `schedule_task`（或 `manage_schedule`）工具：\n"
        '1. 若僅為提醒或待辦通知，請設 `mode="notify"`（0 Token）。\n'
        '2. 若需要定期查詢、巡檢、檢索或研究，請設 `mode="subagent"` 並填入合適的 `subagent_name`。\n'
        "3. `duration_seconds`（單次延遲秒數）與 `cron_expression`（5 欄位 Cron）必須擇一。\n"
        "4. 回覆時簡潔確認排程 ID、觸發時間與「僅於本次 CLI 開啟期間有效」的限制。\n\n"
        f"使用者原始需求：\n{raw_request}"
    )


class ScheduleCommand(CliCommand):
    """會話內背景排程指令（結構化零 Token 語法 ＋ 自然語言轉交 LLM）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        raw = args.strip()
        if not raw:
            return self._render_list(ctx, show_all=False)

        head, *tail = raw.split(maxsplit=1)
        sub = head.lower()
        rest = tail[0].strip() if tail else ""

        if sub in ("list", "all", "history"):
            return self._render_list(ctx, show_all=(sub in ("all", "history")))
        if sub == "help":
            ctx.renderer.message(t("schedule_cmd.usage_help"))
            return CommandResult("handled")
        if sub == "in":
            return self._handle_in(ctx, rest)
        if sub == "every":
            return self._handle_every(ctx, rest)
        if sub == "pause":
            return await self._handle_pause(ctx, rest)
        if sub == "resume":
            return await self._handle_resume(ctx, rest)
        if sub == "cancel":
            return await self._handle_cancel(ctx, rest)
        if sub == "clear":
            return self._handle_clear(ctx)

        prompt = _build_nl_schedule_prompt(ctx, raw)
        return CommandResult("chat", prompt, display_text=f"/schedule {raw}")

    def _render_list(self, ctx: CommandContext, *, show_all: bool) -> CommandResult:
        items = ctx.agent.list_schedules()
        if not items:
            ctx.renderer.message(t("schedule_cmd.empty"))
            ctx.renderer.message(t("schedule_cmd.hint_default"), "dim")
            return CommandResult("handled")

        active_items = [s for s in items if s.status in ("active", "paused")]
        archived_items = [s for s in items if s.status not in ("active", "paused")]
        has_active = any(s.status == "active" for s in items)
        has_paused = any(s.status == "paused" for s in items)
        has_finished = bool(archived_items)

        if not show_all and not active_items:
            ctx.renderer.message(t("schedule_cmd.archived_only", archived=len(archived_items)), "dim")
            ctx.renderer.message(
                _build_schedule_hint(
                    has_active=False,
                    has_paused=False,
                    has_finished=True,
                    has_archived_hidden=True,
                ),
                "dim",
            )
            return CommandResult("handled")

        display_items = items if show_all else active_items
        if show_all:
            ctx.renderer.message(t("schedule_cmd.header_all", count=len(items)), "bold cyan")
        else:
            ctx.renderer.message(
                t("schedule_cmd.header_active", active=len(active_items), total=len(items)),
                "bold cyan",
            )

        for item in display_items:
            line, style = _format_schedule_line(item)
            ctx.renderer.message(line, style or "")

        archived_hidden = not show_all and bool(archived_items)
        if archived_hidden:
            ctx.renderer.message(t("schedule_cmd.hidden_archived", archived=len(archived_items)), "dim")
        ctx.renderer.message(
            _build_schedule_hint(
                has_active=has_active,
                has_paused=has_paused,
                has_finished=has_finished,
                has_archived_hidden=archived_hidden,
            ),
            "dim",
        )
        return CommandResult("handled")

    def _handle_in(self, ctx: CommandContext, rest: str) -> CommandResult:
        dur, mode, sub_name, prompt = _parse_in_args(rest)
        job = ctx.agent.create_schedule(
            prompt=prompt,
            duration_seconds=dur,
            mode=mode,
            subagent_name=sub_name,
        )
        sync_schedule_state(ctx)
        ctx.renderer.message(
            t(
                "schedule_cmd.created_once",
                schedule_id=job.schedule_id,
                seconds=dur,
                mode=_format_mode_label(job),
                next_time=_format_next_time(job.next_run_at),
            ),
            "green",
        )
        return CommandResult("handled")

    def _handle_every(self, ctx: CommandContext, rest: str) -> CommandResult:
        cron_expr, mode, sub_name, max_iter, exact, prompt = _parse_every_args(rest)
        job = ctx.agent.create_schedule(
            prompt=prompt,
            cron_expression=cron_expr,
            mode=mode,
            subagent_name=sub_name,
            max_iterations=max_iter,
            exact_timing=exact,
        )
        sync_schedule_state(ctx)
        ctx.renderer.message(
            t(
                "schedule_cmd.created_cron",
                schedule_id=job.schedule_id,
                cron=job.cron_expression,
                max_iter=job.max_iterations,
                mode=_format_mode_label(job),
                next_time=_format_next_time(job.next_run_at),
            ),
            "green",
        )
        return CommandResult("handled")

    async def _handle_pause(self, ctx: CommandContext, target: str) -> CommandResult:
        sid = target
        if not sid:
            candidates = [s for s in ctx.agent.list_schedules() if s.status == "active"]
            if not candidates:
                ctx.renderer.message(t("schedule_cmd.none_active"))
                return CommandResult("handled")
            choices = [_format_schedule_choice(s) for s in candidates]
            selected = await ctx.reader.choose(t("schedule_cmd.choose_pause"), choices)
            if not selected or selected not in choices:
                return CommandResult("handled")
            sid = candidates[choices.index(selected)].schedule_id

        if ctx.agent.pause_schedule(sid):
            sync_schedule_state(ctx)
            ctx.renderer.message(t("schedule_cmd.paused", schedule_id=sid), "yellow")
        else:
            ctx.renderer.message(t("schedule_cmd.pause_failed", schedule_id=sid), "yellow")
        return CommandResult("handled")

    async def _handle_resume(self, ctx: CommandContext, target: str) -> CommandResult:
        sid = target
        if not sid:
            candidates = [s for s in ctx.agent.list_schedules() if s.status == "paused"]
            if not candidates:
                ctx.renderer.message(t("schedule_cmd.none_paused"))
                return CommandResult("handled")
            choices = [_format_schedule_choice(s) for s in candidates]
            selected = await ctx.reader.choose(t("schedule_cmd.choose_resume"), choices)
            if not selected or selected not in choices:
                return CommandResult("handled")
            sid = candidates[choices.index(selected)].schedule_id

        if ctx.agent.resume_schedule(sid):
            sync_schedule_state(ctx)
            ctx.renderer.message(t("schedule_cmd.resumed", schedule_id=sid), "green")
        else:
            ctx.renderer.message(t("schedule_cmd.resume_failed", schedule_id=sid), "yellow")
        return CommandResult("handled")

    async def _handle_cancel(self, ctx: CommandContext, target: str) -> CommandResult:
        sid = target
        if not sid:
            candidates = list(ctx.agent.list_active_schedules())
            seen_ids = {s.schedule_id for s in candidates}
            list_all_fn = getattr(ctx.agent, "list_schedules", None)
            get_bg_fn = getattr(ctx.agent, "get_background_job", None)
            if callable(list_all_fn) and callable(get_bg_fn):
                for s in list_all_fn():
                    if s.schedule_id in seen_ids or not getattr(s, "last_job_id", None):
                        continue
                    child = get_bg_fn(s.last_job_id)
                    if child is not None and getattr(child, "status", None) == "running":
                        candidates.append(s)
                        seen_ids.add(s.schedule_id)
            if not candidates:
                ctx.renderer.message(t("schedule_cmd.none_to_cancel"))
                return CommandResult("handled")
            choices = [_format_schedule_choice(s) for s in candidates]
            all_choice = t("schedule_cmd.cancel_all_choice", count=len(candidates)) if len(candidates) > 1 else None
            if all_choice:
                choices.append(all_choice)
            selected = await ctx.reader.choose(t("schedule_cmd.choose_cancel"), choices)
            if not selected or selected not in choices:
                return CommandResult("handled")
            if all_choice and selected == all_choice:
                sid = "all"
            else:
                sid = candidates[choices.index(selected)].schedule_id

        if sid.lower() == "all":
            count = await ctx.agent.cancel_all_schedules()
            sync_schedule_state(ctx)
            ctx.renderer.message(t("schedule_cmd.cancelled_all", count=count), "yellow")
            return CommandResult("handled")

        if await ctx.agent.cancel_schedule(sid):
            sync_schedule_state(ctx)
            ctx.renderer.message(t("schedule_cmd.cancelled", schedule_id=sid), "yellow")
        else:
            ctx.renderer.message(t("schedule_cmd.cancel_failed", schedule_id=sid), "yellow")
        return CommandResult("handled")

    def _handle_clear(self, ctx: CommandContext) -> CommandResult:
        cleared = ctx.agent.clear_finished_schedules()
        sync_schedule_state(ctx)
        if cleared > 0:
            ctx.renderer.message(t("schedule_cmd.cleared", count=cleared), "green")
        else:
            ctx.renderer.message(t("schedule_cmd.clear_empty"))
        return CommandResult("handled")
