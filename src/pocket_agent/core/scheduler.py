"""會話內背景排程引擎（單次計時器與 5 欄位 Cron，Strategy Pattern，純標準庫）。"""

import asyncio
import calendar
import logging
import random
import re
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from pocket_agent.core.cancellation import CancellationScope, current_scope
from pocket_agent.core.subagents import get_subagent
from pocket_agent.system.constants import (
    DEFAULT_MAX_ACTIVE_SCHEDULES,
    DEFAULT_MAX_SCHEDULE_HISTORY,
    SCHEDULE_CRON_DEFAULT_MAX_ITERATIONS,
    SCHEDULE_CRON_JITTER_MAX_SEC,
    SCHEDULE_CRON_MAX_ITERATIONS,
    SCHEDULE_MAX_DURATION_SEC,
    SCHEDULE_MIN_DURATION_SEC,
)

log = logging.getLogger("pocket-agent")

SCHEDULE_TOOL_NAMES: frozenset[str] = frozenset({"schedule_task", "manage_schedule"})
_DURATION_TOKEN_RE = re.compile(r"(\d+)([smhd])", re.IGNORECASE)
_UNIT_SECONDS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def is_schedule_tool(name: str) -> bool:
    """判斷工具名稱是否屬於排程控制工具。"""
    return name in SCHEDULE_TOOL_NAMES


def parse_duration_seconds(expr: str) -> int:
    """解析單次延遲時間字串（如 '90'、'30s'、'5m'、'1h30m'、'1d'）為正整數秒數。"""
    raw = str(expr or "").strip()
    if not raw:
        raise ValueError("時間長度不可為空（範例：30s、5m、1h30m）。")
    if raw.isdigit():
        val = int(raw)
        if val <= 0:
            raise ValueError("時間長度必須大於 0 秒。")
        return val

    pos = 0
    total = 0
    for match in _DURATION_TOKEN_RE.finditer(raw):
        if match.start() != pos:
            raise ValueError(f"無效的時間長度格式：{raw}（支援 s/m/h/d，例如 5m、1h30m）")
        pos = match.end()
        amount = int(match.group(1))
        unit = match.group(2).lower()
        total += amount * _UNIT_SECONDS[unit]

    if pos != len(raw) or total <= 0:
        raise ValueError(f"無效的時間長度格式：{raw}（支援 s/m/h/d，例如 5m、1h30m）")
    return total


def _parse_cron_field(
    token: str, min_val: int, max_val: int, *, normalize_dow: bool = False
) -> tuple[frozenset[int], bool]:
    """解析單一 5 欄位 Cron 欄位並回傳 (允許值集合, 是否為受限欄位)。"""
    raw = token.strip()
    if not raw:
        raise ValueError("Cron 欄位不可為空。")
    if raw == "*":
        full = range(min_val, max_val + 1)
        vals = {0 if (normalize_dow and v == 7) else v for v in full}
        return frozenset(vals), False

    values: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Cron 欄位包含空片段：{raw}")
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit():
                raise ValueError(f"Cron 步進值必須為正整數：{part}")
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron 步進值必須大於 0：{part}")
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            start_s, end_s = base.split("-", 1)
            if not (start_s.isdigit() and end_s.isdigit()):
                raise ValueError(f"Cron 範圍必須為整數：{part}")
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"Cron 範圍起點不可大於終點：{part}")
        else:
            if not base.isdigit():
                raise ValueError(f"Cron 數值無效：{part}")
            start = end = int(base)

        if start < min_val or end > max_val:
            raise ValueError(f"Cron 數值超出範圍 [{min_val}..{max_val}]：{part}")

        for val in range(start, end + 1, step):
            values.add(0 if (normalize_dow and val == 7) else val)

    return frozenset(values), True


def _resolve_local_wall_time(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    *,
    tz: tzinfo | None,
) -> datetime | None:
    """將牆鐘時間以 fold=0 解析為目標時區（或系統動態本地時區）的 aware datetime。

    春季跳時造成的不存在分鐘會因往返比對不一致而回傳 None（跳過）；
    秋季回撥重複分鐘僅採第一次（fold=0）。
    """
    naive = datetime(year, month, day, hour, minute, fold=0)
    local_dt = naive.astimezone() if tz is None else naive.replace(tzinfo=tz, fold=0)
    utc_dt = local_dt.astimezone(timezone.utc)
    roundtrip = utc_dt.astimezone() if tz is None else utc_dt.astimezone(tz)
    if (
        roundtrip.year != year
        or roundtrip.month != month
        or roundtrip.day != day
        or roundtrip.hour != hour
        or roundtrip.minute != minute
    ):
        return None
    if roundtrip.fold != 0:
        return None
    return roundtrip


@dataclass(frozen=True)
class CronSchedule:
    """純標準庫 5 欄位標準 Cron 解析與下一次觸發時間計算器。"""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool

    @classmethod
    def parse(cls, expression: str) -> "CronSchedule":
        clean = " ".join(str(expression or "").split())
        parts = clean.split(" ")
        if len(parts) != 5:
            raise ValueError(f"Cron 表達式必須為 5 個欄位（分 時 日 月 週），收到 {len(parts)} 個：{expression!r}")
        minutes, _ = _parse_cron_field(parts[0], 0, 59)
        hours, _ = _parse_cron_field(parts[1], 0, 23)
        dom, dom_res = _parse_cron_field(parts[2], 1, 31)
        months, _ = _parse_cron_field(parts[3], 1, 12)
        dow, dow_res = _parse_cron_field(parts[4], 0, 7, normalize_dow=True)
        return cls(
            expression=clean,
            minutes=minutes,
            hours=hours,
            days_of_month=dom,
            months=months,
            days_of_week=dow,
            dom_restricted=dom_res,
            dow_restricted=dow_res,
        )

    def _matches_day(self, dt: datetime) -> bool:
        cron_dow = (dt.weekday() + 1) % 7  # Python 0=Mon..6=Sun -> Cron 0=Sun..6=Sat
        dom_ok = dt.day in self.days_of_month
        dow_ok = cron_dow in self.days_of_week
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_after(
        self,
        after: datetime,
        *,
        tz: tzinfo | None = None,
        use_local_tz: bool = False,
    ) -> datetime:
        """計算嚴格晚於 `after` 的下一次觸發時間（依目標日期時區規則，分鐘對齊）。"""
        if tz is not None:
            target_tz: tzinfo | None = tz
        elif use_local_tz or after.tzinfo is None:
            target_tz = None
        else:
            target_tz = after.tzinfo

        after_aware = after.astimezone() if after.tzinfo is None else after
        after_utc = after_aware.astimezone(timezone.utc)
        after_local = after_utc.astimezone() if target_tz is None else after_utc.astimezone(target_tz)

        start_wall = after_local.replace(tzinfo=None, second=0, microsecond=0, fold=0)
        candidate = start_wall + timedelta(minutes=1)
        limit = start_wall + timedelta(days=366 * 4 + 2)

        while candidate <= limit:
            if candidate.month not in self.months:
                year = candidate.year + (1 if candidate.month == 12 else 0)
                month = 1 if candidate.month == 12 else candidate.month + 1
                candidate = candidate.replace(year=year, month=month, day=1, hour=0, minute=0)
                continue

            if not self._matches_day(candidate):
                days_in_month = calendar.monthrange(candidate.year, candidate.month)[1]
                if candidate.day < days_in_month:
                    candidate = candidate.replace(day=candidate.day + 1, hour=0, minute=0)
                else:
                    year = candidate.year + (1 if candidate.month == 12 else 0)
                    month = 1 if candidate.month == 12 else candidate.month + 1
                    candidate = candidate.replace(year=year, month=month, day=1, hour=0, minute=0)
                continue

            if candidate.hour not in self.hours:
                later_hours = sorted(h for h in self.hours if h > candidate.hour)
                if later_hours:
                    candidate = candidate.replace(hour=later_hours[0], minute=0)
                else:
                    candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if candidate.minute not in self.minutes:
                later_mins = sorted(m for m in self.minutes if m > candidate.minute)
                if later_mins:
                    candidate = candidate.replace(minute=later_mins[0])
                else:
                    candidate = (candidate + timedelta(hours=1)).replace(minute=0)
                    continue

            resolved = _resolve_local_wall_time(
                candidate.year,
                candidate.month,
                candidate.day,
                candidate.hour,
                candidate.minute,
                tz=target_tz,
            )
            if resolved is not None and resolved.astimezone(timezone.utc) > after_utc:
                return resolved
            candidate = candidate + timedelta(minutes=1)

        raise ValueError(f"Cron 表達式在未來 4 年內無任何有效觸發時間：{self.expression}")


@dataclass
class ScheduleTriggerEvent:
    """單次排程觸發後傳遞給前端的通知事件。"""

    schedule_id: str
    kind: str
    mode: str
    prompt: str
    run_number: int
    max_iterations: int
    subagent_name: str | None = None
    job_id: str | None = None
    skipped: bool = False
    skip_reason: str = ""
    error: str = ""
    triggered_at: float = field(default_factory=time.time)


@dataclass
class ScheduledJob:
    """會話內排程工作資料模型。"""

    schedule_id: str
    kind: str  # once | cron
    mode: str  # notify | subagent
    prompt: str
    duration_seconds: int | None = None
    cron_expression: str | None = None
    subagent_name: str | None = None
    max_iterations: int = 1
    exact_timing: bool = False
    cancel_on_job_id: str | None = None
    status: str = "active"  # active | paused | completed | cancelled | failed
    created_at: float = field(default_factory=time.time)
    next_run_at: float | None = None
    last_run_at: float | None = None
    finished_at: float | None = None
    run_count: int = 0
    last_job_id: str | None = None
    last_error: str = ""
    asyncio_task: asyncio.Task[Any] | None = None
    scope: CancellationScope | None = None
    _cron: CronSchedule | None = None
    _wake_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _pause_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _remaining_sec: float | None = field(default=None, repr=False)
    _target_dt: datetime | None = field(default=None, repr=False)
    _finalized: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self._pause_event.set()


class ScheduleExecutionStrategy(ABC):
    """排程到期執行策略介面（Strategy Pattern）。"""

    @abstractmethod
    def execute(self, parent: Any, job: ScheduledJob, run_number: int) -> ScheduleTriggerEvent:
        """執行單次排程觸發並回傳通知事件。"""


class NotifyOnlyStrategy(ScheduleExecutionStrategy):
    """純提醒通知策略（0 Token，僅傳遞提示事件）。"""

    def execute(self, parent: Any, job: ScheduledJob, run_number: int) -> ScheduleTriggerEvent:
        _ = parent
        return ScheduleTriggerEvent(
            schedule_id=job.schedule_id,
            kind=job.kind,
            mode=job.mode,
            prompt=job.prompt,
            run_number=run_number,
            max_iterations=job.max_iterations,
        )


class ReadonlySubagentStrategy(ScheduleExecutionStrategy):
    """背景唯讀子代理策略（複用 BackgroundSubagentManager 與唯讀工具白名單）。"""

    def execute(self, parent: Any, job: ScheduledJob, run_number: int) -> ScheduleTriggerEvent:
        sub_name = job.subagent_name or ""
        if job.last_job_id and hasattr(parent, "get_background_job"):
            prev_job = parent.get_background_job(job.last_job_id)
            if prev_job is not None and getattr(prev_job, "status", None) == "running":
                return ScheduleTriggerEvent(
                    schedule_id=job.schedule_id,
                    kind=job.kind,
                    mode=job.mode,
                    prompt=job.prompt,
                    run_number=run_number,
                    max_iterations=job.max_iterations,
                    subagent_name=sub_name,
                    job_id=job.last_job_id,
                    skipped=True,
                    skip_reason="previous_run_still_running",
                )

        try:
            bg_job = parent.start_background_subagent(sub_name, job.prompt)
        except (RuntimeError, ValueError) as exc:
            return ScheduleTriggerEvent(
                schedule_id=job.schedule_id,
                kind=job.kind,
                mode=job.mode,
                prompt=job.prompt,
                run_number=run_number,
                max_iterations=job.max_iterations,
                subagent_name=sub_name,
                skipped=True,
                skip_reason="start_failed",
                error=str(exc),
            )

        job.last_job_id = bg_job.job_id
        return ScheduleTriggerEvent(
            schedule_id=job.schedule_id,
            kind=job.kind,
            mode=job.mode,
            prompt=job.prompt,
            run_number=run_number,
            max_iterations=job.max_iterations,
            subagent_name=sub_name,
            job_id=bg_job.job_id,
        )


EXECUTION_STRATEGIES: dict[str, ScheduleExecutionStrategy] = {
    "notify": NotifyOnlyStrategy(),
    "subagent": ReadonlySubagentStrategy(),
}


class ScheduleManager:
    """管理主代理於單一 asyncio 事件迴圈上的會話內背景排程。"""

    def __init__(
        self,
        parent: Any,
        *,
        max_active: int = DEFAULT_MAX_ACTIVE_SCHEDULES,
        max_history: int = DEFAULT_MAX_SCHEDULE_HISTORY,
        local_tz: tzinfo | None = None,
        now_utc_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._parent = parent
        self._max_active = max(1, int(max_active))
        self._max_history = max(1, int(max_history))
        self._schedules: dict[str, ScheduledJob] = {}
        self._local_tz: tzinfo | None = local_tz
        self._now_utc: Callable[[], datetime] = now_utc_fn or (lambda: datetime.now(timezone.utc))
        self.on_state_change: Callable[[], None] | None = None
        self.on_triggered: Callable[[ScheduleTriggerEvent], None] | None = None

    def _current_utc_now(self) -> datetime:
        now = self._now_utc()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _notify_state_change(self) -> None:
        cb = self.on_state_change
        if callable(cb):
            try:
                cb()
            except Exception:
                log.debug("scheduler on_state_change 回呼失敗", exc_info=True)

    def _notify_triggered(self, event: ScheduleTriggerEvent) -> None:
        cb = self.on_triggered
        if callable(cb):
            try:
                cb(event)
            except Exception:
                log.debug("scheduler on_triggered 回呼失敗", exc_info=True)

    def _has_running_child_job(self, job: ScheduledJob) -> bool:
        """判斷排程關聯的最後一次背景子代理工作是否仍在執行中。"""
        if not job.last_job_id or not hasattr(self._parent, "get_background_job"):
            return False
        child = self._parent.get_background_job(job.last_job_id)
        return child is not None and getattr(child, "status", None) == "running"

    def _is_cancellable(self, job: ScheduledJob) -> bool:
        """排程仍在待命／暫停，或雖已完成觸發但關聯子代理仍在執行時，皆可透過排程 ID 取消。"""
        return job.status in ("active", "paused") or self._has_running_child_job(job)

    def _prune_history(self) -> None:
        finished = [s for s in self._schedules.values() if not self._is_cancellable(s)]
        if len(finished) <= self._max_history:
            return
        finished.sort(key=lambda s: s.created_at)
        for old in finished[: len(finished) - self._max_history]:
            self._schedules.pop(old.schedule_id, None)

    def _finalize_schedule(
        self,
        job: ScheduledJob,
        *,
        status: str | None = None,
        notify: bool = True,
    ) -> bool:
        """將排程冪等轉移至終態並裁剪歷史，確保立即取消時亦遵守上限。"""
        if status is not None and job.status in ("active", "paused"):
            job.status = status
        if job.status in ("active", "paused"):
            return False
        if job.finished_at is None:
            job.finished_at = time.time()
        job.next_run_at = None
        if job._finalized:
            return False
        job._finalized = True
        self._prune_history()
        if notify:
            self._notify_state_change()
        return True

    def _compute_next_cron_delay(self, job: ScheduledJob) -> float:
        assert job._cron is not None
        now_utc = self._current_utc_now()
        anchor_utc = max(now_utc, job._target_dt.astimezone(timezone.utc)) if job._target_dt is not None else now_utc
        target_dt = job._cron.next_after(
            anchor_utc,
            tz=self._local_tz,
            use_local_tz=(self._local_tz is None),
        )
        job._target_dt = target_dt
        jitter = 0.0 if job.exact_timing else random.uniform(0.0, float(SCHEDULE_CRON_JITTER_MAX_SEC))
        next_ts = target_dt.timestamp() + jitter
        job.next_run_at = next_ts
        return max(0.05, next_ts - now_utc.timestamp())

    def create(
        self,
        *,
        prompt: str,
        duration_seconds: int | None = None,
        cron_expression: str | None = None,
        mode: str = "notify",
        subagent_name: str | None = None,
        max_iterations: int | None = None,
        exact_timing: bool = False,
        cancel_on_job_id: str | None = None,
    ) -> ScheduledJob:
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise ValueError("排程內容或提醒訊息不可為空。")

        clean_cron = str(cron_expression or "").strip()
        if clean_cron and duration_seconds == 0:
            duration_seconds = None

        has_dur = duration_seconds is not None
        has_cron = bool(clean_cron)
        if not has_dur and not has_cron:
            raise ValueError("必須提供 duration_seconds（單次延遲秒數）或 cron_expression（5 欄位 Cron）其中之一。")
        if has_dur and has_cron:
            raise ValueError(
                f"不可同時提供 duration_seconds ({duration_seconds}) 與 cron_expression ({cron_expression!r})；"
                "週期排程請只傳 cron_expression，單次計時請只傳 duration_seconds。"
            )

        clean_mode = str(mode or "notify").strip().lower()
        if clean_mode not in EXECUTION_STRATEGIES:
            raise ValueError(f"不支援的排程執行模式：{clean_mode}（僅支援 notify / subagent）")

        clean_sub: str | None = None
        if clean_mode == "subagent":
            clean_sub = str(subagent_name or "").strip()
            if not clean_sub:
                raise ValueError("subagent 模式必須指定唯讀子代理名稱。")
            sub_cfg = get_subagent(clean_sub)
            if not sub_cfg:
                raise ValueError(f"找不到子代理：{clean_sub}")
            readonly_tools = self._parent.resolve_readonly_subagent_tools(sub_cfg.get("allowed_tools"))
            if not readonly_tools:
                raise ValueError(f"子代理「{clean_sub}」沒有可用的唯讀免確認工具，無法排程背景執行。")

        active_count = sum(1 for s in self._schedules.values() if s.status in ("active", "paused"))
        if active_count >= self._max_active:
            raise RuntimeError(f"會話內排程已達同時數量上限（{self._max_active} 個），請先取消或等待完成。")

        cron_obj: CronSchedule | None = None
        clean_cron_expr: str | None = None
        clean_dur: int | None = None
        if has_dur:
            clean_dur = int(duration_seconds)  # type: ignore[arg-type]
            if clean_dur < SCHEDULE_MIN_DURATION_SEC or clean_dur > SCHEDULE_MAX_DURATION_SEC:
                raise ValueError(
                    f"單次計時秒數須介於 {SCHEDULE_MIN_DURATION_SEC} 至 {SCHEDULE_MAX_DURATION_SEC} 秒之間。"
                )
            kind = "once"
            resolved_max = 1
            next_ts: float | None = time.time() + clean_dur
        else:
            cron_obj = CronSchedule.parse(str(cron_expression))
            clean_cron_expr = cron_obj.expression
            cron_obj.next_after(
                self._current_utc_now(),
                tz=self._local_tz,
                use_local_tz=(self._local_tz is None),
            )
            kind = "cron"
            raw_max = SCHEDULE_CRON_DEFAULT_MAX_ITERATIONS if max_iterations is None else int(max_iterations)
            if raw_max < 1 or raw_max > SCHEDULE_CRON_MAX_ITERATIONS:
                raise ValueError(f"Cron 最大執行次數須介於 1 至 {SCHEDULE_CRON_MAX_ITERATIONS} 之間。")
            resolved_max = raw_max
            next_ts = None

        loop = asyncio.get_running_loop()
        if not loop.is_running():
            raise RuntimeError("asyncio 事件迴圈尚未啟動，無法建立排程。")

        schedule_id = f"sch-{uuid.uuid4().hex[:6]}"
        clean_watch = str(cancel_on_job_id or "").strip() or None
        job = ScheduledJob(
            schedule_id=schedule_id,
            kind=kind,
            mode=clean_mode,
            prompt=clean_prompt,
            duration_seconds=clean_dur,
            cron_expression=clean_cron_expr,
            subagent_name=clean_sub,
            max_iterations=resolved_max,
            exact_timing=bool(exact_timing),
            cancel_on_job_id=clean_watch if kind == "once" else None,
            next_run_at=next_ts,
            scope=CancellationScope(),
            _cron=cron_obj,
        )
        if kind == "cron":
            self._compute_next_cron_delay(job)

        self._schedules[schedule_id] = job
        job.asyncio_task = loop.create_task(self._runner(job))
        job.asyncio_task.add_done_callback(
            lambda task, target=job: self._finalize_schedule(
                target,
                status="cancelled" if task.cancelled() else "completed",
            )
        )
        self._notify_state_change()
        log.info("SCHEDULE created id=%s kind=%s mode=%s", schedule_id, kind, clean_mode)
        return job

    async def _sleep_until_fire(self, job: ScheduledJob) -> bool:
        """等待直到到期或被取消，期間支援暫停／恢復。回傳 True 代表可觸發。"""
        while True:
            await job._pause_event.wait()
            if job.status != "active":
                return False

            if job.kind == "once":
                if job.next_run_at is None:
                    rem = job._remaining_sec if job._remaining_sec is not None else float(job.duration_seconds or 1)
                    job.next_run_at = time.time() + max(0.05, rem)
                    job._remaining_sec = None
                delay = max(0.0, job.next_run_at - time.time())
            else:
                if job.next_run_at is None:
                    delay = self._compute_next_cron_delay(job)
                else:
                    delay = max(0.0, job.next_run_at - time.time())

            job._wake_event.clear()
            if delay <= 0.0:
                return job.status == "active"

            try:
                await asyncio.wait_for(job._wake_event.wait(), timeout=delay)
                # 被喚醒（例如暫停或狀態變更），回到迴圈頂端重新檢查狀態
                continue
            except asyncio.TimeoutError:
                if job.status != "active":
                    return False
                if job.next_run_at is not None and time.time() < job.next_run_at:
                    continue
                return True

    async def _runner(self, job: ScheduledJob) -> None:
        from pocket_agent.system.paths import session_scope

        token = current_scope.set(job.scope) if job.scope is not None else None
        strategy = EXECUTION_STRATEGIES[job.mode]
        try:
            while job.status in ("active", "paused"):
                ready = await self._sleep_until_fire(job)
                if not ready:
                    break

                job.run_count += 1
                job.last_run_at = time.time()
                job.next_run_at = None

                with session_scope(getattr(self._parent, "session_id", None)):
                    event = strategy.execute(self._parent, job, job.run_count)

                job.last_error = event.error
                self._notify_triggered(event)

                if job.status not in ("active", "paused"):
                    break
                if job.kind == "once" or job.run_count >= job.max_iterations:
                    job.status = "completed"
                    job.finished_at = time.time()
                    break
                if job.status == "paused":
                    continue

                self._compute_next_cron_delay(job)
                self._notify_state_change()
        except asyncio.CancelledError:
            if job.status in ("active", "paused"):
                job.status = "cancelled"
                job.finished_at = time.time()
        except Exception as exc:
            job.status = "failed"
            job.last_error = f"{type(exc).__name__}: {exc}"
            job.finished_at = time.time()
            log.warning("排程 %s 執行失敗：%s", job.schedule_id, exc)
        finally:
            job.next_run_at = None
            if job.scope is not None:
                await job.scope.drain()
            if token is not None:
                current_scope.reset(token)
            self._finalize_schedule(job)

    def list_schedules(self) -> list[ScheduledJob]:
        return list(self._schedules.values())

    def list_active(self) -> list[ScheduledJob]:
        return [s for s in self._schedules.values() if s.status in ("active", "paused")]

    def get(self, schedule_id: str) -> ScheduledJob | None:
        return self._schedules.get(str(schedule_id or "").strip())

    def counts(self) -> tuple[int, int]:
        active = sum(1 for s in self._schedules.values() if s.status == "active")
        paused = sum(1 for s in self._schedules.values() if s.status == "paused")
        return active, paused

    def next_active_summary(self) -> dict[str, Any] | None:
        upcoming = [s for s in self._schedules.values() if s.status == "active" and s.next_run_at is not None]
        if not upcoming:
            return None
        nearest = min(upcoming, key=lambda s: float(s.next_run_at or float("inf")))
        return {
            "schedule_id": nearest.schedule_id,
            "next_run_at": nearest.next_run_at,
            "mode": nearest.mode,
        }

    def pause(self, schedule_id: str) -> bool:
        job = self.get(schedule_id)
        if job is None or job.status != "active":
            return False
        job.status = "paused"
        if job.kind == "once" and job.next_run_at is not None:
            job._remaining_sec = max(0.05, job.next_run_at - time.time())
        job.next_run_at = None
        job._target_dt = None
        job._pause_event.clear()
        job._wake_event.set()
        self._notify_state_change()
        return True

    def resume(self, schedule_id: str) -> bool:
        job = self.get(schedule_id)
        if job is None or job.status != "paused":
            return False
        job.status = "active"
        if job.kind == "once":
            rem = job._remaining_sec if job._remaining_sec is not None else float(job.duration_seconds or 1)
            job.next_run_at = time.time() + max(0.05, rem)
            job._remaining_sec = None
        else:
            self._compute_next_cron_delay(job)
        job._pause_event.set()
        job._wake_event.set()
        self._notify_state_change()
        return True

    async def cancel(self, schedule_id: str) -> bool:
        job = self.get(schedule_id)
        if job is None or not self._is_cancellable(job):
            return False
        was_active = job.status in ("active", "paused")
        if was_active:
            job.status = "cancelled"
            job.finished_at = time.time()
            job.next_run_at = None
            job._pause_event.set()
            job._wake_event.set()
            if job.scope is not None:
                job.scope.cancel()
            if job.asyncio_task is not None and not job.asyncio_task.done():
                job.asyncio_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(job.asyncio_task), timeout=1.0)
                except asyncio.TimeoutError, asyncio.CancelledError, Exception:
                    pass
        child_cancelled = False
        if (
            job.last_job_id
            and hasattr(self._parent, "get_background_job")
            and hasattr(self._parent, "cancel_background_job")
        ):
            child = self._parent.get_background_job(job.last_job_id)
            if child is not None and getattr(child, "status", None) == "running":
                try:
                    child_cancelled = bool(await self._parent.cancel_background_job(job.last_job_id))
                except Exception:
                    log.debug("取消排程關聯背景子代理失敗：%s", job.last_job_id, exc_info=True)
        if was_active:
            self._finalize_schedule(job, status="cancelled")
            return True
        if child_cancelled:
            self._notify_state_change()
        return child_cancelled

    async def cancel_all(self) -> int:
        targets = [s.schedule_id for s in self._schedules.values() if self._is_cancellable(s)]
        cancelled = 0
        for sid in targets:
            if await self.cancel(sid):
                cancelled += 1
        return cancelled

    def clear_finished(self) -> int:
        finished_ids = [sid for sid, s in self._schedules.items() if not self._is_cancellable(s)]
        for sid in finished_ids:
            self._schedules.pop(sid, None)
        if finished_ids:
            self._notify_state_change()
        return len(finished_ids)

    def notify_background_job_finished(self, bg_job_id: str) -> int:
        """當指定背景子代理結束時，自動提前取消監聽該 job_id 的單次排程。"""
        clean_id = str(bg_job_id or "").strip()
        if not clean_id:
            return 0
        cancelled = 0
        for job in list(self._schedules.values()):
            if job.kind == "once" and job.status in ("active", "paused") and job.cancel_on_job_id == clean_id:
                job._pause_event.set()
                job._wake_event.set()
                if job.scope is not None:
                    job.scope.cancel()
                if job.asyncio_task is not None and not job.asyncio_task.done():
                    job.asyncio_task.cancel()
                self._finalize_schedule(job, status="cancelled", notify=False)
                cancelled += 1
        if cancelled:
            self._notify_state_change()
        return cancelled

    async def shutdown(self, timeout: float = 3.0) -> None:
        running = [s for s in self._schedules.values() if s.status in ("active", "paused")]
        if not running:
            return
        for job in running:
            job.status = "cancelled"
            job.finished_at = time.time()
            job.next_run_at = None
            job._pause_event.set()
            job._wake_event.set()
            if job.scope is not None:
                job.scope.cancel()
            if job.asyncio_task is not None and not job.asyncio_task.done():
                job.asyncio_task.cancel()
        tasks = [s.asyncio_task for s in running if s.asyncio_task is not None and not s.asyncio_task.done()]
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
            except (asyncio.TimeoutError, Exception) as err:
                log.warning("背景排程關閉逾時或失敗 (%s 秒): %s", timeout, err)
        for job in running:
            self._finalize_schedule(job, status="cancelled", notify=False)
        self._notify_state_change()


def schedule_tools(readonly_subagents: list[str] | None = None) -> list[dict[str, Any]]:
    """回傳供主代理呼叫的背景排程建立與管理工具 Schema。"""
    sub_prop: dict[str, Any] = {
        "type": "string",
        "description": "mode 為 subagent 時必填之唯讀子代理名稱（例如 verifier、researcher、finder）。",
    }
    if readonly_subagents:
        sub_prop["enum"] = list(readonly_subagents)

    return [
        {
            "type": "function",
            "name": "schedule_task",
            "description": (
                "建立會話內背景排程（僅於本次 CLI 開啟期間有效）。"
                "週期排程請只傳 cron_expression（省略 duration_seconds）；"
                "單次計時請只傳 duration_seconds（省略 cron_expression）。"
                "mode='notify' 為 0 Token 純提醒；"
                "mode='subagent' 會在到期時於背景啟動唯讀子代理執行研究或巡檢"
                "（注意：背景子代理嚴格唯讀、無法自行取消或修改排程，也無法執行寫入或合併，"
                "結果需由使用者透過 /jobs show 或 /jobs collect 檢視與接續）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": (
                            "到期時的提醒文字（notify 模式）或交辦給唯讀子代理的完整任務描述（subagent 模式）。"
                        ),
                    },
                    "duration_seconds": {
                        "type": "integer",
                        "description": (
                            f"單次延遲秒數（{SCHEDULE_MIN_DURATION_SEC}~{SCHEDULE_MAX_DURATION_SEC}），"
                            "與 cron_expression 互斥。"
                        ),
                    },
                    "cron_expression": {
                        "type": "string",
                        "description": (
                            "標準 5 欄位 Cron 表達式（分 時 日 月 週，如 '*/10 * * * *'），與 duration_seconds 互斥。"
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["notify", "subagent"],
                        "description": "執行模式：notify（純提醒，預設）或 subagent（背景唯讀子代理）。",
                    },
                    "subagent_name": sub_prop,
                    "max_iterations": {
                        "type": "integer",
                        "description": (
                            f"Cron 排程最多觸發次數（預設 {SCHEDULE_CRON_DEFAULT_MAX_ITERATIONS}，"
                            f"上限 {SCHEDULE_CRON_MAX_ITERATIONS}）。"
                        ),
                    },
                    "exact_timing": {
                        "type": "boolean",
                        "description": "Cron 排程是否取消隨機抖動以準點觸發（預設 false）。",
                    },
                    "cancel_on_job_id": {
                        "type": "string",
                        "description": ("選填（僅單次計時器）：當指定之背景子代理 job_id 結束時自動提前取消此計時器。"),
                    },
                },
                "required": ["prompt"],
            },
        },
        {
            "type": "function",
            "name": "manage_schedule",
            "description": "查詢、暫停、恢復或取消會話內的背景排程工作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "status", "pause", "resume", "cancel", "cancel_all"],
                        "description": "操作類型。",
                    },
                    "schedule_id": {
                        "type": "string",
                        "description": "目標排程 ID（status / pause / resume / cancel 必填）。",
                    },
                },
                "required": ["action"],
            },
        },
    ]
