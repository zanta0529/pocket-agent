"""Auto-Route 雙模型自動路由核心模組（Strategy + State Pattern）。

將高階規劃（Planner，唯讀）與具體實作（Executor，讀寫）分離至同供應商的
兩個模型／推理強度設定，並支援單一回合內無須使用者介入的內部 Re-plan 迴圈。
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pocket_agent.core.scheduler import SCHEDULE_TOOL_NAMES
from pocket_agent.core.subagents import BACKGROUND_SUBAGENT_TOOL_NAMES
from pocket_agent.system.constants import (
    AUTO_ROUTE_HANDOFF_TOOL,
    AUTO_ROUTE_MIN_TRACKED_STEPS,
    AUTO_ROUTE_REPORT_TOOL,
    AUTO_ROUTE_SOFT_FAIL_REPLAN_THRESHOLD,
    AUTO_ROUTE_STEPS_TOOL,
    DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS,
    DEFAULT_AUTO_ROUTE_FINAL_REVIEW,
    DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_FILES,
    DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_ROUNDS,
    DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_STEPS,
    DEFAULT_AUTO_ROUTE_MAX_REPLANS,
    DEFAULT_AUTO_ROUTE_MAX_REVIEWS,
    DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS,
    DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL,
    DEFAULT_AUTO_ROUTE_REVIEW_MAX_ROUNDS,
    DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE,
    DEFAULT_REASONING_EFFORT,
    MCP_ACTIVATE_TOOL,
    TOOL_OVERWRITE_REQUIRED_PREFIX,
    TOOL_TARGET_NOT_FOUND_PREFIX,
    VALID_AUTO_ROUTE_FINAL_REVIEWS,
    VALID_AUTO_ROUTE_SUBAGENT_ROLES,
    VALID_REASONING_EFFORTS,
)
from pocket_agent.tools.fs_backup import is_current_workspace_scratch_target

if TYPE_CHECKING:
    from pocket_agent.core.agent import Agent


@dataclass(frozen=True)
class HandoffSignal:
    """Planner 交棒給 Executor 的強型別控制訊號。"""

    plan: str
    target_files: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    replan_criteria: str = ""
    summary: str = ""


@dataclass(frozen=True)
class ReplanSignal:
    """Executor 回報給 Planner 重新規劃的強型別控制訊號。"""

    issue: str
    completed_steps: str = ""
    evidence: str = ""


@dataclass(frozen=True)
class ReviewSignal:
    """Executor 觸發中段進度審查或結尾一致性審查的強型別控制訊號。"""

    trigger: str  # "scheduled" | "final"
    rounds_executed: int = 0
    completed_files: tuple[str, ...] = ()
    executor_reply: str = ""


PhaseSignal = HandoffSignal | ReplanSignal | ReviewSignal

PLANNER_READONLY_PHASES: frozenset[str] = frozenset({"planner", "review"})


def is_planner_readonly_phase(phase: str | None) -> bool:
    """判斷目前階段是否屬於 Planner 唯讀領域（含規劃與審查）。"""
    return phase in PLANNER_READONLY_PHASES


@dataclass
class RoleUsageStats:
    """單一 Auto-Route 角色的 Token 與呼叫次數統計值物件。"""

    total_tokens: int = 0
    input_tokens: int = 0
    calls: int = 0

    def record_call(self) -> None:
        self.calls += 1

    def record_tokens(self, total_tokens: int, input_tokens: int = 0) -> None:
        if isinstance(total_tokens, int) and not isinstance(total_tokens, bool) and total_tokens > 0:
            self.total_tokens += total_tokens
        if isinstance(input_tokens, int) and not isinstance(input_tokens, bool) and input_tokens > 0:
            self.input_tokens += input_tokens

    def merge_from(self, other: "RoleUsageStats") -> None:
        self.total_tokens += other.total_tokens
        self.input_tokens += other.input_tokens
        self.calls += other.calls


@dataclass
class AutoRouteUsageStats:
    """Auto-Route 雙角色（Planner 含審查/重規劃 vs. Executor）用量統計容器。"""

    planner: RoleUsageStats = field(default_factory=RoleUsageStats)
    executor: RoleUsageStats = field(default_factory=RoleUsageStats)

    @staticmethod
    def normalize_role(phase: str | None) -> str | None:
        if phase in PLANNER_READONLY_PHASES:
            return "planner"
        if phase == "executor":
            return "executor"
        return None

    def _bucket(self, phase: str | None) -> RoleUsageStats | None:
        role = self.normalize_role(phase)
        if role == "planner":
            return self.planner
        if role == "executor":
            return self.executor
        return None

    def record_call(self, phase: str | None) -> None:
        bucket = self._bucket(phase)
        if bucket is not None:
            bucket.record_call()

    def record_usage(self, phase: str | None, *, total_tokens: int, input_tokens: int = 0) -> None:
        bucket = self._bucket(phase)
        if bucket is not None:
            bucket.record_tokens(total_tokens, input_tokens=input_tokens)

    def merge_from(self, other: "AutoRouteUsageStats") -> None:
        self.planner.merge_from(other.planner)
        self.executor.merge_from(other.executor)

    @property
    def total_tokens(self) -> int:
        return self.planner.total_tokens + self.executor.total_tokens

    @property
    def total_calls(self) -> int:
        return self.planner.calls + self.executor.calls

    @property
    def has_data(self) -> bool:
        return self.total_tokens > 0 or self.total_calls > 0

    @property
    def executor_offload_pct(self) -> int:
        total = self.total_tokens
        if total <= 0:
            return 0
        return max(0, min(100, int(round(self.executor.total_tokens * 100 / total))))

    @property
    def planner_pct(self) -> int:
        if self.total_tokens <= 0:
            return 0
        return 100 - self.executor_offload_pct


@dataclass(frozen=True)
class FinalReviewContext:
    """結尾一致性審查策略的無狀態判定上下文。"""

    mutating_executed: bool
    rounds_executed: int
    step_count: int
    mutated_file_count: int


def _final_review_off(_ctx: FinalReviewContext) -> bool:
    return False


def _final_review_always(ctx: FinalReviewContext) -> bool:
    return ctx.mutating_executed


def _final_review_auto(ctx: FinalReviewContext) -> bool:
    if not ctx.mutating_executed:
        return False
    if ctx.rounds_executed >= DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_ROUNDS:
        return True
    return (
        ctx.step_count >= DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_STEPS
        and ctx.mutated_file_count >= DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_FILES
    )


_FINAL_REVIEW_POLICIES: dict[str, Callable[[FinalReviewContext], bool]] = {
    "off": _final_review_off,
    "always": _final_review_always,
    "auto": _final_review_auto,
}


def normalize_final_review_mode(raw: Any) -> str:
    """正規化結尾審查模式設定；無效值退回預設值。"""
    cleaned = str(raw or "").strip().lower()
    if cleaned in VALID_AUTO_ROUTE_FINAL_REVIEWS:
        return cleaned
    return DEFAULT_AUTO_ROUTE_FINAL_REVIEW


def normalize_subagent_role(raw: Any) -> str:
    """正規化 Auto-Route 期間子代理預設沿用角色設定；無效值退回預設值。"""
    cleaned = str(raw or "").strip().lower()
    if cleaned in VALID_AUTO_ROUTE_SUBAGENT_ROLES:
        return cleaned
    return DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE


def should_trigger_final_review(mode: str, ctx: FinalReviewContext) -> bool:
    """依表驅動策略判定 Executor 完成後是否應回交 Planner 進行一致性審查。"""
    policy = _FINAL_REVIEW_POLICIES.get(normalize_final_review_mode(mode), _final_review_auto)
    return policy(ctx)


VALID_PLAN_STEP_STATUSES: tuple[str, ...] = ("pending", "in_progress", "done", "skipped", "failed")


@dataclass
class PlanStepItem:
    """單一交棒步驟的狀態項目（1-based 索引）。"""

    index: int
    title: str
    status: str = "pending"


class PlanStepTracker:
    """Auto-Route Executor 單輪步驟進度狀態機（State Pattern，僅供即時視覺化）。"""

    def __init__(self, steps: Sequence[str]) -> None:
        self._items: list[PlanStepItem] = []
        for raw_title in steps:
            cleaned = " ".join(str(raw_title or "").split())
            if cleaned:
                self._items.append(PlanStepItem(index=len(self._items) + 1, title=cleaned))

    @property
    def total(self) -> int:
        return len(self._items)

    @property
    def completed(self) -> int:
        return sum(1 for item in self._items if item.status in ("done", "skipped"))

    def _parse_indices(self, raw_values: Any) -> tuple[list[int], list[str]]:
        if not isinstance(raw_values, (list, tuple)):
            return [], []
        valid: list[int] = []
        ignored: list[str] = []
        for raw in raw_values:
            if isinstance(raw, bool):
                ignored.append(str(raw))
                continue
            try:
                idx = int(raw)
            except TypeError, ValueError:
                ignored.append(str(raw))
                continue
            if 1 <= idx <= len(self._items):
                valid.append(idx)
            else:
                ignored.append(str(idx))
        return valid, ignored

    def apply_updates(
        self,
        *,
        done: Any = (),
        in_progress: Any = (),
        skipped: Any = (),
        failed: Any = (),
    ) -> tuple[bool, list[str]]:
        """依確定性優先序套用步驟狀態更新（done > failed > skipped > in_progress）。"""
        changed = False
        ignored: list[str] = []
        status_batches: tuple[tuple[str, Any], ...] = (
            ("in_progress", in_progress),
            ("skipped", skipped),
            ("failed", failed),
            ("done", done),
        )
        for target_status, raw_seq in status_batches:
            indices, bad = self._parse_indices(raw_seq)
            ignored.extend(bad)
            for idx in indices:
                item = self._items[idx - 1]
                if item.status != target_status:
                    item.status = target_status
                    changed = True
        return changed, ignored

    def snapshot(self) -> dict[str, Any]:
        return {
            "steps": [{"index": s.index, "title": s.title, "status": s.status} for s in self._items],
            "completed": self.completed,
            "total": self.total,
        }

    def format_status(self, *, changed: bool, ignored: Sequence[str] = ()) -> str:
        active = [f"#{s.index}" for s in self._items if s.status == "in_progress"]
        active_note = f"（進行中：{', '.join(active)}）" if active else ""
        base = (
            f"[PLAN_STEPS] 已更新進度：{self.completed}/{self.total} 完成{active_note}。"
            if changed
            else f"[PLAN_STEPS] 目前進度維持：{self.completed}/{self.total} 完成{active_note}。"
        )
        if ignored:
            return f"{base} 已忽略無效編號：{', '.join(ignored)}。"
        return base


@dataclass
class LoopRunOptions:
    """Agent._run_loop 的單階段執行參數物件（封裝階段策略與行為差異）。"""

    phase_name: str | None = None
    model_override: str | None = None
    reasoning_effort_override: str | None = None
    allowed_tools_override: list[str] | None = None
    allowed_tools_refresh_fn: Callable[[Agent], list[str]] | None = None
    extra_tools: list[dict[str, Any]] | None = None
    phase_instructions: str | None = None
    working_items: list | None = None
    commit_to_history: bool = True
    max_rounds_override: int | None = None
    replan_on_failure: bool = False
    sync_initial_compaction: bool = False
    penultimate_reminder: str | None = None
    redundant_read_hint: str | None = None
    skill_query_override: str | None = None
    expected_target_files: tuple[str, ...] = ()
    require_action_audit: bool = False
    soft_fail_replan_threshold: int = 0
    unauthorized_tool_hint: str | None = None
    blocked_tool_fallback_tool: str | None = None
    blocked_tool_fallback_prompt: str | None = None
    handoff_audit_trigger_fn: Callable[[str], bool] | None = None
    handoff_audit_nudge: str | None = None
    review_interval: int = 0
    excluded_tools: frozenset[str] = frozenset()


PLANNER_SUBAGENT_TOOL_NAMES: frozenset[str] = (
    frozenset({"run_subagent", "run_subagents_parallel"}) | BACKGROUND_SUBAGENT_TOOL_NAMES
)


def build_planner_allowed_tools(agent: "Agent") -> list[str]:
    """單一來源：建置 Planner 階段允許的唯讀安全工具、唯讀子代理與控制／排程工具清單。"""
    return sorted(
        (agent._readonly_safe_tool_set() - {"write_scratch_note"})
        | PLANNER_SUBAGENT_TOOL_NAMES
        | SCHEDULE_TOOL_NAMES
        | {"ask_question", AUTO_ROUTE_HANDOFF_TOOL, MCP_ACTIVATE_TOOL}
    )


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
    max_reviews: int = DEFAULT_AUTO_ROUTE_MAX_REVIEWS
    review_interval: int = DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL
    final_review: str = DEFAULT_AUTO_ROUTE_FINAL_REVIEW
    subagent_role: str = DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE

    def __post_init__(self) -> None:
        from pocket_agent.system.providers import SUPPORTED_PROVIDERS

        cleaned_provider = str(self.provider or "").strip().lower()
        if cleaned_provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"不支援的 Auto-Route 供應商: {self.provider!r}")
        for attr_name in ("max_replans", "max_reviews", "review_interval"):
            val = getattr(self, attr_name)
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                raise ValueError(f"{attr_name} 必須為非負整數: {val!r}")
        cleaned_final = str(self.final_review or DEFAULT_AUTO_ROUTE_FINAL_REVIEW).strip().lower()
        if cleaned_final not in VALID_AUTO_ROUTE_FINAL_REVIEWS:
            raise ValueError(
                f"無效的 final_review 設定 {self.final_review!r}，必須為 {VALID_AUTO_ROUTE_FINAL_REVIEWS} 之一。"
            )
        cleaned_subagent_role = str(self.subagent_role or DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE).strip().lower()
        if cleaned_subagent_role not in VALID_AUTO_ROUTE_SUBAGENT_ROLES:
            raise ValueError(
                f"無效的 subagent_role 設定 {self.subagent_role!r}，必須為 {VALID_AUTO_ROUTE_SUBAGENT_ROLES} 之一。"
            )
        object.__setattr__(self, "provider", cleaned_provider)
        object.__setattr__(self, "final_review", cleaned_final)
        object.__setattr__(self, "subagent_role", cleaned_subagent_role)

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
        max_reviews: int | None = None,
        review_interval: int | None = None,
        final_review: str | None = None,
        subagent_role: str | None = None,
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
            resolved_reviews = DEFAULT_AUTO_ROUTE_MAX_REVIEWS if max_reviews is None else int(max_reviews)
            resolved_interval = DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL if review_interval is None else int(review_interval)
            resolved_final = (
                DEFAULT_AUTO_ROUTE_FINAL_REVIEW if final_review is None else normalize_final_review_mode(final_review)
            )
            resolved_subagent_role = (
                DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE if subagent_role is None else normalize_subagent_role(subagent_role)
            )
            return cls(
                provider=provider,
                planner=planner,
                executor=executor,
                max_replans=resolved_max,
                max_reviews=resolved_reviews,
                review_interval=resolved_interval,
                final_review=resolved_final,
                subagent_role=resolved_subagent_role,
            )
        except TypeError, ValueError:
            return None


def _parse_non_negative_int(raw: Any, default: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        parsed = int(raw)
        return parsed if parsed >= 0 else default
    except TypeError, ValueError:
        return default


def resolve_auto_route_review_settings() -> tuple[int, int, str]:
    """從設定檔解析 `(max_reviews, review_interval, final_review)`。"""
    from pocket_agent.system.config import config

    max_reviews = _parse_non_negative_int(
        config.get("auto_route.max_reviews", DEFAULT_AUTO_ROUTE_MAX_REVIEWS),
        DEFAULT_AUTO_ROUTE_MAX_REVIEWS,
    )
    review_interval = _parse_non_negative_int(
        config.get("auto_route.review_interval", DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL),
        DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL,
    )
    final_review = normalize_final_review_mode(config.get("auto_route.final_review", DEFAULT_AUTO_ROUTE_FINAL_REVIEW))
    return max_reviews, review_interval, final_review


def load_auto_route_profile(provider: str) -> AutoRouteConfig | None:
    """從設定檔讀取指定供應商的 Auto-Route Profile；無效或未設定時回傳 None。"""
    from pocket_agent.system.config import config

    norm_provider = str(provider or "").strip().lower()
    if not norm_provider:
        return None
    raw_profile = config.get(f"auto_route.profiles.{norm_provider}")
    max_replans = _parse_non_negative_int(
        config.get("auto_route.max_replans", DEFAULT_AUTO_ROUTE_MAX_REPLANS),
        DEFAULT_AUTO_ROUTE_MAX_REPLANS,
    )
    max_reviews, review_interval, final_review = resolve_auto_route_review_settings()
    subagent_role = resolve_auto_route_subagent_role()
    return AutoRouteConfig.from_profile_dict(
        norm_provider,
        raw_profile,
        max_replans=max_replans,
        max_reviews=max_reviews,
        review_interval=review_interval,
        final_review=final_review,
        subagent_role=subagent_role,
    )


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


def resolve_auto_route_subagent_role() -> str:
    """從設定檔或環境變數解析 Auto-Route 期間子代理預設沿用的角色。"""
    from pocket_agent.system.config import config

    return normalize_subagent_role(config.get("auto_route.subagent_role", DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE))


def resolve_subagent_model_and_effort(
    *,
    sub_config: dict[str, Any],
    parent_reasoning_effort: str,
    auto_route_cfg: AutoRouteConfig | None = None,
    active_phase: str | None = None,
) -> tuple[str | None, str]:
    """解析子代理實際應使用的 `(model, reasoning_effort)`。

    優先序：
    1. `.md` 子代理定義檔中的明確 `model` / `reasoning_effort` 覆寫。
    2. Auto-Route 進行中（Planner 或 Executor 階段）且未覆寫時，依
       `auto_route_cfg.subagent_role`（預設 `"executor"`）沿用對應角色設定。
    3. 其餘情況：沿用父代理設定（`model=None` 由 `create_ephemeral_subagent` 繼承）。
    """
    explicit_model = str(sub_config.get("model") or "").strip() or None
    explicit_effort = str(sub_config.get("reasoning_effort") or "").strip().lower() or None

    role_cfg: RoleModelConfig | None = None
    if auto_route_cfg is not None and active_phase in ("planner", "executor"):
        role_cfg = (
            auto_route_cfg.planner
            if normalize_subagent_role(auto_route_cfg.subagent_role) == "planner"
            else auto_route_cfg.executor
        )

    resolved_model = explicit_model if explicit_model is not None else (role_cfg.model if role_cfg else None)
    resolved_effort = (
        explicit_effort
        if explicit_effort is not None
        else (role_cfg.reasoning_effort if role_cfg else parent_reasoning_effort)
    )
    return resolved_model, resolved_effort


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
        "Hand off a complete, self-contained implementation blueprint to the Executor model, which "
        "runs with lower reasoning capacity, holds all file-write/shell/action tools, and cannot ask "
        "you follow-up questions. Before calling this tool, finish all necessary read-only inspection "
        "and resolve architecture, interfaces, edge cases, and implementation decisions—only skip "
        "codebase inspection for greenfield scripts or already-approved plans while still providing "
        "full design details. Deliver `target_files`, non-empty ordered `steps`, and a concrete "
        "`plan`. Always call ALONE in a standalone round (never combine with read_file/search_files). "
        "Skip ONLY for pure Q&A/read-only explanations, read-only review/verification, or "
        "approval-gated planning turns that must stop for explicit user approval before editing."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "plan": {
                "type": "string",
                "description": (
                    "Detailed step-by-step execution blueprint scoped strictly to THIS turn: "
                    "target files, exact line ranges/symbols/fixtures, explicit out-of-scope files "
                    "not to re-read, exact logic changes, and manual verification commands to list. "
                    "For research or report-writing tasks, embed all verified facts, numbers, "
                    "tables, source titles, and exact URLs directly inside `plan` so Executor "
                    "does not need to re-fetch web pages or re-read project instruction files."
                ),
            },
            "target_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Explicit list of workspace target file paths to create or modify in this turn "
                    "(use [] for non-file tasks; exclude session scratch paths or `<session_id>` "
                    "templates, and on re-plans include ONLY remaining uncompleted files)."
                ),
            },
            "steps": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Required non-empty list of ordered, concrete implementation steps scoped strictly to this turn. "
                    "Never include steps instructing Executor to re-verify already-fetched URLs or re-read "
                    "project instructions."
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
        "required": ["plan", "target_files", "steps"],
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


UPDATE_PLAN_STEPS_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": AUTO_ROUTE_STEPS_TOOL,
    "description": (
        "Update live progress of the numbered steps from `[Auto-Route Plan Handoff]` using 1-based step "
        "indices. Call in the SAME round alongside your action/edit tool calls (e.g. mark step 1 done "
        "and step 2 in_progress while calling the tool for step 2) so progress updates add zero extra rounds."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "done": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "1-based step numbers completed.",
            },
            "in_progress": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "1-based step numbers currently being executed.",
            },
            "skipped": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "1-based step numbers intentionally skipped.",
            },
            "failed": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "1-based step numbers that failed.",
            },
        },
        "required": [],
    },
}


def build_planner_instructions(
    replan_attempt: int = 0,
    *,
    session_modified_files: Sequence[str] = (),
) -> str:
    """建置 Planner 階段的系統指示（內部協議，不經 UI 多語系替換）。"""
    lines = [
        "[Auto-Route Role: PLANNER (Read-Only)]",
        "You are the Planner in a dual-model Planner -> Executor pipeline.",
        "- Protocol Precedence: Even if earlier general instructions, `AGENTS.md`, or loaded skills "
        "describe direct file editing or implementation workflows, this Planner -> Executor protocol "
        "overrides direct editing (except safety boundaries). Convert all file creation, edits, "
        "command execution, or non-readonly/write MCP actions into a `handoff_to_executor` call instead "
        "of executing them yourself. "
        "HOWEVER, when the user or an active workflow explicitly requires proposing a plan and waiting "
        "for explicit human approval first, or restricts the turn to read-only review/verification, "
        "honor that stop gate: do NOT call `handoff_to_executor` early just to write draft plans/reports, "
        "do NOT complain about missing write tools, and deliver the plan/report in clearly demarcated "
        "conversation blocks before stopping.",
        "- Intentional Tool Withholding: File-writing, file-editing, shell-execution, and "
        "non-readonly/confirmation-gated MCP tools (such as Notion page/database writes or GitHub PR "
        "creation) are intentionally removed in the Planner phase by design—this is NOT a broken "
        "environment or a read-only MCP limitation. NEVER attempt to call unavailable write/edit/shell/"
        "MCP tools, NEVER complain to the user about missing write tools or claim an MCP server only "
        "supports read-only operations, and NEVER try to bypass this boundary via `activate_mcp_server` "
        "or `schedule_task`.",
        "- Planner Ownership & Self-Contained Handoff: Executor runs with lower reasoning capacity, "
        "is dedicated to faithful execution rather than architectural design, and cannot ask you "
        "follow-up questions mid-execution. Nothing you decided survives unless written into "
        "`handoff_to_executor` (or already in the conversation). Resolve all architecture, file "
        "paths, API/CLI interfaces, dependencies, edge cases, exact logic changes, and "
        "`replan_criteria` BEFORE handing off; if requirements are genuinely ambiguous with major "
        "design trade-offs, clarify with `ask_question` first instead of guessing or punting design.",
        "- You are strictly in READ-ONLY mode: explore the codebase/context using read-only tools, "
        "clarify ambiguous requirements with `ask_question` if necessary, and design the implementation.",
        "- Control-Tool Scope: Use `schedule_task`/`manage_schedule` ONLY for explicit timer or cron "
        "requests, and `activate_mcp_server` ONLY when read-only inspection genuinely needs a lazy MCP.",
        "- Read-Only Subagents: You MAY delegate parallel or focused read-only research, file discovery, "
        "or verification to read-only subagents (`run_subagent`, `run_subagents_parallel`, or background "
        "read-only subagent tools). Subagents launched in Planner are strictly read-only (`on_confirm=None`, "
        "`accept_edits=False`) and cannot write files. Once their results return, answer directly for pure "
        "Q&A, or synthesize their verified findings into `handoff_to_executor` when file output is needed "
        "(when subagents produce lengthy reports or sandbox scratch notes, Executor automatically receives "
        "the completed subagent list and readable scratch note paths via `read_file`, so synthesize the "
        "key structure, facts, and exact URLs in `plan` without stuffing raw dumps into JSON).",
        "- Pure Q&A, Approval Gates & Read-Only Review: Skip `handoff_to_executor` and answer directly "
        "in TWO cases only: (1) pure questions, explanations, or read-only analysis requiring NO file "
        "creation/modifications, shell commands, or side-effect actions; (2) turns where the user or "
        "active workflow explicitly requires presenting a plan for explicit user approval first, or "
        "explicitly scopes the turn to read-only review/verification.",
        "- Match Planning Depth to Task Size: For authorized implementation tasks that create or modify "
        "workspace files—even a small standalone utility script—you MUST hand off via "
        "`handoff_to_executor` rather than pasting code in prose or pausing unnecessarily for extra "
        "confirmation (unless the user explicitly asked for chat-only snippets or a plan-approval gate). "
        "Do not waste rounds scanning unrelated files for small, clear, or greenfield tasks (or when "
        "the user approves a plan already drafted), and hand off promptly once ready—without "
        "sacrificing blueprint completeness: deliver a concrete, self-contained `plan` with "
        "`target_files` and non-empty ordered `steps` so Executor never has to design on the fly.",
        "- Standalone Handoff Round: Finish all required read-only inspection FIRST, then call "
        "`handoff_to_executor` ALONE in a standalone round (NEVER call `handoff_to_executor` in the "
        "same round as `read_file` or `search_files`).",
        "- Blueprint Scope: When edits or execution are needed, call `handoff_to_executor` with "
        "`target_files`, ordered `steps`, and a concrete, accurate `plan` scoped strictly to THIS turn "
        "(target files, exact line ranges/symbols/fixtures, explicit out-of-scope modules/phases NOT "
        "to re-read, and manual verification commands to list). For research, writing, or documentation "
        "tasks, embed all verified facts, numbers, source titles, exact URLs, and relevant project/style "
        "constraints directly inside `plan`; NEVER put steps telling Executor to re-fetch web pages or "
        "re-read `docs/PROJECT_INSTRUCTIONS.md`.",
    ]
    if session_modified_files:
        joined = ", ".join(session_modified_files)
        lines.append(f"- Previously modified files in this session: {joined}")
    if replan_attempt > 0:
        lines.append(
            f"- [REPLAN ATTEMPT #{replan_attempt}] Executor reported a blocker or plan mismatch. "
            "Review the `[Auto-Route Replan Report]` in the conversation, inspect files read-only if needed: "
            "if all requested workspace deliverables are already verified complete, answer the user directly "
            "and finish WITHOUT calling `handoff_to_executor`; otherwise, either call `handoff_to_executor` "
            "with ONLY remaining uncompleted workspace files in `target_files` (never re-list already-completed "
            "files you instruct Executor not to rewrite) or explain clearly why the task cannot proceed."
        )
    return "\n".join(lines)


def build_review_instructions(
    trigger: str,
    *,
    review_attempt: int = 1,
    max_reviews: int = DEFAULT_AUTO_ROUTE_MAX_REVIEWS,
    can_handoff: bool = True,
) -> str:
    """建置 Planner Review 階段的系統指示（嚴格唯讀，不經 UI 多語系替換）。"""
    lines = [
        f"[Auto-Route Role: PLANNER REVIEW #{review_attempt}/{max_reviews} (Read-Only)]",
        "You are the Planner performing an independent read-only Plan Review of Executor's progress.",
        "- Intentional Tool Withholding: File-writing, editing, and shell tools are disabled by design. "
        "NEVER attempt unavailable write/shell tools or complain about missing write tools.",
    ]
    if trigger == "scheduled":
        lines.append(
            "- Mid-Task Progress Check: Compare the active blueprint and `target_files` against "
            "`Workspace Operations So Far` to prevent plan drift. Inspect files read-only ONLY if needed "
            "to verify key changes."
        )
        if can_handoff:
            lines.append(
                "- Next Action: If planned steps remain or course correction is needed, call "
                "`handoff_to_executor` ALONE in a standalone round with the updated remaining `steps`, "
                "`target_files`, and concrete `plan`. Only answer directly without handoff if the entire "
                "task is already complete and verified."
            )
    else:
        lines.append(
            "- Final Consistency Check: Executor has already presented its implementation reply to the user. "
            "Verify that all `target_files` and planned `steps` were addressed consistently without drift "
            "or unapproved omissions."
        )
        if can_handoff:
            lines.append(
                "- Next Action: If concrete gaps, missing target edits, out-of-scope extra files "
                "(check `WARNING — Out-of-Scope Mutated Files`), or regressions remain, call "
                "`handoff_to_executor` ALONE in a standalone round with targeted follow-up `steps` to fix "
                "or clean them up. Otherwise, finish WITHOUT calling `handoff_to_executor` and output ONLY a "
                "concise 2-4 line consistency verdict (do NOT repeat Executor's full file list or summary)."
            )
        else:
            lines.append(
                "- Final Review Budget Reached: Finish WITHOUT calling `handoff_to_executor` and output a "
                "concise 2-4 line consistency verdict noting any remaining gaps or manual checks."
            )
    return "\n".join(lines)


def _normalize_scope_path_keys(raw_path: str) -> set[str]:
    """產生相對與解析後的正規化路徑鍵，供計畫目標與實際異動檔案比對。"""
    cleaned = str(raw_path or "").strip().strip("'\"")
    if not cleaned:
        return set()
    keys = {cleaned.replace("\\", "/").casefold()}
    try:
        keys.add(str(Path(cleaned).expanduser().resolve(strict=False)).replace("\\", "/").casefold())
    except Exception:
        pass
    return keys


def find_out_of_scope_mutated_files(
    target_files: Sequence[str],
    mutated_files: Sequence[str],
) -> list[str]:
    """比對實際異動檔案與交棒 `target_files`，回傳超出計畫範圍的額外異動檔案清單。"""
    if not target_files or not mutated_files:
        return []
    target_keys: set[str] = set()
    for tf in target_files:
        target_keys.update(_normalize_scope_path_keys(tf))
    if not target_keys:
        return []

    out_of_scope: list[str] = []
    seen: set[str] = set()
    for mf in mutated_files:
        cleaned = str(mf or "").strip()
        if not cleaned or cleaned in seen:
            continue
        if is_current_workspace_scratch_target(Path(cleaned)):
            continue
        if not (_normalize_scope_path_keys(cleaned) & target_keys):
            seen.add(cleaned)
            out_of_scope.append(cleaned)
    return out_of_scope


def build_review_report_message(
    signal: HandoffSignal,
    review_signal: ReviewSignal,
    *,
    review_attempt: int,
    exec_ledger: str = "",
    step_snapshot: dict[str, Any] | None = None,
) -> str:
    """組裝交回 Planner 審查的潔淨進度報告訊息。"""
    label = "Mid-Task Progress Review" if review_signal.trigger == "scheduled" else "Final Consistency Review"
    parts = [f"[Auto-Route Plan Review #{review_attempt} ({label})]"]
    if signal.summary:
        parts.append(f"Plan Summary: {signal.summary}")
    if signal.target_files:
        parts.append("Target Files:\n" + "\n".join(f"- {path}" for path in signal.target_files))

    step_rows = step_snapshot.get("steps") if isinstance(step_snapshot, dict) else None
    if isinstance(step_rows, list) and step_rows:
        step_lines = [
            f"{row.get('index', idx)}. [{row.get('status', 'pending')}] {row.get('title', '')}"
            for idx, row in enumerate(step_rows, 1)
            if isinstance(row, dict)
        ]
        if step_lines:
            parts.append("Step Progress:\n" + "\n".join(step_lines))
    elif signal.steps:
        parts.append("Planned Steps:\n" + "\n".join(f"{idx}. {step}" for idx, step in enumerate(signal.steps, 1)))

    parts.append(f"Executor Rounds Executed: {review_signal.rounds_executed}")
    if review_signal.completed_files:
        parts.append("Mutated Files:\n" + "\n".join(f"- {path}" for path in review_signal.completed_files))
        out_of_scope = find_out_of_scope_mutated_files(signal.target_files, review_signal.completed_files)
        if out_of_scope:
            parts.append(
                "WARNING — Out-of-Scope Mutated Files (NOT in Target Files):\n"
                + "\n".join(f"- {path}" for path in out_of_scope)
            )
    if exec_ledger:
        parts.append(f"Workspace Operations So Far:\n{exec_ledger}")
    if review_signal.executor_reply:
        preview = review_signal.executor_reply.strip()
        if len(preview) > 1500:
            preview = preview[:1497] + "..."
        parts.append(f"Executor Output So Far:\n{preview}")
    return "\n\n".join(parts)


def build_executor_instructions(
    plan: str = "",
    replan_criteria: str = "",
    *,
    can_replan: bool = True,
    enable_step_tracking: bool = False,
) -> str:
    """建置 Executor 階段的系統指示（內部協議，不經 UI 多語系替換）。"""
    lines = [
        "[Auto-Route Role: EXECUTOR]",
        "You are the Executor in a dual-model Planner -> Executor pipeline.",
        "- Carry out the latest `[Auto-Route Plan Handoff]` accurately and completely, respecting all "
        "workspace safety and confirmation boundaries (list manual verification commands instead of "
        "running tests via `run_command`).",
        "- Execute every required change via tools (`replace_file_content`, `write_to_file`, etc.); "
        "never claim completion with prose or code snippets alone without applying the edits.",
        "- Focus strictly on execution: do NOT re-scan or re-read unrelated modules that Planner already "
        "investigated or that belong to later phases. Read only the exact target region(s) needed immediately "
        "before editing, then promptly invoke `replace_file_content` or `write_to_file`.",
        "- Do NOT duplicate Planner's completed research or subagent work: treat facts, source URLs, "
        "completed subagent summaries, and project guidelines in `[Auto-Route Plan Handoff]` and "
        "`Planner Read-Only Context So Far` (including already-read instruction files like "
        "`docs/PROJECT_INSTRUCTIONS.md` and already-fetched web URLs) as verified. "
        "Do NOT re-run `read_url_content` or `search_web` on URLs already fetched by Planner, "
        "NEVER re-run `run_subagent` or `run_subagents_parallel` to repeat Planner's research, "
        "do NOT re-read already-read instruction files, and do NOT invent "
        "alternative output filenames outside `Target Files`. If `Planner / Subagent Scratch Notes` are "
        "listed and you need full details to draft/write a deliverable, read them directly via `read_file`; "
        "only report gaps via `report_to_planner` if critical information is genuinely missing.",
        "- Do NOT call `use_skill` unless the Active Plan explicitly names a skill you still need to load; "
        "Planner has already applied workflow/review skills when designing the plan.",
        "- Before finishing, verify every planned step and target file is addressed without unapproved "
        "deviations, and concisely list the actually modified files and changes in your final reply.",
        "- Tool Grounding & Runtime Credentials: Always invoke exact tool names from your actual "
        "available tool schemas (if a blueprint mentions a mismatched/shortened tool name, map it to "
        "the real available tool instead of quoting nonexistent names). For MCP tools carrying "
        "`[Runtime Connection Prompt: ...]` (e.g., RDP/SSH/DB/GitHub tools), call the tool directly "
        "and NEVER ask the user in chat for hosts, usernames, passwords, tokens, or SSH keys—PocketAgent "
        "prompts securely at runtime when needed.",
    ]
    if enable_step_tracking:
        lines.append(
            f"- Live Step Progress: Call `{AUTO_ROUTE_STEPS_TOOL}` with 1-based step numbers "
            "(e.g., `done=[1], in_progress=[2]`) in the SAME round alongside your action/edit tool calls "
            "as you advance through Execution Steps; do NOT spend a standalone round just to update progress "
            "(except when marking the final step done if needed)."
        )
    if plan:
        lines.append(f"- Active Plan:\n{plan}")
    if replan_criteria:
        lines.append(f"- Re-plan Criteria:\n{replan_criteria}")
    if can_replan:
        lines.append(
            "- If the user denies a confirmation with custom instructions changing direction, follow those "
            "instructions; if that conflicts with the blueprint, or if critical context is missing, "
            "assumptions conflict with the target file, or a step fails repeatedly, DO NOT loop on broad "
            "read-only searches or guess blindly. Call `report_to_planner` ALONE in a standalone round with "
            "`issue`, `completed_steps`, and `evidence` so the Planner can revise the plan internally."
        )
    else:
        lines.append(
            "- Maximum internal re-plan attempts have been reached. Do NOT call `report_to_planner`; "
            "complete what is safe and clearly report any remaining blockers and progress to the user."
        )
    return "\n".join(lines)


def extract_completed_subagent_runs(turn_items: Sequence[Any], *, max_items: int = 8) -> list[str]:
    """從單輪 Planner 工作區項目萃取已成功完成的子代理呼叫摘要，避免 Executor 重跑研究。"""
    outputs_by_id: dict[str, str] = {}
    calls: list[dict[str, Any]] = []
    for item in turn_items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            calls.append(item)
        elif item_type == "function_call_output" and item.get("call_id"):
            outputs_by_id[str(item["call_id"])] = str(item.get("output") or "")

    entries: list[str] = []
    for fc in calls:
        name = str(fc.get("name") or "")
        if name not in ("run_subagent", "run_subagents_parallel"):
            continue
        cid = str(fc.get("call_id") or "")
        out = outputs_by_id.get(cid, "").strip()
        if not out or out.startswith(_EVIDENCE_PREFIXES):
            continue

        try:
            args = json.loads(str(fc.get("arguments") or "{}"))
        except Exception:
            args = {}
        if not isinstance(args, dict):
            args = {}

        if name == "run_subagent":
            sub_name = str(args.get("name") or "subagent").strip()
            preview = " ".join(str(args.get("task") or "").split())
            if len(preview) > 100:
                preview = preview[:97] + "..."
            entries.append(f"{sub_name}: {preview}" if preview else sub_name)
        else:
            raw_tasks = args.get("tasks")
            if isinstance(raw_tasks, list) and raw_tasks:
                task_parts: list[str] = []
                for t_item in raw_tasks:
                    if not isinstance(t_item, dict):
                        continue
                    t_name = str(t_item.get("name") or "subagent").strip()
                    t_preview = " ".join(str(t_item.get("task") or "").split())
                    if len(t_preview) > 60:
                        t_preview = t_preview[:57] + "..."
                    task_parts.append(f"{t_name} ({t_preview})" if t_preview else t_name)
                summary_line = f"parallel({len(raw_tasks)}): " + ", ".join(task_parts)
                if len(summary_line) > 220:
                    summary_line = summary_line[:217] + "..."
                entries.append(summary_line)
            else:
                entries.append("run_subagents_parallel")

    return entries[-max_items:]


def build_executor_handoff_message(
    signal: HandoffSignal,
    *,
    planner_ledger: str = "",
    completed_subagents: Sequence[str] = (),
    scratch_note_paths: Sequence[str] = (),
) -> str:
    """組裝交棒給 Executor 的單一潔淨 `[Auto-Route Plan Handoff]` 訊息。"""
    parts = ["[Auto-Route Plan Handoff]"]
    if signal.summary:
        parts.append(f"Summary: {signal.summary}")
    if signal.target_files:
        parts.append("Target Files:\n" + "\n".join(f"- {path}" for path in signal.target_files))
    if signal.steps:
        parts.append("Execution Steps:\n" + "\n".join(f"{idx}. {step}" for idx, step in enumerate(signal.steps, 1)))
    parts.append(f"Detailed Blueprint:\n{signal.plan}")
    if signal.replan_criteria:
        parts.append(f"[Re-plan Criteria]\n{signal.replan_criteria}")
    if completed_subagents:
        parts.append(
            "Completed Planner Subagents (Already Finished — DO NOT Re-run):\n"
            + "\n".join(f"- {s}" for s in completed_subagents)
        )
    if scratch_note_paths:
        parts.append(
            "Planner / Subagent Scratch Notes (Readable via read_file if full details are needed):\n"
            + "\n".join(f"- {p}" for p in scratch_note_paths)
        )
    if planner_ledger:
        parts.append(f"Planner Read-Only Context So Far:\n{planner_ledger}")
    return "\n\n".join(parts)


_EVIDENCE_PREFIXES: tuple[str, ...] = (
    "[ERROR]",
    "Error:",
    "[使用者拒絕",
    TOOL_TARGET_NOT_FOUND_PREFIX,
    TOOL_OVERWRITE_REQUIRED_PREFIX,
)


def extract_recent_failure_evidence(
    turn_items: list[dict[str, Any]],
    *,
    max_items: int = 4,
    max_chars: int = 1200,
) -> str:
    """從單輪工作區項目萃取最近實際失敗或軟失敗的工具呼叫證據，供 Re-plan 使用。"""
    outputs_by_id: dict[str, str] = {}
    calls: list[dict[str, Any]] = []
    for item in turn_items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            calls.append(item)
        elif item_type == "function_call_output" and item.get("call_id"):
            outputs_by_id[str(item["call_id"])] = str(item.get("output") or "")

    entries: list[str] = []
    for fc in calls:
        cid = str(fc.get("call_id") or "")
        out = outputs_by_id.get(cid, "").strip()
        if not out or not out.startswith(_EVIDENCE_PREFIXES):
            continue
        name = str(fc.get("name") or "unknown")
        raw_args = " ".join(str(fc.get("arguments") or "").split())
        if len(raw_args) > 120:
            raw_args = raw_args[:117] + "..."
        clean_out = " ".join(out.split())
        if len(clean_out) > 280:
            clean_out = clean_out[:277] + "..."
        entries.append(f"- {name}({raw_args}) -> {clean_out}")

    if not entries:
        return ""

    selected = entries[-max_items:]
    text = "\n".join(selected)
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


_PLANNER_MISSING_TOOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:我|本階段|目前環境|目前狀態|目前模式)[^。\n]{0,24}"
        r"(?:沒有|缺少|缺乏|不具備|無權限|無法使用|無法直接)[^。\n]{0,24}"
        r"(?:寫入|寫檔|建立檔案|新增檔案|修改檔案|編輯檔案|執行指令|"
        r"write_to_file|replace_file_content|append_to_file|run_command|寫入工具|編輯工具)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:處於|屬於|為|因為是|由於)[^。\n]{0,12}(?:唯讀|read-only)[^。\n]{0,24}"
        r"(?:無法|不能|不可)[^。\n]{0,20}(?:建立|新增|寫入|修改|編輯|執行|建立檔案|寫檔)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i|planner)\b[^.\n]{0,30}\b(?:do not have|don't have|lack|cannot|can't|unable to)\b"
        r"[^.\n]{0,30}(?:write_to_file|replace_file_content|run_command|write(?:ing)?\s+files?|"
        r"create\s+files?|edit(?:ing)?\s+files?|write\s+tools?|file[- ]writ)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bin\s+read-only\s+mode\b[^.\n]{0,35}\b(?:cannot|can't|unable to)\b"
        r"[^.\n]{0,25}\b(?:write|create|edit|modify|run|execute)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:目前|當前|現有)[^。\n]{0,20}(?:工具|MCP)[^。\n]{0,16}"
        r"(?:僅支援|只支援|僅提供|只提供|僅能)[^。\n]{0,12}(?:讀取|唯讀)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:不支援|無法執行|無法進行)[^。\n]{0,12}"
        r"(?:寫入操作|寫入功能|建立頁面|更新頁面|建立資料庫)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:available|current)\b[^.\n]{0,25}\b(?:mcp|tools?)\b[^.\n]{0,20}"
        r"\b(?:only\s+support|limited\s+to)\b[^.\n]{0,20}\bread[- ]?only\b",
        re.IGNORECASE,
    ),
)


def detect_planner_missing_tool_excuse(reply_text: str) -> bool:
    """偵測 Planner 是否在純文字回覆中宣稱缺少寫入／執行工具或因唯讀模式無法建立／修改檔案。"""
    cleaned = str(reply_text or "").strip()
    if not cleaned:
        return False
    return any(pattern.search(cleaned) is not None for pattern in _PLANNER_MISSING_TOOL_PATTERNS)


def _extract_last_user_text(items: list[Any]) -> str:
    """擷取對話項目中最後一則使用者純文字提問，避免包裝訊息干擾技能檢索。"""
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
    """Planner（唯讀）→ 全自動交棒 → Executor（讀寫）→ 內部 Re-plan / Plan Review 策略。"""

    def __init__(self, route_config: AutoRouteConfig) -> None:
        self.config = route_config

    @staticmethod
    def _format_summary(
        used_executor: bool,
        replan_count: int,
        *,
        review_count: int = 0,
        planner_limit: bool = False,
    ) -> str:
        if not used_executor:
            return "P (limit)" if planner_limit else "P"
        parts = ["P→E"]
        if replan_count > 0:
            parts.append(f"{replan_count} replan")
        if review_count > 0:
            parts.append(f"{review_count} review")
        return ", ".join(parts)

    def _build_readonly_planner_options(
        self,
        agent: "Agent",
        *,
        phase_name: str,
        phase_instructions: str,
        working_items: list,
        max_rounds_override: int,
        sync_initial_compaction: bool,
        penultimate_reminder: str | None,
        skill_query_override: str,
    ) -> LoopRunOptions:
        """單一來源：建置 Planner 與 Plan Review 共用的唯讀階段執行參數。"""
        cfg = self.config
        return LoopRunOptions(
            phase_name=phase_name,
            model_override=cfg.planner.model,
            reasoning_effort_override=cfg.planner.reasoning_effort,
            allowed_tools_override=build_planner_allowed_tools(agent),
            allowed_tools_refresh_fn=build_planner_allowed_tools,
            extra_tools=[HANDOFF_TO_EXECUTOR_SCHEMA],
            phase_instructions=phase_instructions,
            working_items=working_items,
            commit_to_history=False,
            max_rounds_override=max_rounds_override,
            sync_initial_compaction=sync_initial_compaction,
            penultimate_reminder=penultimate_reminder,
            skill_query_override=skill_query_override,
            unauthorized_tool_hint=(
                "目前處於唯讀 Planner 規劃階段（寫入與執行工具為刻意停用，"
                "並非環境故障）。請勿重試寫入工具或啟用其他工具；"
                "請先完成必要的唯讀查證與具體實作設計（勿把整體設計留給推理較弱的 "
                "Executor），再於後續單獨一輪呼叫 "
                f"`{AUTO_ROUTE_HANDOFF_TOOL}`"
                "（附帶 `target_files`、非空 `steps` 與完整 `plan`）交棒執行。"
                "若目前屬於明確要求先提案等待人工核准的規劃階段或唯讀審查，"
                "請直接於對話區塊呈現完整計畫或報告並結束，勿提前交棒。"
            ),
            blocked_tool_fallback_tool=AUTO_ROUTE_HANDOFF_TOOL,
            blocked_tool_fallback_prompt=(
                "[系統強制導引] 你在唯讀 Planner 階段連續嘗試呼叫未授權的寫入或執行工具，"
                f"系統已將可用工具收斂為僅保留 `{AUTO_ROUTE_HANDOFF_TOOL}`。"
                "若任務需要建立或修改檔案（含小工具腳本）或執行動作，"
                f"請於 `{AUTO_ROUTE_HANDOFF_TOOL}` 寫明 `target_files`、非空 `steps` "
                "與完整自包含 `plan` 後交棒（勿讓 Executor 自行決定設計方向）；"
                "若為純問答、唯讀審查，或須先呈現計畫等待使用者明確核准之規劃階段，"
                "請直接以文字回覆使用者。"
            ),
            handoff_audit_trigger_fn=detect_planner_missing_tool_excuse,
            handoff_audit_nudge=(
                "[系統交棒稽核] 目前為唯讀 Planner 階段，"
                "寫入、執行與非唯讀 MCP 工具為刻意停用（並非環境缺少工具或 MCP 不支援寫入）。"
                "若使用者需求包含建立或修改檔案（含小工具腳本）、執行指令或呼叫寫入型 MCP 工具，"
                "請先完成必要的唯讀查證與具體設計（切勿草率交棒讓推理較弱的 Executor 自行設計），"
                f"再單獨呼叫 `{AUTO_ROUTE_HANDOFF_TOOL}`"
                "（附帶 `target_files`、非空 `steps` 與完整 `plan`）交棒執行；"
                "僅在任務為純問答、唯讀審查，或使用者／已載入流程明確要求先提出計畫等待人工核准時，"
                "才直接以文字呈現內容並結束（切勿宣稱缺少寫入工具或僅支援讀取）。"
            ),
        )

    @staticmethod
    def _resolve_phase_tool_items(
        agent: "Agent",
        working_items: list,
        fallback_start_idx: int,
    ) -> list:
        captured = getattr(agent, "_last_loop_tool_items", None)
        if isinstance(captured, list) and captured:
            return list(captured)
        safe_start = min(max(0, fallback_start_idx), len(working_items))
        return list(working_items[safe_start:])

    @staticmethod
    def _build_replan_items(
        agent: "Agent",
        exec_working_items: list,
        base_history_len: int,
        exec_signal: ReplanSignal,
        replan_count: int,
        exec_phase_items: list | None = None,
    ) -> list:
        from pocket_agent.core.compaction import build_operation_ledger

        turn_exec_items = (
            list(exec_phase_items)
            if exec_phase_items is not None
            else exec_working_items[min(base_history_len, len(exec_working_items)) :]
        )
        ledger = build_operation_ledger(turn_exec_items, activity=None)
        auto_evidence = extract_recent_failure_evidence(turn_exec_items)
        combined_evidence = exec_signal.evidence
        if auto_evidence and auto_evidence not in combined_evidence:
            combined_evidence = f"{combined_evidence}\n{auto_evidence}".strip() if combined_evidence else auto_evidence

        planner_items = list(agent.history)
        report_parts = [f"[Auto-Route Replan Report #{replan_count}]", f"Issue: {exec_signal.issue}"]
        if exec_signal.completed_steps:
            report_parts.append(f"Completed Steps: {exec_signal.completed_steps}")
        if combined_evidence:
            report_parts.append(f"Evidence:\n{combined_evidence}")
        if ledger:
            report_parts.append(f"Workspace Operations So Far:\n{ledger}")
        planner_items.append({"role": "user", "content": "\n".join(report_parts)})
        return planner_items

    async def _run_review_phase(
        self,
        agent: "Agent",
        *,
        signal: HandoffSignal,
        review_signal: ReviewSignal,
        review_count: int,
        exec_working_items: list,
        base_history_len: int,
        tracker: PlanStepTracker | None,
        original_user_query: str,
        exec_phase_items: list | None = None,
    ) -> tuple[str, str, list]:
        from pocket_agent.core.compaction import build_operation_ledger

        cfg = self.config
        agent._phase_signal = None
        agent._plan_steps = None
        agent._active_phase = "review"
        agent._emit(
            "phase_change",
            {
                "phase": "review",
                "trigger": review_signal.trigger,
                "model": cfg.planner.model,
                "effort": cfg.planner.reasoning_effort,
                "review_count": review_count,
                "max_reviews": cfg.max_reviews,
            },
        )
        turn_exec_items = (
            list(exec_phase_items)
            if exec_phase_items is not None
            else exec_working_items[min(base_history_len, len(exec_working_items)) :]
        )
        exec_ledger = build_operation_ledger(turn_exec_items, activity=None)
        review_items: list = list(agent.history)
        review_items.append(
            {
                "role": "user",
                "content": build_review_report_message(
                    signal,
                    review_signal,
                    review_attempt=review_count,
                    exec_ledger=exec_ledger,
                    step_snapshot=tracker.snapshot() if tracker is not None else None,
                ),
            }
        )
        review_max_rounds = min(resolve_auto_route_max_rounds("planner"), DEFAULT_AUTO_ROUTE_REVIEW_MAX_ROUNDS)
        review_opts = self._build_readonly_planner_options(
            agent,
            phase_name="review",
            phase_instructions=build_review_instructions(
                review_signal.trigger,
                review_attempt=review_count,
                max_reviews=cfg.max_reviews,
                can_handoff=True,
            ),
            working_items=review_items,
            max_rounds_override=max(2, review_max_rounds),
            sync_initial_compaction=False,
            penultimate_reminder=None,
            skill_query_override=original_user_query,
        )
        r_thinking, r_reply = await agent._run_loop(options=review_opts)
        review_phase_items = self._resolve_phase_tool_items(agent, review_items, len(agent.history))
        return r_thinking, r_reply, review_phase_items

    @staticmethod
    def _combine_final_review_reply(exec_reply: str, review_reply: str) -> str:
        e_clean = exec_reply.strip()
        r_clean = review_reply.strip()
        if e_clean and r_clean:
            return f"{exec_reply}\n\n{review_reply}"
        return exec_reply or review_reply

    async def run_turn(self, agent: "Agent") -> tuple[str, str]:
        from pocket_agent.core.compaction import build_operation_ledger

        cfg = self.config
        base_history_len = len(agent.history)
        original_user_query = _extract_last_user_text(agent.history)
        planner_items: list = list(agent.history)
        replan_count = 0
        review_count = 0
        used_executor = False
        all_thinking: list[str] = []
        pending_handoff: HandoffSignal | None = None
        pending_readonly_items: list = []
        pending_fetched_before: dict[str, int] = {}
        pending_notes_before: set[str] = set()

        changes = agent.activity.get_file_changes(sync_disk=False)
        session_modified_files = list(
            dict.fromkeys(
                list(changes.get("added", [])) + list(changes.get("modified", [])) + list(changes.get("deleted", []))
            )
        )

        planner_penultimate_hint = (
            "[系統提醒] 本規劃階段僅剩最後 1 次工具呼叫機會。"
            "若所有目標檔案與關鍵符號皆已查證明確，請立即呼叫 `handoff_to_executor` 交棒；"
            "若關鍵檔案尚未查證完成，請直接向使用者說明已掌握資訊與待確認項目，切勿交出未完成或不確定的藍圖。"
        )

        try:
            while True:
                if pending_handoff is not None:
                    signal: PhaseSignal | None = pending_handoff
                    readonly_phase_items = pending_readonly_items
                    pre_planner_fetched = pending_fetched_before
                    pre_planner_notes = pending_notes_before
                    pending_handoff = None
                else:
                    pre_planner_fetched = agent.activity.get_fetched_url_counts()
                    pre_planner_notes = set(getattr(agent, "scratch_note_paths", ()) or ())
                    agent._phase_signal = None
                    agent._plan_steps = None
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

                    planner_opts = self._build_readonly_planner_options(
                        agent,
                        phase_name="planner",
                        phase_instructions=build_planner_instructions(
                            replan_count,
                            session_modified_files=session_modified_files,
                        ),
                        working_items=planner_items,
                        max_rounds_override=resolve_auto_route_max_rounds("planner"),
                        sync_initial_compaction=(replan_count == 0),
                        penultimate_reminder=planner_penultimate_hint,
                        skill_query_override=original_user_query,
                    )
                    p_thinking, p_reply = await agent._run_loop(options=planner_opts)
                    if p_thinking:
                        all_thinking.append(p_thinking)

                    if agent.cancel_requested:
                        agent.last_turn_route_summary = self._format_summary(
                            used_executor,
                            replan_count,
                            review_count=review_count,
                        )
                        return "\n".join(all_thinking), p_reply

                    signal = agent._phase_signal
                    if not isinstance(signal, HandoffSignal):
                        hit_limit = bool(getattr(agent, "_last_loop_hit_round_limit", False))
                        if used_executor and replan_count > 0:
                            suffix = " (limit)" if hit_limit else ""
                            summary = f"P→E→P{suffix}, {replan_count} replan"
                            if review_count > 0:
                                summary += f", {review_count} review"
                            agent.last_turn_route_summary = summary
                        else:
                            agent.last_turn_route_summary = self._format_summary(
                                used_executor,
                                replan_count,
                                review_count=review_count,
                                planner_limit=hit_limit,
                            )
                        return "\n".join(all_thinking), p_reply
                    readonly_phase_items = self._resolve_phase_tool_items(agent, planner_items, base_history_len)

                used_executor = True
                can_replan = replan_count < cfg.max_replans
                can_review = review_count < cfg.max_reviews
                tracker = PlanStepTracker(signal.steps) if signal.steps else None
                agent._plan_steps = tracker
                enable_step_tool = tracker is not None and tracker.total >= AUTO_ROUTE_MIN_TRACKED_STEPS

                agent._phase_signal = None
                agent._active_phase = "executor"
                agent._emit(
                    "phase_change",
                    {
                        "phase": "executor",
                        "model": cfg.executor.model,
                        "effort": cfg.executor.reasoning_effort,
                        "summary": signal.summary,
                        "steps": tracker.snapshot()["steps"] if tracker is not None else [],
                        "replan_count": replan_count,
                        "max_replans": cfg.max_replans,
                    },
                )

                # 潔淨交棒：僅攜帶已定案藍圖與本輪 Planner 唯讀紀錄，避免計畫重複 3 次與探索雜訊
                turn_fetched_urls = agent.activity.get_fetched_urls_since(pre_planner_fetched)
                planner_ledger = build_operation_ledger(
                    readonly_phase_items,
                    activity=None,
                    extra_fetched_urls=turn_fetched_urls,
                )
                completed_subagents = extract_completed_subagent_runs(readonly_phase_items)
                turn_scratch_notes = [
                    p for p in (getattr(agent, "scratch_note_paths", ()) or ()) if p not in pre_planner_notes
                ]
                exec_working_items: list = list(agent.history)
                exec_working_items.append(
                    {
                        "role": "user",
                        "content": build_executor_handoff_message(
                            signal,
                            planner_ledger=planner_ledger,
                            completed_subagents=completed_subagents,
                            scratch_note_paths=turn_scratch_notes,
                        ),
                    }
                )

                exec_penultimate_hint = (
                    "[系統提醒] 本執行階段僅剩最後 1 次工具呼叫機會。"
                    + (
                        "請立即執行最關鍵的檔案修改（或呼叫 `report_to_planner` 回報缺口），"
                        if can_replan
                        else "請立即執行最關鍵的檔案修改，完成安全範圍內的步驟並準備彙整阻塞點，"
                    )
                    + "切勿再進行額外的唯讀探索。"
                )
                exec_extra_tools: list[dict[str, Any]] = []
                if can_replan:
                    exec_extra_tools.append(REPORT_TO_PLANNER_SCHEMA)
                if enable_step_tool:
                    exec_extra_tools.append(UPDATE_PLAN_STEPS_SCHEMA)

                exec_unauthorized_hint = (
                    "目前處於 Executor 執行階段，子代理研究與派發已由 Planner 完成，禁止重複啟動子代理。"
                    "請直接依交棒藍圖與列出的沙盒筆記（read_file）完成實作與寫檔"
                    + ("；若確實缺少關鍵素材，請改呼叫 `report_to_planner`。" if can_replan else "。")
                )
                exec_opts = LoopRunOptions(
                    phase_name="executor",
                    model_override=cfg.executor.model,
                    reasoning_effort_override=cfg.executor.reasoning_effort,
                    extra_tools=exec_extra_tools,
                    phase_instructions=build_executor_instructions(
                        can_replan=can_replan,
                        enable_step_tracking=enable_step_tool,
                    ),
                    working_items=exec_working_items,
                    commit_to_history=False,
                    max_rounds_override=resolve_auto_route_max_rounds("executor"),
                    replan_on_failure=can_replan,
                    penultimate_reminder=exec_penultimate_hint,
                    redundant_read_hint="若缺少關鍵資訊請呼叫 report_to_planner。" if can_replan else None,
                    skill_query_override=original_user_query,
                    expected_target_files=signal.target_files,
                    require_action_audit=True,
                    soft_fail_replan_threshold=AUTO_ROUTE_SOFT_FAIL_REPLAN_THRESHOLD if can_replan else 0,
                    unauthorized_tool_hint=exec_unauthorized_hint,
                    review_interval=cfg.review_interval if can_review else 0,
                    excluded_tools=PLANNER_SUBAGENT_TOOL_NAMES,
                )
                e_thinking, e_reply = await agent._run_loop(options=exec_opts)
                exec_phase_items = self._resolve_phase_tool_items(agent, exec_working_items, base_history_len)
                if e_thinking:
                    all_thinking.append(e_thinking)

                if agent.cancel_requested:
                    agent.last_turn_route_summary = self._format_summary(
                        used_executor,
                        replan_count,
                        review_count=review_count,
                    )
                    return "\n".join(all_thinking), e_reply

                exec_signal = agent._phase_signal
                if isinstance(exec_signal, ReplanSignal) and replan_count < cfg.max_replans:
                    replan_count += 1
                    agent._active_phase = "replan"
                    agent._emit(
                        "phase_change",
                        {
                            "phase": "replan",
                            "model": cfg.planner.model,
                            "effort": cfg.planner.reasoning_effort,
                            "attempt": replan_count,
                            "max_replans": cfg.max_replans,
                            "reason": exec_signal.issue,
                        },
                    )
                    planner_items = self._build_replan_items(
                        agent,
                        exec_working_items,
                        base_history_len,
                        exec_signal,
                        replan_count,
                        exec_phase_items=exec_phase_items,
                    )
                    continue

                review_signal: ReviewSignal | None = None
                if can_review:
                    if isinstance(exec_signal, ReviewSignal):
                        review_signal = exec_signal
                    elif exec_signal is None:
                        mutated_files = tuple(getattr(agent, "_last_loop_mutated_files", ()) or ())
                        final_ctx = FinalReviewContext(
                            mutating_executed=bool(getattr(agent, "_last_loop_mutating_executed", False)),
                            rounds_executed=int(getattr(agent, "_last_loop_tool_rounds", 0)),
                            step_count=len(signal.steps),
                            mutated_file_count=len(mutated_files),
                        )
                        if should_trigger_final_review(cfg.final_review, final_ctx):
                            review_signal = ReviewSignal(
                                trigger="final",
                                rounds_executed=final_ctx.rounds_executed,
                                completed_files=mutated_files,
                                executor_reply=e_reply,
                            )

                if review_signal is not None:
                    review_count += 1
                    pre_review_fetched = agent.activity.get_fetched_url_counts()
                    pre_review_notes = set(getattr(agent, "scratch_note_paths", ()) or ())
                    r_thinking, r_reply, review_phase_items = await self._run_review_phase(
                        agent,
                        signal=signal,
                        review_signal=review_signal,
                        review_count=review_count,
                        exec_working_items=exec_working_items,
                        base_history_len=base_history_len,
                        tracker=tracker,
                        original_user_query=original_user_query,
                        exec_phase_items=exec_phase_items,
                    )
                    if r_thinking:
                        all_thinking.append(r_thinking)

                    if agent.cancel_requested:
                        agent.last_turn_route_summary = self._format_summary(
                            used_executor,
                            replan_count,
                            review_count=review_count,
                        )
                        return "\n".join(all_thinking), r_reply

                    review_next = agent._phase_signal
                    if isinstance(review_next, HandoffSignal):
                        pending_handoff = review_next
                        pending_readonly_items = review_phase_items
                        pending_fetched_before = pre_review_fetched
                        pending_notes_before = pre_review_notes
                        continue

                    final_reply = (
                        self._combine_final_review_reply(e_reply, r_reply)
                        if review_signal.trigger == "final"
                        else r_reply
                    )
                    agent.last_turn_route_summary = self._format_summary(
                        used_executor,
                        replan_count,
                        review_count=review_count,
                    )
                    return "\n".join(all_thinking), final_reply

                agent.last_turn_route_summary = self._format_summary(
                    used_executor,
                    replan_count,
                    review_count=review_count,
                )
                return "\n".join(all_thinking), e_reply
        finally:
            agent._active_phase = None
            agent._phase_signal = None
            agent._plan_steps = None
