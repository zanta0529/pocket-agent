"""Agent 單階段對話迴圈、串流重試、平行唯讀派發與收斂守護模組。"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import sys
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pocket_agent.core.cancellation import run_sync
from pocket_agent.core.compaction import ensure_paired_tool_calls
from pocket_agent.core.context_pipeline import ContextPipeline
from pocket_agent.core.guards import DivergenceGuard
from pocket_agent.core.instructions import collect_git_snapshot
from pocket_agent.core.routing import LoopRunOptions, ReviewSignal
from pocket_agent.core.subagents import build_subagent_labels, is_subagent_tool
from pocket_agent.core.tool_catalog import (
    DOC_WRITE_TOOLS,
    FS_WRITE_TOOLS,
    PATH_GATED_SAFE_TOOLS,
    resolve_mcp_tool_name,
)
from pocket_agent.core.tool_registry import (
    McpToolHandler,
    WebResearchGuard,
    classify_tool_result,
    default_tool_registry,
)
from pocket_agent.engines.base import (
    EventImageGenerationDone,
    EventIncomplete,
    EventText,
    EventThinking,
    EventToolCallDelta,
    EventToolCallDone,
    EventToolCallStart,
    EventUsage,
    iter_stream_with_idle_timeout,
)
from pocket_agent.extensions.mcp import parse_mcp_tool_name
from pocket_agent.extensions.skills import skills_index_prompt
from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    AUTO_ROUTE_HANDOFF_TOOL,
    AUTO_ROUTE_REPORT_TOOL,
    DEFAULT_GIT_SNAPSHOT_ENABLED,
    DEFAULT_KEEP_RECENT_OUTPUTS,
    DEFAULT_MAX_PARALLEL_SUBAGENTS,
    DEFAULT_MAX_STREAM_RETRIES,
    DEFAULT_MAX_TRUNCATED_TURNS,
    DEFAULT_STREAM_RETRY_BASE_SEC,
    WEB_RESEARCH_HARD_LIMIT,
    WEB_RESEARCH_SOFT_LIMIT,
)
from pocket_agent.system.i18n import t
from pocket_agent.tools.fs import resolve_workspace_roots
from pocket_agent.tools.fs_backup import is_current_workspace_scratch_target
from pocket_agent.tools.image import save_image_b64

if TYPE_CHECKING:
    from pocket_agent.engines.base import BaseEngine

log = logging.getLogger("pocket-agent")

_CONTROL_TOOLS: frozenset[str] = frozenset({AUTO_ROUTE_HANDOFF_TOOL, AUTO_ROUTE_REPORT_TOOL})


def _resolve_agent_attr(attr_name: str, fallback: Any) -> Any:
    """優先從 pocket_agent.core.agent 解析符號，維持對既有 monkeypatch 測試的相容性。"""
    agent_mod = sys.modules.get("pocket_agent.core.agent")
    if agent_mod is not None:
        return getattr(agent_mod, attr_name, fallback)
    return fallback


def _canonicalize_mcp_tool_call_name(agent: Any, name: str) -> str:
    """僅對非內建工具之 MCP 呼叫進行唯一標準名稱正規化，避免遮蔽內建工具。"""
    if isinstance(default_tool_registry.resolve(name), McpToolHandler):
        return resolve_mcp_tool_name(agent, name)
    return name


def sanitize_surrogates(obj: Any) -> Any:
    """遞迴清理字串中無法編碼為 UTF-8 的孤立代理字元（Surrogates）。"""
    if isinstance(obj, str):
        if obj.isascii():
            return obj
        try:
            obj.encode("utf-8")
            return obj
        except UnicodeEncodeError:
            return obj.encode("utf-8", "replace").decode("utf-8")
    if isinstance(obj, list):
        return [sanitize_surrogates(i) for i in obj]
    if isinstance(obj, dict):
        return {k: sanitize_surrogates(v) for k, v in obj.items()}
    return obj


def extract_latest_user_query(items: list[Any]) -> str:
    """從對話項目尾端擷取最後一則使用者訊息文字（支援純文字與多模態 input_text）。"""
    for msg in reversed(items):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "input_text":
                    return str(part.get("text") or "")
        return ""
    return ""


def parse_tool_arguments(raw_args: str) -> tuple[dict[str, Any] | None, str | None]:
    """解析工具呼叫 JSON 參數，失敗時自動修復尾隨逗號並於無法恢復時回傳錯誤訊息。"""
    raw = raw_args.strip()
    try:
        parsed = json.loads(raw) if raw else {}
        return (parsed if isinstance(parsed, dict) else {}), None
    except json.JSONDecodeError as e:
        fixed_raw = re.sub(r",\s*([\]}])", r"\1", raw)
        try:
            parsed = json.loads(fixed_raw) if fixed_raw else {}
            log.info("Auto-fixed JSON decode error.")
            return (parsed if isinstance(parsed, dict) else {}), None
        except json.JSONDecodeError:
            log.error("JSONDecodeError on tool args after fallback; chars=%d", len(raw))
            err = f"[ERROR] JSON 解碼失敗: {e}。請檢查跳脫字元，特別是 Windows 路徑中的反斜線，建議改用正斜線 (/)。"
            return None, err


@dataclass
class _LoopState:
    """單次 _run_loop_impl 執行期間跨輪次共享的可變狀態。"""

    stream_consecutive_errors: int = 0
    tool_consecutive_all_errors: int = 0
    edit_soft_fail_streak: int = 0
    mutating_tool_executed: bool = False
    touched_target_keys: set[str] = field(default_factory=set)
    completed_mutated_files: list[str] = field(default_factory=list)
    phase_tool_items: list[dict[str, Any]] = field(default_factory=list)
    audit_nudge_count: int = 0
    unauthorized_tool_attempted: bool = False
    handoff_audit_nudge_count: int = 0
    blocked_tool_fallback_used: bool = False
    last_round_tool_count: int = 0
    truncated_continue_count: int = 0
    accumulated_truncated_parts: list[str] = field(default_factory=list)
    tool_rounds_executed: int = 0
    round_limit_notice_injected: bool = False
    penultimate_reminder_injected: bool = False


@dataclass
class _StreamRoundOutcome:
    """單輪串流消費與重試後的結構化結果。"""

    input_items: list[Any]
    thinking: str = ""
    text: str = ""
    fc_list: list[dict[str, Any]] = field(default_factory=list)
    incomplete_reason: str | None = None
    retry_round: bool = False
    aborted_reply: tuple[str, str] | None = None


class TurnLoopRunner:
    """封裝 Agent._run_loop_impl 的單階段對話迴圈協作者。"""

    def __init__(self, agent: Any, options: LoopRunOptions | None = None) -> None:
        self.agent = agent
        self.opts = options or LoopRunOptions()
        self.state = _LoopState()

    def _compute_static_context(self, engine: BaseEngine, initial_query: str) -> tuple[str, str, str]:
        profile = self.agent.effective_tool_profile(engine_override=engine)
        if profile.repo_map_budget_cap == 0:
            rm_str = ""
        else:
            from pocket_agent.tools.repo_map import default_repo_map

            search_roots = resolve_workspace_roots(self.agent.workspace_dirs)
            max_repo_budget = min(1200, int(self.agent._budget.effective_input_budget * 0.05))
            if profile.repo_map_budget_cap is not None:
                max_repo_budget = min(max_repo_budget, profile.repo_map_budget_cap)
            rm_str = default_repo_map.build_repo_map(search_roots, budget_tokens=max_repo_budget)
        skills_fn = _resolve_agent_attr("skills_index_prompt", skills_index_prompt)
        sk_str = skills_fn(self.agent.workspace_dirs, initial_query) if profile.include_skills else ""
        if getattr(self.agent, "_session_git_snapshot", None) is None:
            raw_gs = config.get("system.git_snapshot_enabled", DEFAULT_GIT_SNAPSHOT_ENABLED)
            gs_enabled = (
                raw_gs.strip().lower() not in ("0", "false", "no", "off") if isinstance(raw_gs, str) else bool(raw_gs)
            )
            git_fn = _resolve_agent_attr("collect_git_snapshot", collect_git_snapshot)
            self.agent._session_git_snapshot = git_fn() if (not self.agent._is_subagent and gs_enabled) else ""
        gs_str = (self.agent._session_git_snapshot or "") if profile.include_git_snapshot else ""
        return rm_str, sk_str, gs_str

    def _resolve_web_limits(self) -> tuple[int, int]:
        try:
            s_lim = getattr(self.agent, "web_research_soft_limit", None)
            web_soft = int(
                s_lim if s_lim is not None else config.get("agent.web_research_soft_limit", WEB_RESEARCH_SOFT_LIMIT)
            )
            h_lim = getattr(self.agent, "web_research_hard_limit", None)
            web_hard = int(
                h_lim if h_lim is not None else config.get("agent.web_research_hard_limit", WEB_RESEARCH_HARD_LIMIT)
            )
            return web_soft, web_hard
        except TypeError, ValueError:
            return WEB_RESEARCH_SOFT_LIMIT, WEB_RESEARCH_HARD_LIMIT

    def _apply_round_limit_notice(
        self,
        round_idx: int,
        max_rounds: int,
        input_items: list[Any],
        tools: list[Any],
    ) -> list[Any]:
        """最後一輪強制清空工具並注入收斂指示，或於倒數第二輪附加提醒。"""
        if round_idx == max_rounds:
            self.agent._last_loop_hit_round_limit = True
            if not self.state.round_limit_notice_injected:
                if self.agent._is_subagent:
                    input_items.append(
                        {
                            "role": "user",
                            "content": (
                                "[系統通知] 本次研究探勘已達工具呼叫上限。請勿再呼叫工具，"
                                "請直接依據先前所有探索到的檔案與資訊，產出完整、結構化的研究分析報告。"
                            ),
                        }
                    )
                    self.state.round_limit_notice_injected = True
                elif round_idx > 1:
                    input_items.append(
                        {
                            "role": "user",
                            "content": (
                                "[系統通知] 本階段已達工具呼叫輪次上限，系統已停用本輪的工具呼叫以強制收斂。"
                                "請勿宣稱環境缺少編輯或執行工具；請直接總結目前已完成進度、"
                                "已掌握的關鍵事實與尚未完成的項目，供使用者決定是否接續執行。"
                            ),
                        }
                    )
                    self.state.round_limit_notice_injected = True
            return []
        if (
            max_rounds >= 4
            and round_idx == max_rounds - 1
            and self.opts.penultimate_reminder
            and not self.state.penultimate_reminder_injected
        ):
            input_items.append({"role": "user", "content": self.opts.penultimate_reminder})
            self.state.penultimate_reminder_injected = True
        return tools

    async def _consume_stream_round(
        self,
        *,
        engine: BaseEngine,
        budget: Any,
        input_items: list[Any],
        instructions: str,
        tools: list[Any],
        effective_effort: str,
        allowed_tools_override: list[str] | None,
        extra_tools: list[dict[str, Any]] | None,
        excluded_tools: frozenset[str] | set[str] | None,
    ) -> _StreamRoundOutcome:
        thinking_chunks: list[str] = []
        text_chunks: list[str] = []
        func_calls: dict[str, dict[str, Any]] = {}
        incomplete_reason: str | None = None

        resolve_reasoning = getattr(engine, "resolve_reasoning_param", None)
        reasoning_param = (
            resolve_reasoning(effective_effort)
            if callable(resolve_reasoning)
            else engine.format_reasoning_param(effective_effort)
        )
        reasoning_fallback_used = False
        retry_round = False

        while True:
            has_stream_output = False
            try:
                stream = engine.stream_chat(
                    input_items=input_items,
                    instructions=instructions,
                    tools=tools,
                    reasoning_param=reasoning_param,
                    cancel_check=lambda: self.agent.cancel_requested,
                    build_tools_callback=lambda: self.agent._build_tools(
                        allowed_tools_override=allowed_tools_override,
                        extra_tools=extra_tools,
                        engine_override=engine,
                        excluded_tools=excluded_tools,
                    ),
                )

                resolve_timeout = getattr(engine, "resolve_stream_idle_timeout", None)
                if callable(resolve_timeout):
                    idle_timeout = resolve_timeout(
                        reasoning_effort=effective_effort,
                        reasoning_param=reasoning_param,
                    )
                else:
                    idle_timeout = getattr(engine, "stream_idle_timeout_sec", None)
                if isinstance(idle_timeout, (int, float)) and not isinstance(idle_timeout, bool) and idle_timeout > 0:
                    iter_timeout_fn = _resolve_agent_attr(
                        "iter_stream_with_idle_timeout",
                        iter_stream_with_idle_timeout,
                    )
                    stream = iter_timeout_fn(stream, float(idle_timeout))

                async with aclosing(stream):
                    async for event in stream:
                        if self.agent.cancel_requested:
                            break

                        if isinstance(event, EventThinking):
                            has_stream_output = True
                            thinking_chunks.append(event.delta)
                            self.agent._emit("thinking", event.delta)

                        elif isinstance(event, EventText):
                            has_stream_output = True
                            text_chunks.append(event.delta)
                            self.agent._emit("text", event.delta)

                        elif isinstance(event, EventIncomplete):
                            incomplete_reason = event.reason or "length"

                        elif isinstance(event, EventToolCallStart):
                            has_stream_output = True
                            func_calls[event.call_id] = {
                                "call_id": event.call_id,
                                "name": event.name,
                                "arguments": "",
                                "completed": False,
                            }
                            log.debug("TOOL item.added call_id=%s name=%s", event.call_id, event.name)
                            self.agent._emit("tool_stream_start", event.name)

                        elif isinstance(event, EventToolCallDelta):
                            has_stream_output = True
                            log.debug("TOOL args.delta call_id=%s chars=%d", event.call_id, len(event.delta))

                        elif isinstance(event, EventToolCallDone):
                            has_stream_output = True
                            if event.call_id in func_calls:
                                func_calls[event.call_id]["arguments"] = event.full_args
                                func_calls[event.call_id]["completed"] = True
                            log.debug("TOOL item.done call_id=%s chars=%d", event.call_id, len(event.full_args))

                        elif isinstance(event, EventImageGenerationDone):
                            has_stream_output = True
                            save_fn = _resolve_agent_attr("save_image_b64", save_image_b64)
                            path = save_fn(event.b64)
                            self.agent.last_images.append(path)
                            self.agent.activity.record_file_change(path, "added", existed_before=False)
                            log.debug("IMAGE saved %s", path)
                            self.agent._emit("image_saved", str(path))

                        elif isinstance(event, EventUsage):
                            self.agent.total_tokens += event.total_tokens
                            record_usage_fn = getattr(self.agent, "_record_phase_usage", None)
                            if callable(record_usage_fn):
                                record_usage_fn(
                                    self.opts.phase_name,
                                    event.total_tokens,
                                    event.input_tokens,
                                )
                            if event.input_tokens > 0:
                                self.agent.context_usage = budget.snapshot(
                                    input_items,
                                    instructions,
                                    tools,
                                    actual_input_tokens=event.input_tokens,
                                )
            except Exception as e:
                fmt_err_fn = getattr(engine, "format_error_summary", None)
                err_detail = fmt_err_fn(e) if callable(fmt_err_fn) else str(e)
                is_active_fn = getattr(engine, "is_reasoning_param_active", None)
                has_active_reasoning = (
                    bool(is_active_fn(reasoning_param))
                    if callable(is_active_fn)
                    else (
                        reasoning_param is not None
                        and type(reasoning_param).__name__ not in ("NotGiven", "Omit")
                        and bool(reasoning_param)
                    )
                )
                calibrate_fn = getattr(engine, "calibrate_reasoning_capability_from_error", None)
                if (
                    not reasoning_fallback_used
                    and not has_stream_output
                    and has_active_reasoning
                    and callable(calibrate_fn)
                ):
                    calibrated = calibrate_fn(e, effective_effort)
                    if calibrated in ("model", "effort"):
                        reasoning_fallback_used = True
                        reasoning_param = engine.format_reasoning_param("auto")
                        if calibrated == "effort":
                            notice = t(
                                "cli.reasoning_fallback_effort",
                                model=engine.model,
                                effort=str(effective_effort or "auto"),
                            )
                        else:
                            notice = t(
                                "cli.reasoning_fallback_model",
                                model=engine.model,
                                effort=str(effective_effort or "auto"),
                            )
                        log.warning(
                            "模型 %s 不支援推理強度 %r（分類=%s），本輪改以預設模式重送：%s",
                            engine.model,
                            effective_effort,
                            calibrated,
                            err_detail,
                        )
                        self.agent._emit("system", notice)
                        continue

                # 額度／用量類錯誤重試無意義；上下文超載亦不可偷偷自動重送，應立即向外拋出交由外層處理
                if (
                    engine.is_non_retryable_error(e)
                    or engine.is_context_overflow(e)
                    or getattr(e, "retryable", True) is False
                ):
                    raise

                self.state.stream_consecutive_errors += 1
                max_stream_retries = max(
                    1,
                    int(getattr(self.agent, "max_stream_retries", DEFAULT_MAX_STREAM_RETRIES)),
                )
                if self.state.stream_consecutive_errors > max_stream_retries:
                    log.error("連續錯誤過多，中斷代理執行：%s", err_detail, exc_info=True)
                    reason = " ".join(str(err_detail).split())
                    if len(reason) > 400:
                        reason = reason[:400] + "…"
                    aborted = (
                        "",
                        self.agent._stopped_reply(
                            "連續發生太多次執行錯誤，為保護系統穩定已自動中斷。\n\n"
                            f"最後一次錯誤：{type(e).__name__}：{reason}"
                            f"{self.agent._build_interrupted_checkpoint_notice(self.state.phase_tool_items, reason)}"
                        ),
                    )
                    return _StreamRoundOutcome(input_items=input_items, aborted_reply=aborted)

                log.warning(
                    "串流連線遭遇異常，進行第 %d 次重試（最多 %d 次）：%s",
                    self.state.stream_consecutive_errors,
                    max_stream_retries,
                    err_detail,
                )
                self.agent._emit(
                    "thinking",
                    "\n[連線異常] 串流中斷或逾時，正在進行第 "
                    f"{self.state.stream_consecutive_errors}/{max_stream_retries} 次重試…",
                )
                if engine.is_invalid_tool_call_error(e):
                    input_items = ensure_paired_tool_calls(input_items)
                    self.agent.history = ensure_paired_tool_calls(self.agent.history)
                input_items = [
                    m
                    for m in input_items
                    if not (
                        isinstance(m, dict)
                        and m.get("role") == "system"
                        and "[System Error]" in str(m.get("content", ""))
                    )
                ]
                is_transport_fn = getattr(engine, "is_transient_transport_error", None)
                is_transport_err = is_transport_fn(e) is True if callable(is_transport_fn) else False
                if not is_transport_err:
                    err_msg = {
                        "role": "system",
                        "content": f"[System Error] 串流執行時發生例外：{err_detail}。請換個方式重試。",
                    }
                    input_items.append(err_msg)
                base_sec = float(getattr(self.agent, "stream_retry_base_sec", DEFAULT_STREAM_RETRY_BASE_SEC))
                backoff_sec = (
                    min(base_sec * (2 ** (self.state.stream_consecutive_errors - 1)) + random.uniform(0.0, 0.25), 10.0)
                    if base_sec > 0
                    else 0.0
                )
                await self.agent._sleep_with_cancel(backoff_sec)
                retry_round = True
                break
            else:
                self.state.stream_consecutive_errors = 0
                input_items = [
                    m
                    for m in input_items
                    if not (
                        isinstance(m, dict)
                        and m.get("role") == "system"
                        and "[System Error]" in str(m.get("content", ""))
                    )
                ]
                break

        if retry_round:
            return _StreamRoundOutcome(input_items=input_items, retry_round=True)

        record_call_fn = getattr(self.agent, "_record_phase_call", None)
        if callable(record_call_fn):
            record_call_fn(self.opts.phase_name)

        thinking = "".join(thinking_chunks)
        text = "".join(text_chunks)
        fc_list: list[dict[str, Any]] = []
        for fc in func_calls.values():
            if not fc.get("completed", False):
                log.warning(
                    "TOOL %s (call_id=%s) 串流未完整接收 Done 事件，已安全阻斷執行",
                    fc.get("name"),
                    fc.get("call_id"),
                )
            else:
                fc_list.append(fc)

        if incomplete_reason is not None and fc_list:
            log.warning(
                "串流未完整終止 (reason=%s)，已阻斷本輪 %d 個工具呼叫派發",
                incomplete_reason,
                len(fc_list),
            )
            fc_list = []

        return _StreamRoundOutcome(
            input_items=input_items,
            thinking=thinking,
            text=text,
            fc_list=fc_list,
            incomplete_reason=incomplete_reason,
        )

    def _handle_no_tool_reply(
        self,
        *,
        text: str,
        incomplete_reason: str | None,
        round_idx: int,
        max_rounds: int,
        max_truncated: int,
        input_items: list[Any],
        commit_to_history: bool,
        replan_on_failure: bool,
    ) -> tuple[bool, str]:
        """處理無工具呼叫的純文字回覆（落地稽核、交棒稽核、長度截斷自動續接）。回傳 (should_continue, final_text)。"""
        if (
            self.opts.require_action_audit
            and self.opts.expected_target_files
            and self.state.audit_nudge_count == 0
            and round_idx < max_rounds
            and not self.agent.cancel_requested
        ):
            audit_targets = [
                tf for tf in self.opts.expected_target_files if not self.agent._is_scratch_audit_placeholder(tf)
            ]
            if audit_targets:
                missing_targets = [
                    tf
                    for tf in audit_targets
                    if not (self.agent._normalize_target_keys(tf) & self.state.touched_target_keys)
                ]
                if not self.state.mutating_tool_executed or missing_targets:
                    self.state.audit_nudge_count += 1
                    self.agent._append_intermediate_assistant_text(
                        input_items,
                        text,
                        commit_to_history=commit_to_history,
                    )
                    missing_str = "、".join(missing_targets) if missing_targets else "（尚未執行任何實作動作）"
                    audit_msg = (
                        f"[系統落地稽核] 本輪尚有以下計畫目標未實際執行或未觸及：{missing_str}。\n"
                        "請立即使用工具完成對應變更或執行動作；"
                        + (
                            "若因計畫不符或阻塞而無法執行，請單獨呼叫 `report_to_planner` 回報，切勿僅以文字結束。"
                            if replan_on_failure
                            else "若確實無法執行，請具體說明實際阻礙。"
                        )
                    )
                    input_items.append({"role": "user", "content": audit_msg})
                    return True, text

        if (
            self.opts.handoff_audit_nudge
            and self.state.handoff_audit_nudge_count == 0
            and round_idx < max_rounds
            and not self.agent.cancel_requested
        ):
            should_nudge_handoff = self.state.unauthorized_tool_attempted or (
                callable(self.opts.handoff_audit_trigger_fn) and self.opts.handoff_audit_trigger_fn(text)
            )
            if should_nudge_handoff:
                self.state.handoff_audit_nudge_count += 1
                self.agent._append_intermediate_assistant_text(
                    input_items,
                    text,
                    commit_to_history=commit_to_history,
                )
                input_items.append({"role": "user", "content": self.opts.handoff_audit_nudge})
                return True, text

        if (
            incomplete_reason == "length"
            and self.state.truncated_continue_count < max_truncated
            and round_idx < max_rounds
            and not self.agent.cancel_requested
        ):
            self.state.truncated_continue_count += 1
            self.state.accumulated_truncated_parts.append(text)
            self.agent._append_intermediate_assistant_text(
                input_items,
                text,
                commit_to_history=commit_to_history,
            )
            input_items.append(
                {
                    "role": "user",
                    "content": (
                        "[系統通知] 上一段回覆因達輸出長度上限被截斷，請直接從中斷處無縫接續完成，勿重複已輸出內容。"
                    ),
                }
            )
            return True, text

        if incomplete_reason is not None and incomplete_reason != "length":
            log.warning("串流於完成前中斷 (reason=%s)，保留已接收文字且不自動重送", incomplete_reason)
        if self.state.accumulated_truncated_parts:
            text = "".join(self.state.accumulated_truncated_parts) + text
        return False, text

    async def _run_parallel_readonly_batch(
        self,
        fc_list: list[dict[str, Any]],
        *,
        effective_allowed: list[str] | None,
        web_guard: WebResearchGuard,
    ) -> tuple[dict[str, tuple[str | None, BaseException | None]], set[str]]:
        """CR-003：若開頭連續有多個免確認唯讀工具呼叫，先以 asyncio.gather 平行執行 I/O。"""
        parallel_results: dict[str, tuple[str | None, BaseException | None]] = {}
        parallel_blocked: set[str] = set()
        if len(fc_list) <= 1:
            return parallel_results, parallel_blocked

        parallel_batch: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        web_guard.reset_projection()
        for p_fc in fc_list:
            p_name = p_fc["name"]
            if effective_allowed is not None and p_name not in effective_allowed:
                break
            if not web_guard.allow_parallel_batch(p_name):
                break
            p_raw = p_fc["arguments"].strip()
            try:
                p_args = json.loads(p_raw) if p_raw else {}
            except json.JSONDecodeError:
                break
            if not isinstance(p_args, dict) or not self.agent._is_parallel_safe_tool(p_name, p_args):
                break
            parallel_batch.append((p_fc, p_args, p_raw))

        if len(parallel_batch) < 2:
            return parallel_results, parallel_blocked

        sem = asyncio.Semaphore(5)
        sub_items = [p_args for p_fc, p_args, _ in parallel_batch if is_subagent_tool(p_fc["name"])]
        sub_labels = build_subagent_labels(sub_items) if len(sub_items) >= 2 else []
        sub_sem = asyncio.Semaphore(DEFAULT_MAX_PARALLEL_SUBAGENTS) if sub_labels else None
        sub_label_by_cid: dict[str, str] = {}
        if sub_labels:
            idx_sub = 0
            for p_fc, _p_args, _p_raw in parallel_batch:
                if is_subagent_tool(p_fc["name"]):
                    sub_label_by_cid[p_fc["call_id"]] = sub_labels[idx_sub]
                    idx_sub += 1
            self.agent._emit(
                "parallel_subagents_start",
                {"count": len(sub_labels), "labels": sub_labels},
            )

        async def _run_one_parallel(
            p_fc: dict[str, Any],
            p_args: dict[str, Any],
            p_raw: str,
        ) -> tuple[str, str | None, BaseException | None, bool]:
            async with sem:
                try:
                    if not self.agent._is_subagent:
                        hook_res = await run_sync(
                            self.agent._invoke_hooks,
                            "before_tool",
                            {"tool_name": p_fc["name"], "tool_args": p_raw},
                        )
                        if hook_res.blocked:
                            msg = f'[ERROR] Blocked by hook "{hook_res.blocked_by}": {hook_res.block_reason}'
                            return p_fc["call_id"], msg, None, True
                    if self.agent.cancel_requested:
                        raise asyncio.CancelledError()
                    cid = p_fc["call_id"]
                    if cid in sub_label_by_cid and sub_sem is not None:
                        handler = default_tool_registry.resolve(p_fc["name"])
                        exec_res = await handler.execute_parallel(
                            p_args,
                            self.agent,
                            display_label=sub_label_by_cid[cid],
                            semaphore=sub_sem,
                        )
                        res = exec_res.output
                    else:
                        res = await self.agent._execute_safe_read_io(p_fc["name"], p_args)
                    return cid, res, None, False
                except BaseException as exc:
                    return p_fc["call_id"], None, exc, False

        try:
            gathered = await asyncio.gather(
                *(_run_one_parallel(p_fc, p_args, p_raw) for p_fc, p_args, p_raw in parallel_batch)
            )
        finally:
            if sub_labels:
                self.agent._emit("parallel_subagents_done", {})
        for cid, res, exc, blocked_flag in gathered:
            parallel_results[cid] = (res, exc)
            if blocked_flag:
                parallel_blocked.add(cid)

        return parallel_results, parallel_blocked

    def _record_mutating_tool_progress(
        self,
        fc: dict[str, Any],
        args: dict[str, Any],
        *,
        ok_status: bool,
        tool_status: str,
        generated_fpath: Path | None,
    ) -> None:
        raw_target = ""
        ignore_scratch_mutation = False
        if fc["name"] in FS_WRITE_TOOLS:
            raw_target = str(args.get("path") or args.get("target_file") or args.get("file") or "").strip()
            if raw_target:
                is_scratch_target = is_current_workspace_scratch_target(Path(raw_target))
                is_explicit_target = bool(
                    self.opts.expected_target_files
                    and any(
                        self.agent._normalize_target_keys(tf) & self.agent._normalize_target_keys(raw_target)
                        for tf in self.opts.expected_target_files
                    )
                )
                ignore_scratch_mutation = is_scratch_target and not is_explicit_target

        if not ignore_scratch_mutation:
            self.state.mutating_tool_executed = True
            self.agent._last_loop_mutating_executed = True
            self.agent._turn_committed_steps = True

        if fc["name"] in FS_WRITE_TOOLS:
            if not ignore_scratch_mutation:
                self.state.touched_target_keys.update(self.agent._normalize_target_keys(raw_target))
            if ok_status and tool_status == "ok" and raw_target:
                if not ignore_scratch_mutation and raw_target not in self.state.completed_mutated_files:
                    self.state.completed_mutated_files.append(raw_target)
                    self.agent._last_loop_mutated_files = tuple(self.state.completed_mutated_files)
                self.state.edit_soft_fail_streak = 0
            elif tool_status in ("target_not_found", "overwrite_required"):
                self.state.edit_soft_fail_streak += 1
        elif fc["name"] in DOC_WRITE_TOOLS and generated_fpath is not None:
            self.state.touched_target_keys.update(self.agent._normalize_target_keys(str(generated_fpath)))
            if ok_status:
                fpath_str = str(generated_fpath)
                if fpath_str not in self.state.completed_mutated_files:
                    self.state.completed_mutated_files.append(fpath_str)
                    self.agent._last_loop_mutated_files = tuple(self.state.completed_mutated_files)

    async def _execute_tool_round(
        self,
        *,
        fc_list: list[dict[str, Any]],
        thinking: str,
        text: str,
        input_items: list[Any],
        commit_to_history: bool,
        effective_allowed: list[str] | None,
        excluded_tools: frozenset[str] | set[str] | None,
        web_guard: WebResearchGuard,
    ) -> tuple[bool, tuple[str, str] | None, bool]:
        """循序（與開頭唯讀平行批次）執行本輪工具呼叫。回傳 (all_errors, early_return, tools_need_refresh)。"""
        for fc in fc_list:
            raw_fc_name = fc.get("name")
            if isinstance(raw_fc_name, str) and raw_fc_name:
                fc["name"] = _canonicalize_mcp_tool_call_name(self.agent, raw_fc_name)

        deferred_control_ids: set[str] = set()
        if len(fc_list) > 1:
            deferred_control_ids = {fc["call_id"] for fc in fc_list if fc.get("name") in _CONTROL_TOOLS}

        parallel_results, parallel_blocked = await self._run_parallel_readonly_batch(
            fc_list,
            effective_allowed=effective_allowed,
            web_guard=web_guard,
        )

        round_text_recorded = False

        def _commit_tool_pair(target_fc: dict[str, Any], tool_result: object) -> None:
            nonlocal round_text_recorded
            if not round_text_recorded:
                self.agent._append_intermediate_assistant_text(
                    input_items,
                    text,
                    commit_to_history=commit_to_history,
                )
                round_text_recorded = True
            self.agent._append_tool_pair(
                input_items,
                target_fc,
                tool_result,
                commit_to_history=commit_to_history,
            )
            if len(input_items) >= 2:
                self.state.phase_tool_items.append(dict(input_items[-2]))
                self.state.phase_tool_items.append(dict(input_items[-1]))
                self.agent._last_loop_tool_items = self.state.phase_tool_items

        all_errors = True
        has_deferred_control = False
        tools_need_refresh = False
        for fc in fc_list:
            if self.agent.cancel_requested:
                return (
                    all_errors,
                    (thinking, self.agent._stopped_reply("" if round_text_recorded else text)),
                    tools_need_refresh,
                )

            if fc["call_id"] in deferred_control_ids:
                has_deferred_control = True
                result = (
                    f"[ERROR] 不可與其他工具在同一輪併發呼叫 `{fc['name']}`；"
                    "請先檢視本輪其他工具的執行結果，確認資訊完整後再於下一輪單獨呼叫"
                    f" `{fc['name']}`。"
                )
                self.agent._emit(
                    "tool_done",
                    {"call_id": fc["call_id"], "name": fc["name"], "result": result, "ok": False},
                )
                _commit_tool_pair(fc, result)
                continue

            if (effective_allowed is not None and fc["name"] not in effective_allowed) or (
                excluded_tools and fc["name"] in excluded_tools
            ):
                self.state.unauthorized_tool_attempted = True
                hint = f"{self.opts.unauthorized_tool_hint}" if self.opts.unauthorized_tool_hint else ""
                result = f"[ERROR] 工具 {fc['name']} 未經授權，無法執行。" + hint
                self.agent._emit(
                    "tool_done",
                    {"call_id": fc["call_id"], "name": fc["name"], "result": result, "ok": False},
                )
                _commit_tool_pair(fc, result)
                continue

            blocked_result = web_guard.check_limit(fc["name"])
            if blocked_result is not None:
                try:
                    blocked_args = json.loads(fc["arguments"].strip() or "{}")
                    if isinstance(blocked_args, dict):
                        self.agent.activity.record_tool_result(fc["name"], blocked_args, blocked_result)
                except Exception:
                    pass
                self.agent._emit(
                    "tool_done",
                    {
                        "call_id": fc["call_id"],
                        "name": fc["name"],
                        "arguments": fc["arguments"],
                        "result": blocked_result,
                        "ok": True,
                        "status": "web_limit_blocked",
                    },
                )
                _commit_tool_pair(fc, blocked_result)
                all_errors = False
                continue

            self.agent._emit(
                "tool_start",
                {
                    "call_id": fc["call_id"],
                    "name": fc["name"],
                    "arguments": fc["arguments"],
                    # 路徑型工具是否免確認需待參數檢查後才知道，顯示上保守視為非 safe_read
                    "is_safe_read": (
                        fc["name"] in getattr(self.agent, "_safe_read_tools", set())
                        and fc["name"] not in PATH_GATED_SAFE_TOOLS
                        and parse_mcp_tool_name(fc["name"])[1] not in PATH_GATED_SAFE_TOOLS
                    ),
                },
            )

            args: dict[str, Any] = {}
            existed_before: bool | None = None
            generated_fpath: Path | None = None
            handler = default_tool_registry.resolve(fc["name"])

            try:
                raw = fc["arguments"].strip()
                parsed_args, parse_err = parse_tool_arguments(raw)
                if parsed_args is None:
                    result = parse_err or "[ERROR] JSON 解碼失敗"
                    self.agent._emit(
                        "tool_done",
                        {"call_id": fc["call_id"], "name": fc["name"], "result": result, "ok": False},
                    )
                    _commit_tool_pair(fc, result)
                    continue
                args = parsed_args

                log.debug("TOOL calling %s", fc["name"])

                if fc["call_id"] in parallel_results:
                    p_res, p_exc = parallel_results[fc["call_id"]]
                    if p_exc is not None:
                        raise p_exc
                    result = p_res if p_res is not None else ""
                    hook_blocked = fc["call_id"] in parallel_blocked
                else:
                    hook_blocked = False
                    if not self.agent._is_subagent:
                        hook_res = await run_sync(
                            self.agent._invoke_hooks,
                            "before_tool",
                            {"tool_name": fc["name"], "tool_args": raw},
                        )
                        if hook_res.blocked:
                            hook_blocked = True
                            result = f'[ERROR] Blocked by hook "{hook_res.blocked_by}": {hook_res.block_reason}'

                    if self.agent.cancel_requested:
                        return (
                            all_errors,
                            (thinking, self.agent._stopped_reply("" if round_text_recorded else text)),
                            tools_need_refresh,
                        )

                    if not hook_blocked:
                        exec_res = await handler.execute(fc["name"], args, fc["call_id"], self.agent)
                        existed_before = exec_res.existed_before
                        generated_fpath = exec_res.generated_path
                        result = exec_res.output
                        if exec_res.refresh_tools:
                            tools_need_refresh = True

                        if exec_res.stop_loop:
                            self.agent._emit(
                                "tool_done",
                                {
                                    "call_id": fc["call_id"],
                                    "name": fc["name"],
                                    "result": result,
                                    "ok": True,
                                    "status": "ok",
                                },
                            )
                            _commit_tool_pair(fc, result)
                            return all_errors, (thinking, text), tools_need_refresh

                        if exec_res.short_circuit:
                            if exec_res.ok_override is not None:
                                self.agent.activity.record_tool_result(fc["name"], args, result)
                                all_errors = False
                                self.agent._emit(
                                    "tool_done",
                                    {
                                        "call_id": fc["call_id"],
                                        "name": fc["name"],
                                        "result": result,
                                        "ok": exec_res.ok_override,
                                    },
                                )
                                _commit_tool_pair(fc, result)
                                continue
                            return (
                                all_errors,
                                (thinking, self.agent._stopped_reply("" if round_text_recorded else text)),
                                tools_need_refresh,
                            )

                log.debug("TOOL result name=%s chars=%d", fc["name"], len(result) if isinstance(result, str) else 0)

                if not self.agent._is_subagent and not hook_blocked:
                    after_res = await run_sync(
                        self.agent._invoke_hooks,
                        "after_tool",
                        {"tool_name": fc["name"], "tool_result": result, "tool_args": raw},
                    )
                    if after_res.injected_outputs and isinstance(result, str):
                        result = f"{result}\n\n{after_res.format_injected_block('after_tool')}"
                ok_status, tool_status = classify_tool_result(result)
                if ok_status:
                    all_errors = False
            except asyncio.CancelledError:
                log.warning("TOOL cancelled during execution: name=%s", fc["name"])
                result = handler.on_cancel(fc["name"], self.agent)
                self.agent._emit(
                    "tool_done",
                    {"call_id": fc["call_id"], "name": fc["name"], "result": result, "ok": False},
                )
                _commit_tool_pair(fc, result)
                raise
            except Exception as e:
                if handler.is_sensitive(fc["name"], self.agent):
                    self.agent.is_sensitive_session = True
                    log.error("TOOL error name=%s type=%s", fc["name"], type(e).__name__)
                    result = "[ERROR] 敏感診斷工具執行失敗，未回傳原始例外內容。"
                else:
                    log.error("TOOL error %s: %s", type(e).__name__, e)
                    result = f"[ERROR] {e}"
                ok_status = False
                tool_status = "error"

            self.agent.activity.record_tool_result(
                fc["name"],
                args,
                result,
                existed_before=existed_before,
                generated_path=generated_fpath,
            )

            if self.agent._is_mutating_tool(fc["name"]):
                self._record_mutating_tool_progress(
                    fc,
                    args,
                    ok_status=ok_status,
                    tool_status=tool_status,
                    generated_fpath=generated_fpath,
                )

            use_scratch_note_only = (
                effective_allowed is not None
                and "write_scratch_note" in effective_allowed
                and "write_to_file" not in effective_allowed
            )
            allow_write_file = effective_allowed is None or "write_to_file" in effective_allowed
            result = web_guard.decorate_result(
                fc["name"],
                result,
                ok_status=ok_status,
                is_sensitive_session=self.agent.is_sensitive_session,
                scratch_note_filename=(
                    (self.agent.scratch_note_filename or "research_notes.md") if use_scratch_note_only else None
                ),
                allow_scratch_reminder=use_scratch_note_only or allow_write_file,
            )

            self.agent._emit(
                "tool_done",
                {
                    "call_id": fc["call_id"],
                    "name": fc["name"],
                    "result": result,
                    "ok": ok_status,
                    "status": tool_status,
                },
            )

            if not ok_status and web_guard.is_soft_error(fc["name"], result):
                all_errors = False
            _commit_tool_pair(fc, result)

        effective_all_errors = all_errors and not has_deferred_control
        return effective_all_errors, None, tools_need_refresh

    def _evaluate_post_round_guards(
        self,
        *,
        fc_list: list[dict[str, Any]],
        thinking: str,
        text: str,
        effective_all_errors: bool,
        round_idx: int,
        max_rounds: int,
        tools: list[Any],
        effective_allowed: list[str] | None,
        allowed_tools_override: list[str] | None,
        input_items: list[Any],
        divergence_guard: DivergenceGuard,
    ) -> tuple[str, tuple[str, str] | None, list[Any], list[str] | None, list[str] | None, int]:
        """評估編輯軟失敗、發散防護、連續錯誤收斂與排程審查訊號。"""
        replan_on_failure = self.opts.replan_on_failure

        if (
            replan_on_failure
            and self.opts.soft_fail_replan_threshold > 0
            and self.state.edit_soft_fail_streak >= self.opts.soft_fail_replan_threshold
        ):
            log.warning(
                "TOOL Executor 連續 %d 次編輯軟失敗 (TARGET_NOT_FOUND / OVERWRITE_REQUIRED)，觸發 Re-plan",
                self.state.edit_soft_fail_streak,
            )
            self.agent._phase_signal = self.agent._build_auto_replan_signal(
                f"Executor encountered {self.state.edit_soft_fail_streak} consecutive recoverable edit mismatches.",
                self.state.completed_mutated_files,
                self.state.phase_tool_items,
                f"edit_soft_fail_streak={self.state.edit_soft_fail_streak}",
            )
            return "return", (thinking, text), tools, effective_allowed, allowed_tools_override, max_rounds

        self.state.last_round_tool_count = len(fc_list)
        div_state = divergence_guard.observe_round(fc_list)
        if div_state == "stop":
            if divergence_guard.last_trigger_kind == "redundant_read":
                paths_str = "、".join(divergence_guard.last_redundant_paths)
                log.warning("TOOL 偵測到反覆重複讀取未修改檔案 (%s)，主動中止迴圈", paths_str)
                if replan_on_failure:
                    self.agent._phase_signal = self.agent._build_auto_replan_signal(
                        f"Executor repeatedly re-read unmodified files without editing: {paths_str}",
                        self.state.completed_mutated_files,
                        self.state.phase_tool_items,
                        "DivergenceGuard redundant-read stop threshold triggered.",
                    )
                    return "return", (thinking, text), tools, effective_allowed, allowed_tools_override, max_rounds
                stopped = (
                    thinking,
                    self.agent._stopped_reply(
                        f"偵測到代理反覆重複讀取未修改的檔案（{paths_str}）而無進展，已主動中止以避免無效迴圈。"
                    ),
                )
                return "return", stopped, tools, effective_allowed, allowed_tools_override, max_rounds

            log.warning("TOOL 偵測到連續重複呼叫相同工具與參數，主動中止迴圈")
            if replan_on_failure:
                self.agent._phase_signal = self.agent._build_auto_replan_signal(
                    "Executor repeated identical tool calls without progress.",
                    self.state.completed_mutated_files,
                    self.state.phase_tool_items,
                    "DivergenceGuard triggered stop threshold.",
                )
                return "return", (thinking, text), tools, effective_allowed, allowed_tools_override, max_rounds
            stopped = (
                thinking,
                self.agent._stopped_reply(
                    "偵測到代理連續重複執行完全相同的工具呼叫而無進展，已主動中止以避免無效迴圈。"
                ),
            )
            return "return", stopped, tools, effective_allowed, allowed_tools_override, max_rounds

        if div_state == "warn":
            if divergence_guard.last_trigger_kind == "redundant_read":
                paths_str = "、".join(divergence_guard.last_redundant_paths)
                hint_suffix = f"{self.opts.redundant_read_hint}" if self.opts.redundant_read_hint else ""
                warn_msg = (
                    f"[系統提醒] 你已多次重複讀取未修改檔案的重疊區段（{paths_str}）。"
                    "請直接依已取得的內容執行修改或回覆，切勿微調行號反覆重讀。"
                    + (f" {hint_suffix}" if hint_suffix else "")
                )
            else:
                warn_msg = (
                    "[系統提醒] 你已連續兩輪以完全相同的參數呼叫相同工具。"
                    "請檢視先前的工具輸出並調整策略或直接回覆，切勿再次重複相同呼叫。"
                )
            input_items.append({"role": "user", "content": warn_msg})

        if effective_all_errors:
            self.state.tool_consecutive_all_errors += 1
            if self.state.tool_consecutive_all_errors >= 2:
                log.warning("TOOL 連續 %d 輪全部錯誤，強制跳出", self.state.tool_consecutive_all_errors)
                if replan_on_failure:
                    self.agent._phase_signal = self.agent._build_auto_replan_signal(
                        "Consecutive tool execution rounds failed with errors.",
                        self.state.completed_mutated_files,
                        self.state.phase_tool_items,
                        f"tool_consecutive_all_errors={self.state.tool_consecutive_all_errors}",
                    )
                    return "return", (thinking, text), tools, effective_allowed, allowed_tools_override, max_rounds
                if (
                    self.state.unauthorized_tool_attempted
                    and self.opts.blocked_tool_fallback_tool
                    and not self.state.blocked_tool_fallback_used
                    and round_idx + 1 < max_rounds
                ):
                    narrowed_tools = [
                        t_item for t_item in tools if t_item.get("name") == self.opts.blocked_tool_fallback_tool
                    ]
                    if narrowed_tools:
                        self.state.blocked_tool_fallback_used = True
                        self.state.tool_consecutive_all_errors = 0
                        tools = narrowed_tools
                        effective_allowed = [self.opts.blocked_tool_fallback_tool]
                        allowed_tools_override = [self.opts.blocked_tool_fallback_tool]
                        fallback_msg = self.opts.blocked_tool_fallback_prompt or (
                            "[系統強制導引] 偵測到連續嘗試未授權工具，"
                            f"系統已將可用工具收斂為僅保留 `{self.opts.blocked_tool_fallback_tool}`。"
                        )
                        input_items.append({"role": "user", "content": fallback_msg})
                        return "continue", None, tools, effective_allowed, allowed_tools_override, max_rounds
                input_items.append(
                    {
                        "role": "user",
                        "content": (
                            "工具連續回傳錯誤。請根據錯誤訊息：\n"
                            "1. 告訴使用者問題的原因\n"
                            "2. 提供具體的修復步驟\n"
                            "3. 不要再呼叫工具"
                        ),
                    }
                )
                return "continue", None, [], effective_allowed, allowed_tools_override, max_rounds + 1
        else:
            self.state.tool_consecutive_all_errors = 0

        self.state.tool_rounds_executed += 1
        self.agent._last_loop_tool_rounds = self.state.tool_rounds_executed
        if (
            self.opts.review_interval > 0
            and self.state.tool_rounds_executed >= self.opts.review_interval
            and round_idx < max_rounds
            and not self.agent.cancel_requested
        ):
            self.agent._phase_signal = ReviewSignal(
                trigger="scheduled",
                rounds_executed=self.state.tool_rounds_executed,
                completed_files=tuple(self.state.completed_mutated_files),
            )
            return "return", (thinking, text), tools, effective_allowed, allowed_tools_override, max_rounds

        return "next", None, tools, effective_allowed, allowed_tools_override, max_rounds

    async def run(self) -> tuple[str, str]:
        """執行完整的多輪對話與工具呼叫迴圈，回傳 (thinking, reply)。"""
        opts = self.opts
        self.agent._last_loop_hit_round_limit = False
        self.agent._last_loop_tool_rounds = 0
        self.agent._last_loop_mutating_executed = False
        self.agent._last_loop_mutated_files = ()
        self.agent._last_loop_tool_items = []

        tools = self.agent._build_tools(
            allowed_tools_override=opts.allowed_tools_override,
            extra_tools=opts.extra_tools,
            engine_override=self.agent.get_engine_for_model(opts.model_override),
            excluded_tools=opts.excluded_tools,
        )
        engine = self.agent.get_engine_for_model(opts.model_override)
        self.agent._last_used_engine = engine
        budget = self.agent._resolve_budget(engine_override=engine)

        allowed_tools_override = opts.allowed_tools_override
        extra_tools = opts.extra_tools
        phase_instructions = opts.phase_instructions
        working_items = opts.working_items
        commit_to_history = opts.commit_to_history
        sync_initial_compaction = opts.sync_initial_compaction

        input_items: list[Any] = working_items if working_items is not None else list(self.agent.history)
        target_history = self.agent.history if commit_to_history else input_items
        effective_allowed = allowed_tools_override if allowed_tools_override is not None else self.agent.allowed_tools
        excluded_tools = opts.excluded_tools

        input_items = sanitize_surrogates(input_items)
        if working_items is not None:
            working_items[:] = input_items
            input_items = working_items
            target_history = working_items if not commit_to_history else self.agent.history

        effective_effort = (
            opts.reasoning_effort_override
            if opts.reasoning_effort_override is not None
            else self.agent.reasoning_effort
        )

        # CR-001：於單次 _run_loop 起始非同步預先計算 RepoMap 與 Skills 目錄並快取
        initial_query = opts.skill_query_override or extract_latest_user_query(input_items)
        cached_repo_map, cached_skills_prompt, cached_git_snapshot = await run_sync(
            self._compute_static_context,
            engine,
            initial_query,
        )

        pipeline = ContextPipeline(budget, engine)
        web_soft_limit, web_hard_limit = self._resolve_web_limits()
        web_guard = WebResearchGuard(web_soft_limit, web_hard_limit)
        divergence_guard = DivergenceGuard()
        try:
            max_truncated = max(0, int(config.get("system.max_truncated_turns", DEFAULT_MAX_TRUNCATED_TURNS)))
        except TypeError, ValueError:
            max_truncated = DEFAULT_MAX_TRUNCATED_TURNS

        max_rounds = opts.max_rounds_override if opts.max_rounds_override is not None else self.agent.max_tool_rounds
        round_idx = 0
        while round_idx < max_rounds:
            round_idx += 1
            if commit_to_history and round_idx > 1:
                self.agent._turn_committed_steps = True
            if self.agent.cancel_requested:
                return "", self.agent._stopped_reply("")

            self.agent._emit("round_start")
            user_query = extract_latest_user_query(input_items)
            instructions = sanitize_surrogates(
                self.agent._instructions(
                    user_query,
                    repo_map_str=cached_repo_map,
                    skills_prompt=cached_skills_prompt,
                    phase_instructions=phase_instructions,
                    allowed_tools_override=effective_allowed,
                    git_snapshot=cached_git_snapshot,
                )
            )
            tools = self._apply_round_limit_notice(round_idx, max_rounds, input_items, tools)

            prep_history = (
                self.agent.history
                if (round_idx == 1 and sync_initial_compaction and not commit_to_history)
                else target_history
            )
            prep = await pipeline.prepare(
                input_items,
                prep_history,
                instructions,
                tools,
                cancel_check=lambda: self.agent.cancel_requested,
                activity=self.agent.activity,
                keep_recent_outputs=max(DEFAULT_KEEP_RECENT_OUTPUTS, self.state.last_round_tool_count),
            )
            if working_items is not None and prep.input_items is not working_items:
                working_items[:] = prep.input_items
                input_items = working_items
            else:
                input_items = prep.input_items
            if prep.history_mutated:
                dedup = getattr(self.agent, "_read_dedup", None)
                if dedup is not None:
                    dedup.invalidate_all()
            if prep.overflow_error is not None:
                self.agent._turn_aborted_by_budget = True
                return "", prep.overflow_error

            self.agent.context_usage = budget.snapshot(
                input_items,
                instructions,
                tools,
                estimated_tokens=prep.estimated_tokens,
            )

            outcome = await self._consume_stream_round(
                engine=engine,
                budget=budget,
                input_items=input_items,
                instructions=instructions,
                tools=tools,
                effective_effort=effective_effort,
                allowed_tools_override=allowed_tools_override,
                extra_tools=extra_tools,
                excluded_tools=excluded_tools,
            )
            input_items = outcome.input_items
            if outcome.aborted_reply is not None:
                return outcome.aborted_reply
            if outcome.retry_round:
                round_idx -= 1
                continue

            if self.agent.cancel_requested:
                return outcome.thinking, self.agent._stopped_reply(outcome.text)

            if not outcome.fc_list:
                should_continue, final_text = self._handle_no_tool_reply(
                    text=outcome.text,
                    incomplete_reason=outcome.incomplete_reason,
                    round_idx=round_idx,
                    max_rounds=max_rounds,
                    max_truncated=max_truncated,
                    input_items=input_items,
                    commit_to_history=commit_to_history,
                    replan_on_failure=opts.replan_on_failure,
                )
                if should_continue:
                    continue
                return outcome.thinking, final_text

            effective_all_errors, early_return, tools_need_refresh = await self._execute_tool_round(
                fc_list=outcome.fc_list,
                thinking=outcome.thinking,
                text=outcome.text,
                input_items=input_items,
                commit_to_history=commit_to_history,
                effective_allowed=effective_allowed,
                excluded_tools=excluded_tools,
                web_guard=web_guard,
            )
            if early_return is not None:
                return early_return

            if tools_need_refresh:
                if opts.allowed_tools_refresh_fn is not None:
                    allowed_tools_override = opts.allowed_tools_refresh_fn(self.agent)
                    effective_allowed = allowed_tools_override
                tools = self.agent._build_tools(
                    allowed_tools_override=allowed_tools_override,
                    extra_tools=extra_tools,
                    engine_override=engine,
                    excluded_tools=excluded_tools,
                )

            action, guard_reply, tools, effective_allowed, allowed_tools_override, max_rounds = (
                self._evaluate_post_round_guards(
                    fc_list=outcome.fc_list,
                    thinking=outcome.thinking,
                    text=outcome.text,
                    effective_all_errors=effective_all_errors,
                    round_idx=round_idx,
                    max_rounds=max_rounds,
                    tools=tools,
                    effective_allowed=effective_allowed,
                    allowed_tools_override=allowed_tools_override,
                    input_items=input_items,
                    divergence_guard=divergence_guard,
                )
            )
            if action == "return" and guard_reply is not None:
                return guard_reply
            if action == "continue":
                continue

        if self.agent._is_subagent:
            return "", "（子代理已達工具呼叫上限，且未產出額外分析內容）"
        return "", "（已達工具呼叫上限）"
