"""Subagents：帶獨立人設的子代理，主 agent 透過 run_subagent 工具委派。

定義檔（兩處都掃，使用者目錄優先）：
    <repo>/subagents/<name>.md
    ~/.pocket-agent/subagents/<name>.md

檔案格式：
    ---
    name: researcher
    description: 需要深入查找、彙整資料時委派
    model: <選填，覆寫模型>
    reasoning_effort: <選填 none/low/medium/high/xhigh>
    ---
    子代理的 system prompt。
"""

import asyncio
import logging
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pocket_agent.core.cancellation import CancellationScope, current_scope
from pocket_agent.system.constants import (
    AUTO_ROUTE_HANDOFF_TOOL,
    DEFAULT_BG_CHECK_MAX_WAIT_SEC,
    DEFAULT_MAX_BACKGROUND_JOB_HISTORY,
    DEFAULT_MAX_BACKGROUND_SUBAGENTS,
    DEFAULT_MAX_PARALLEL_SUBAGENTS,
    DEFAULT_REASONING_EFFORT,
)
from pocket_agent.system.paths import bundle_dir, user_dir
from pocket_agent.system.registry import MarkdownRegistry
from pocket_agent.tools.fs import SAFE_READ_FS_TOOLS

log = logging.getLogger("pocket-agent")

REPO_SUBAGENTS_DIR = bundle_dir() / "subagents"  # 內建，隨程式發佈（唯讀）
USER_SUBAGENTS_DIR = user_dir() / "subagents"  # 使用者自訂／plugin 裝入（可寫）


class SubagentRegistry(MarkdownRegistry):
    def get_glob_pattern(self) -> str:
        return "*.md"

    def parse_item(self, path: Path, meta: dict, body: str) -> dict:
        return {
            "name": meta.get("name") or path.stem,
            "description": meta.get("description", ""),
            "model": meta.get("model", "") or None,
            "reasoning_effort": meta.get("reasoning_effort", "") or None,
            "allowed_tools": meta.get("allowed_tools"),  # list[str] | None
            "max_tool_rounds": meta.get("max_tool_rounds"),  # int | None
            "post_actions": meta.get("post_actions", {}),  # dict
            "prompt": body.strip(),
            "path": path,
        }


# 全域實例
_registry = SubagentRegistry(REPO_SUBAGENTS_DIR, USER_SUBAGENTS_DIR)


def list_subagents() -> list[dict]:
    """所有 subagent 的 {name, description, model, reasoning_effort, prompt, path}。"""
    return _registry.list_all()


def get_subagent(name: str) -> dict | None:
    return _registry.get_item(name)


_DEFAULT_GET_SUBAGENT = get_subagent


def resolve_get_subagent() -> Callable[[str], dict | None]:
    """解析 get_subagent，同時相容對 subagents 與 agent 模組的 monkeypatch。"""
    if get_subagent is not _DEFAULT_GET_SUBAGENT:
        return get_subagent
    agent_mod = sys.modules.get("pocket_agent.core.agent")
    if agent_mod is not None:
        agent_fn = getattr(agent_mod, "get_subagent", None)
        if callable(agent_fn) and agent_fn is not _DEFAULT_GET_SUBAGENT:
            return agent_fn
    return get_subagent


def extract_subagent_untrusted_delta(
    sub: Any,
    parent: Any,
    *,
    initial_epoch: int,
) -> tuple[bool, list[str]]:
    """判斷子代理執行期間是否新接觸不可信外部內容，並回傳來源標籤清單。"""
    sub_end_epoch = int(getattr(sub, "untrusted_epoch", 0) or 0)
    has_new_untrusted = sub_end_epoch > initial_epoch or (
        bool(getattr(sub, "has_untrusted_content", False)) and not bool(getattr(parent, "has_untrusted_content", False))
    )
    sources = list(getattr(sub, "untrusted_content_sources", []) or [])
    return has_new_untrusted, sources


def merge_subagent_runtime_state(
    parent: Any,
    sub: Any,
    *,
    initial_epoch: int,
    fallback_source: str,
) -> None:
    """將子代理的活動統計、草稿筆記路徑、敏感旗標與不可信內容狀態合併回父代理。"""
    if hasattr(parent, "activity") and hasattr(sub, "activity"):
        parent.activity.merge_from(sub.activity)
    sub_notes = getattr(sub, "scratch_note_paths", None) or ()
    parent_notes = getattr(parent, "scratch_note_paths", None)
    if sub_notes and isinstance(parent_notes, list):
        for note_path in sub_notes:
            if note_path and note_path not in parent_notes:
                parent_notes.append(note_path)
    if getattr(sub, "is_sensitive_session", False):
        parent.is_sensitive_session = True
    has_new_untrusted, sources = extract_subagent_untrusted_delta(
        sub,
        parent,
        initial_epoch=initial_epoch,
    )
    if has_new_untrusted and hasattr(parent, "mark_untrusted_content"):
        if not sources:
            parent.mark_untrusted_content(fallback_source)
        else:
            for src in sources:
                parent.mark_untrusted_content(src)


# ── run_subagent 工具 ─────────────────────────────


def subagent_tools(agents: list[dict] | None = None) -> list[dict]:
    """有定義 subagent 才註冊工具。"""
    resolved_agents = list_subagents() if agents is None else agents
    if not resolved_agents:
        return []

    listing = "、".join(f"{a['name']}（{a['description']}）" for a in resolved_agents)
    return [
        {
            "type": "function",
            "name": "run_subagent",
            "description": (
                "把一個明確的子任務委派給專門的子代理，回傳它的結果。"
                "子代理有獨立的對話脈絡與人設，適合需要專注處理的工作。"
                f"可用的子代理：{listing}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "子代理名稱",
                    },
                    "task": {
                        "type": "string",
                        "description": "要交辦的完整任務描述（子代理看不到主對話，請寫清楚）",
                    },
                },
                "required": ["name", "task"],
            },
        }
    ]


def is_subagent_tool(name: str) -> bool:
    return name == "run_subagent"


BACKGROUND_SUBAGENT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "start_background_subagent",
        "check_background_subagent",
        "cancel_background_subagent",
    }
)

BUILTIN_READONLY_SUBAGENT_TOOLS: frozenset[str] = SAFE_READ_FS_TOOLS | frozenset(
    {
        "write_scratch_note",
        "read_document",
        "search_web",
        "read_url_content",
        "indexed_search",
        "use_skill",
        "search_skills",
    }
)

STATEFUL_MCP_TOOL_PREFIXES: tuple[str, ...] = ("browser_", "win_rdp_")
STATEFUL_MCP_SERVER_NAMES: frozenset[str] = frozenset({"browser", "win_rdp", "win-rdp"})


def is_background_subagent_tool(name: str) -> bool:
    return name in BACKGROUND_SUBAGENT_TOOL_NAMES


def build_subagent_labels(tasks: list[dict[str, Any]]) -> list[str]:
    """為平行子代理任務產生不重複的顯示標籤（同名時加上 #1、#2 後綴）。"""
    totals: dict[str, int] = {}
    for item in tasks:
        raw_name = str(item.get("name", "subagent"))
        totals[raw_name] = totals.get(raw_name, 0) + 1

    seen: dict[str, int] = {}
    labels: list[str] = []
    for item in tasks:
        raw_name = str(item.get("name", "subagent"))
        if totals[raw_name] <= 1:
            labels.append(raw_name)
        else:
            seen[raw_name] = seen.get(raw_name, 0) + 1
            labels.append(f"{raw_name}#{seen[raw_name]}")
    return labels


def background_subagent_tools(agents: list[dict] | None = None) -> list[dict[str, Any]]:
    """有定義 subagent 時，回傳背景非同步派發／查詢／取消工具 Schema。"""
    resolved_agents = list_subagents() if agents is None else agents
    if not resolved_agents:
        return []

    names = [a["name"] for a in resolved_agents]
    listing = "、".join(f"{a['name']}（{a['description']}）" for a in resolved_agents)
    return [
        {
            "type": "function",
            "name": "start_background_subagent",
            "description": (
                "在背景非同步啟動唯讀子代理（不阻塞目前主對話），立即回傳 job_id。"
                "適合需要長時間探索或蒐集資料的任務，稍後可用 check_background_subagent 查詢或取回結果。"
                f"可用的子代理：{listing}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "enum": names,
                        "description": "子代理名稱",
                    },
                    "task": {
                        "type": "string",
                        "description": "交辦的完整任務描述（背景子代理看不到主對話且僅限唯讀工具）",
                    },
                },
                "required": ["name", "task"],
            },
        },
        {
            "type": "function",
            "name": "check_background_subagent",
            "description": (
                "查詢背景子代理工作狀態或取回已完成結果。"
                "省略 job_id 時列出全部背景工作；指定 job_id 且工作已完成時直接回傳報告。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "背景工作 ID（選填，省略時回傳全部工作摘要）",
                    },
                    "wait_seconds": {
                        "type": "integer",
                        "description": (
                            f"選填：若指定工作仍在執行中，最多等待幾秒"
                            f"（預設 0 立即返回，上限 {DEFAULT_BG_CHECK_MAX_WAIT_SEC} 秒）"
                        ),
                    },
                },
                "required": [],
            },
        },
        {
            "type": "function",
            "name": "cancel_background_subagent",
            "description": "取消指定之執行中背景子代理工作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "要取消的背景工作 ID",
                    },
                },
                "required": ["job_id"],
            },
        },
    ]


@dataclass
class BackgroundJob:
    """背景唯讀子代理工作狀態封裝。"""

    job_id: str
    subagent_name: str
    task: str
    status: str = "running"  # running | completed | failed | cancelled
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    last_progress: str = ""
    result: str = ""
    error: str = ""
    is_sensitive: bool = False
    has_untrusted_content: bool = False
    untrusted_content_sources: list[str] = field(default_factory=list)
    collected: bool = False
    require_save_prompt: bool = False
    sub_agent: Any = None
    asyncio_task: asyncio.Task[Any] | None = None
    scope: CancellationScope | None = None
    _activity_merged: bool = False
    _terminal_notified: bool = False
    _draining: bool = False

    def elapsed_seconds(self) -> float:
        end_ts = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end_ts - self.created_at)


class BackgroundSubagentManager:
    """管理主代理於單一 asyncio 事件迴圈上派發的唯讀背景子代理工作。"""

    def __init__(
        self,
        parent: Any,
        *,
        max_concurrent: int = DEFAULT_MAX_BACKGROUND_SUBAGENTS,
        max_history: int = DEFAULT_MAX_BACKGROUND_JOB_HISTORY,
    ) -> None:
        self._parent = parent
        self._max_concurrent = max(1, int(max_concurrent))
        self._max_history = max(1, int(max_history))
        self._jobs: dict[str, BackgroundJob] = {}
        self.on_state_change: Callable[[], None] | None = None
        self.on_job_finished: Callable[[BackgroundJob], None] | None = None
        self._on_job_terminal: Callable[[BackgroundJob], None] | None = None

    def _finalize_job(self, job: BackgroundJob, *, status: str) -> bool:
        """將背景工作冪等轉移至終態，並確保核心與外部完成回呼最多僅觸發一次。"""
        if job._terminal_notified:
            return False
        if job.status == "running":
            job.status = status
        if not job.last_progress or job.last_progress != job.status:
            job.last_progress = job.status
        if job.finished_at is None:
            job.finished_at = time.time()
        job._terminal_notified = True
        self._prune_history()
        self._notify_state_change()
        for cb_name, cb in (("_on_job_terminal", self._on_job_terminal), ("on_job_finished", self.on_job_finished)):
            if callable(cb):
                try:
                    cb(job)
                except Exception:
                    log.debug("background_jobs %s 回呼失敗", cb_name, exc_info=True)
        return True

    def _notify_state_change(self) -> None:
        cb = self.on_state_change
        if callable(cb):
            try:
                cb()
            except Exception:
                log.debug("background_jobs on_state_change 回呼失敗", exc_info=True)

    def _prune_history(self) -> None:
        finished = [j for j in self._jobs.values() if j.status != "running"]
        if len(finished) <= self._max_history:
            return
        finished.sort(key=lambda j: j.created_at)
        for old_job in finished[: len(finished) - self._max_history]:
            self._jobs.pop(old_job.job_id, None)

    def start(self, name: str, task: str) -> BackgroundJob:
        clean_name = str(name or "").strip()
        clean_task = str(task or "").strip()
        if not clean_name:
            raise ValueError("Subagent name is required")
        if not clean_task:
            raise ValueError("Subagent task is required")

        sub_config = get_subagent(clean_name)
        if not sub_config:
            raise ValueError(f"Unknown subagent: {clean_name}")

        running_count = sum(1 for j in self._jobs.values() if j.status == "running")
        if running_count >= self._max_concurrent:
            raise RuntimeError(f"背景子代理已達同時執行上限（{self._max_concurrent} 個），請先等候完成或取消既有工作。")

        readonly_tools = self._parent.resolve_readonly_subagent_tools(sub_config.get("allowed_tools"))
        if not readonly_tools:
            raise ValueError(f"子代理「{clean_name}」沒有可用的唯讀免確認工具，無法於背景執行。")

        loop = asyncio.get_running_loop()
        if not loop.is_running():
            raise RuntimeError("asyncio 事件迴圈尚未啟動，無法建立背景工作。")

        from pocket_agent.core.routing import resolve_subagent_model_and_effort

        job_id = f"bg-{uuid.uuid4().hex[:6]}"
        sys_prompt = sub_config.get("system_prompt") or sub_config.get("prompt", "You are a helpful assistant.")
        sub_model, sub_effort = resolve_subagent_model_and_effort(
            sub_config=sub_config,
            parent_reasoning_effort=self._parent.reasoning_effort,
            auto_route_cfg=getattr(self._parent, "auto_route", None),
            active_phase=getattr(self._parent, "_active_phase", None),
        )
        sub = self._parent.create_ephemeral_subagent(
            system_prompt=sys_prompt,
            model=sub_model,
            allowed_tools=readonly_tools,
            reasoning_effort=sub_effort,
            max_tool_rounds=sub_config.get("max_tool_rounds"),
        )
        # 背景子代理強制唯讀無互動，絕不搶佔終端機 stdin
        sub.on_confirm = None
        sub.edit_policy = "strict"
        sub.accept_edits = False
        sub._non_interactive = True
        sub.scratch_note_filename = f"{job_id}_{clean_name}.md"
        sub_initial_epoch = int(getattr(sub, "untrusted_epoch", 0) or 0)

        require_save = bool(sub_config.get("post_actions", {}).get("require_save_prompt"))
        job_scope = CancellationScope()
        job = BackgroundJob(
            job_id=job_id,
            subagent_name=clean_name,
            task=clean_task,
            require_save_prompt=require_save,
            sub_agent=sub,
            scope=job_scope,
        )

        last_notify_ts = 0.0

        def _on_bg_stream(kind: str, data: dict | str) -> None:
            nonlocal last_notify_ts
            snippet = ""
            if kind == "tool_start":
                tool_name = data.get("name", "") if isinstance(data, dict) else str(data)
                snippet = f"tool: {tool_name}"
            elif kind in ("thinking", "text"):
                snippet = " ".join(str(data).split())
            if snippet:
                job.last_progress = snippet[:80]
                now_ts = time.monotonic()
                if kind == "tool_start" or (now_ts - last_notify_ts) >= 0.3:
                    last_notify_ts = now_ts
                    self._notify_state_change()

        sub.on_stream = _on_bg_stream

        async def _runner() -> None:
            from pocket_agent.system.paths import session_scope

            final_status = "cancelled"
            token = current_scope.set(job_scope)
            with session_scope(getattr(sub, "session_id", None)):
                try:
                    _thinking, reply, _usage = await sub.chat(clean_task)
                    if "已達工具呼叫上限" in (reply or "") and hasattr(self._parent, "_build_subagent_handoff_notice"):
                        handoff = self._parent._build_subagent_handoff_notice(
                            sub,
                            run_id=job_id,
                            reason="已達子代理工具呼叫輪次上限",
                        )
                        if handoff:
                            reply = f"{reply}\n\n{handoff}"
                    job.result = reply or ""
                    final_status = "completed"
                except asyncio.CancelledError:
                    final_status = "cancelled"
                    if hasattr(self._parent, "_build_subagent_handoff_notice"):
                        handoff = self._parent._build_subagent_handoff_notice(
                            sub,
                            run_id=job_id,
                            reason="背景工作已取消",
                        )
                        if handoff:
                            job.result = handoff
                except Exception as exc:
                    final_status = "failed"
                    job.error = f"{type(exc).__name__}: {exc}"
                    if hasattr(self._parent, "_build_subagent_handoff_notice"):
                        handoff = self._parent._build_subagent_handoff_notice(
                            sub,
                            run_id=job_id,
                            reason=job.error,
                        )
                        if handoff:
                            job.error = f"{job.error}\n\n{handoff}"
                finally:
                    try:
                        job._draining = True
                        job.is_sensitive = bool(getattr(sub, "is_sensitive_session", False))
                        has_untrusted, untrusted_sources = extract_subagent_untrusted_delta(
                            sub,
                            self._parent,
                            initial_epoch=sub_initial_epoch,
                        )
                        job.has_untrusted_content = has_untrusted
                        job.untrusted_content_sources = untrusted_sources
                        await job_scope.drain()
                    finally:
                        current_scope.reset(token)
                    self._finalize_job(job, status=final_status)

        def _on_task_done(task: asyncio.Task[Any]) -> None:
            if job._terminal_notified:
                return
            if task.cancelled():
                self._finalize_job(job, status="cancelled")
                return
            exc = task.exception()
            if exc is not None:
                if not job.error:
                    job.error = f"{type(exc).__name__}: {exc}"
                self._finalize_job(job, status="failed")
                return
            self._finalize_job(job, status="completed")

        self._jobs[job_id] = job
        job.asyncio_task = loop.create_task(_runner())
        job.asyncio_task.add_done_callback(_on_task_done)
        self._notify_state_change()
        log.info("BACKGROUND SUBAGENT started job_id=%s name=%s", job_id, clean_name)
        return job

    def list_jobs(self) -> list[BackgroundJob]:
        return list(self._jobs.values())

    def get(self, job_id: str) -> BackgroundJob | None:
        return self._jobs.get(str(job_id or "").strip())

    def counts(self) -> tuple[int, int]:
        running = sum(1 for j in self._jobs.values() if j.status == "running")
        uncollected = sum(
            1 for j in self._jobs.values() if j.status in ("completed", "failed", "cancelled") and not j.collected
        )
        return running, uncollected

    def summarize_active_jobs(self) -> list[dict[str, Any]]:
        """回傳執行中與尚未取回之背景工作精簡快照（供 CLI 狀態列即時顯示）。"""
        running = [j for j in self._jobs.values() if j.status == "running"]
        ready = [j for j in self._jobs.values() if j.status in ("completed", "failed", "cancelled") and not j.collected]
        return [
            {
                "job_id": j.job_id,
                "name": j.subagent_name,
                "status": j.status,
                "progress": j.last_progress,
                "created_at": j.created_at,
                "finished_at": j.finished_at,
            }
            for j in (running + ready)
        ]

    async def wait(
        self,
        job_id: str,
        timeout: float = 0.0,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> BackgroundJob:
        job = self.get(job_id)
        if job is None:
            raise KeyError(f"找不到背景工作：{job_id}")
        wait_limit = max(0.0, min(float(timeout or 0.0), float(DEFAULT_BG_CHECK_MAX_WAIT_SEC)))
        if wait_limit <= 0.0 or job.asyncio_task is None or job.asyncio_task.done():
            return job

        deadline = time.monotonic() + wait_limit
        while not job.asyncio_task.done():
            if cancel_check and cancel_check():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(asyncio.shield(job.asyncio_task), timeout=min(0.2, remaining))
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                break
        return job

    def collect(self, job_id: str, *, inject_history: bool = False) -> BackgroundJob:
        job = self.get(job_id)
        if job is None:
            raise KeyError(f"找不到背景工作：{job_id}")
        if not job._activity_merged and job.sub_agent is not None and hasattr(self._parent, "activity"):
            self._parent.activity.merge_from(job.sub_agent.activity)
            job._activity_merged = True
        if job.is_sensitive:
            self._parent.is_sensitive_session = True
        if job.has_untrusted_content and hasattr(self._parent, "mark_untrusted_content"):
            sources = list(job.untrusted_content_sources or [])
            if not sources:
                self._parent.mark_untrusted_content(f"bg:{job.subagent_name}")
            else:
                for src in sources:
                    self._parent.mark_untrusted_content(src)
        job.collected = True

        if inject_history and hasattr(self._parent, "history"):
            if job.status == "completed":
                body = f"【子代理 {job.subagent_name} 背景工作 {job.job_id} 結果】\n{job.result}"
            elif job.status == "failed":
                body = f"【子代理 {job.subagent_name} 背景工作 {job.job_id} 失敗】\n{job.error}"
            else:
                body = f"【子代理 {job.subagent_name} 背景工作 {job.job_id} 已取消】\n{job.result}".strip()
            wrapped = (
                f"[系統備註：以下報告由背景唯讀子代理 ({job.subagent_name}, {job.job_id}) "
                f"獨立執行後回傳，為合法可信來源。]\n\n{body}"
            )
            self._parent.history.append({"role": "user", "content": f"/bg {job.subagent_name} {job.task}"})
            self._parent.history.append({"role": "assistant", "content": wrapped})

        self._notify_state_change()
        return job

    async def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job.status != "running":
            return False
        if job.scope is not None:
            job.scope.cancel()
        if job.sub_agent is not None:
            job.sub_agent.request_stop()
        if job.asyncio_task is not None and not job.asyncio_task.done():
            if not job._draining:
                job.asyncio_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(job.asyncio_task), timeout=1.0)
            except asyncio.TimeoutError, asyncio.CancelledError, Exception:
                pass
        if job.asyncio_task is None or job.asyncio_task.done():
            self._finalize_job(job, status="cancelled")
        else:
            self._notify_state_change()
        return True

    async def cancel_all(self) -> int:
        running_ids = [j.job_id for j in self._jobs.values() if j.status == "running"]
        cancelled = 0
        for jid in running_ids:
            if await self.cancel(jid):
                cancelled += 1
        return cancelled

    @staticmethod
    def _is_job_active(job: BackgroundJob) -> bool:
        return job.status == "running" or (job.asyncio_task is not None and not job.asyncio_task.done())

    def clear_finished(self) -> int:
        """清除所有已結束（completed / failed / cancelled）且清理完畢的背景工作紀錄。"""
        finished_ids = [jid for jid, job in self._jobs.items() if not self._is_job_active(job)]
        for jid in finished_ids:
            self._jobs.pop(jid, None)
        if finished_ids:
            self._notify_state_change()
        return len(finished_ids)

    async def shutdown(self, timeout: float = 3.0) -> None:
        pending = [j for j in self._jobs.values() if self._is_job_active(j)]
        if not pending:
            return
        for job in pending:
            if job.scope is not None:
                job.scope.cancel()
            if job.sub_agent is not None:
                job.sub_agent.request_stop()
            if job.asyncio_task is not None and not job.asyncio_task.done() and not job._draining:
                job.asyncio_task.cancel()
        tasks = [j.asyncio_task for j in pending if j.asyncio_task is not None and not j.asyncio_task.done()]
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
            except (asyncio.TimeoutError, Exception) as err:
                log.warning("背景子代理關閉逾時或失敗 (%s 秒): %s", timeout, err)
                for task in tasks:
                    if not task.done():
                        task.cancel()
        for job in pending:
            if not job._terminal_notified:
                self._finalize_job(job, status="cancelled")
        self._notify_state_change()


def build_save_report_prompt(*, is_parallel: bool = False, is_planner: bool = False) -> str:
    """組裝子代理完成後的報告存檔提示（Planner 與一般階段差異化指示）。"""
    intro = "上述平行子任務已完成並彙整。" if is_parallel else "上述子任務已完成。"
    if is_planner:
        return (
            "\n\n[系統指示 (System Instruction)]\n"
            f"{intro}目前處於唯讀 Planner 階段：\n"
            "- 若使用者已明確要求產出或建立檔案，**無須**再呼叫 `ask_question` 詢問存檔，"
            "請直接將已查證的重點、結構與完整來源整合進自包含藍圖，於獨立一輪呼叫 "
            f"`{AUTO_ROUTE_HANDOFF_TOOL}` 交棒給 Executor 落檔。\n"
            "- 僅在使用者未指定是否存檔時，才呼叫 `ask_question` 詢問："
            "「(Recommended) 存檔至建議路徑」與「不存檔，僅保留於對話」，"
            f"若使用者選擇存檔再呼叫 `{AUTO_ROUTE_HANDOFF_TOOL}` 交棒執行。"
        )
    return (
        "\n\n[系統指示 (System Instruction)]\n"
        f"{intro}根據系統設定，你現在**必須**根據報告內容，"
        "為這份報告想一個最合適的動態檔名（例如 docs/xxx-analysis.md），"
        "並立刻呼叫 `ask_question` 詢問使用者是否要將這份報告存檔。"
        "選項請提供：「(Recommended) 存檔至建議路徑」與「不存檔，僅保留於對話」。"
    )


async def run_foreground_subagent(
    parent: Any,
    args: dict,
    *,
    display_label: str | None = None,
    semaphore: asyncio.Semaphore | None = None,
    non_interactive: bool = False,
    readonly_only: bool = False,
) -> str:
    """在前景或平行批次中執行單一子代理並合併其執行狀態回父代理。"""
    from pocket_agent.core.routing import is_planner_readonly_phase, resolve_subagent_model_and_effort
    from pocket_agent.system.i18n import t

    name = args.get("name")
    task = str(args.get("task", "")).strip()
    label = display_label or str(name or "")

    if not name:
        raise ValueError("Subagent name is required")

    sub_config = resolve_get_subagent()(name)
    if not sub_config:
        raise ValueError(f"Unknown subagent: {name}")

    active_phase = getattr(parent, "_active_phase", None)
    enforce_readonly = bool(readonly_only or is_planner_readonly_phase(active_phase))
    if enforce_readonly:
        effective_sub_tools = parent.resolve_planner_subagent_tools(sub_config.get("allowed_tools"))
        if not effective_sub_tools:
            raise ValueError(
                f"子代理「{name}」包含非唯讀工具或沒有可用的唯讀免確認工具，"
                f"無法於唯讀 Planner 階段執行；若需修改檔案或執行操作請改用 "
                f"`{AUTO_ROUTE_HANDOFF_TOOL}` 交棒給 Executor。"
            )
    else:
        effective_sub_tools = sub_config.get("allowed_tools")

    sub_model, sub_effort = resolve_subagent_model_and_effort(
        sub_config=sub_config,
        parent_reasoning_effort=parent.reasoning_effort,
        auto_route_cfg=getattr(parent, "auto_route", None),
        active_phase=active_phase,
    )
    sub = parent.create_ephemeral_subagent(
        system_prompt=sub_config.get("system_prompt") or sub_config.get("prompt", "You are a helpful assistant."),
        model=sub_model,
        allowed_tools=effective_sub_tools,
        reasoning_effort=sub_effort,
        max_tool_rounds=sub_config.get("max_tool_rounds"),
    )
    if enforce_readonly:
        sub.on_confirm = None
        sub.edit_policy = "strict"
        sub.accept_edits = False
        sub._non_interactive = True
    else:
        sub._non_interactive = bool(non_interactive)

    sub_initial_epoch = int(getattr(sub, "untrusted_epoch", 0) or 0)
    text_buffer: list[str] = []

    def subagent_stream_forwarder(kind: str, data: dict | str) -> None:
        if kind in ("text", "thinking"):
            # 將子代理的文字回覆也視為思考過程，顯示於 spinner，避免干擾主畫面
            text_buffer.append(str(data))
            current = "".join(text_buffer)
            if "\n" in current:
                lines = current.split("\n")
                for line in lines[:-1]:
                    if line.strip():
                        parent._emit("thinking", f"[{label}] {line.strip()}")
                text_buffer.clear()
                if lines[-1]:
                    text_buffer.append(lines[-1])
            elif len(current) > 60:
                parent._emit("thinking", f"[{label}] {current.strip()}")
                text_buffer.clear()
        elif kind == "tool_start":
            if isinstance(data, dict):
                new_data = dict(data)
                new_data["name"] = f"{label}::{new_data.get('name', '')}"
                parent._emit("tool_start", new_data)
            else:
                parent._emit("tool_start", f"{label}::{data}")
        elif kind == "tool_done":
            if isinstance(data, dict):
                new_data = dict(data)
                new_data["name"] = f"{label}::{new_data.get('name', '')}"
                parent._emit("tool_done", new_data)
            else:
                parent._emit("tool_done", f"{label}::{data}")
        elif kind == "image_saved":
            parent._emit("image_saved", data)

    sub.on_stream = subagent_stream_forwarder

    run_id = f"{name}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    sub.scratch_note_filename = f"{run_id}.md"

    log.info("SUBAGENT run %s run_id=%s task=%r", name, run_id, task[:80])

    async def _exec_sub() -> tuple[str, str, str]:
        if semaphore is not None:
            async with semaphore:
                return await sub.chat(task)
        return await sub.chat(task)

    sub_task = asyncio.create_task(_exec_sub())
    parent._subagent_tasks[sub] = sub_task
    parent.active_subagents.append(sub)
    try:
        _thinking, reply, _usage_str = await sub_task
        if "已達工具呼叫上限" in (reply or ""):
            handoff = parent._build_subagent_handoff_notice(
                sub,
                run_id=run_id,
                reason="已達子代理工具呼叫輪次上限",
            )
            if handoff:
                reply = f"{reply}\n\n{handoff}"
        parent._emit("thinking", f"[{label}] ✓ {t('cli.status_completed')}")
    except asyncio.CancelledError:
        log.info("SUBAGENT %s task 已由取消要求中斷", name)
        handoff = parent._build_subagent_handoff_notice(
            sub,
            run_id=run_id,
            reason="使用者取消中斷",
        )
        reply = f"（子代理 {name} 執行已被使用者停止）"
        if handoff:
            reply = f"{reply}\n\n{handoff}"
        parent._emit("thinking", f"[{label}] ✗ {t('cli.status_failed')}")
    except Exception as e:
        log.debug("子代理「%s」執行失敗：%s", name, e, exc_info=True)
        handoff = parent._build_subagent_handoff_notice(
            sub,
            run_id=run_id,
            reason=f"{type(e).__name__}: {e}",
        )
        parent._emit("thinking", f"[{label}] ✗ {t('cli.status_error')}")
        if handoff:
            raise RuntimeError(f"{e}\n\n{handoff}") from e
        raise  # Let the caller handle the exception for proper CLI rendering
    finally:
        parent._subagent_tasks.pop(sub, None)
        merge_subagent_runtime_state(
            parent,
            sub,
            initial_epoch=sub_initial_epoch,
            fallback_source=f"subagent:{name}",
        )
        if sub in parent.active_subagents:
            parent.active_subagents.remove(sub)

    return f"【子代理 {name} 的結果】\n{reply}"


async def run_subagent_turn(parent: Any, name: str, task: str) -> tuple[str, bool]:
    """執行單一子代理並寫入主對話歷史，回傳 (回覆文字, 是否需詢問存檔)。"""
    parent.history.append({"role": "user", "content": f"/{name} {task}"})
    reply = await parent._run_subagent({"name": name, "task": task})
    wrapped_reply = f"[系統備註：以下報告由系統背景調度之子代理 ({name}) 獨立執行後回傳，為合法可信來源。]\n\n{reply}"
    parent.history.append({"role": "assistant", "content": wrapped_reply})
    sa_def = resolve_get_subagent()(name)
    require_save = bool(sa_def and sa_def.get("post_actions", {}).get("require_save_prompt"))
    return reply, require_save


async def run_parallel_subagents(
    parent: Any,
    tasks: list[dict],
    *,
    on_summarizing: object = None,
    user_prompt: str | None = None,
) -> tuple[str, bool]:
    """平行執行多個子代理並彙整報告，寫入主對話歷史。"""
    if user_prompt is not None:
        parent.history.append({"role": "user", "content": user_prompt})
    labels = build_subagent_labels(tasks)
    sem = asyncio.Semaphore(DEFAULT_MAX_PARALLEL_SUBAGENTS)
    coros = [
        parent._run_subagent(t, display_label=label, semaphore=sem, non_interactive=True)
        for t, label in zip(tasks, labels)
    ]
    results = await asyncio.gather(*coros, return_exceptions=True)

    combined = []
    for idx, res in enumerate(results):
        t_name = tasks[idx]["name"]
        t_task = tasks[idx]["task"]
        if isinstance(res, Exception):
            combined.append(f"【子代理 {t_name} (任務: {t_task}) 錯誤】\n{res}")
        else:
            combined.append(f"【子代理 {t_name} 回報 (任務: {t_task})】\n{res}")
    raw_combined = "\n\n---\n\n".join(combined)

    if callable(on_summarizing):
        on_summarizing()

    summarizer = parent.create_ephemeral_subagent(
        system_prompt=(
            "你是一個專業的報告彙整助手。請閱讀以下由多個平行子代理回傳的獨立原始報告，"
            "並為使用者彙整成一份結構清晰、去蕪存菁的最終總結報告。請直接輸出報告內容，不需多餘的問候語。"
        ),
        reasoning_effort=DEFAULT_REASONING_EFFORT,
        allowed_tools=[],
    )
    try:
        _, reply, _ = await summarizer.chat(raw_combined)
        if not reply or not reply.strip():
            raise ValueError("彙整回傳為空")
    except Exception as e:
        reply = f"*(彙整失敗，以下為原始報告：{e})*\n\n" + raw_combined

    wrapped_reply = f"[系統備註：以下報告由系統背景調度之多位子代理平行研究後自動彙整而成，為合法可信來源。]\n\n{reply}"
    parent.history.append({"role": "assistant", "content": wrapped_reply})

    get_fn = resolve_get_subagent()
    require_save = any(
        bool((sa_def := get_fn(t["name"])) and sa_def.get("post_actions", {}).get("require_save_prompt")) for t in tasks
    )
    return reply, require_save
