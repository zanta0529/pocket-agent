"""核心工具派發抽象層（Adapter / Command Pattern）。

將 Agent 主迴圈與各具體工具模組（fs、shell、doc、document、web、rag、skills、subagents、MCP）
的判斷與呼叫差異解耦，維持核心主迴圈的獨立性與可擴充性。
"""

import asyncio
import inspect
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pocket_agent.core.cancellation import run_sync
from pocket_agent.core.routing import is_planner_readonly_phase
from pocket_agent.core.scheduler import is_schedule_tool
from pocket_agent.core.subagents import (
    build_subagent_labels,
    get_subagent,
    is_background_subagent_tool,
    is_subagent_tool,
)
from pocket_agent.core.tool_catalog import format_mcp_tool_preview, resolve_mcp_tool_name
from pocket_agent.extensions.mcp import parse_mcp_tool_name
from pocket_agent.extensions.skills import call_skill_tool, is_skill_tool
from pocket_agent.system.constants import (
    AUTO_ROUTE_HANDOFF_TOOL,
    AUTO_ROUTE_REPORT_TOOL,
    AUTO_ROUTE_STEPS_TOOL,
    DEFAULT_BG_JOB_TASK_PREVIEW_CHARS,
    DEFAULT_MAX_PARALLEL_SUBAGENTS,
    MCP_ACTIVATE_TOOL,
    TOOL_NOT_FOUND_PREFIX,
    TOOL_OVERWRITE_REQUIRED_PREFIX,
    TOOL_TARGET_NOT_FOUND_PREFIX,
    WEB_RESEARCH_CHECKPOINT_INTERVAL,
)
from pocket_agent.system.permissions import PermissionDecision, evaluate_mcp_permission
from pocket_agent.tools.doc import call_doc_tool, is_doc_tool
from pocket_agent.tools.document import call_document_tool, is_document_tool
from pocket_agent.tools.fs import (
    _validate_safe_path,
    call_fs_tool,
    call_scratch_tool,
    classify_fs_write_risk,
    is_fs_tool,
    is_safe_read_fs_tool,
    is_scratch_tool,
    wrap_external_content,
)
from pocket_agent.tools.rag import call_indexed_search, is_rag_tool
from pocket_agent.tools.shell import call_shell_tool, is_shell_tool
from pocket_agent.tools.web import call_web_tool, is_soft_web_error, is_web_tool


def _resolve_callable(attr_name: str, fallback: Any) -> Any:
    """優先從 pocket_agent.core.agent 解析，以相容對該模組之 monkeypatch/patch 測試。"""
    import sys

    agent_mod = sys.modules.get("pocket_agent.core.agent")
    if agent_mod is not None:
        return getattr(agent_mod, attr_name, fallback)
    return fallback


_SOFT_TOOL_STATUS_PREFIXES: tuple[tuple[str, str], ...] = (
    (TOOL_NOT_FOUND_PREFIX, "not_found"),
    (TOOL_OVERWRITE_REQUIRED_PREFIX, "overwrite_required"),
    (TOOL_TARGET_NOT_FOUND_PREFIX, "target_not_found"),
)
_ERROR_TOOL_PREFIXES: tuple[str, ...] = ("Error:", "[ERROR]", "[使用者拒絕")


def classify_tool_result(result: object) -> tuple[bool, str]:
    """依統一前綴判定工具執行結果的 `(ok_status, tool_status)`。"""
    if not isinstance(result, str):
        return True, "ok"
    if result.startswith(_ERROR_TOOL_PREFIXES):
        return False, "error"
    for prefix, status in _SOFT_TOOL_STATUS_PREFIXES:
        if result.startswith(prefix):
            return True, status
    return True, "ok"


@dataclass
class ToolExecutionResult:
    """統一的工具執行結果封裝。"""

    output: str
    generated_path: Path | None = None
    existed_before: bool | None = None
    short_circuit: bool = False
    ok_override: bool | None = None
    stop_loop: bool = False
    refresh_tools: bool = False


class ToolHandler(ABC):
    """工具派發轉接器介面。"""

    allows_dynamic_parallel_safe: bool = False

    @abstractmethod
    def matches(self, name: str) -> bool:
        """判斷此 Handler 是否負責處理指定名稱的工具。"""

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        """判斷該工具呼叫是否為無副作用且免互動確認的唯讀操作。"""
        return False

    def is_sensitive(self, name: str, agent: Any) -> bool:
        """判斷該工具是否屬於敏感診斷工具（失敗時須遮罩原始例外訊息）。"""
        return False

    def on_cancel(self, name: str, agent: Any) -> str:
        """工具執行遭使用者取消時的收尾與提示訊息。"""
        return "[操作已由使用者取消中斷，工作可能仍在非同步執行緒中收尾，未產出後續回應]"

    @abstractmethod
    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        """執行工具並回傳統一結果。"""


def _normalize_str_tuple(raw: Any) -> tuple[str, ...]:
    """將選填的字串序列正規化為去重且保留順序的 tuple[str, ...]。"""
    if not isinstance(raw, (list, tuple)):
        return ()
    items: list[str] = []
    seen: set[str] = set()
    for val in raw:
        text = str(val or "").strip()
        if text and text not in seen:
            seen.add(text)
            items.append(text)
    return tuple(items)


class HandoffToExecutorHandler(ToolHandler):
    """Auto-Route Planner 交棒給 Executor 執行之內部控制工具轉接器。"""

    def matches(self, name: str) -> bool:
        return name == AUTO_ROUTE_HANDOFF_TOOL

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        from pocket_agent.core.routing import HandoffSignal

        plan = str(args.get("plan") or "").strip()
        if not plan:
            return ToolExecutionResult(output="[ERROR] plan 參數不可為空。")
        steps = _normalize_str_tuple(args.get("steps"))
        if not steps:
            return ToolExecutionResult(
                output=(
                    "[ERROR] steps 參數不可為空；請先完成具體規劃，"
                    "提供有序且可執行的實作步驟清單（`steps`），"
                    f"再重新呼叫 `{AUTO_ROUTE_HANDOFF_TOOL}`。"
                )
            )
        agent._phase_signal = HandoffSignal(
            plan=plan,
            target_files=_normalize_str_tuple(args.get("target_files")),
            steps=steps,
            replan_criteria=str(args.get("replan_criteria") or "").strip(),
            summary=str(args.get("summary") or "").strip(),
        )
        return ToolExecutionResult(output="[AUTO_ROUTE] 已交棒給 Executor 執行。", stop_loop=True)


class ReportToPlannerHandler(ToolHandler):
    """Auto-Route Executor 內部回報 Planner 重新規劃之控制工具轉接器。"""

    def matches(self, name: str) -> bool:
        return name == AUTO_ROUTE_REPORT_TOOL

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        from pocket_agent.core.routing import ReplanSignal

        issue = str(args.get("issue") or "").strip()
        if not issue:
            return ToolExecutionResult(output="[ERROR] issue 參數不可為空。")
        agent._phase_signal = ReplanSignal(
            issue=issue,
            completed_steps=str(args.get("completed_steps") or "").strip(),
            evidence=str(args.get("evidence") or "").strip(),
        )
        return ToolExecutionResult(output="[AUTO_ROUTE] 已內部回報給 Planner 重新規劃。", stop_loop=True)


class UpdatePlanStepsHandler(ToolHandler):
    """Auto-Route Executor 即時更新交棒步驟進度之內部控制工具轉接器（Adapter Pattern）。"""

    allows_dynamic_parallel_safe: bool = True

    def matches(self, name: str) -> bool:
        return name == AUTO_ROUTE_STEPS_TOOL

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        return True

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        tracker = getattr(agent, "_plan_steps", None)
        if tracker is None:
            return ToolExecutionResult(output="[PLAN_STEPS] 目前無作用中之步驟清單，已略過。")
        changed, ignored = tracker.apply_updates(
            done=args.get("done") or (),
            in_progress=args.get("in_progress") or (),
            skipped=args.get("skipped") or (),
            failed=args.get("failed") or (),
        )
        if changed:
            agent._emit("plan_steps_update", tracker.snapshot())
        return ToolExecutionResult(output=tracker.format_status(changed=changed, ignored=ignored))


class ActivateMcpServerHandler(ToolHandler):
    """按需熱掛載 Lazy MCP 伺服器之內建控制工具轉接器。"""

    def matches(self, name: str) -> bool:
        return name == MCP_ACTIVATE_TOOL

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        server_name = str(args.get("server_name") or "").strip()
        if not server_name:
            return ToolExecutionResult(output="[ERROR] server_name 參數不可為空。")
        mcp_mgr = getattr(agent, "mcp", None)
        if mcp_mgr is None or not callable(getattr(mcp_mgr, "enable_server", None)):
            return ToolExecutionResult(output="[ERROR] 目前環境不支援動態啟用 MCP 服務。")
        ok, detail, count = await mcp_mgr.enable_server(server_name, allow_disabled=False)
        if not ok:
            return ToolExecutionResult(output=f"[ERROR] {detail}")
        grouped = mcp_mgr.get_grouped_tools() if hasattr(mcp_mgr, "get_grouped_tools") else {}
        tool_entries = grouped.get(detail, []) if isinstance(grouped, dict) else []
        tool_names = [
            str(item.get("name") or "") for item in tool_entries if isinstance(item, dict) and item.get("name")
        ]
        is_planner = is_planner_readonly_phase(getattr(agent, "_active_phase", None))
        if is_planner:
            from pocket_agent.core.routing import build_planner_allowed_tools

            allowed_set = set(build_planner_allowed_tools(agent))
            callable_tools = [n for n in tool_names if n in allowed_set]
            blocked_tools = [n for n in tool_names if n not in allowed_set]
            if callable_tools:
                preview = format_mcp_tool_preview(callable_tools)
                output = (
                    f"[SUCCESS] 已啟用 MCP 服務 '{detail}'，目前唯讀 Planner 階段可呼叫 "
                    f"{len(callable_tools)} 個唯讀工具：{preview}。"
                )
                if blocked_tools:
                    blocked_preview = format_mcp_tool_preview(blocked_tools)
                    output += (
                        f"（另有 {len(blocked_tools)} 個非唯讀／需確認工具於 Planner 階段已過濾，"
                        f"供交棒給 Executor 使用的實際工具名稱：{blocked_preview}；"
                        f"若需使用請單獨呼叫 `{AUTO_ROUTE_HANDOFF_TOOL}` 交棒給 Executor。）"
                    )
            else:
                preview = format_mcp_tool_preview(tool_names)
                exec_tools_note = f"供交棒給 Executor 使用的實際工具名稱：{preview}。" if preview else ""
                output = (
                    f"[SUCCESS] 已為本次會話啟用 MCP 服務 '{detail}'（共 {count} 個工具），"
                    "但唯讀 Planner 階段沒有可直接呼叫的唯讀工具。"
                    f"{exec_tools_note}"
                    "請勿在此階段嘗試呼叫其工具，也勿自行猜測工具名稱或向使用者索取帳密／憑證；"
                    f"若需使用請立即單獨呼叫 `{AUTO_ROUTE_HANDOFF_TOOL}` 交棒給 Executor。"
                )
            return ToolExecutionResult(output=output, refresh_tools=True)

        preview = format_mcp_tool_preview(tool_names) or f"共 {count} 個工具"
        has_conn_fn = getattr(mcp_mgr, "has_runtime_conn_params", None)
        has_runtime_conn = callable(has_conn_fn) and any(has_conn_fn(n) is True for n in tool_names)
        conn_note = (
            "（連線參數與憑證由系統於呼叫時自動讀取或於終端機安全詢問，請直接呼叫工具，切勿向使用者索取帳密。）"
            if has_runtime_conn
            else ""
        )
        return ToolExecutionResult(
            output=(
                f"[SUCCESS] 已啟用 MCP 服務 '{detail}'，載入 {count} 個工具：{preview}。"
                f"現在可以直接呼叫這些工具。{conn_note}"
            ),
            refresh_tools=True,
        )


class SkillToolHandler(ToolHandler):
    def matches(self, name: str) -> bool:
        return is_skill_tool(name)

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        return True

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        fn = _resolve_callable("call_skill_tool", call_skill_tool)
        output = await run_sync(fn, name, args, agent.workspace_dirs)
        return ToolExecutionResult(output=output)


def _append_save_report_prompt(result: str, agent: Any, *, is_parallel: bool) -> str:
    """依目前階段附加存檔提示；Executor 已有交棒目標故不重覆詢問，並相容測試 mock 簽章。"""
    active_phase = getattr(agent, "_active_phase", None)
    if active_phase == "executor":
        return result
    is_planner = active_phase == "planner"
    fn = agent.build_save_report_prompt
    if _callable_accepts_kwarg(fn, "is_planner"):
        return result + fn(is_parallel=is_parallel, is_planner=is_planner)
    return result + fn(is_parallel=is_parallel)


class ParallelSubagentsToolHandler(ToolHandler):
    """平行派發多個子代理並彙整結果。"""

    def matches(self, name: str) -> bool:
        return name == "run_subagents_parallel"

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        tasks = args.get("tasks", [])
        if not tasks:
            return ToolExecutionResult(output="[ERROR] 未提供任何子代理任務。")
        labels = build_subagent_labels(tasks)
        sem = asyncio.Semaphore(DEFAULT_MAX_PARALLEL_SUBAGENTS)
        agent._emit("parallel_subagents_start", {"count": len(tasks), "labels": labels})
        coros = [
            agent._run_subagent(t, display_label=label, semaphore=sem, non_interactive=True)
            for t, label in zip(tasks, labels)
        ]
        try:
            results = await asyncio.gather(*coros, return_exceptions=True)
        finally:
            agent._emit("parallel_subagents_done", {})

        combined = []
        require_save_prompt = False
        for idx, res in enumerate(results):
            t_name = tasks[idx].get("name", f"Subagent-{idx}")
            sa_def = get_subagent(t_name)
            if sa_def and sa_def.get("post_actions", {}).get("require_save_prompt"):
                require_save_prompt = True

            if isinstance(res, asyncio.CancelledError):
                combined.append(f"【子代理 {t_name} 已取消】")
            elif isinstance(res, BaseException):
                combined.append(f"【子代理 {t_name} 錯誤】\n{res}")
            else:
                combined.append(str(res))

        result = wrap_external_content("\n\n".join(combined))
        if require_save_prompt:
            result = _append_save_report_prompt(result, agent, is_parallel=True)
        return ToolExecutionResult(output=result)


class AskQuestionToolHandler(ToolHandler):
    """暫停代理迴圈並向使用者提出結構化選項問題。"""

    def matches(self, name: str) -> bool:
        return name == "ask_question"

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        if getattr(agent, "_non_interactive", False):
            return ToolExecutionResult(
                output=(
                    "[ERROR] 背景或平行子代理不可呼叫 ask_question 互動提問，請直接依現有資訊完成分析或回報資料缺口。"
                )
            )
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        def set_result_threadsafe(res: Any) -> None:
            loop.call_soon_threadsafe(fut.set_result, res)

        agent._emit(
            "ask_question",
            {
                "call_id": call_id,
                "questions": args.get("questions", []),
                "callback": set_result_threadsafe,
            },
        )
        result_dict = await fut
        return ToolExecutionResult(output=json.dumps(result_dict, ensure_ascii=False))


class SubagentToolHandler(ToolHandler):
    """委派單一子代理執行任務。"""

    allows_dynamic_parallel_safe: bool = True

    def matches(self, name: str) -> bool:
        return is_subagent_tool(name)

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        sub_name = str(args.get("name") or "").strip()
        if not sub_name:
            return False
        if is_planner_readonly_phase(getattr(agent, "_active_phase", None)) and hasattr(
            agent, "resolve_planner_subagent_tools"
        ):
            sa_def = get_subagent(sub_name)
            if not sa_def:
                return False
            return bool(agent.resolve_planner_subagent_tools(sa_def.get("allowed_tools")))
        return bool(hasattr(agent, "is_readonly_subagent") and agent.is_readonly_subagent(sub_name))

    @staticmethod
    def _finalize_subagent_output(raw_result: str, sub_name: str, agent: Any) -> ToolExecutionResult:
        result = wrap_external_content(raw_result)
        sa_def = get_subagent(sub_name)
        if sa_def and sa_def.get("post_actions", {}).get("require_save_prompt"):
            result = _append_save_report_prompt(result, agent, is_parallel=False)
        return ToolExecutionResult(output=result)

    async def execute_parallel(
        self,
        args: dict,
        agent: Any,
        *,
        display_label: str,
        semaphore: asyncio.Semaphore,
    ) -> ToolExecutionResult:
        raw_result = await agent._run_subagent(
            args,
            display_label=display_label,
            semaphore=semaphore,
            non_interactive=True,
        )
        return self._finalize_subagent_output(raw_result, str(args.get("name") or ""), agent)

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        raw_result = await agent._run_subagent(args)
        return self._finalize_subagent_output(raw_result, str(args.get("name") or ""), agent)


class BackgroundSubagentToolHandler(ToolHandler):
    """非同步派發、查詢／取回與取消唯讀背景子代理。"""

    def matches(self, name: str) -> bool:
        return is_background_subagent_tool(name)

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        if name == "start_background_subagent":
            sub_name = str(args.get("name") or "").strip()
            task = str(args.get("task") or "").strip()
            job = agent.start_background_subagent(sub_name, task)
            return ToolExecutionResult(
                output=(
                    f"已於背景啟動唯讀子代理 `{job.subagent_name}`（job_id: `{job.job_id}`）。\n"
                    f"可先處理其他工作或回覆使用者，稍後呼叫 `check_background_subagent` 查詢進度或取回結果。"
                )
            )

        if name == "cancel_background_subagent":
            job_id = str(args.get("job_id") or "").strip()
            if not job_id:
                return ToolExecutionResult(output="[ERROR] 請提供要取消的 job_id。")
            ok = await agent.cancel_background_job(job_id)
            if ok:
                return ToolExecutionResult(output=f"已取消背景子代理工作 `{job_id}`。")
            return ToolExecutionResult(output=f"[ERROR] 找不到執行中的背景工作 `{job_id}`（可能已完成或不存在）。")

        # check_background_subagent
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            jobs = agent.list_background_jobs()
            if not jobs:
                return ToolExecutionResult(output="目前沒有任何背景子代理工作。")
            lines = ["目前背景子代理工作清單："]
            for j in jobs:
                progress = f" | 進度: {j.last_progress}" if j.status == "running" and j.last_progress else ""
                collected = " [已取回]" if j.collected else ""
                raw_task = " ".join((getattr(j, "task", "") or "").split())
                if len(raw_task) > DEFAULT_BG_JOB_TASK_PREVIEW_CHARS:
                    raw_task = f"{raw_task[: DEFAULT_BG_JOB_TASK_PREVIEW_CHARS - 1].rstrip()}…"
                task_note = f' — "{raw_task}"' if raw_task else ""
                lines.append(
                    f"- `{j.job_id}` [{j.subagent_name}] 狀態: {j.status}"
                    f" ({j.elapsed_seconds():.1f}s){collected}{progress}{task_note}"
                )
            return ToolExecutionResult(output="\n".join(lines))

        raw_wait = args.get("wait_seconds", 0)
        try:
            wait_sec = int(raw_wait) if raw_wait is not None else 0
        except TypeError, ValueError:
            wait_sec = 0

        job = await agent.wait_background_job(job_id, timeout=float(wait_sec))
        if job.status == "running":
            progress = f"（目前進度：{job.last_progress}）" if job.last_progress else ""
            return ToolExecutionResult(
                output=(
                    f"背景工作 `{job.job_id}`（{job.subagent_name}）仍在執行中，"
                    f"已耗時 {job.elapsed_seconds():.1f}s{progress}。"
                )
            )

        job = agent.collect_background_job(job_id, inject_history=False)
        if job.status == "completed":
            output = wrap_external_content(f"【子代理 {job.subagent_name} 背景結果 ({job.job_id})】\n{job.result}")
            if job.require_save_prompt:
                output = _append_save_report_prompt(output, agent, is_parallel=False)
            return ToolExecutionResult(output=output)
        if job.status == "failed":
            return ToolExecutionResult(output=f"[ERROR] 背景工作 `{job.job_id}` 執行失敗：\n{job.error}")
        extra = f"\n{job.result}" if job.result else ""
        return ToolExecutionResult(output=f"背景工作 `{job.job_id}`（{job.subagent_name}）已取消。{extra}")


class ScheduleToolHandler(ToolHandler):
    """建立與管理會話內背景排程（單次計時或 Cron）。"""

    def matches(self, name: str) -> bool:
        return is_schedule_tool(name)

    @staticmethod
    def _coerce_opt_int(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, int):
            return val
        if isinstance(val, str) and val.strip().lstrip("-").isdigit():
            return int(val.strip())
        raise ValueError(f"預期為整數參數，收到：{val!r}")

    @staticmethod
    def _format_next_run(next_run_at: float | None) -> str:
        if next_run_at is None:
            return "—"
        return datetime.fromtimestamp(next_run_at).astimezone().strftime("%Y-%m-%d %H:%M:%S")

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        if name == "schedule_task":
            prompt = str(args.get("prompt") or "").strip()
            dur = self._coerce_opt_int(args.get("duration_seconds"))
            cron_expr = str(args.get("cron_expression") or "").strip() or None
            if cron_expr is not None and dur == 0:
                dur = None
            if dur is None and cron_expr is None:
                received = ", ".join(sorted(args.keys())) or "（無參數）"
                return ToolExecutionResult(
                    output=(
                        "[ERROR] 必須提供 `cron_expression`（週期排程，例如 '* * * * *'）"
                        "或 `duration_seconds`（單次延遲秒數）其中之一。"
                        f"本次收到的參數鍵：{received}。"
                    )
                )
            mode = str(args.get("mode") or "notify").strip().lower()
            sub_name = str(args.get("subagent_name") or "").strip() or None
            max_iter = self._coerce_opt_int(args.get("max_iterations"))
            exact_timing = bool(args.get("exact_timing", False))
            cancel_on_job_id = str(args.get("cancel_on_job_id") or "").strip() or None

            job = agent.create_schedule(
                prompt=prompt,
                duration_seconds=dur,
                cron_expression=cron_expr,
                mode=mode,
                subagent_name=sub_name,
                max_iterations=max_iter,
                exact_timing=exact_timing,
                cancel_on_job_id=cancel_on_job_id,
            )
            mode_desc = f"背景唯讀子代理 `{job.subagent_name}`" if job.mode == "subagent" else "純提醒（0 Token）"
            kind_desc = (
                f"單次計時 {job.duration_seconds}s"
                if job.kind == "once"
                else f"Cron `{job.cron_expression}`（最多 {job.max_iterations} 次）"
            )
            next_str = self._format_next_run(job.next_run_at)
            return ToolExecutionResult(
                output=(
                    f"已建立會話內背景排程 `{job.schedule_id}`。\n"
                    f"- 類型：{kind_desc}\n"
                    f"- 模式：{mode_desc}\n"
                    f"- 下次觸發：{next_str}\n"
                    "- 注意：此排程僅於本次 CLI 開啟期間有效，關閉程式後將自動停止。"
                )
            )

        # manage_schedule
        action = str(args.get("action") or "list").strip().lower()
        schedule_id = str(args.get("schedule_id") or "").strip()

        if action == "list":
            items = agent.list_schedules()
            if not items:
                return ToolExecutionResult(output="目前沒有任何會話內排程。")
            lines = ["目前會話內排程清單："]
            for s in items:
                mode_tag = f"subagent:{s.subagent_name}" if s.mode == "subagent" else "notify"
                next_str = self._format_next_run(s.next_run_at)
                lines.append(
                    f"- `{s.schedule_id}` [{s.status}] ({s.kind}/{mode_tag}, "
                    f"{s.run_count}/{s.max_iterations}, 下次: {next_str}) — {s.prompt}"
                )
            return ToolExecutionResult(output="\n".join(lines))

        if action == "cancel_all":
            count = await agent.cancel_all_schedules()
            return ToolExecutionResult(output=f"已取消 {count} 個進行中的排程。")

        if not schedule_id:
            return ToolExecutionResult(output=f"[ERROR] 操作 `{action}` 需要提供 schedule_id。")

        if action == "status":
            s = agent.get_schedule(schedule_id)
            if s is None:
                return ToolExecutionResult(output=f"[ERROR] 找不到排程 `{schedule_id}`。")
            next_str = self._format_next_run(s.next_run_at)
            return ToolExecutionResult(
                output=(
                    f"排程 `{s.schedule_id}`：狀態 `{s.status}`、類型 `{s.kind}`、模式 `{s.mode}`、"
                    f"已執行 {s.run_count}/{s.max_iterations} 次、下次觸發 {next_str}。"
                )
            )
        if action == "pause":
            ok = agent.pause_schedule(schedule_id)
            if ok:
                return ToolExecutionResult(output=f"已暫停排程 `{schedule_id}`。")
            return ToolExecutionResult(output=f"[ERROR] 無法暫停排程 `{schedule_id}`（可能非活躍中或不存在）。")
        if action == "resume":
            ok = agent.resume_schedule(schedule_id)
            if ok:
                return ToolExecutionResult(output=f"已恢復排程 `{schedule_id}`。")
            return ToolExecutionResult(output=f"[ERROR] 無法恢復排程 `{schedule_id}`（可能非暫停中或不存在）。")
        if action == "cancel":
            ok = await agent.cancel_schedule(schedule_id)
            if ok:
                return ToolExecutionResult(output=f"已取消排程 `{schedule_id}`。")
            return ToolExecutionResult(output=f"[ERROR] 無法取消排程 `{schedule_id}`（可能已結束或不存在）。")
        return ToolExecutionResult(output=f"[ERROR] 不支援的 manage_schedule action：{action}")


class ShellToolHandler(ToolHandler):
    def matches(self, name: str) -> bool:
        return is_shell_tool(name)

    def on_cancel(self, name: str, agent: Any) -> str:
        from pocket_agent.tools.shell import interrupt_active_shell_processes_with_status

        killed, statuses = interrupt_active_shell_processes_with_status()
        if killed > 0:
            all_confirmed = bool(statuses) and all(s.exited and s.tree_cleanup_confirmed for s in statuses)
            if all_confirmed:
                return f"[操作已由使用者取消中斷，進行中之 {killed} 個 Shell 子行程樹已確認終止]"
            return f"[操作已由使用者取消中斷，已請求終止 {killed} 個 Shell 子行程樹（部分程序樹清理未確認）]"
        return "[操作已由使用者取消中斷，Shell 指令未執行或已終止]"

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        before_snap = await run_sync(agent.activity.take_workspace_snapshot, agent.workspace_dirs)
        fn = _resolve_callable("call_shell_tool", call_shell_tool)
        if _callable_accepts_kwarg(fn, "workspace_dirs"):
            result = await run_sync(fn, name, args, agent.on_confirm, agent.workspace_dirs)
        else:
            result = await run_sync(fn, name, args, agent.on_confirm)
        if not isinstance(result, str) or not result.startswith(("[使用者拒絕", "[操作已由使用者取消", "[ERROR]")):
            await run_sync(agent.activity.apply_workspace_diff, before_snap, agent.workspace_dirs)
            dedup = getattr(agent, "_read_dedup", None)
            if dedup is not None and hasattr(dedup, "invalidate_all"):
                dedup.invalidate_all()
        return ToolExecutionResult(output=result)


class ScratchToolHandler(ToolHandler):
    """沙盒專用筆記工具轉接器（免確認、非平行安全、敏感會話阻斷）。"""

    def matches(self, name: str) -> bool:
        return is_scratch_tool(name)

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        if getattr(agent, "is_sensitive_session", False):
            return ToolExecutionResult(
                output="[ERROR] 敏感會話期間基於資安政策，禁止將內容寫入沙盒筆記。",
            )
        fn = _resolve_callable("call_scratch_tool", call_scratch_tool)
        result = await run_sync(fn, name, args)
        if isinstance(result, str) and result.startswith("[SUCCESS]") and "：" in result:
            note_path = result.split("：", 1)[-1].strip()
            paths = getattr(agent, "scratch_note_paths", None)
            if isinstance(paths, list) and note_path and note_path not in paths:
                paths.append(note_path)
        return ToolExecutionResult(output=result)


def _callable_accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    """檢查可呼叫物件是否接受指定關鍵字參數，以維持測試 monkeypatch 相容性。"""
    try:
        sig = inspect.signature(fn)
    except TypeError, ValueError:
        return False
    return kwarg_name in sig.parameters or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )


def _is_confirmation_escalated(agent: Any, *, for_fs_edit: bool = False) -> bool:
    """安全查詢 Agent 是否因不可信外部內容而須升級為人工確認（相容 MagicMock）。"""
    fn = getattr(agent, "should_escalate_confirmation", None)
    if not callable(fn):
        return False
    if _callable_accepts_kwarg(fn, "for_fs_edit"):
        return fn(for_fs_edit=for_fs_edit) is True
    return fn() is True


def _resolve_agent_edit_policy(agent: Any) -> str:
    """安全解析 Agent 目前之檔案編輯確認策略（相容精簡測試替身與 MagicMock）。"""
    fn = getattr(agent, "effective_edit_policy", None)
    if callable(fn):
        res = fn()
        if res in ("auto", "ask", "strict"):
            return res
    if getattr(agent, "edit_policy", None) == "strict":
        return "strict"
    if getattr(agent, "accept_edits", False) is True:
        return "auto"
    return "ask"


def _should_auto_allow_fs_write(agent: Any, target_path: Path | None) -> bool:
    """綜合編輯策略、污染世代、檔案風險分級與 Auto-Route target_files 判定是否免確認放行。"""
    if getattr(agent, "_non_interactive", False) is True and getattr(agent, "on_confirm", None) is None:
        return False
    if _resolve_agent_edit_policy(agent) != "auto":
        return False
    if _is_confirmation_escalated(agent, for_fs_edit=True):
        return False
    if target_path is not None:
        risk_tier, _ = classify_fs_write_risk(target_path)
        if risk_tier != "normal":
            return False
        in_plan_fn = getattr(agent, "is_target_file_in_active_plan", None)
        if callable(in_plan_fn) and in_plan_fn(target_path) is False:
            return False
    return True


class FsToolHandler(ToolHandler):
    def matches(self, name: str) -> bool:
        return is_fs_tool(name)

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        return is_safe_read_fs_tool(name)

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        existed_before: bool | None = None
        resolved_write_target: Path | None = None
        is_write_op = name in ("write_to_file", "append_to_file", "replace_file_content")
        if is_write_op:
            target_p = args.get("path") or args.get("target_file") or args.get("file") or ""
            existed_before = agent.activity.inspect_file_before_tool(target_p)
            if str(target_p).strip():
                try:
                    resolved_write_target = _validate_safe_path(
                        str(target_p),
                        getattr(agent, "workspace_dirs", None),
                        is_write=True,
                    )
                except ValueError:
                    resolved_write_target = None
        effective_accept_edits = _should_auto_allow_fs_write(agent, resolved_write_target) if is_write_op else False
        is_sensitive = bool(getattr(agent, "is_sensitive_session", False))
        fs_confirm = (lambda _desc: True) if effective_accept_edits else agent.on_confirm
        fn = _resolve_callable("call_fs_tool", call_fs_tool)
        dedup = getattr(agent, "_read_dedup", None)
        resolved_read_target: Path | None = None
        if name == "read_file" and dedup is not None and fn is call_fs_tool:
            raw_path = str(args.get("path") or args.get("target_file") or args.get("file") or args.get("target") or "")
            if raw_path.strip():
                try:
                    candidate = _validate_safe_path(raw_path, agent.workspace_dirs)
                    if candidate.exists() and candidate.is_file():
                        resolved_read_target = candidate
                        cwd = Path.cwd().resolve()
                        disp = str(candidate.relative_to(cwd)) if candidate.is_relative_to(cwd) else raw_path
                        stub = dedup.check_unchanged(candidate, disp, args)
                        if stub is not None:
                            return ToolExecutionResult(output=stub)
                except ValueError:
                    pass

        extra_kwargs: dict[str, Any] = {}
        if name == "write_to_file" and effective_accept_edits and _callable_accepts_kwarg(fn, "require_overwrite_flag"):
            extra_kwargs["require_overwrite_flag"] = True
        if is_write_op and not is_sensitive and _callable_accepts_kwarg(fn, "auto_allow_scratch"):
            extra_kwargs["auto_allow_scratch"] = True
        if name == "search_files" and is_sensitive and _callable_accepts_kwarg(fn, "allow_disk_index"):
            extra_kwargs["allow_disk_index"] = False
        result = await run_sync(fn, name, args, fs_confirm, agent.workspace_dirs, **extra_kwargs)

        if dedup is not None:
            if (
                resolved_read_target is not None
                and isinstance(result, str)
                and not result.startswith(("[ERROR]", TOOL_NOT_FOUND_PREFIX))
            ):
                dedup.record_read(resolved_read_target, args)
            elif is_write_op:
                raw_target = str(args.get("path") or args.get("target_file") or args.get("file") or "").strip()
                if raw_target:
                    try:
                        resolved_write = _validate_safe_path(raw_target, agent.workspace_dirs, is_write=True)
                        dedup.invalidate_path(resolved_write)
                    except ValueError:
                        dedup.invalidate_path(raw_target)
                else:
                    dedup.invalidate_all()

        return ToolExecutionResult(output=result, existed_before=existed_before)


class DocumentToolHandler(ToolHandler):
    def matches(self, name: str) -> bool:
        return is_document_tool(name)

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        return True

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        fn = _resolve_callable("call_document_tool", call_document_tool)
        result = await run_sync(fn, name, args, agent.workspace_dirs)
        return ToolExecutionResult(output=result)


class WebToolHandler(ToolHandler):
    def matches(self, name: str) -> bool:
        return is_web_tool(name)

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        return True

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        fn = _resolve_callable("call_web_tool", call_web_tool)
        result = await run_sync(fn, name, args)
        marker = getattr(agent, "mark_untrusted_content", None)
        if callable(marker):
            marker(name)
        return ToolExecutionResult(output=result)


class DocGenToolHandler(ToolHandler):
    def matches(self, name: str) -> bool:
        return is_doc_tool(name)

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        effective_accept_edits = _should_auto_allow_fs_write(agent, None)
        doc_confirm = (lambda _desc: True) if effective_accept_edits else agent.on_confirm
        fn = _resolve_callable("call_doc_tool", call_doc_tool)
        result, fpath = await run_sync(
            fn,
            name,
            args,
            doc_confirm,
            agent.workspace_dirs,
            lambda: agent.cancel_requested,
        )
        if fpath:
            agent.last_files.append(fpath)
        return ToolExecutionResult(output=result, generated_path=fpath)


class IndexedSearchToolHandler(ToolHandler):
    def matches(self, name: str) -> bool:
        return is_rag_tool(name)

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        return True

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        fn = _resolve_callable("call_indexed_search", call_indexed_search)
        is_sensitive = getattr(agent, "is_sensitive_session", False) is True
        extra_kwargs: dict[str, Any] = {}
        if is_sensitive and _callable_accepts_kwarg(fn, "allow_disk_index"):
            extra_kwargs["allow_disk_index"] = False
        result = await run_sync(fn, args, agent.workspace_dirs, **extra_kwargs)
        return ToolExecutionResult(output=result)


class McpToolHandler(ToolHandler):
    """預設後備：處理所有外部或內建 MCP 工具。"""

    def matches(self, name: str) -> bool:
        return True

    def is_parallel_safe(self, name: str, args: dict, agent: Any) -> bool:
        return not agent._needs_mcp_confirm(name, args)

    def is_sensitive(self, name: str, agent: Any) -> bool:
        canonical_name = resolve_mcp_tool_name(agent, name)
        if hasattr(agent, "mcp") and hasattr(agent.mcp, "is_sensitive_tool"):
            return bool(agent.mcp.is_sensitive_tool(canonical_name))
        _, raw_name = parse_mcp_tool_name(canonical_name)
        return raw_name.startswith(("rhel_", "win_", "mysql_", "mssql_"))

    async def execute(self, name: str, args: dict, call_id: str, agent: Any) -> ToolExecutionResult:
        canonical_name = resolve_mcp_tool_name(agent, name)
        server_name, raw_name = parse_mcp_tool_name(canonical_name)
        if evaluate_mcp_permission(server_name, raw_name) == PermissionDecision.DENY:
            return ToolExecutionResult(
                output=f"[ERROR] 權限規則已拒絕執行 MCP 工具 {canonical_name}（符合 permissions.json deny 規則）。",
                short_circuit=True,
            )
        missing_fn = getattr(agent.mcp, "get_missing_required_args", None) if hasattr(agent, "mcp") else None
        if callable(missing_fn):
            missing_args = missing_fn(canonical_name, args)
            if isinstance(missing_args, list) and missing_args:
                missing_str = ", ".join(str(k) for k in missing_args)
                return ToolExecutionResult(
                    output=(
                        f"[ERROR] 呼叫 MCP 工具 {canonical_name} 缺少必填參數：{missing_str}。"
                        "請補齊所有必填參數後再重新呼叫。"
                    ),
                )
        if agent._needs_mcp_confirm(canonical_name, args):
            if agent.on_confirm is None:
                raise RuntimeError(f"缺乏使用者確認機制，拒絕執行 MCP 工具 {canonical_name}")
            ok = await run_sync(agent.on_confirm, canonical_name, args)
            if isinstance(ok, str) and ok.strip():
                result = (
                    f"[使用者拒絕執行此工具，並提供後續指示：\n"
                    f"「{ok.strip()}」\n"
                    "請立即並嚴格遵循使用者的上述指示繼續處理任務，切勿再次嘗試執行違背該指示的工具。]"
                )
                return ToolExecutionResult(output=result, short_circuit=True, ok_override=True)
            if ok is not True:
                raise Exception(f"使用者拒絕執行 MCP 工具 {canonical_name}")

        if agent.cancel_requested:
            return ToolExecutionResult(output="", short_circuit=True)

        if hasattr(agent, "mcp") and hasattr(agent.mcp, "is_sensitive_tool"):
            if agent.mcp.is_sensitive_tool(canonical_name):
                agent.is_sensitive_session = True

        result = await agent.mcp.call(canonical_name, args)
        is_trusted_fn = getattr(agent.mcp, "is_trusted_tool", None) if hasattr(agent, "mcp") else None
        if not (callable(is_trusted_fn) and is_trusted_fn(canonical_name) is True):
            marker = getattr(agent, "mark_untrusted_content", None)
            if callable(marker):
                marker(f"mcp:{server_name or raw_name}")
        return ToolExecutionResult(output=result)


class ToolRegistry:
    """集中管理並派發所有工具轉接器。"""

    def __init__(self, handlers: list[ToolHandler], fallback: ToolHandler) -> None:
        self._handlers = handlers
        self._fallback = fallback

    def resolve(self, name: str) -> ToolHandler:
        for handler in self._handlers:
            if handler.matches(name):
                return handler
        return self._fallback


default_tool_registry = ToolRegistry(
    handlers=[
        HandoffToExecutorHandler(),
        ReportToPlannerHandler(),
        UpdatePlanStepsHandler(),
        ActivateMcpServerHandler(),
        SkillToolHandler(),
        ParallelSubagentsToolHandler(),
        AskQuestionToolHandler(),
        SubagentToolHandler(),
        BackgroundSubagentToolHandler(),
        ScheduleToolHandler(),
        ShellToolHandler(),
        ScratchToolHandler(),
        FsToolHandler(),
        DocumentToolHandler(),
        WebToolHandler(),
        DocGenToolHandler(),
        IndexedSearchToolHandler(),
    ],
    fallback=McpToolHandler(),
)


class WebResearchGuard:
    """封裝網路調研次數上限、收斂提醒與階段性筆記檢查點邏輯，從主迴圈解耦。"""

    def __init__(self, soft_limit: int, hard_limit: int) -> None:
        self.soft_limit = soft_limit
        self.hard_limit = hard_limit
        self.call_count = 0
        self.projected_count = 0
        self.convergence_warned = False

    def reset_projection(self) -> None:
        self.projected_count = self.call_count

    def allow_parallel_batch(self, name: str) -> bool:
        if not is_web_tool(name):
            return True
        self.projected_count += 1
        return self.projected_count <= self.hard_limit

    def check_limit(self, name: str) -> str | None:
        if not is_web_tool(name):
            return None
        self.call_count += 1
        if self.call_count > self.hard_limit:
            return (
                f"[調研上限攔截] 本輪網路檢索次數已達上限（{self.hard_limit} 次）。"
                "系統已暫停執行新的網路調研，請立即根據目前累積之資訊完成回答或寫入檔案。"
            )
        return None

    def decorate_result(
        self,
        name: str,
        result: str,
        *,
        ok_status: bool,
        is_sensitive_session: bool,
        scratch_note_filename: str | None = None,
        allow_scratch_reminder: bool = True,
    ) -> str:
        if not is_web_tool(name):
            return result
        if ok_status and self.call_count >= self.soft_limit and not self.convergence_warned:
            self.convergence_warned = True
            return result + (
                f"\n\n[系統提醒：調研收斂] 你已執行多次網路檢索（累計 {self.call_count} 次）。"
                "請檢視現有資訊是否充足，優先開始產出解答或建立檔案，避免無休止調研。"
            )
        if (
            ok_status
            and allow_scratch_reminder
            and self.call_count < self.soft_limit
            and self.call_count > 0
            and self.call_count % WEB_RESEARCH_CHECKPOINT_INTERVAL == 0
            and not is_sensitive_session
        ):
            if scratch_note_filename:
                return result + (
                    f"\n\n[系統提醒：階段性筆記] 已完成 {self.call_count} 次網路檢索。"
                    "若研究仍需多步探索，建議適時使用 `write_scratch_note`"
                    f"（檔名 `{scratch_note_filename}`）將已確認的重點與有效網址記錄至沙盒筆記，"
                    "以防範長對話壓縮或網路瞬斷造成資訊遺失。"
                )
            from pocket_agent.system.paths import scratch_dir

            notes_path = scratch_dir() / "notes.md"
            return result + (
                f"\n\n[系統提醒：階段性筆記] 已完成 {self.call_count} 次網路檢索。"
                "若研究仍需多步探索，建議適時使用 `write_to_file` "
                f"將已確認的重點與有效網址記錄至 `{notes_path}`，"
                "以防範長對話壓縮或網路瞬斷造成資訊遺失。"
            )
        return result

    @staticmethod
    def is_soft_error(name: str, result: str) -> bool:
        return is_web_tool(name) and is_soft_web_error(result)
