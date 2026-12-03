"""Auto-Route 雙模型自動路由核心模組（Strategy + State Pattern）。

將高階規劃（Planner，唯讀）與具體實作（Executor，讀寫）分離至同供應商的
兩個模型／推理強度設定，並支援單一回合內無須使用者介入的內部 Re-plan 迴圈。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pocket_agent.core.scheduler import SCHEDULE_TOOL_NAMES
from pocket_agent.system.constants import (
    AUTO_ROUTE_HANDOFF_TOOL,
    AUTO_ROUTE_REPORT_TOOL,
    DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS,
    DEFAULT_AUTO_ROUTE_MAX_REPLANS,
    DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS,
    DEFAULT_REASONING_EFFORT,
    MCP_ACTIVATE_TOOL,
    VALID_REASONING_EFFORTS,
)

if TYPE_CHECKING:
    from pocket_agent.core.agent import Agent


@dataclass(frozen=True)
class RoleModelConfig:
    """單一角色（Planner 或 Executor）的模型與推理強度設定。"""

    model: str
    reasoning_effort: str = DEFAULT_REASONING_EFFORT

    def __post_init__(self) -> None:
        cleaned_model = str(self.model or "").strip()
        if not cleaned_model or any(ch.isspace() for ch in cleaned_model):
            raise ValueError(f"無效的模型名稱: {self.model!r}")
        cleaned_effort = str(self.reasoning_effort or DEFAULT_REASONING_EFFORT).strip().lower()
        if cleaned_effort not in VALID_REASONING_EFFORTS:
            raise ValueError(f"無效的推理強度 {self.reasoning_effort!r}，必須為 {VALID_REASONING_EFFORTS} 之一。")
        object.__setattr__(self, "model", cleaned_model)
        object.__setattr__(self, "reasoning_effort", cleaned_effort)

    def to_dict(self) -> dict[str, str]:
        return {
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
        }


@dataclass(frozen=True)
class AutoRouteConfig:
    """同供應商雙角色 Auto-Route 組態（強制單一供應商不變量）。"""

    provider: str
    planner: RoleModelConfig
    executor: RoleModelConfig
    max_replans: int = DEFAULT_AUTO_ROUTE_MAX_REPLANS

    def __post_init__(self) -> None:
        from pocket_agent.system.providers import SUPPORTED_PROVIDERS

        cleaned_provider = str(self.provider or "").strip().lower()
        if cleaned_provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"不支援的 Auto-Route 供應商: {self.provider!r}")
        if not isinstance(self.max_replans, int) or isinstance(self.max_replans, bool) or self.max_replans < 0:
            raise ValueError(f"max_replans 必須為非負整數: {self.max_replans!r}")
        object.__setattr__(self, "provider", cleaned_provider)

    def to_profile_dict(self) -> dict[str, dict[str, str]]:
        return {
            "planner": self.planner.to_dict(),
            "executor": self.executor.to_dict(),
        }

    @classmethod
    def from_profile_dict(
        cls,
        provider: str,
        data: Any,
        *,
        max_replans: int | None = None,
    ) -> "AutoRouteConfig | None":
        if not isinstance(data, dict):
            return None
        p_raw = data.get("planner")
        e_raw = data.get("executor")
        if not isinstance(p_raw, dict) or not isinstance(e_raw, dict):
            return None
        try:
            planner = RoleModelConfig(
                model=p_raw.get("model", ""),
                reasoning_effort=p_raw.get("reasoning_effort", DEFAULT_REASONING_EFFORT),
            )
            executor = RoleModelConfig(
                model=e_raw.get("model", ""),
                reasoning_effort=e_raw.get("reasoning_effort", DEFAULT_REASONING_EFFORT),
            )
            resolved_max = DEFAULT_AUTO_ROUTE_MAX_REPLANS if max_replans is None else int(max_replans)
            return cls(
                provider=provider,
                planner=planner,
                executor=executor,
                max_replans=resolved_max,
            )
        except TypeError, ValueError:
            return None


def load_auto_route_profile(provider: str) -> AutoRouteConfig | None:
    """從設定檔讀取指定供應商的 Auto-Route Profile；無效或未設定時回傳 None。"""
    from pocket_agent.system.config import config

    norm_provider = str(provider or "").strip().lower()
    if not norm_provider:
        return None
    raw_profile = config.get(f"auto_route.profiles.{norm_provider}")
    raw_max = config.get("auto_route.max_replans", DEFAULT_AUTO_ROUTE_MAX_REPLANS)
    try:
        max_replans = int(raw_max) if raw_max is not None else DEFAULT_AUTO_ROUTE_MAX_REPLANS
    except TypeError, ValueError:
        max_replans = DEFAULT_AUTO_ROUTE_MAX_REPLANS
    return AutoRouteConfig.from_profile_dict(norm_provider, raw_profile, max_replans=max_replans)


def save_auto_route_profile(cfg: AutoRouteConfig) -> None:
    """將 Auto-Route Profile 寫入設定檔（依 provider 隔離儲存）。"""
    from pocket_agent.system.config import config

    config.set(f"auto_route.profiles.{cfg.provider}", cfg.to_profile_dict())


def is_auto_route_enabled() -> bool:
    """查詢設定檔是否啟用 Auto-Route 模式。"""
    from pocket_agent.system.config import config

    return bool(config.get("auto_route.enabled", False))


def set_auto_route_enabled(enabled: bool) -> None:
    """更新設定檔中的 Auto-Route 啟用旗標。"""
    from pocket_agent.system.config import config

    config.set("auto_route.enabled", bool(enabled))


def resolve_auto_route_max_rounds(role: str) -> int:
    """依設定檔或環境變數解析 Auto-Route 角色單階段輪次上限（無效值或 < 2 時退回預設常數）。"""
    from pocket_agent.system.config import config

    is_planner = role == "planner"
    cfg_key = "auto_route.planner_max_rounds" if is_planner else "auto_route.executor_max_rounds"
    default_val = DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS if is_planner else DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS
    raw = config.get(cfg_key, default_val)
    if isinstance(raw, bool) or raw is None:
        return default_val
    try:
        parsed = int(raw)
    except TypeError, ValueError:
        return default_val
    return parsed if parsed >= 2 else default_val


HANDOFF_TO_EXECUTOR_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": AUTO_ROUTE_HANDOFF_TOOL,
    "description": (
        "Hand off a concrete, actionable implementation plan to the Executor model. "
        "Call this tool ONLY when file edits, commands, document generation, or other "
        "actionable execution steps are required. For pure Q&A or read-only explanations, "
        "answer the user directly without calling this tool."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "plan": {
                "type": "string",
                "description": (
                    "Detailed step-by-step execution blueprint scoped strictly to THIS turn: "
                    "target files, exact line ranges/symbols/fixtures, explicit out-of-scope files "
                    "not to re-read, exact logic changes, and manual verification commands to list."
                ),
            },
            "replan_criteria": {
                "type": "string",
                "description": (
                    "Explicit conditions under which Executor should call report_to_planner "
                    "instead of guessing (e.g., missing symbol, unexpected API, repeated failure)."
                ),
            },
            "summary": {
                "type": "string",
                "description": "Concise one-line summary of the plan for status display.",
            },
        },
        "required": ["plan"],
    },
}


REPORT_TO_PLANNER_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": AUTO_ROUTE_REPORT_TOOL,
    "description": (
        "Report an implementation blocker, plan mismatch, or repeated failure back to "
        "the Planner model for internal replanning without interrupting the user."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "issue": {
                "type": "string",
                "description": "Clear explanation of what went wrong or why the current plan cannot proceed.",
            },
            "completed_steps": {
                "type": "string",
                "description": "Summary of steps already completed before the blocker occurred.",
            },
            "evidence": {
                "type": "string",
                "description": "Relevant error messages, file observations, or tool outputs.",
            },
        },
        "required": ["issue"],
    },
}


def build_planner_instructions(replan_attempt: int = 0) -> str:
    """建置 Planner 階段的系統指示（內部協議，不經 UI 多語系替換）。"""
    base = (
        "[Auto-Route Role: PLANNER (Read-Only)]\n"
        "You are the Planner in a dual-model Planner -> Executor pipeline.\n"
        "- You are strictly in READ-ONLY mode: explore the codebase/context using read-only tools, "
        "clarify ambiguous requirements with `ask_question` if necessary, and design the implementation.\n"
        "- If the user's request is a pure question, explanation, or read-only analysis that requires "
        "NO file modifications, shell commands, or side-effect actions, answer the user directly and finish "
        "WITHOUT calling `handoff_to_executor`.\n"
        "- When edits or execution are needed, call `handoff_to_executor` with a concrete, accurate plan "
        "scoped strictly to THIS turn (target files, exact line ranges/symbols/fixtures, explicit out-of-scope "
        "modules/phases NOT to re-read, and manual verification commands to list—never instruct running tests "
        "via `run_command`). For small, clear tasks or when the user approves a plan already drafted in the "
        "conversation, hand off promptly based on the agreed plan instead of re-reading the codebase or "
        "re-loading skills unnecessarily."
    )
    if replan_attempt > 0:
        base += (
            f"\n- [REPLAN ATTEMPT #{replan_attempt}] Executor reported a blocker or plan mismatch. "
            "Review the `[Auto-Route Replan Report]` in the conversation, inspect files read-only if needed, "
            "and either call `handoff_to_executor` with a revised plan or explain clearly to the user why "
            "the task cannot proceed."
        )
    return base


def build_executor_instructions(
    plan: str,
    replan_criteria: str = "",
    *,
    can_replan: bool = True,
) -> str:
    """建置 Executor 階段的系統指示（內部協議，不經 UI 多語系替換）。"""
    lines = [
        "[Auto-Route Role: EXECUTOR]",
        "You are the Executor in a dual-model Planner -> Executor pipeline.",
        "- Carry out the Planner's blueprint accurately and completely, respecting all workspace safety "
        "and confirmation boundaries (list manual verification commands instead of running tests via `run_command`).",
        "- Focus strictly on execution: do NOT re-scan or re-read unrelated modules that Planner already "
        "investigated or that belong to later phases. Read only the exact target region(s) needed immediately "
        "before editing, then promptly invoke `replace_file_content` or `write_to_file`.",
        "- Do NOT call `use_skill` unless the Active Plan explicitly names a skill you still need to load; "
        "Planner has already applied workflow/review skills when designing the plan.",
        f"- Active Plan:\n{plan}",
    ]
    if replan_criteria:
        lines.append(f"- Re-plan Criteria:\n{replan_criteria}")
    if can_replan:
        lines.append(
            "- If critical context is missing, the plan's assumptions conflict with the target file, "
            "or a step fails repeatedly, DO NOT loop on broad read-only searches or guess blindly. "
            "Call `report_to_planner` immediately with `issue`, `completed_steps`, and `evidence` so the "
            "Planner can revise the plan internally."
        )
    else:
        lines.append(
            "- Maximum internal re-plan attempts have been reached. Do NOT call `report_to_planner`; "
            "complete what is safe and clearly report any remaining blockers and progress to the user."
        )
    return "\n".join(lines)


class TurnExecutionStrategy(ABC):
    """單輪對話執行策略介面（Strategy Pattern）。"""

    @abstractmethod
    async def run_turn(self, agent: "Agent") -> tuple[str, str]:
        """執行單一使用者提問輪次並回傳 (thinking, reply)。"""


class SingleModelStrategy(TurnExecutionStrategy):
    """預設單一模型執行策略。"""

    async def run_turn(self, agent: "Agent") -> tuple[str, str]:
        return await agent._run_loop()


class AutoRouteStrategy(TurnExecutionStrategy):
    """Planner（唯讀）→ 全自動交棒 → Executor（讀寫）→ 內部 Re-plan 雙階段策略。"""

    def __init__(self, route_config: AutoRouteConfig) -> None:
        self.config = route_config

    @staticmethod
    def _format_summary(used_executor: bool, replan_count: int) -> str:
        if not used_executor:
            return "P"
        if replan_count > 0:
            return f"P→E, {replan_count} replan"
        return "P→E"

    async def run_turn(self, agent: "Agent") -> tuple[str, str]:
        cfg = self.config
        working_items: list = list(agent.history)
        replan_count = 0
        used_executor = False
        all_thinking: list[str] = []

        try:
            while True:
                agent._phase_signal = None
                agent._active_phase = "planner"
                agent._emit(
                    "phase_change",
                    {
                        "phase": "planner",
                        "model": cfg.planner.model,
                        "effort": cfg.planner.reasoning_effort,
                        "replan_count": replan_count,
                        "max_replans": cfg.max_replans,
                    },
                )

                planner_tools = sorted(
                    agent._readonly_safe_tool_set()
                    | SCHEDULE_TOOL_NAMES
                    | {"ask_question", AUTO_ROUTE_HANDOFF_TOOL, MCP_ACTIVATE_TOOL}
                )
                planner_max_rounds = resolve_auto_route_max_rounds("planner")
                p_thinking, p_reply = await agent._run_loop(
                    model_override=cfg.planner.model,
                    reasoning_effort_override=cfg.planner.reasoning_effort,
                    allowed_tools_override=planner_tools,
                    extra_tools=[HANDOFF_TO_EXECUTOR_SCHEMA],
                    phase_instructions=build_planner_instructions(replan_count),
                    working_items=working_items,
                    commit_to_history=False,
                    max_rounds_override=planner_max_rounds,
                    sync_initial_compaction=(replan_count == 0),
                )
                if p_thinking:
                    all_thinking.append(p_thinking)

                if agent.cancel_requested:
                    agent.last_turn_route_summary = self._format_summary(used_executor, replan_count)
                    return "\n".join(all_thinking), p_reply

                signal = agent._phase_signal
                if not isinstance(signal, dict) or signal.get("type") != "handoff":
                    agent.last_turn_route_summary = (
                        f"P→E→P, {replan_count} replan"
                        if used_executor and replan_count > 0
                        else self._format_summary(used_executor, replan_count)
                    )
                    return "\n".join(all_thinking), p_reply

                plan = str(signal.get("plan") or "").strip()
                replan_criteria = str(signal.get("replan_criteria") or "").strip()
                summary = str(signal.get("summary") or "").strip()
                used_executor = True
                can_replan = replan_count < cfg.max_replans

                agent._phase_signal = None
                agent._active_phase = "executor"
                agent._emit(
                    "phase_change",
                    {
                        "phase": "executor",
                        "model": cfg.executor.model,
                        "effort": cfg.executor.reasoning_effort,
                        "summary": summary,
                        "replan_count": replan_count,
                        "max_replans": cfg.max_replans,
                    },
                )

                handoff_note = f"[Auto-Route Plan Handoff]\n{plan}"
                if replan_criteria:
                    handoff_note += f"\n\n[Re-plan Criteria]\n{replan_criteria}"
                working_items.append({"role": "user", "content": handoff_note})

                exec_extra_tools = [REPORT_TO_PLANNER_SCHEMA] if can_replan else []
                executor_max_rounds = resolve_auto_route_max_rounds("executor")
                e_thinking, e_reply = await agent._run_loop(
                    model_override=cfg.executor.model,
                    reasoning_effort_override=cfg.executor.reasoning_effort,
                    extra_tools=exec_extra_tools,
                    phase_instructions=build_executor_instructions(
                        plan,
                        replan_criteria,
                        can_replan=can_replan,
                    ),
                    working_items=working_items,
                    commit_to_history=False,
                    max_rounds_override=executor_max_rounds,
                    replan_on_failure=can_replan,
                )
                if e_thinking:
                    all_thinking.append(e_thinking)

                if agent.cancel_requested:
                    agent.last_turn_route_summary = self._format_summary(used_executor, replan_count)
                    return "\n".join(all_thinking), e_reply

                exec_signal = agent._phase_signal
                if (
                    isinstance(exec_signal, dict)
                    and exec_signal.get("type") == "replan"
                    and replan_count < cfg.max_replans
                ):
                    replan_count += 1
                    issue = str(exec_signal.get("issue") or "").strip()
                    completed = str(exec_signal.get("completed_steps") or "").strip()
                    evidence = str(exec_signal.get("evidence") or "").strip()
                    agent._active_phase = "replan"
                    agent._emit(
                        "phase_change",
                        {
                            "phase": "replan",
                            "model": cfg.planner.model,
                            "effort": cfg.planner.reasoning_effort,
                            "attempt": replan_count,
                            "max_replans": cfg.max_replans,
                            "reason": issue,
                        },
                    )
                    from pocket_agent.core.compaction import build_operation_ledger

                    ledger = build_operation_ledger(working_items, activity=agent.activity)
                    working_items = list(agent.history)
                    report_parts = [f"[Auto-Route Replan Report #{replan_count}]", f"Issue: {issue}"]
                    if completed:
                        report_parts.append(f"Completed Steps: {completed}")
                    if evidence:
                        report_parts.append(f"Evidence: {evidence}")
                    if ledger:
                        report_parts.append(f"Workspace Operations So Far:\n{ledger}")
                    working_items.append({"role": "user", "content": "\n".join(report_parts)})
                    continue

                agent.last_turn_route_summary = self._format_summary(used_executor, replan_count)
                return "\n".join(all_thinking), e_reply
        finally:
            agent._active_phase = None
            agent._phase_signal = None
