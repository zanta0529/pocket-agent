"""Tests for session-scoped background scheduling (/schedule & ScheduleManager)."""

import asyncio
from datetime import datetime, timedelta, timezone, tzinfo
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text
from rich.cells import cell_len
from rich.console import Console

from pocket_agent.core import scheduler as sched_mod
from pocket_agent.core.agent import Agent
from pocket_agent.core.routing import AutoRouteConfig, RoleModelConfig
from pocket_agent.core.scheduler import (
    CronSchedule,
    ScheduleManager,
    parse_duration_seconds,
)
from pocket_agent.core.tool_registry import default_tool_registry
from pocket_agent.engines.base import EventText, EventUsage
from pocket_agent.frontend.cli.arg_completers import complete_slash_command_args
from pocket_agent.frontend.cli.commands import CommandHandler
from pocket_agent.frontend.cli.render import CliRenderer, toolbar
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.system.constants import PROVIDER_GEMINI


def _make_agent() -> Agent:
    mock_mcp = Mock()
    mock_mcp.openai_tools.return_value = []
    return Agent(client=Mock(), mcp=mock_mcp, model="m", provider="openai")


def _make_renderer() -> CliRenderer:
    return CliRenderer(Console(file=StringIO(), force_terminal=False, no_color=True, width=120))


# ── 1. Duration parsing ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("30", 30),
        ("30s", 30),
        ("5m", 300),
        ("2h", 7200),
        ("1d", 86400),
        ("1h30m", 5400),
        ("2m30s", 150),
        ("1D2H3M4S", 86400 + 7200 + 180 + 4),
    ],
)
def test_parse_duration_seconds_valid(expr: str, expected: int) -> None:
    assert parse_duration_seconds(expr) == expected


@pytest.mark.parametrize("expr", ["", "0", "0s", "-5m", "5w", "abc", "10m extra", "m5"])
def test_parse_duration_seconds_invalid(expr: str) -> None:
    with pytest.raises(ValueError):
        parse_duration_seconds(expr)


# ── 2. CronSchedule parsing & next_after ─────────────────────────────────────


def test_cron_schedule_fields_and_sunday_normalization() -> None:
    cron = CronSchedule.parse("0,30 9-17/4 * * 0,7")
    assert cron.minutes == frozenset({0, 30})
    assert cron.hours == frozenset({9, 13, 17})
    assert cron.days_of_week == frozenset({0})

    # 2026-12-05 is Saturday -> next Sunday is 2026-12-06
    base = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)
    nxt = cron.next_after(base)
    assert nxt == datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)


def test_cron_schedule_dom_dow_posix_union() -> None:
    # 15th of month OR Monday (1)
    cron = CronSchedule.parse("0 12 15 * 1")
    # 2026-12-13 is Sunday -> 2026-12-14 is Monday (matches DOW=1)
    base = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    assert cron.next_after(base) == datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def test_cron_schedule_leap_year_feb_29() -> None:
    cron = CronSchedule.parse("0 0 29 2 *")
    base = datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc)
    assert cron.next_after(base) == datetime(2028, 2, 29, 0, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "10-5 * * * *",
        "abc * * * *",
        "0 0 31 2 *",
    ],
)
def test_cron_schedule_invalid_fail_closed(expr: str) -> None:
    with pytest.raises(ValueError):
        cron = CronSchedule.parse(expr)
        cron.next_after(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc))


# ── 3. ScheduleManager lifecycle & strategies ────────────────────────────────


def test_schedule_manager_oneshot_notify(monkeypatch) -> None:
    monkeypatch.setattr(sched_mod, "SCHEDULE_MIN_DURATION_SEC", 0)

    async def _run() -> None:
        agent = _make_agent()
        events = []
        done = asyncio.Event()

        def _on_trig(ev) -> None:
            events.append(ev)
            done.set()

        assert agent.scheduler is not None
        agent.scheduler.on_triggered = _on_trig

        job = agent.create_schedule(prompt="喝水提醒", duration_seconds=0, mode="notify")
        await asyncio.wait_for(done.wait(), timeout=1.0)
        await asyncio.sleep(0.05)

        assert len(events) == 1
        assert events[0].schedule_id == job.schedule_id
        assert events[0].mode == "notify"
        assert job.status == "completed"
        assert job.run_count == 1
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_schedule_manager_cron_max_iterations(monkeypatch) -> None:
    async def _run() -> None:
        agent = _make_agent()
        assert agent.scheduler is not None
        monkeypatch.setattr(agent.scheduler, "_compute_next_cron_delay", lambda _j: 0.02)

        events = []
        done = asyncio.Event()

        def _on_trig(ev) -> None:
            events.append(ev)
            if len(events) >= 2:
                done.set()

        agent.scheduler.on_triggered = _on_trig
        job = agent.create_schedule(
            prompt="週期檢查",
            cron_expression="*/5 * * * *",
            mode="notify",
            max_iterations=2,
            exact_timing=True,
        )
        await asyncio.wait_for(done.wait(), timeout=1.0)
        await asyncio.sleep(0.05)

        assert len(events) == 2
        assert job.status == "completed"
        assert job.run_count == 2
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_schedule_manager_pause_resume_cancel_and_shutdown() -> None:
    async def _run() -> None:
        agent = _make_agent()
        job = agent.create_schedule(prompt="稍後提醒", duration_seconds=60, mode="notify")
        assert agent.schedule_counts() == (1, 0)

        assert agent.pause_schedule(job.schedule_id) is True
        assert job.status == "paused"
        assert agent.schedule_counts() == (0, 1)

        assert agent.resume_schedule(job.schedule_id) is True
        assert job.status == "active"
        assert agent.schedule_counts() == (1, 0)

        assert await agent.cancel_schedule(job.schedule_id) is True
        assert job.status == "cancelled"
        assert agent.schedule_counts() == (0, 0)

        job2 = agent.create_schedule(prompt="另一筆", duration_seconds=60, mode="notify")
        await agent.shutdown(timeout=1.0)
        assert job2.status == "cancelled"

    asyncio.run(_run())


def test_schedule_manager_subagent_and_non_overlap(monkeypatch) -> None:
    monkeypatch.setattr(sched_mod, "SCHEDULE_MIN_DURATION_SEC", 0)

    async def _run() -> None:
        agent = _make_agent()
        assert agent.scheduler is not None
        monkeypatch.setattr(agent.scheduler, "_compute_next_cron_delay", lambda _j: 0.02)

        sub_cfg = {"name": "verifier", "allowed_tools": ["read_file"], "prompt": "check"}
        running_job = SimpleNamespace(job_id="bg-111111", status="running")
        start_calls: list[tuple[str, str]] = []

        def _fake_start(name: str, task: str):
            start_calls.append((name, task))
            return running_job

        monkeypatch.setattr(agent, "start_background_subagent", _fake_start)
        monkeypatch.setattr(agent, "get_background_job", lambda jid: running_job if jid == "bg-111111" else None)

        events = []
        done = asyncio.Event()

        def _on_trig(ev) -> None:
            events.append(ev)
            if len(events) >= 2:
                done.set()

        agent.scheduler.on_triggered = _on_trig

        with patch("pocket_agent.core.scheduler.get_subagent", return_value=sub_cfg):
            job = agent.create_schedule(
                prompt="檢查 CI",
                cron_expression="*/5 * * * *",
                mode="subagent",
                subagent_name="verifier",
                max_iterations=2,
            )
            await asyncio.wait_for(done.wait(), timeout=1.0)
            await asyncio.sleep(0.05)

        assert len(start_calls) == 1
        assert len(events) == 2
        assert events[0].skipped is False and events[0].job_id == "bg-111111"
        assert events[1].skipped is True and events[1].skip_reason == "previous_run_still_running"
        assert job.status == "completed"
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_schedule_manager_cancel_on_bg_job_finished_and_cap() -> None:
    async def _run() -> None:
        agent = _make_agent()
        assert agent.scheduler is not None

        watcher = agent.create_schedule(
            prompt="bg timeout",
            duration_seconds=60,
            mode="notify",
            cancel_on_job_id="bg-abc",
        )
        cancelled = agent.scheduler.notify_background_job_finished("bg-abc")
        await asyncio.sleep(0.05)
        assert cancelled == 1
        assert watcher.status == "cancelled"

        for idx in range(5):
            agent.create_schedule(prompt=f"p{idx}", duration_seconds=60)
        with pytest.raises(RuntimeError):
            agent.create_schedule(prompt="overflow", duration_seconds=60)

        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_schedule_manager_rejects_non_readonly_subagent() -> None:
    async def _run() -> None:
        agent = _make_agent()
        bad_cfg = {"name": "writer", "allowed_tools": ["write_to_file", "run_command"], "prompt": "x"}
        with patch("pocket_agent.core.scheduler.get_subagent", return_value=bad_cfg):
            with pytest.raises(ValueError):
                agent.create_schedule(
                    prompt="write",
                    duration_seconds=30,
                    mode="subagent",
                    subagent_name="writer",
                )
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


# ── 4. ToolRegistry integration ──────────────────────────────────────────────


def test_schedule_tool_handler_create_and_manage() -> None:
    async def _run() -> None:
        agent = _make_agent()
        h_create = default_tool_registry.resolve("schedule_task")
        res1 = await h_create.execute(
            "schedule_task",
            {"prompt": "測試工具排程", "duration_seconds": 30},
            "c1",
            agent,
        )
        assert "sch-" in res1.output

        h_mgr = default_tool_registry.resolve("manage_schedule")
        res_list = await h_mgr.execute("manage_schedule", {"action": "list"}, "c2", agent)
        assert "測試工具排程" in res_list.output

        res_cancel = await h_mgr.execute("manage_schedule", {"action": "cancel_all"}, "c3", agent)
        assert "已取消 1 個" in res_cancel.output
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


# ── 5. CLI /schedule command & /new interactive prompt ───────────────────────


def test_cli_schedule_structured_and_natural_language() -> None:
    async def _run() -> None:
        agent = _make_agent()
        state = CliState("openai", "m")
        renderer = _make_renderer()
        reader = SimpleNamespace(choose=AsyncMock(return_value=None))
        handler = CommandHandler(agent, state, reader, renderer, [])

        # Structured one-shot
        r1 = await handler.dispatch("/schedule in 5m 記得休息")
        assert r1.action == "handled"
        assert state.active_schedules_count == 1

        # Structured cron with --bg
        sub_cfg = {"name": "verifier", "allowed_tools": ["read_file"], "prompt": "check"}
        with patch("pocket_agent.core.scheduler.get_subagent", return_value=sub_cfg):
            r2 = await handler.dispatch('/schedule every "*/10 * * * *" --bg verifier --max 3 --exact 巡檢 CI')
        assert r2.action == "handled"
        assert state.active_schedules_count == 2

        # List & cancel all
        r_list = await handler.dispatch("/schedule")
        assert r_list.action == "handled"

        r_cancel = await handler.dispatch("/schedule cancel all")
        assert r_cancel.action == "handled"
        assert state.active_schedules_count == 0

        r_clear = await handler.dispatch("/schedule clear")
        assert r_clear.action == "handled"
        assert agent.list_schedules() == []

        # Natural language fallback
        r_nl = await handler.dispatch("/schedule 10 分鐘後提醒我開會")
        assert r_nl.action == "chat"
        assert "schedule_task" in r_nl.prompt
        assert r_nl.display_text == "/schedule 10 分鐘後提醒我開會"

        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_new_command_prompts_keep_or_stop_schedules() -> None:
    async def _run() -> None:
        agent = _make_agent()
        state = CliState("openai", "m")
        renderer = _make_renderer()

        # Keep schedules
        agent.create_schedule(prompt="keep me", duration_seconds=60)
        reader_keep = SimpleNamespace(choose=AsyncMock(return_value="保留並繼續執行（推薦）"))
        handler_keep = CommandHandler(agent, state, reader_keep, renderer, [])
        await handler_keep.dispatch("/new")
        reader_keep.choose.assert_awaited_once()
        assert len(agent.list_active_schedules()) == 1

        # Stop schedules
        reader_stop = SimpleNamespace(choose=AsyncMock(return_value="全部停止並取消排程"))
        handler_stop = CommandHandler(agent, state, reader_stop, renderer, [])
        await handler_stop.dispatch("/new")
        reader_stop.choose.assert_awaited_once()
        assert len(agent.list_active_schedules()) == 0
        assert state.active_schedules_count == 0

        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


# ── 6. Autocomplete & Toolbar rendering ──────────────────────────────────────


def test_schedule_arg_completer() -> None:
    async def _run() -> None:
        agent = _make_agent()
        state = CliState("openai", "m")
        job = agent.create_schedule(prompt="補全測試", duration_seconds=60)

        sub_comps = [
            c.text for c in complete_slash_command_args("/schedule ", state, agent, lambda *_a, **_kw: iter(()))
        ]
        assert {"in", "every", "list", "pause", "resume", "cancel", "clear"}.issubset(set(sub_comps))

        cancel_comps = [
            c.text for c in complete_slash_command_args("/schedule cancel ", state, agent, lambda *_a, **_kw: iter(()))
        ]
        assert job.schedule_id in cancel_comps

        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


@pytest.mark.parametrize("width", [0, 1, 5, 40, 60, 80, 120])
def test_toolbar_renders_schedule_badge_within_width(width: int) -> None:
    state = CliState("openai", "gpt-6-astra")
    state.active_schedules_count = 2
    state.next_schedule_time = "14:30:00"
    rendered = fragment_list_to_text(toolbar(state, width))
    assert cell_len(rendered) <= width
    if width >= 80:
        assert "2 排程" in rendered


def test_schedule_zero_duration_with_cron_and_distinct_errors() -> None:
    async def _run() -> None:
        agent = _make_agent()
        h_create = default_tool_registry.resolve("schedule_task")

        # duration_seconds=0 alongside cron_expression should normalize cleanly
        res_ok = await h_create.execute(
            "schedule_task",
            {"prompt": "每分鐘檢查", "duration_seconds": 0, "cron_expression": "* * * * *"},
            "c1",
            agent,
        )
        assert "sch-" in res_ok.output

        # Missing both should return actionable error echoing received keys
        res_none = await h_create.execute(
            "schedule_task",
            {"prompt": "缺少時間參數", "interval": 60},
            "c2",
            agent,
        )
        assert "[ERROR]" in res_none.output
        assert "interval" in res_none.output

        # Providing both non-zero duration and cron should distinguish the conflict
        with pytest.raises(ValueError, match="不可同時提供"):
            agent.create_schedule(prompt="衝突", duration_seconds=30, cron_expression="* * * * *")

        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_auto_route_planner_sees_schedule_tools() -> None:
    class _PlannerOnlyEngine:
        supports_image_generation = False
        supports_reasoning_effort = True
        provider_name = PROVIDER_GEMINI
        model = "gemini-4-neon"

        def __init__(self) -> None:
            self.tool_names: list[str] = []

        def context_window(self) -> int:
            return 128_000

        async def fetch_context_window(self) -> int:
            return 128_000

        def format_reasoning_param(self, reasoning_effort: str | None) -> str | None:
            return reasoning_effort

        def is_non_retryable_error(self, _exc: Exception) -> bool:
            return False

        def is_context_overflow(self, _exc: Exception) -> bool:
            return False

        def is_invalid_tool_call_error(self, _exc: Exception) -> bool:
            return False

        def connection_error_hint(self, _exc: Exception) -> str | None:
            return None

        async def stream_chat(self, input_items, instructions, tools, **_kwargs):
            _ = (input_items, instructions)
            self.tool_names = [t["name"] for t in tools]
            yield EventText("Planner 可見排程工具")
            yield EventUsage(total_tokens=10, input_tokens=5)

    mock_mcp = Mock()
    mock_mcp.openai_tools.return_value = []
    planner_eng = _PlannerOnlyEngine()
    agent = Agent(client=Mock(), mcp=mock_mcp, model="gemini-4-neon", provider=PROVIDER_GEMINI)
    agent._model_engines[(PROVIDER_GEMINI, id(agent.client), "gemini-4-neon")] = planner_eng
    agent._engine_cache = ((PROVIDER_GEMINI, id(agent.client), "gemini-4-neon"), planner_eng)
    agent.set_auto_route(
        AutoRouteConfig(
            provider=PROVIDER_GEMINI,
            planner=RoleModelConfig("gemini-4-neon", "high"),
            executor=RoleModelConfig("gemini-4-hydrogen", "medium"),
        )
    )

    asyncio.run(agent.chat("請每分鐘幫我查一次 PR"))
    assert "schedule_task" in planner_eng.tool_names
    assert "manage_schedule" in planner_eng.tool_names
    assert "write_to_file" not in planner_eng.tool_names


def test_render_schedule_tool_target_summary() -> None:
    stream = StringIO()
    renderer = CliRenderer(Console(file=stream, force_terminal=False, no_color=True, width=120))
    renderer.event(
        "tool_start",
        {
            "name": "schedule_task",
            "arguments": '{"cron_expression": "* * * * *", "mode": "subagent", "subagent_name": "verifier"}',
            "is_safe_read": False,
        },
    )
    renderer.event("tool_done", {"name": "schedule_task", "ok": True})
    renderer.event(
        "tool_start",
        {
            "name": "manage_schedule",
            "arguments": '{"action": "cancel", "schedule_id": "sch-123456"}',
            "is_safe_read": False,
        },
    )
    renderer.event("tool_done", {"name": "manage_schedule", "ok": True})
    out = stream.getvalue()
    assert 'cron="* * * * *"' in out
    assert "mode=subagent:verifier" in out
    assert "action=cancel id=sch-123456" in out


def test_schedule_cancel_also_cancels_running_child_bg_job(monkeypatch) -> None:
    async def _run() -> None:
        agent = _make_agent()
        cancelled_children: list[str] = []

        async def _fake_cancel_bg(job_id: str) -> bool:
            cancelled_children.append(job_id)
            return True

        child_running = SimpleNamespace(job_id="bg-child1", status="running")
        child_done = SimpleNamespace(job_id="bg-child2", status="completed")

        monkeypatch.setattr(agent, "cancel_background_job", _fake_cancel_bg)
        monkeypatch.setattr(
            agent,
            "get_background_job",
            lambda jid: {"bg-child1": child_running, "bg-child2": child_done}.get(jid),
        )

        j1 = agent.create_schedule(prompt="child running", duration_seconds=60)
        j1.last_job_id = "bg-child1"
        j2 = agent.create_schedule(prompt="child completed", duration_seconds=60)
        j2.last_job_id = "bg-child2"

        count = await agent.cancel_all_schedules()
        assert count == 2
        assert cancelled_children == ["bg-child1"]
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_cron_delay_advances_past_previous_target_no_double_fire() -> None:
    from datetime import timedelta

    async def _run() -> None:
        agent = _make_agent()
        assert agent.scheduler is not None

        job = agent.create_schedule(
            prompt="no double fire",
            cron_expression="* * * * *",
            exact_timing=True,
        )
        # Simulate waking up slightly before a minute-aligned previous target
        prev_target = (datetime.now().astimezone() + timedelta(minutes=1)).replace(second=0, microsecond=0)
        job._target_dt = prev_target

        agent.scheduler._compute_next_cron_delay(job)
        assert job._target_dt is not None
        assert job._target_dt > prev_target
        assert job._target_dt == prev_target + timedelta(minutes=1)
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_runner_respects_cancel_and_pause_from_on_triggered_callback(monkeypatch) -> None:
    monkeypatch.setattr(sched_mod, "SCHEDULE_MIN_DURATION_SEC", 0)

    async def _run() -> None:
        agent = _make_agent()
        assert agent.scheduler is not None

        done = asyncio.Event()

        def _cancel_on_trigger(ev) -> None:
            j = agent.get_schedule(ev.schedule_id)
            if j is not None:
                j.status = "cancelled"
            done.set()

        agent.scheduler.on_triggered = _cancel_on_trigger
        j1 = agent.create_schedule(prompt="cancel in cb", duration_seconds=0)
        await asyncio.wait_for(done.wait(), timeout=1.0)
        await asyncio.sleep(0.05)
        assert j1.status == "cancelled"

        done2 = asyncio.Event()
        monkeypatch.setattr(agent.scheduler, "_compute_next_cron_delay", lambda _j: 0.02)

        def _pause_on_trigger(ev) -> None:
            agent.pause_schedule(ev.schedule_id)
            done2.set()

        agent.scheduler.on_triggered = _pause_on_trigger
        j2 = agent.create_schedule(
            prompt="pause in cb",
            cron_expression="* * * * *",
            max_iterations=3,
        )
        await asyncio.wait_for(done2.wait(), timeout=1.0)
        await asyncio.sleep(0.05)
        assert j2.status == "paused"
        assert j2.next_run_at is None
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_background_job_all_terminal_states_notify_scheduler_once(monkeypatch) -> None:
    """從實際 cancel() / 完成 / 失敗入口驗證背景作業每個終態恰好通知一次並只撤銷關聯計時器。"""
    monkeypatch.setattr(sched_mod, "SCHEDULE_MIN_DURATION_SEC", 0)
    sub_def = {"name": "researcher", "description": "r", "allowed_tools": ["read_file"], "system_prompt": "SP"}
    monkeypatch.setattr("pocket_agent.core.subagents.get_subagent", lambda n: sub_def if n == "researcher" else None)

    async def _run() -> None:
        # 1. Unstarted job cancelled immediately + unrelated timers remain active
        agent = _make_agent()
        assert agent.background_jobs is not None and agent.scheduler is not None
        finished_ids: list[str] = []
        agent.background_jobs.on_job_finished = lambda j: finished_ids.append(j.job_id)

        async def _slow_chat(_self_sub, _task: str):
            await asyncio.sleep(5.0)
            return "", "done", "0s"

        monkeypatch.setattr(Agent, "chat", _slow_chat)

        triggered_ids: list[str] = []
        unrelated_done = asyncio.Event()

        def _on_trig(ev) -> None:
            triggered_ids.append(ev.schedule_id)
            unrelated_done.set()

        agent.scheduler.on_triggered = _on_trig

        job_unstarted = agent.start_background_subagent("researcher", "never started")
        watcher = agent.create_schedule(
            prompt="linked timeout",
            duration_seconds=1,
            mode="notify",
            cancel_on_job_id=job_unstarted.job_id,
        )
        unrelated_once = agent.create_schedule(prompt="unrelated once", duration_seconds=1, mode="notify")
        unrelated_cron = agent.create_schedule(prompt="unrelated cron", cron_expression="*/5 * * * *", mode="notify")
        deadline = sched_mod.time.time() + 0.15
        watcher.next_run_at = deadline
        unrelated_once.next_run_at = deadline

        assert await agent.cancel_background_job(job_unstarted.job_id) is True
        assert await agent.cancel_background_job(job_unstarted.job_id) is False  # repeat cancel
        assert finished_ids == [job_unstarted.job_id]
        assert watcher.status == "cancelled"
        assert unrelated_cron.status == "active"

        await asyncio.wait_for(unrelated_done.wait(), timeout=1.0)
        await asyncio.sleep(0.05)
        assert unrelated_once.schedule_id in triggered_ids
        assert watcher.schedule_id not in triggered_ids
        await agent.shutdown(timeout=1.0)

        # 2. Running job cancelled: must NOT notify before finally cleanup completes
        agent2 = _make_agent()
        assert agent2.background_jobs is not None
        notified2: list[str] = []
        agent2.background_jobs.on_job_finished = lambda j: notified2.append(j.job_id)

        started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def _gated_chat(_self_sub, _task: str):
            started.set()
            try:
                await asyncio.sleep(5.0)
                return "", "ok", "0s"
            finally:
                await release_cleanup.wait()

        monkeypatch.setattr(Agent, "chat", _gated_chat)
        job_running = agent2.start_background_subagent("researcher", "running job")
        watcher2 = agent2.create_schedule(
            prompt="linked timeout 2",
            duration_seconds=60,
            mode="notify",
            cancel_on_job_id=job_running.job_id,
        )
        await asyncio.wait_for(started.wait(), timeout=1.0)

        cancel_task = asyncio.create_task(agent2.cancel_background_job(job_running.job_id))
        await asyncio.sleep(0.05)
        # Still cleaning up in finally -> must NOT have notified yet
        assert notified2 == []
        assert watcher2.status == "active"

        release_cleanup.set()
        assert await cancel_task is True
        assert notified2 == [job_running.job_id]
        assert watcher2.status == "cancelled"
        await agent2.shutdown(timeout=1.0)

        # 3. Race between cancel() and natural completion + control groups (completed / failed)
        agent3 = _make_agent()
        assert agent3.background_jobs is not None
        notified3: list[tuple[str, str]] = []
        agent3.background_jobs.on_job_finished = lambda j: notified3.append((j.job_id, j.status))

        async def _instant_chat(_self_sub, task: str):
            if task == "fail":
                raise RuntimeError("boom")
            return "", "completed", "0s"

        monkeypatch.setattr(Agent, "chat", _instant_chat)
        j_race = agent3.start_background_subagent("researcher", "ok")
        w_race = agent3.create_schedule(prompt="race", duration_seconds=60, cancel_on_job_id=j_race.job_id)
        await asyncio.sleep(0)
        await agent3.cancel_background_job(j_race.job_id)
        assert [item[0] for item in notified3].count(j_race.job_id) == 1
        assert w_race.status == "cancelled"

        j_ok = agent3.start_background_subagent("researcher", "ok")
        w_ok = agent3.create_schedule(prompt="ok", duration_seconds=60, cancel_on_job_id=j_ok.job_id)
        await agent3.wait_background_job(j_ok.job_id, timeout=1.0)
        assert (j_ok.job_id, "completed") in notified3
        assert notified3.count((j_ok.job_id, "completed")) == 1
        assert w_ok.status == "cancelled"

        j_fail = agent3.start_background_subagent("researcher", "fail")
        w_fail = agent3.create_schedule(prompt="fail", duration_seconds=60, cancel_on_job_id=j_fail.job_id)
        await agent3.wait_background_job(j_fail.job_id, timeout=1.0)
        assert (j_fail.job_id, "failed") in notified3
        assert notified3.count((j_fail.job_id, "failed")) == 1
        assert w_fail.status == "cancelled"
        await agent3.shutdown(timeout=1.0)

    asyncio.run(_run())


class _USEasternTZ(tzinfo):
    """純標準庫美東時區（EST UTC-5 / EDT UTC-4），不依賴系統 tzdata。"""

    _EST = timedelta(hours=-5)
    _EDT = timedelta(hours=-4)
    _DST_OFFSET = timedelta(hours=1)

    @staticmethod
    def _nth_sunday(year: int, month: int, nth: int) -> int:
        first_wd = datetime(year, month, 1).weekday()  # 0=Mon..6=Sun
        first_sun = 1 + (6 - first_wd) % 7
        return first_sun + (nth - 1) * 7

    @classmethod
    def _dst_bounds_local(cls, year: int) -> tuple[datetime, datetime]:
        start = datetime(year, 3, cls._nth_sunday(year, 3, 2), 2, 0)
        end = datetime(year, 11, cls._nth_sunday(year, 11, 1), 2, 0)
        return start, end

    def _is_dst_local(self, dt: datetime) -> bool:
        naive = dt.replace(tzinfo=None)
        start, end = self._dst_bounds_local(naive.year)
        if naive < start:
            return False
        if naive >= end:
            return False
        # Repeated hour 01:00..01:59 on fall-back Sunday: fold=0 is EDT, fold=1 is EST
        if naive >= end - timedelta(hours=1):
            return dt.fold == 0
        return True

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return self._EST
        return self._EDT if self._is_dst_local(dt) else self._EST

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        return self._DST_OFFSET if self._is_dst_local(dt) else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "EDT" if (dt is not None and self._is_dst_local(dt)) else "EST"

    def fromutc(self, dt: datetime) -> datetime:
        naive_utc = dt.replace(tzinfo=None)
        start_local, end_local = self._dst_bounds_local(naive_utc.year)
        spring_utc = start_local - self._EST  # 02:00 EST -> 07:00Z
        fall_utc = end_local - self._EDT  # 02:00 EDT -> 06:00Z
        if naive_utc < spring_utc or naive_utc >= fall_utc + self._DST_OFFSET:
            return (naive_utc + self._EST).replace(tzinfo=self, fold=0)
        if naive_utc < fall_utc:
            return (naive_utc + self._EDT).replace(tzinfo=self, fold=0)
        return (naive_utc + self._EST).replace(tzinfo=self, fold=1)


def test_cron_dst_transitions_with_exact_utc_timestamps(monkeypatch) -> None:
    """Cron 應依目標日期的時區規則換算觸發時刻，跳過春季缺口並只觸發秋季回撥第一次。"""
    eastern = _USEasternTZ()

    # 1. America/New_York daily 09:00 across spring forward (2025-03-09)
    cron_9am = CronSchedule.parse("0 9 * * *")
    t1 = cron_9am.next_after(datetime(2025, 3, 8, 0, 0, tzinfo=timezone.utc), tz=eastern)
    assert t1.astimezone(timezone.utc) == datetime(2025, 3, 8, 14, 0, tzinfo=timezone.utc)
    t2 = cron_9am.next_after(t1, tz=eastern)
    assert t2.astimezone(timezone.utc) == datetime(2025, 3, 9, 13, 0, tzinfo=timezone.utc)

    # Verify ScheduleManager._compute_next_cron_delay uses _local_tz and exact_timing=True
    async def _mgr_spring() -> None:
        agent = _make_agent()
        assert agent.scheduler is not None
        current_utc = [datetime(2025, 3, 8, 0, 0, tzinfo=timezone.utc)]
        agent.scheduler._local_tz = eastern
        agent.scheduler._now_utc = lambda: current_utc[0]

        job = agent.create_schedule(prompt="9am", cron_expression="0 9 * * *", exact_timing=True)
        assert job.next_run_at == datetime(2025, 3, 8, 14, 0, tzinfo=timezone.utc).timestamp()

        current_utc[0] = datetime(2025, 3, 8, 14, 0, tzinfo=timezone.utc)
        agent.scheduler._compute_next_cron_delay(job)
        assert job.next_run_at == datetime(2025, 3, 9, 13, 0, tzinfo=timezone.utc).timestamp()
        await agent.shutdown(timeout=1.0)

    asyncio.run(_mgr_spring())

    # 2. America/New_York daily 02:30 across spring forward: 2025-03-09 skipped
    cron_230 = CronSchedule.parse("30 2 * * *")
    spring_skip = cron_230.next_after(datetime(2025, 3, 8, 12, 0, tzinfo=timezone.utc), tz=eastern)
    assert spring_skip.astimezone(timezone.utc) == datetime(2025, 3, 10, 6, 30, tzinfo=timezone.utc)

    # 3. America/New_York daily 01:30 across fall back (2025-11-02): fires once at 05:30Z, never 06:30Z
    cron_130 = CronSchedule.parse("30 1 * * *")
    fall_first = cron_130.next_after(datetime(2025, 11, 2, 4, 0, tzinfo=timezone.utc), tz=eastern)
    assert fall_first.astimezone(timezone.utc) == datetime(2025, 11, 2, 5, 30, tzinfo=timezone.utc)
    fall_next = cron_130.next_after(fall_first, tz=eastern)
    assert fall_next.astimezone(timezone.utc) == datetime(2025, 11, 3, 6, 30, tzinfo=timezone.utc)
    # Starting inside fold=1 before 01:30 EST (06:15Z) also must NOT fire at 06:30Z on Nov 2
    fall_from_fold1 = cron_130.next_after(datetime(2025, 11, 2, 6, 15, tzinfo=timezone.utc), tz=eastern)
    assert fall_from_fold1.astimezone(timezone.utc) == datetime(2025, 11, 3, 6, 30, tzinfo=timezone.utc)

    # 4. UTC control group + one-shot timer control group
    utc1 = cron_9am.next_after(datetime(2025, 3, 8, 0, 0, tzinfo=timezone.utc), tz=timezone.utc)
    utc2 = cron_9am.next_after(utc1, tz=timezone.utc)
    assert utc1 == datetime(2025, 3, 8, 9, 0, tzinfo=timezone.utc)
    assert utc2 == datetime(2025, 3, 9, 9, 0, tzinfo=timezone.utc)

    async def _oneshot_control() -> None:
        agent = _make_agent()
        monkeypatch.setattr(sched_mod.time, "time", lambda: 1_700_000_000.0)
        once_job = agent.create_schedule(prompt="once", duration_seconds=60)
        assert once_job.next_run_at == 1_700_000_060.0
        await agent.shutdown(timeout=1.0)

    asyncio.run(_oneshot_control())


def test_background_job_defers_terminal_status_until_drain_and_shutdown_waits(monkeypatch) -> None:
    """背景工作須待 job_scope.drain() 完成才發布終態，且 shutdown() 須等待清理結束。"""

    async def _run() -> None:
        agent = _make_agent()
        assert agent.background_jobs is not None
        finished_callbacks: list[tuple[str, str]] = []
        terminal_callbacks: list[tuple[str, str]] = []
        agent.background_jobs.on_job_finished = lambda j: finished_callbacks.append((j.job_id, j.status))
        agent.background_jobs._on_job_terminal = lambda j: terminal_callbacks.append((j.job_id, j.status))

        drain_entered = asyncio.Event()
        release_drain = asyncio.Event()

        async def _fake_chat(_self_sub, _task: str):
            return "", "bg result", "0s"

        async def _gated_drain(_self_scope):
            drain_entered.set()
            await release_drain.wait()

        monkeypatch.setattr(Agent, "chat", _fake_chat)
        monkeypatch.setattr("pocket_agent.core.cancellation.CancellationScope.drain", _gated_drain)

        job = agent.start_background_subagent("researcher", "drain gate")
        await asyncio.wait_for(drain_entered.wait(), timeout=1.0)

        # drain 尚未結束前不得發布終態，也不得被 clear_finished() 清掉
        assert job.status == "running"
        assert finished_callbacks == []
        assert terminal_callbacks == []
        assert agent.background_jobs.clear_finished() == 0

        shutdown_task = asyncio.create_task(agent.shutdown(timeout=2.0))
        await asyncio.sleep(0.05)
        assert not shutdown_task.done()

        release_drain.set()
        await asyncio.wait_for(shutdown_task, timeout=1.0)

        assert job.status == "completed"
        assert finished_callbacks == [(job.job_id, "completed")]
        assert terminal_callbacks == [(job.job_id, "completed")]

    asyncio.run(_run())


def test_background_job_cancel_during_drain_does_not_interrupt_drain(monkeypatch) -> None:
    """工作已進入 drain() 期間執行單筆 cancel() 不得取消 runner Task 或提前發布終態。"""

    async def _run() -> None:
        agent = _make_agent()
        assert agent.background_jobs is not None
        finished_callbacks: list[tuple[str, str]] = []
        terminal_callbacks: list[tuple[str, str]] = []
        agent.background_jobs.on_job_finished = lambda j: finished_callbacks.append((j.job_id, j.status))
        agent.background_jobs._on_job_terminal = lambda j: terminal_callbacks.append((j.job_id, j.status))

        drain_entered = asyncio.Event()
        release_drain = asyncio.Event()

        async def _fake_chat(_self_sub, _task: str):
            return "", "bg result", "0s"

        async def _gated_drain(_self_scope):
            drain_entered.set()
            await release_drain.wait()

        monkeypatch.setattr(Agent, "chat", _fake_chat)
        monkeypatch.setattr("pocket_agent.core.cancellation.CancellationScope.drain", _gated_drain)

        job = agent.start_background_subagent("researcher", "cancel during drain")
        await asyncio.wait_for(drain_entered.wait(), timeout=1.0)

        cancel_task = asyncio.create_task(agent.cancel_background_job(job.job_id))
        await asyncio.sleep(0.05)

        assert job.asyncio_task is not None and not job.asyncio_task.done()
        assert job.status == "running"
        assert finished_callbacks == []
        assert terminal_callbacks == []

        release_drain.set()
        await asyncio.wait_for(cancel_task, timeout=2.0)
        await asyncio.wait_for(job.asyncio_task, timeout=1.0)

        assert job.status == "completed"
        assert finished_callbacks == [(job.job_id, "completed")]
        assert terminal_callbacks == [(job.job_id, "completed")]

    asyncio.run(_run())


def test_schedule_cancel_after_oneshot_and_final_cron_fire_cancels_running_child(monkeypatch) -> None:
    """單次與末次 Cron 排程觸發後轉為 completed，只要關聯子代理仍在執行仍須可由排程 ID 取消。"""

    async def _run() -> None:
        agent = _make_agent()
        assert agent.scheduler is not None
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow_chat(_self_sub, _task: str):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                raise
            return "", "done", "0s"

        async def _fire_once(self_mgr, job):
            if job.run_count > 0:
                return False
            return True

        monkeypatch.setattr(Agent, "chat", _slow_chat)
        monkeypatch.setattr(ScheduleManager, "_sleep_until_fire", _fire_once)

        # 1. 單次排程觸發後轉 completed，但關聯背景子代理仍在執行中
        once_job = agent.create_schedule(
            prompt="check status",
            duration_seconds=60,
            mode="subagent",
            subagent_name="researcher",
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        if once_job.asyncio_task is not None:
            await asyncio.wait_for(once_job.asyncio_task, timeout=1.0)
        assert once_job.status == "completed"
        assert once_job.last_job_id is not None
        child = agent.get_background_job(once_job.last_job_id)
        assert child is not None and child.status == "running"

        # 關聯子代理尚未結束前，clear_finished_schedules 不得提前移除紀錄
        assert agent.clear_finished_schedules() == 0
        assert await agent.cancel_schedule(once_job.schedule_id) is True
        assert child.status == "cancelled"
        assert await agent.cancel_schedule(once_job.schedule_id) is False

        # 2. 末次 Cron（max_iterations=1）觸發後亦可由 cancel_all_schedules() 連帶取消子代理
        started.clear()
        cron_job = agent.create_schedule(
            prompt="final cron run",
            cron_expression="* * * * *",
            mode="subagent",
            subagent_name="researcher",
            max_iterations=1,
            exact_timing=True,
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        if cron_job.asyncio_task is not None:
            await asyncio.wait_for(cron_job.asyncio_task, timeout=1.0)
        assert cron_job.status == "completed"
        assert cron_job.last_job_id is not None
        cron_child = agent.get_background_job(cron_job.last_job_id)
        assert cron_child is not None and cron_child.status == "running"

        assert await agent.cancel_all_schedules() == 1
        assert cron_child.status == "cancelled"
        await agent.shutdown(timeout=1.0)

    asyncio.run(_run())


def test_schedule_immediate_cancel_enforces_max_history_without_other_runners() -> None:
    """同一事件迴圈回合立即取消排程時，不依賴其他 runner 收尾亦須遵守 max_history 上限。"""

    async def _run() -> None:
        agent = _make_agent()
        mgr = ScheduleManager(agent, max_active=5, max_history=3)

        # 1. 透過 cancel() 立即取消，不經過 sleep 讓 _runner 啟動
        for idx in range(7):
            job = mgr.create(prompt=f"imm-{idx}", duration_seconds=60)
            assert await mgr.cancel(job.schedule_id) is True

        finished = [s for s in mgr.list_schedules() if s.status not in ("active", "paused")]
        assert len(finished) <= 3

        # 2. 透過 notify_background_job_finished() 同回合立即取消
        mgr2 = ScheduleManager(agent, max_active=5, max_history=2)
        for idx in range(5):
            mgr2.create(prompt=f"watch-{idx}", duration_seconds=60, cancel_on_job_id=f"bg-{idx}")
            assert mgr2.notify_background_job_finished(f"bg-{idx}") == 1

        finished2 = [s for s in mgr2.list_schedules() if s.status not in ("active", "paused")]
        assert len(finished2) <= 2

        await mgr.shutdown(timeout=0.5)
        await mgr2.shutdown(timeout=0.5)
        await agent.shutdown(timeout=0.5)

    asyncio.run(_run())
