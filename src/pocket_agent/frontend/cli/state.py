"""Session state and attachment transaction boundaries for the CLI."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from pocket_agent.system.constants import DEFAULT_EDIT_POLICY
from pocket_agent.system.i18n import t


def _new_session_id() -> str:
    from pocket_agent.core.sessions import new_session_id

    return new_session_id()


@dataclass
class CliState:
    provider: str
    model: str
    pending_files: list[str] = field(default_factory=list)
    last_failed_input: str = ""
    session_id: str = field(default_factory=_new_session_id)
    session_tokens: int = 0  # 本 session 累計 token 用量
    context_used_tokens: int = 0  # 最近一輪的當前上下文水位（供 toolbar 顯示）
    session_approved_commands: set = field(default_factory=set)  # 本次對話中允許的指令清單
    session_approved_files: dict[str, int] = field(default_factory=dict)  # 本次對話中依污染世代允許的檔案路徑
    session_approved_mcp_tools: dict[str, frozenset[str]] = field(
        default_factory=dict
    )  # 本次對話中允許的 MCP 工具規則 → 核准時已知外部來源集合
    session_approved_shell_rules: set[str] = field(default_factory=set)  # 本次對話中允許的 shell(...) 規則
    session_approved_shell_epoch_rules: dict[str, int] = field(
        default_factory=dict
    )  # 受污染會話隔離沙盒內按 untrusted_epoch 核准的 shell(...) 規則
    acknowledged_shell_sandbox_epoch: int = 0  # 使用者於隔離沙盒 Shell 確認面板明確核准過之污染世代
    edit_policy: str = DEFAULT_EDIT_POLICY  # 檔案編輯確認策略：auto / ask / strict
    accept_edits: bool = DEFAULT_EDIT_POLICY == "auto"  # Accept-edits mode：當次會話自動核准工作區內一般檔案編輯
    sandbox_mode: str | None = None  # 顯式覆寫顯示用沙盒模式（None 時由 config 即時讀取）
    reasoning_effort: str = "auto"  # 推理強度：auto / high / medium / low / none
    quota_supported: bool = False
    quota_limit: float | None = None
    quota_remaining: float | None = None
    context_window: int = 128000
    staged_update_version: str | None = None
    pending_update_restart: bool = False
    logged_out: bool = False
    bg_jobs_running: int = 0
    bg_jobs_done: int = 0
    bg_job_summaries: list[dict[str, object]] = field(default_factory=list)
    active_schedules_count: int = 0
    next_schedule_time: str = ""
    auto_route_enabled: bool = False
    planner_model: str = ""
    planner_effort: str = "auto"
    executor_model: str = ""
    executor_effort: str = "auto"
    active_phase: str | None = None
    last_turn_route_summary: str = ""
    session_planner_tokens: int = 0
    session_executor_tokens: int = 0
    session_planner_calls: int = 0
    session_executor_calls: int = 0
    last_turn_planner_tokens: int = 0
    last_turn_executor_tokens: int = 0
    last_turn_thoughts: list[tuple[str, str]] = field(default_factory=list)  # 上一輪各階段思考原文 (phase_label, text)

    def reset_role_usage(self) -> None:
        """清空本會話與上一輪的分角色 Token 與呼叫次數統計。"""
        self.session_planner_tokens = 0
        self.session_executor_tokens = 0
        self.session_planner_calls = 0
        self.session_executor_calls = 0
        self.last_turn_planner_tokens = 0
        self.last_turn_executor_tokens = 0

    def record_turn_role_usage(self, role_usage: object) -> None:
        """從 Agent.last_turn_role_usage 安全同步單輪與會話累計分角色統計。"""
        if role_usage is None:
            self.last_turn_planner_tokens = 0
            self.last_turn_executor_tokens = 0
            return
        planner = getattr(role_usage, "planner", None)
        executor = getattr(role_usage, "executor", None)
        p_tok = getattr(planner, "total_tokens", 0)
        e_tok = getattr(executor, "total_tokens", 0)
        p_calls = getattr(planner, "calls", 0)
        e_calls = getattr(executor, "calls", 0)
        p_tok_ok = p_tok if isinstance(p_tok, int) and not isinstance(p_tok, bool) and p_tok > 0 else 0
        e_tok_ok = e_tok if isinstance(e_tok, int) and not isinstance(e_tok, bool) and e_tok > 0 else 0
        p_calls_ok = p_calls if isinstance(p_calls, int) and not isinstance(p_calls, bool) and p_calls > 0 else 0
        e_calls_ok = e_calls if isinstance(e_calls, int) and not isinstance(e_calls, bool) and e_calls > 0 else 0
        self.last_turn_planner_tokens = p_tok_ok
        self.last_turn_executor_tokens = e_tok_ok
        self.session_planner_tokens += p_tok_ok
        self.session_executor_tokens += e_tok_ok
        self.session_planner_calls += p_calls_ok
        self.session_executor_calls += e_calls_ok

    def add_files(self, paths: list[str]) -> list[str]:
        # Validate the whole batch before committing, including readability.
        normalized = []
        for value in paths:
            path = Path(value).expanduser().resolve(strict=True)
            if not path.is_file() and not path.is_dir():
                raise ValueError(t("cli.invalid_path", path=path))
            if path.is_file():
                with path.open("rb"):
                    pass
            normalized.append(str(path))
        known = {os.path.normcase(p) for p in self.pending_files}
        added = []
        for value in normalized:
            key = os.path.normcase(value)
            if key not in known:
                known.add(key)
                self.pending_files.append(value)
                added.append(value)
        return added

    def snapshot(self) -> list[str]:
        # Revalidate pending files: they may have disappeared since attachment.
        self.add_files(list(self.pending_files))
        return list(self.pending_files)

    def consume(self, snapshot: list[str]) -> None:
        sent = set(snapshot)
        self.pending_files[:] = [p for p in self.pending_files if p not in sent]
        self.last_failed_input = ""

    def remove(self, number: int) -> str:
        if not 1 <= number <= len(self.pending_files):
            raise ValueError(t("cli.attachment_index_out_of_range"))
        return self.pending_files.pop(number - 1)


def sync_session_context(state: CliState, agent: object | None, session_id: str) -> None:
    """同步前端狀態、Agent 實例與 paths 上下文之 Session ID。"""
    from pocket_agent.system.paths import set_active_session_id

    state.session_id = session_id
    if agent is not None:
        if callable(getattr(type(agent), "set_session_id", None)):
            agent.set_session_id(session_id)
        else:
            setattr(agent, "session_id", session_id)
    set_active_session_id(session_id)


def clear_session_approvals(state: object) -> None:
    """清空本次會話所有暫時性工具／指令／檔案核准快取。"""
    for attr in (
        "session_approved_mcp_tools",
        "session_approved_files",
        "session_approved_commands",
        "session_approved_shell_rules",
        "session_approved_shell_epoch_rules",
    ):
        container = getattr(state, attr, None)
        if isinstance(container, (dict, set)):
            container.clear()
    if hasattr(state, "acknowledged_shell_sandbox_epoch"):
        setattr(state, "acknowledged_shell_sandbox_epoch", 0)
