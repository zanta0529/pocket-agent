"""Session state and attachment transaction boundaries for the CLI."""

import os
from dataclasses import dataclass, field
from pathlib import Path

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
    accept_edits: bool = False  # Accept-edits mode：當次會話自動核准檔案新增與編輯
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
