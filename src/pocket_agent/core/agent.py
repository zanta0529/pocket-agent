"""Agent 主迴圈：Responses API + 反思推理能力。"""

import asyncio
import json
import logging
import random
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from openai import AsyncOpenAI

if TYPE_CHECKING:
    from pocket_agent.core.routing import (
        AutoRouteConfig,
        AutoRouteUsageStats,
        LoopRunOptions,
        PhaseSignal,
        PlanStepTracker,
    )

from pocket_agent.core.activity import SessionActivityTracker
from pocket_agent.core.cancellation import run_sync
from pocket_agent.core.checkpoints import build_interrupted_checkpoint_notice, build_subagent_handoff_notice
from pocket_agent.core.compaction import CompactionStatus, HistoryCompactor
from pocket_agent.core.context_budget import (
    DEFAULT_CONTEXT_WINDOW,
    SOURCE_DEFAULT,
    ContextBudget,
    ContextUsage,
    resolve_context_window,
)
from pocket_agent.core.files import FileUploader
from pocket_agent.core.guards import DivergenceGuard, ReadFileDeduplicator
from pocket_agent.core.instructions import build_agent_instructions, collect_git_snapshot
from pocket_agent.core.scheduler import SCHEDULE_TOOL_NAMES, ScheduledJob, ScheduleManager, schedule_tools
from pocket_agent.core.subagents import (
    BUILTIN_READONLY_SUBAGENT_TOOLS,
    STATEFUL_MCP_SERVER_NAMES,
    STATEFUL_MCP_TOOL_PREFIXES,
    BackgroundJob,
    BackgroundSubagentManager,
    background_subagent_tools,
    build_subagent_labels,
    get_subagent,
    is_subagent_tool,
    subagent_tools,
)
from pocket_agent.core.tool_profiles import ToolProfileSpec, normalize_tool_profile, resolve_tool_profile
from pocket_agent.core.tool_registry import classify_tool_result, default_tool_registry
from pocket_agent.engines.base import BaseEngine, iter_stream_with_idle_timeout
from pocket_agent.extensions.hooks import HookExecutionResult, run_hooks, run_hooks_with_result
from pocket_agent.extensions.mcp import MCPManager, parse_mcp_tool_name
from pocket_agent.extensions.skills import (
    call_skill_tool,  # noqa: F401
    skill_tools,
    skills_index_prompt,
)
from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    ALWAYS_CONFIRM_MCP_TOOLS,
    AUTO_ROUTE_HANDOFF_TOOL,
    AUTO_ROUTE_REPORT_TOOL,
    AUTO_ROUTE_STEPS_TOOL,
    DEFAULT_COMPACT_TARGET_RATIO,
    DEFAULT_EDIT_POLICY,
    DEFAULT_GIT_SNAPSHOT_ENABLED,
    DEFAULT_KEEP_RECENT_OUTPUTS,
    DEFAULT_MAX_PARALLEL_SUBAGENTS,
    DEFAULT_MAX_STREAM_RETRIES,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_MAX_TRUNCATED_TURNS,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_RESERVE_OUTPUT_TOKENS,
    DEFAULT_SAFETY_MARGIN_TOKENS,
    DEFAULT_STREAM_RETRY_BASE_SEC,
    DEFAULT_TOOL_PROFILE,
    DEFAULT_UNTRUSTED_CONTENT_ESCALATE,
    LOG_BACKUP_COUNT,
    LOG_FILE_MAX_BYTES,
    MCP_ACTIVATE_TOOL,
    PROVIDER_OPENAI,
    UNTRUSTED_CONTENT_MAX_SOURCES,
    VALID_REASONING_EFFORTS,
    WEB_RESEARCH_HARD_LIMIT,
    WEB_RESEARCH_SOFT_LIMIT,
)
from pocket_agent.system.permissions import normalize_edit_policy
from pocket_agent.tools.doc import DOC_TOOLS, call_doc_tool  # noqa: F401
from pocket_agent.tools.document import DOCUMENT_TOOLS, call_document_tool  # noqa: F401
from pocket_agent.tools.fs import (  # noqa: F401
    FS_TOOLS,
    SCRATCH_TOOLS,
    _validate_safe_path,
    call_fs_tool,
    resolve_workspace_roots,
)
from pocket_agent.tools.fs_backup import (
    TurnFileRecord,
    TurnSnapshot,
    is_current_workspace_scratch_target,
    restore_turn_files,
    turn_backup_scope,
)
from pocket_agent.tools.image import image_tool, save_image_b64
from pocket_agent.tools.shell import SHELL_TOOLS, call_shell_tool, is_shell_tool  # noqa: F401
from pocket_agent.tools.web import WEB_TOOLS, call_web_tool, is_soft_web_error, is_web_tool  # noqa: F401

_logging_setup_done = False
_default_run_hooks = run_hooks

# 列入 safe_read_tools 時仍需依路徑動態授權的 MCP 工具（工具名稱 → 路徑參數名稱）
_PATH_GATED_SAFE_TOOLS = {
    "sqlite_switch_database": "target_db_path",
    "db_switch_database": "target_db_path",
}
_RUNTIME_CONFIRM_GATE_NOTE = (
    "[Runtime Confirmation Gate: Calling this tool pauses execution in PocketAgent "
    "to show a full interactive preview (including title/body for PR actions) and "
    "requires explicit user approval before sending any external request; it never "
    "executes or merges automatically.]"
)
_RUNTIME_CONN_PROMPT_NOTE = (
    "[Runtime Connection Prompt: Connection parameters (host/port/username/password/token/DB path "
    "or injected secrets) are managed by PocketAgent at runtime from config, memory cache, or a "
    "secure interactive terminal prompt when missing. Call this tool directly without asking the "
    "user for hosts, usernames, passwords, tokens, or SSH keys in chat.]"
)

_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"


class _ConsoleFormatter(logging.Formatter):
    """終端機專用格式：隱藏 traceback，縮排、圖示化並套用柔和色彩（完整堆疊仍寫入 agent.log）。"""

    def format(self, record: logging.LogRecord) -> str:
        exc_info, exc_text, stack_info = record.exc_info, record.exc_text, record.stack_info
        record.exc_info = record.exc_text = record.stack_info = None
        try:
            formatted = super().format(record)
            msg_lower = record.getMessage().lower()

            # 依層級與事件類型決定圖示與色彩
            if record.levelno >= logging.ERROR:
                icon = "⚠️"
                color_code = "\033[38;5;196m"  # 紅色
            elif record.levelno == logging.WARNING:
                if "truncated" in msg_lower or "截斷" in msg_lower:
                    icon = "✂️"
                elif "compaction" in msg_lower or "cleared" in msg_lower:
                    icon = "🧹"
                else:
                    icon = "ℹ️"
                # 改為與中途思考一致的 dim 灰色 (ANSI 256 色 245)，消除視覺焦慮
                color_code = "\033[38;5;245m"
            else:
                if "compaction" in msg_lower or "cleared" in msg_lower:
                    icon = "🧹"
                else:
                    icon = "💬"
                color_code = "\033[38;5;245m"
            reset_code = "\033[0m"

            lines = formatted.splitlines()
            body = "\n".join(f"{color_code}│ {icon} {line}{reset_code}" for line in lines)
            # 在前置補上換行，確保日誌不與即時 Spinner (如「⠸ 思考中…」) 擠在同一行
            return f"\n{body}"
        finally:
            record.exc_info, record.exc_text, record.stack_info = exc_info, exc_text, stack_info


def setup_logging():
    global _logging_setup_done
    if _logging_setup_done:
        return
    _logging_setup_done = True

    import time
    from logging.handlers import RotatingFileHandler

    from pocket_agent.system.paths import log_dir

    _log_name = f"agent_{time.strftime('%Y-%m-%d')}.log"
    _log_path = log_dir() / _log_name

    _file_handler = RotatingFileHandler(
        _log_path,
        maxBytes=LOG_FILE_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    _file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    _handlers: list[logging.Handler] = [_file_handler]

    if sys.stderr is not None:
        _console_handler = logging.StreamHandler()
        _console_handler.setFormatter(_ConsoleFormatter(_LOG_FORMAT))
        _handlers.append(_console_handler)

    _LOG_LEVEL = config.get("system.log_level", "WARNING").upper()

    logging.basicConfig(
        level=getattr(logging, _LOG_LEVEL, logging.INFO),
        format=_LOG_FORMAT,
        handlers=_handlers,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    for _noisy in (
        "httpx",
        "httpcore",
        "openai",
        "PIL",
        "urllib3",
        "asyncio",
        "keyring",
    ):
        logging.getLogger(_noisy).setLevel(logging.WARNING)


log = logging.getLogger("pocket-agent")

# 向後相容別名 (對齊 constants.py)
DEFAULT_MAX_TOOL_ROUNDS = DEFAULT_MAX_TOOL_ROUNDS


class Agent:
    def __init__(
        self,
        client: AsyncOpenAI,
        mcp: MCPManager,
        model: str | None = None,
        system_prompt: str = "You are a helpful assistant.",
        reasoning_effort: str | None = None,  # auto/high/medium/low/none；未指定時讀設定或預設 auto
        max_tool_rounds: int | None = None,  # 未指定時讀 MAX_TOOL_ROUNDS 環境變數
        is_subagent: bool = False,  # 子代理不觸發 hooks、不能再開子代理
        allowed_tools: list[str] | None = None,  # 限定可使用的工具清單（None 代表全開）
        provider: str | None = None,  # 模型供應商 ID；未指定時由 EngineFactory 依 client 推論（向下相容）
        session_id: str | None = None,  # 所屬會話 ID，用於隔離暫存與研究筆記目錄
    ):
        setup_logging()
        from pocket_agent.system.config import config

        self.client = client
        self.provider = provider
        self.session_id: str | None = session_id
        self._engine_cache: tuple[tuple[str, int, str], BaseEngine] | None = None
        self._model_engines: dict[tuple[str, int, str], BaseEngine] = {}
        self.auto_route: AutoRouteConfig | None = None
        self._active_phase: str | None = None
        self._phase_signal: PhaseSignal | None = None
        self._plan_steps: PlanStepTracker | None = None
        self._last_loop_hit_round_limit: bool = False
        self._last_loop_tool_rounds: int = 0
        self._last_loop_mutating_executed: bool = False
        self._last_loop_mutated_files: tuple[str, ...] = ()
        self._last_loop_tool_items: list[dict] = []
        self.last_turn_route_summary: str = ""
        from pocket_agent.core.routing import AutoRouteUsageStats

        self.last_turn_role_usage: AutoRouteUsageStats | None = None
        self.session_role_usage: AutoRouteUsageStats = AutoRouteUsageStats()
        self.mcp = mcp
        self._is_subagent = is_subagent
        self.allowed_tools = allowed_tools
        self.model = model or config.get("active_model", "gpt-6-astra")
        self.system_prompt = system_prompt
        raw_effort = reasoning_effort if reasoning_effort is not None else config.get("system.reasoning_effort")
        self.reasoning_effort = str(raw_effort).strip().lower() if raw_effort else DEFAULT_REASONING_EFFORT

        rounds_val = max_tool_rounds or config.get("system.max_tool_rounds")
        self.max_tool_rounds = int(rounds_val) if rounds_val is not None else DEFAULT_MAX_TOOL_ROUNDS

        self.files = FileUploader(client, cancel_check=lambda: self.cancel_requested)
        self.history: list[dict] = []
        self.web_research_soft_limit: int | None = None
        self.web_research_hard_limit: int | None = None
        self.max_stream_retries: int = DEFAULT_MAX_STREAM_RETRIES
        self.stream_retry_base_sec: float = DEFAULT_STREAM_RETRY_BASE_SEC
        self.context_usage: ContextUsage | None = None  # 最近一輪的上下文使用快照（/usage 顯示用）
        self._budget = ContextBudget(DEFAULT_CONTEXT_WINDOW)
        self._turn_aborted_by_budget: bool = False
        self._turn_committed_steps: bool = False
        self._last_used_engine: BaseEngine | None = None
        self.cancel_requested = False  # 使用者按「停止」時設為 True（跨執行緒安全）
        self.last_images: list[Path] = []  # 本輪 chat 產生的圖片路徑（GUI 顯示用）
        self.last_files: list[Path] = []  # 本輪 chat 產生的文件路徑（GUI 顯示用）
        self.workspace_dirs: list[str] = []  # CLI 與 GUI 共用的工作區路徑清單（使用者透過 /add-dir 明確授權）
        self.is_sensitive_session: bool = False  # 敏感工具呼叫後設為 True，防止對話內容與衍生內容落盤
        self.has_untrusted_content: bool = False  # 是否已讀入不可信外部內容（網頁／外部 MCP）
        self.untrusted_content_sources: list[str] = []
        self.untrusted_epoch: int = 0
        self._acknowledged_untrusted_epoch: int = 0
        self._active_target_files: tuple[str, ...] = ()
        self.scratch_note_filename: str | None = None
        self.scratch_note_paths: list[str] = []

        self.active_subagents: list["Agent"] = []  # 追蹤執行中的子代理，用於連動取消與狀態監控
        self._subagent_tasks: dict["Agent", asyncio.Task] = {}  # 追蹤子代理非同步 Task 以便立即中斷
        self._current_task: asyncio.Task | None = None  # 當前主代理執行 Task
        self._bg_tasks: set[asyncio.Task] = set()  # 追蹤背景任務以防垃圾回收
        self._non_interactive: bool = False
        self.background_jobs: BackgroundSubagentManager | None = (
            None if is_subagent else BackgroundSubagentManager(self)
        )
        self.scheduler: ScheduleManager | None = None if is_subagent else ScheduleManager(self)
        if self.background_jobs is not None and self.scheduler is not None:
            _sched = self.scheduler
            self.background_jobs._on_job_terminal = lambda job: _sched.notify_background_job_finished(job.job_id)

        # 串流回呼：callable(kind, data)，從背景 asyncio thread 呼叫，
        # GUI 端需自行轉回主執行緒。kind 與 data 的對應：
        #   round_start  data=""                    工具呼叫後重跑，清掉上一輪暫定文字
        #   thinking     data=推理片段（str）
        #   text         data=回覆片段（str）
        #   tool_start   data={call_id, name, arguments}
        #   tool_done    data={call_id, name, result, ok}
        #   image_saved  data=圖片存檔路徑（str）  agent 在 chat 中生圖完成時觸發
        self.on_stream = None

        # CLI 指令確認回呼：callable(command) -> bool | str。
        # None 時不確認直接執行；GUI 會掛上跳確認視窗的實作。
        self.on_confirm = None
        self.edit_policy: str = normalize_edit_policy(config.get("system.edit_policy", DEFAULT_EDIT_POLICY))
        self.accept_edits: bool = self.edit_policy == "auto"  # Accept-edits mode：當次會話自動核准工作區內一般檔案編輯
        self.tool_profile: str = normalize_tool_profile(config.get("system.tool_profile", DEFAULT_TOOL_PROFILE))
        self.user_instructions: list[str] = []
        self.activity = SessionActivityTracker()
        self._read_dedup = ReadFileDeduplicator()
        self._session_git_snapshot: str | None = None
        self.turn_snapshots: list[TurnSnapshot] = []

        # 背景非同步預載模型視窗快取（若為主代理且使用者未手動指定設定值）
        if not self._is_subagent and not config.get("system.context_window"):
            self.spawn_background_task(self.engine.fetch_context_window())

    @property
    def engine(self) -> BaseEngine:
        """目前 provider／client／model 對應的 Engine（Adapter）；相關設定變動時自動重建。"""
        from pocket_agent.engines import EngineFactory

        provider = self.provider or EngineFactory.resolve_provider(self.client)
        key = (provider, id(self.client), self.model)
        if self._engine_cache is None or self._engine_cache[0] != key:
            self._engine_cache = (key, EngineFactory.create(provider, self.client, self.model))
        return self._engine_cache[1]

    def get_engine_for_model(self, model: str | None = None) -> BaseEngine:
        """依指定模型名稱取得同供應商的 Engine 實例（未指定或相同時複用 self.engine）。"""
        if not model or model == self.model:
            return self.engine

        from pocket_agent.engines import EngineFactory

        provider = self.provider or EngineFactory.resolve_provider(self.client)
        key = (provider, id(self.client), model)
        cached = self._model_engines.get(key)
        if cached is None:
            cached = EngineFactory.create(provider, self.client, model)
            self._model_engines[key] = cached
        return cached

    def _prune_stale_model_engines(self) -> None:
        """移除已更換 client 後不再使用的模型引擎快取，避免殘留舊連線。"""
        active_id = id(self.client)
        stale_keys = [k for k in self._model_engines if k[1] != active_id]
        for k in stale_keys:
            self._model_engines.pop(k, None)

    @property
    def supports_reasoning_effort(self) -> bool:
        """目前引擎是否支援傳遞 reasoning_effort 推理強度參數。"""
        return bool(getattr(self.engine, "supports_reasoning_effort", False))

    def set_auto_route(self, cfg: "AutoRouteConfig | None") -> None:
        """啟用或停用 Auto-Route 雙模型路由組態，並驗證同供應商不變量。"""
        self._prune_stale_model_engines()
        if cfg is None:
            from pocket_agent.system.config import config as active_config

            self.auto_route = None
            self._active_phase = None
            self._phase_signal = None
            self._plan_steps = None
            raw_effort = active_config.get("system.reasoning_effort")
            cleaned = str(raw_effort).strip().lower() if raw_effort else DEFAULT_REASONING_EFFORT
            self.reasoning_effort = cleaned if cleaned in VALID_REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
            return

        current_provider = (self.provider or self.engine.provider_name or "").strip().lower()
        if current_provider and cfg.provider != current_provider:
            raise ValueError(f"Auto-Route 不可跨供應商設定：目前為 {current_provider}，收到 {cfg.provider}。")
        self.auto_route = cfg
        self.model = cfg.planner.model
        self.reasoning_effort = cfg.planner.reasoning_effort
        if not self._is_subagent and not config.get("system.context_window"):
            self.spawn_background_task(self.get_engine_for_model(cfg.planner.model).fetch_context_window())
            if cfg.executor.model != cfg.planner.model:
                self.spawn_background_task(self.get_engine_for_model(cfg.executor.model).fetch_context_window())

    def spawn_background_task(self, coro) -> asyncio.Task | None:
        """建立並追蹤背景非同步任務，於結束時自動從集合移除。"""
        try:
            loop = asyncio.get_running_loop()
            if not loop.is_running():
                coro.close()
                return None
            task = loop.create_task(coro)
        except RuntimeError:
            coro.close()
            return None
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _emit(self, kind: str, data="") -> None:
        callback = self.on_stream
        if callback is None:
            return
        try:
            callback(kind, data)
        except Exception:
            log.exception("on_stream callback 失敗")

    def _invoke_hooks(self, event: str, context: dict) -> HookExecutionResult:
        """統一呼叫生命週期 Hook，相容測試對 run_hooks 的 monkeypatch。"""
        if run_hooks is not _default_run_hooks:
            run_hooks(event, context)
            return HookExecutionResult()
        return run_hooks_with_result(event, context)

    # ── Public API ────────────────────────────────

    async def chat(
        self,
        user_input: str,
        attachments: list[str] | None = None,
    ) -> tuple[str, str, str]:
        """
        回傳 (thinking, answer, usage_str)。
        thinking：模型的推理過程（可能為空字串）
        answer：最終回覆
        usage_str：耗時與 token 數的格式化字串
        """
        import time

        self.cancel_requested = False
        self._turn_aborted_by_budget = False
        self._turn_committed_steps = False
        self._last_used_engine = None
        self.total_tokens = 0
        start_time = time.time()
        current_task = asyncio.current_task()
        self._current_task = current_task

        from pocket_agent.system.paths import session_scope

        with session_scope(self.session_id):
            if not self._is_subagent:
                hook_res = await run_sync(self._invoke_hooks, "before_send", {"user_input": user_input})
                if hook_res.blocked:
                    if self._current_task is current_task:
                        self._current_task = None
                    return "", f"[Hook 阻斷：{hook_res.blocked_by}] {hook_res.block_reason}", ""

            turn_snap = (
                None
                if self._is_subagent
                else TurnSnapshot(
                    turn_id=uuid.uuid4().hex[:8],
                    prompt_preview=" ".join(user_input.split())[:60],
                    history_index=len(self.history),
                )
            )
            content = await self._build_content(user_input, attachments or [])
            pre_turn_history = list(self.history)
            self.history.append({"role": "user", "content": content})

            self.last_images = []
            self.last_files = []
            self.last_turn_route_summary = ""
            self._active_phase = None
            self._phase_signal = None
            self._plan_steps = None

            from pocket_agent.core.routing import AutoRouteStrategy, AutoRouteUsageStats, SingleModelStrategy

            use_auto_route = self.auto_route is not None and not self._is_subagent
            self.last_turn_role_usage = AutoRouteUsageStats() if use_auto_route else None
            strategy = AutoRouteStrategy(self.auto_route) if use_auto_route else SingleModelStrategy()

            try:
                with turn_backup_scope(turn_snap):
                    thinking, reply = await strategy.run_turn(self)
            except Exception as e:
                engine = self._last_used_engine or self.engine
                if engine.is_context_overflow(e):
                    log.info("Context exceeded intercepted.")
                    calibrate_fn = getattr(engine, "calibrate_context_window_from_error", None)
                    calibrated = calibrate_fn(e) if callable(calibrate_fn) else None
                    if isinstance(calibrated, int) and calibrated > 0:
                        log.info("Auto-calibrated context window for %s to %d tokens.", engine.model, calibrated)
                        self._resolve_budget(engine_override=engine)
                    from pocket_agent.core.compaction import ensure_paired_tool_calls

                    if not self._turn_committed_steps:
                        self.history = pre_turn_history  # Remove the failed user input from history
                    else:
                        self.history = ensure_paired_tool_calls(self.history)
                    notice = {
                        "role": "system",
                        "content": (
                            "[System] 發生 Context Exceeded (上下文超載) 錯誤。"
                            "請改用 `run_subagents_parallel` 派發子代理，"
                            "或使用 `indexed_search` 進行精準檢索。"
                        ),
                    }
                    self.history.append(notice)
                    return (
                        "",
                        "⚠️ **上下文超載 (Context Exceeded)**\n\n"
                        "系統已自動攔截此錯誤並保護您的對話脈絡。\n"
                        "建議作法：請明確指示我「**委派子代理**」或「**改用精準搜尋**」來拆解這個大型任務。",
                        "",
                    )

                if engine.is_non_retryable_error(e):
                    log.info(f"API Error {getattr(e, 'status_code', None)} intercepted.")
                    from pocket_agent.core.compaction import ensure_paired_tool_calls

                    if not self._turn_committed_steps:
                        self.history = pre_turn_history
                    else:
                        self.history = ensure_paired_tool_calls(self.history)
                    if hasattr(engine, "format_api_error_async"):
                        formatted_err = await engine.format_api_error_async(e)
                    else:
                        formatted_err = engine.format_api_error(e)
                    raise RuntimeError(formatted_err) from e

                from pocket_agent.core.compaction import ensure_paired_tool_calls

                self.history = ensure_paired_tool_calls(self.history)
                hint = engine.connection_error_hint(e)
                if hint:
                    raise RuntimeError(f"{e}{hint}") from e
                raise

            if self._turn_aborted_by_budget:
                from pocket_agent.core.compaction import ensure_paired_tool_calls

                if not self._turn_committed_steps:
                    self.history = pre_turn_history
                else:
                    self.history = ensure_paired_tool_calls(self.history)
                if self._current_task is current_task:
                    self._current_task = None
                return thinking, reply, ""

            if self.last_images:
                paths = "\n".join(f"🖼️ {p}" for p in self.last_images)
                reply = (f"{reply}\n\n" if reply.strip() else "") + f"圖片已存檔：\n{paths}"
            if self.last_files:
                paths = "\n".join(f"📄 {p}" for p in self.last_files)
                reply = (f"{reply}\n\n" if reply.strip() else "") + f"檔案已產生：\n{paths}"

            elapsed = time.time() - start_time
            if self.total_tokens:
                usage_str = f"Thought for {elapsed:.1f}s, {self.total_tokens} tokens"
            else:
                usage_str = f"Thought for {elapsed:.1f}s"

            self.history.append({"role": "assistant", "content": reply})
            if turn_snap is not None:
                self.turn_snapshots.append(turn_snap)

            if not self._is_subagent:
                from pocket_agent.core.auto_learn import AutoLearnService
                from pocket_agent.system.config import config

                if config.get("system.auto_learn") is True and AutoLearnService.should_trigger(reply):
                    log.info("Auto-Learn 觸發：背景進行知識萃取...")
                    self.spawn_background_task(AutoLearnService.learn_from_history(self))

                await run_sync(
                    self._invoke_hooks,
                    "after_response",
                    {"user_input": user_input, "reply": reply},
                )

            if self._current_task is current_task:
                self._current_task = None
            return thinking, reply, usage_str

    def request_stop(self) -> bool:
        """要求停止本輪工作（從 GUI 執行緒或訊號處理常式呼叫）。
        若有執行中的子代理，中斷所有子代理及其 Task（保留主代理繼續處理其部分結果）。
        回傳 True 代表中斷了主代理；False 代表僅中斷子代理。
        """
        if self.active_subagents:
            for sub in list(self.active_subagents):
                sub.request_stop()
            for task in list(self._subagent_tasks.values()):
                if not task.done():
                    task.cancel()
            return False

        self.cancel_requested = True
        if self._current_task is not None and not self._current_task.done():
            self._current_task.cancel()
        return True

    async def shutdown(self, timeout: float = 3.0) -> None:
        """優雅關閉 Agent：中斷所有子代理、取消並收斂背景任務。"""
        self.cancel_requested = True
        for sub in list(self.active_subagents):
            sub.request_stop()
        for task in list(self._subagent_tasks.values()):
            if not task.done():
                task.cancel()
        if self._subagent_tasks:
            await asyncio.gather(*self._subagent_tasks.values(), return_exceptions=True)
            self._subagent_tasks.clear()

        if self._current_task is not None and not self._current_task.done():
            self._current_task.cancel()

        if self.scheduler is not None:
            await self.scheduler.shutdown(timeout=timeout)

        if self.background_jobs is not None:
            await self.background_jobs.shutdown(timeout=timeout)

        if self._bg_tasks:
            tasks = list(self._bg_tasks)
            for t in tasks:
                if not t.done():
                    t.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
            except (asyncio.TimeoutError, Exception) as bg_err:
                log.warning("Agent 背景任務關閉逾時或失敗 (%s 秒): %s", timeout, bg_err)
            finally:
                self._bg_tasks.clear()

    @property
    def supports_image_generation(self) -> bool:
        """目前引擎是否支援圖片生成能力。"""
        return bool(self.engine.supports_image_generation)

    @property
    def supports_image_command(self) -> bool:
        """/image 獨立指令目前僅限使用 ChatGPT OAuth (openai) 訂閱配額。"""
        provider = self.provider or getattr(self.engine, "provider_name", "")
        return str(provider).lower() == PROVIDER_OPENAI and self.supports_image_generation

    async def get_quota(self):
        return await self.engine.get_quota()

    async def generate_image(
        self,
        prompt: str,
        *,
        output_path: Path | str,
        input_images: list[str] | None = None,
    ) -> Path:
        """透過核心生圖流程產生圖片並自動記錄檔案變更。"""
        from pocket_agent.tools.image import generate_image as _generate_image

        out = await _generate_image(
            prompt,
            output_path=output_path,
            input_images=input_images,
            workspace_dirs=self.workspace_dirs,
        )
        self.activity.record_file_change(out, "added", existed_before=False)
        return out

    @staticmethod
    def _stopped_reply(text: str) -> str:
        return (f"{text}\n\n" if text.strip() else "") + "⏹ 已由使用者停止"

    def set_session_id(self, session_id: str | None) -> None:
        """更新目前會話 ID。"""
        self.session_id = session_id

    def _reset_role_usage_tracking(self) -> None:
        from pocket_agent.core.routing import AutoRouteUsageStats

        self.last_turn_role_usage = None
        self.session_role_usage = AutoRouteUsageStats()

    def _record_phase_call(self, phase_name: str | None) -> None:
        if not phase_name:
            return
        from pocket_agent.core.routing import AutoRouteUsageStats

        turn_usage = getattr(self, "last_turn_role_usage", None)
        if isinstance(turn_usage, AutoRouteUsageStats):
            turn_usage.record_call(phase_name)
        sess_usage = getattr(self, "session_role_usage", None)
        if isinstance(sess_usage, AutoRouteUsageStats):
            sess_usage.record_call(phase_name)

    def _record_phase_usage(self, phase_name: str | None, total_tokens: int, input_tokens: int) -> None:
        if not phase_name:
            return
        from pocket_agent.core.routing import AutoRouteUsageStats

        turn_usage = getattr(self, "last_turn_role_usage", None)
        if isinstance(turn_usage, AutoRouteUsageStats):
            turn_usage.record_usage(phase_name, total_tokens=total_tokens, input_tokens=input_tokens)
        sess_usage = getattr(self, "session_role_usage", None)
        if isinstance(sess_usage, AutoRouteUsageStats):
            sess_usage.record_usage(phase_name, total_tokens=total_tokens, input_tokens=input_tokens)

    def clear_history(self) -> None:
        self.history.clear()
        self.user_instructions.clear()
        self.activity.clear()
        self.has_untrusted_content = False
        self.untrusted_content_sources.clear()
        self.untrusted_epoch = 0
        self._acknowledged_untrusted_epoch = 0
        self._read_dedup.invalidate_all()
        self._session_git_snapshot = None
        self.turn_snapshots.clear()
        self._reset_role_usage_tracking()

    def load_session_history(self, history: list[dict], *, session_id: str | None = None) -> None:
        """載入既有會話歷史並重設相關執行狀態。"""
        if session_id is not None:
            self.session_id = session_id
        self.history = list(history)
        self.is_sensitive_session = False
        self.has_untrusted_content = False
        self.untrusted_content_sources.clear()
        self.untrusted_epoch = 0
        self._acknowledged_untrusted_epoch = 0
        self.context_usage = None
        self.user_instructions.clear()
        self.last_images.clear()
        self.last_files.clear()
        self.scratch_note_paths.clear()
        self.activity.rebuild_from_history(self.history)
        self._read_dedup.invalidate_all()
        self._session_git_snapshot = None
        self.turn_snapshots.clear()
        self._reset_role_usage_tracking()

    def rewind_to_turn(
        self,
        turn_index: int,
        *,
        restore_code: bool = True,
        restore_conversation: bool = True,
    ) -> dict[str, object]:
        """回溯至指定 Turn 開始前之程式碼與／或對話狀態。"""
        if turn_index < 0 or turn_index >= len(self.turn_snapshots):
            raise IndexError(f"Invalid turn index: {turn_index}")

        target_snap = self.turn_snapshots[turn_index]
        restored: list[str] = []
        deleted: list[str] = []

        if restore_code:
            earliest_by_path: dict[str, TurnFileRecord] = {}
            for snap in self.turn_snapshots[turn_index:]:
                for rec in snap.file_changes:
                    if rec.path not in earliest_by_path:
                        earliest_by_path[rec.path] = rec
            if earliest_by_path:
                restored, deleted = restore_turn_files(list(earliest_by_path.values()))
                self._read_dedup.invalidate_all()

        if restore_conversation:
            self.history = list(self.history[: target_snap.history_index])
            self.turn_snapshots = list(self.turn_snapshots[:turn_index])
            self.activity.rebuild_from_history(self.history)
            self._read_dedup.invalidate_all()
            self.context_usage = None

        return {
            "prompt": target_snap.prompt_preview,
            "restored": restored,
            "deleted": deleted,
            "history_len": len(self.history),
        }

    def effective_edit_policy(self) -> str:
        """回傳目前實際生效之編輯確認策略（相容直接賦值 agent.accept_edits 的測試替身）。"""
        raw_policy = getattr(self, "edit_policy", None)
        if raw_policy == "strict":
            return "strict"
        if getattr(self, "accept_edits", False) is True:
            return "auto"
        return "ask"

    def set_edit_policy(self, policy: str) -> str:
        """統一設定主代理與所有執行中子代理的檔案編輯確認策略。"""
        normalized = normalize_edit_policy(policy)
        self.edit_policy = normalized
        self.accept_edits = normalized == "auto"
        for sub in list(getattr(self, "active_subagents", [])):
            sub_setter = getattr(sub, "set_edit_policy", None)
            if callable(sub_setter):
                sub_setter(normalized)
            else:
                sub.edit_policy = normalized
                sub.accept_edits = normalized == "auto"
        return normalized

    def set_accept_edits(self, enabled: bool) -> None:
        """統一設定主代理與所有執行中子代理的 Accept-edits 模式。"""
        if bool(enabled):
            self.set_edit_policy("auto")
            return
        if getattr(self, "edit_policy", None) == "strict":
            self.accept_edits = False
            for sub in list(getattr(self, "active_subagents", [])):
                sub.accept_edits = False
            return
        self.set_edit_policy("ask")

    def mark_untrusted_content(self, source: str) -> None:
        """標記目前會話已讀入不可信外部內容並推進污染世代，用於動態升級後續寫入／執行確認。"""
        self.has_untrusted_content = True
        self.untrusted_epoch = int(getattr(self, "untrusted_epoch", 0) or 0) + 1
        clean = str(source or "").strip() or "external_content"
        if clean in self.untrusted_content_sources:
            self.untrusted_content_sources.remove(clean)
        self.untrusted_content_sources.append(clean)
        if len(self.untrusted_content_sources) > UNTRUSTED_CONTENT_MAX_SOURCES:
            del self.untrusted_content_sources[:-UNTRUSTED_CONTENT_MAX_SOURCES]

    def acknowledge_untrusted_content(self) -> None:
        """將目前污染世代標記為已由使用者確認過，並同步至進行中之子代理。"""
        epoch = int(getattr(self, "untrusted_epoch", 0) or 0)
        self._acknowledged_untrusted_epoch = epoch
        for sub in list(getattr(self, "active_subagents", [])):
            sub._acknowledged_untrusted_epoch = epoch

    def is_untrusted_escalation_active(self) -> bool:
        """目前會話是否因接觸不可信外部內容而啟用安全升級保護。"""
        if not getattr(self, "has_untrusted_content", False):
            return False
        raw = config.get("system.untrusted_content_escalate", DEFAULT_UNTRUSTED_CONTENT_ESCALATE)
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            return raw.strip().lower() not in ("0", "false", "no", "off")
        return bool(raw)

    def should_escalate_confirmation(self, *, for_fs_edit: bool = False) -> bool:
        """是否因已接觸不可信外部內容而須強制升級為人工確認。"""
        if not self.is_untrusted_escalation_active():
            return False
        if for_fs_edit:
            if self.effective_edit_policy() == "strict":
                return True
            return int(getattr(self, "untrusted_epoch", 0) or 0) > int(
                getattr(self, "_acknowledged_untrusted_epoch", 0) or 0
            )
        return True

    def is_target_file_in_active_plan(self, target: Path | str) -> bool | None:
        """在 Auto-Route Executor 階段檢查目標檔案是否屬於交棒計畫之 target_files。"""
        if getattr(self, "_active_phase", None) != "executor":
            return None
        plan_files = getattr(self, "_active_target_files", ()) or ()
        if not plan_files:
            return None
        target_keys = self._normalize_target_keys(str(target))
        if not target_keys:
            return None
        plan_keys: set[str] = set()
        for item in plan_files:
            plan_keys.update(self._normalize_target_keys(str(item)))
        return bool(target_keys & plan_keys)

    def untrusted_source_summary(self) -> str:
        """回傳最近接觸之不可信外部來源簡短摘要，供確認面板提示。"""
        return ", ".join(self.untrusted_content_sources[-3:]) or "external_content"

    def reset_session(self, *, session_id: str | None = None) -> None:
        """徹底清空當前會話歷史與相關狀態旗標，並清除已結束的背景工作紀錄。"""
        if session_id is not None:
            self.session_id = session_id
        self.clear_history()
        self.is_sensitive_session = False
        self.set_edit_policy(config.get("system.edit_policy", DEFAULT_EDIT_POLICY))
        self.context_usage = None
        self.last_images.clear()
        self.last_files.clear()
        self.scratch_note_paths.clear()
        self.clear_finished_background_jobs()
        self.clear_finished_schedules()

    async def compact_history(self, keep_recent: int = 4) -> tuple[CompactionStatus, int, int]:
        """回傳壓縮狀態、舊區段估算 tokens、摘要估算 tokens。"""
        self.cancel_requested = False
        if len(self.history) < 4:
            return CompactionStatus.SKIPPED, 0, 0

        compactor = HistoryCompactor(self.engine, keep_recent_messages=keep_recent)
        new_items, status = await compactor.compact_history(
            self.history,
            cancel_check=lambda: self.cancel_requested,
        )
        if status is not CompactionStatus.SUCCESS:
            return status, 0, 0

        summary_item = new_items[0]
        self.history = list(new_items)
        self.context_usage = None
        self._read_dedup.invalidate_all()
        return status, summary_item["original_tokens"], summary_item["compacted_tokens"]

    def check_new_workspace_dir(self, path_str: str) -> tuple[str, str, Path | None]:
        """檢查是否能將外部目錄加入工作區。
        回傳 (status_code, message, resolved_path)
        status_code: invalid, not_found, in_default, already_authorized, needs_auth
        """
        try:
            target_dir = Path(path_str).expanduser().resolve()
        except Exception:
            return "invalid", "無效的路徑格式。", None

        if not target_dir.exists() or not target_dir.is_dir():
            return "not_found", f"目錄不存在或非資料夾：{target_dir}", target_dir

        cwd = Path.cwd().resolve()
        try:
            target_dir.relative_to(cwd)
            return "in_default", f"{target_dir} 已經在預設工作區內。", target_dir
        except ValueError:
            pass

        if str(target_dir) in self.workspace_dirs:
            return "already_authorized", f"{target_dir} 已經授權過。", target_dir

        return "needs_auth", f"目錄 {target_dir} 位於目前工作區外。", target_dir

    def add_workspace_dir(self, target_dir: Path) -> None:
        if str(target_dir) not in self.workspace_dirs:
            self.workspace_dirs.append(str(target_dir))

    def remove_workspace_dir(self, target_dir: str) -> tuple[bool, str]:
        from pathlib import Path

        try:
            target = str(Path(target_dir).expanduser().resolve())
        except Exception:
            return False, "無效的路徑格式。"

        if target in self.workspace_dirs:
            self.workspace_dirs.remove(target)
            return True, f"已從額外授權目錄中移除：{target}"
        return False, f"找不到該授權目錄：{target}"

    def create_ephemeral_subagent(
        self,
        system_prompt: str,
        *,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        model: str | None = None,
        allowed_tools: list[str] | None = None,
        max_tool_rounds: int | None = None,
    ) -> "Agent":
        """建立臨時子代理實例，統一繼承連線、工作區與權限設定（Factory）。"""
        sub = Agent(
            client=self.client,
            mcp=self.mcp,
            provider=self.provider or self.engine.provider_name,
            model=model or self.model,
            system_prompt=system_prompt,
            is_subagent=True,
            allowed_tools=allowed_tools,
            reasoning_effort=reasoning_effort,
            max_tool_rounds=max_tool_rounds or self.max_tool_rounds,
            session_id=self.session_id,
        )
        sub.workspace_dirs = list(self.workspace_dirs)
        sub.on_confirm = self.on_confirm
        sub.edit_policy = self.effective_edit_policy()
        sub.accept_edits = self.accept_edits
        sub.user_instructions = list(self.user_instructions)
        sub.has_untrusted_content = self.has_untrusted_content
        sub.untrusted_content_sources = list(self.untrusted_content_sources)
        sub.untrusted_epoch = int(getattr(self, "untrusted_epoch", 0) or 0)
        sub._acknowledged_untrusted_epoch = int(getattr(self, "_acknowledged_untrusted_epoch", 0) or 0)
        sub._active_target_files = tuple(getattr(self, "_active_target_files", ()) or ())
        return sub

    def _readonly_safe_tool_set(self) -> set[str]:
        """回傳背景／平行唯讀子代理允許使用的免確認唯讀工具集合。"""
        allowed = set(BUILTIN_READONLY_SUBAGENT_TOOLS)
        mcp_tools = self.mcp.openai_tools() if hasattr(self.mcp, "openai_tools") else []
        for tool in mcp_tools or []:
            if not isinstance(tool, dict) or not tool.get("_is_safe_read"):
                continue
            t_name = str(tool.get("name") or "")
            if not t_name:
                continue
            server_name, raw_name = parse_mcp_tool_name(t_name)
            if t_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
                continue
            if t_name in _PATH_GATED_SAFE_TOOLS or raw_name in _PATH_GATED_SAFE_TOOLS:
                continue
            if (server_name and server_name.lower() in STATEFUL_MCP_SERVER_NAMES) or raw_name.startswith(
                STATEFUL_MCP_TOOL_PREFIXES
            ):
                continue
            allowed.add(t_name)
        return allowed

    def resolve_readonly_subagent_tools(self, configured_tools: list[str] | None) -> list[str]:
        """過濾子代理設定之工具清單，僅保留唯讀免確認工具。"""
        readonly_set = self._readonly_safe_tool_set()
        if configured_tools is None:
            return sorted(readonly_set)
        return [t for t in configured_tools if t in readonly_set]

    def resolve_planner_subagent_tools(self, configured_tools: list[str] | None) -> list[str]:
        """檢查並回傳 Planner 階段可安全使用的唯讀子代理工具清單。

        若子代理明確宣告任何寫檔、文件產出、Shell、強制確認或有狀態 MCP 工具，
        一律判定為非唯讀／高風險子代理並回傳空清單（禁止於 Planner 階段使用）。
        """
        if isinstance(configured_tools, list):
            disallowed_builtin = self._FS_WRITE_TOOLS | self._DOC_WRITE_TOOLS | {"run_command"}
            for raw_tool in configured_tools:
                t_name = str(raw_tool or "").strip()
                if not t_name:
                    continue
                server_name, raw_name = parse_mcp_tool_name(t_name)
                if t_name in disallowed_builtin or raw_name in disallowed_builtin:
                    return []
                if t_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
                    return []
                if (server_name and server_name.lower() in STATEFUL_MCP_SERVER_NAMES) or raw_name.startswith(
                    STATEFUL_MCP_TOOL_PREFIXES
                ):
                    return []
        return self.resolve_readonly_subagent_tools(configured_tools)

    def is_readonly_subagent(self, name: str) -> bool:
        """判斷指定子代理是否明確宣告為純唯讀免確認工具集。"""
        sub_cfg = get_subagent(name)
        if not sub_cfg:
            return False
        configured = sub_cfg.get("allowed_tools")
        if not isinstance(configured, list) or not configured:
            return False
        readonly_set = self._readonly_safe_tool_set()
        return all(t in readonly_set for t in configured)

    def start_background_subagent(self, name: str, task: str) -> BackgroundJob:
        """公開介面：在背景非同步啟動唯讀子代理工作。"""
        if self.background_jobs is None:
            raise RuntimeError("子代理不可再啟動背景子代理。")
        return self.background_jobs.start(name, task)

    def list_background_jobs(self) -> list[BackgroundJob]:
        if self.background_jobs is None:
            return []
        return self.background_jobs.list_jobs()

    def get_background_job(self, job_id: str) -> BackgroundJob | None:
        if self.background_jobs is None:
            return None
        return self.background_jobs.get(job_id)

    def background_job_counts(self) -> tuple[int, int]:
        if self.background_jobs is None:
            return 0, 0
        return self.background_jobs.counts()

    async def wait_background_job(self, job_id: str, timeout: float = 0.0) -> BackgroundJob:
        if self.background_jobs is None:
            raise RuntimeError("子代理不可查詢背景子代理。")
        return await self.background_jobs.wait(
            job_id,
            timeout=timeout,
            cancel_check=lambda: self.cancel_requested,
        )

    def collect_background_job(self, job_id: str, *, inject_history: bool = False) -> BackgroundJob:
        if self.background_jobs is None:
            raise RuntimeError("子代理不可取回背景子代理。")
        return self.background_jobs.collect(job_id, inject_history=inject_history)

    async def cancel_background_job(self, job_id: str) -> bool:
        if self.background_jobs is None:
            return False
        return await self.background_jobs.cancel(job_id)

    async def cancel_all_background_jobs(self) -> int:
        if self.background_jobs is None:
            return 0
        return await self.background_jobs.cancel_all()

    def clear_finished_background_jobs(self) -> int:
        if self.background_jobs is None:
            return 0
        return self.background_jobs.clear_finished()

    def create_schedule(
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
        """公開介面：建立會話內背景排程（單次計時或 Cron）。"""
        if self.scheduler is None:
            raise RuntimeError("子代理不可建立背景排程。")
        return self.scheduler.create(
            prompt=prompt,
            duration_seconds=duration_seconds,
            cron_expression=cron_expression,
            mode=mode,
            subagent_name=subagent_name,
            max_iterations=max_iterations,
            exact_timing=exact_timing,
            cancel_on_job_id=cancel_on_job_id,
        )

    def list_schedules(self) -> list[ScheduledJob]:
        if self.scheduler is None:
            return []
        return self.scheduler.list_schedules()

    def list_active_schedules(self) -> list[ScheduledJob]:
        if self.scheduler is None:
            return []
        return self.scheduler.list_active()

    def get_schedule(self, schedule_id: str) -> ScheduledJob | None:
        if self.scheduler is None:
            return None
        return self.scheduler.get(schedule_id)

    def schedule_counts(self) -> tuple[int, int]:
        if self.scheduler is None:
            return 0, 0
        return self.scheduler.counts()

    def pause_schedule(self, schedule_id: str) -> bool:
        if self.scheduler is None:
            return False
        return self.scheduler.pause(schedule_id)

    def resume_schedule(self, schedule_id: str) -> bool:
        if self.scheduler is None:
            return False
        return self.scheduler.resume(schedule_id)

    async def cancel_schedule(self, schedule_id: str) -> bool:
        if self.scheduler is None:
            return False
        return await self.scheduler.cancel(schedule_id)

    async def cancel_all_schedules(self) -> int:
        if self.scheduler is None:
            return 0
        return await self.scheduler.cancel_all()

    def clear_finished_schedules(self) -> int:
        if self.scheduler is None:
            return 0
        return self.scheduler.clear_finished()

    async def extract_skill(self) -> str:
        """非同步呼叫 LLM 總結對話為 Skill Markdown。"""
        from pocket_agent.core.auto_learn import AutoLearnService

        return await AutoLearnService.extract_skill(self)

    def _needs_mcp_confirm(self, name: str, args: dict) -> bool:
        """判斷 MCP 工具是否需要人工確認；強制確認工具不可豁免，路徑型工具僅工作區內免確認。

        通過工作區檢查時，會就地將路徑參數正規化為絕對路徑，避免 MCP 子行程以不同 CWD 解析。
        """
        _, raw_name = parse_mcp_tool_name(name)
        if name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
            return True
        if name not in getattr(self, "_safe_read_tools", set()):
            return True
        arg_key = _PATH_GATED_SAFE_TOOLS.get(name) or _PATH_GATED_SAFE_TOOLS.get(raw_name)
        if arg_key is None:
            return False
        raw = str(args.get(arg_key) or "").strip().strip("'\"")
        # UNC／混合斜線網路路徑須在任何檔案系統操作前攔下，避免 resolve() 觸發 SMB 認證外洩
        if not raw or raw.startswith(("\\\\", "//", "/\\", "\\/")):
            return True
        try:
            args[arg_key] = str(_validate_safe_path(raw, self.workspace_dirs))
        except ValueError:
            return True
        return False

    # ── Core loop ─────────────────────────────────

    def _lazy_mcp_servers(self) -> list:
        """回傳目前可按需啟用之 Lazy MCP 伺服器清單（子代理不開放）。"""
        if self._is_subagent:
            return []
        fn = getattr(self.mcp, "list_lazy_activatable_servers", None)
        if not callable(fn):
            return []
        items = fn()
        if not isinstance(items, list):
            return []
        return [s for s in items if isinstance(getattr(s, "name", None), str) and s.name]

    def _build_tools(
        self,
        *,
        allowed_tools_override: list[str] | None = None,
        extra_tools: list[dict] | None = None,
        engine_override: BaseEngine | None = None,
        excluded_tools: frozenset[str] | set[str] | None = None,
    ) -> list:
        """MCP 工具 + hosted 生圖工具 + 本地文件工具 + shell 工具 + 原生檔案工具 + 網路工具 + skill / subagent 工具。"""
        from pocket_agent.tools.rag import INDEXED_SEARCH_TOOL

        tools = (
            list(self.mcp.openai_tools() or [])
            + DOC_TOOLS
            + DOCUMENT_TOOLS
            + SHELL_TOOLS
            + SCRATCH_TOOLS
            + FS_TOOLS
            + WEB_TOOLS
            + [INDEXED_SEARCH_TOOL]
            + skill_tools(self.workspace_dirs)
        )

        target_engine = engine_override or self.engine
        if target_engine.supports_image_generation:
            tools.insert(0, image_tool())

        ask_question = {
            "type": "function",
            "name": "ask_question",
            "description": (
                "Use this tool to ask the user one or more questions to clarify requirements, "
                "solicit design feedback, or explicitly confirm critical decisions (e.g., asking for permission "
                "to overwrite a file or proceed with a destructive action). "
                "You can provide multiple-choice options, but the user is also allowed to provide a "
                "free-text custom response. "
                "Execution will pause until the user answers."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "question": {"type": "string"},
                                "options": {"type": "array", "items": {"type": "string"}},
                                "is_multi_select": {"type": "boolean"},
                            },
                            "required": ["question", "options"],
                        },
                    }
                },
                "required": ["questions"],
            },
        }
        tools.append(ask_question)

        # --- Fan-out: Parallel Subagents ---
        from pocket_agent.core.routing import is_planner_readonly_phase
        from pocket_agent.core.subagents import list_subagents

        is_planner_phase = is_planner_readonly_phase(getattr(self, "_active_phase", None))
        all_subagent_defs = list_subagents()
        exposed_subagent_defs = (
            [a for a in all_subagent_defs if self.resolve_planner_subagent_tools(a.get("allowed_tools"))]
            if is_planner_phase
            else all_subagent_defs
        )

        available_subagents = [a["name"] for a in exposed_subagent_defs]
        available_str = "、".join(available_subagents) or "（無可用子代理）"

        name_prop = {"type": "string", "description": "子代理名稱"}
        if available_subagents:
            name_prop["enum"] = available_subagents

        run_subagents_parallel = {
            "type": "function",
            "name": "run_subagents_parallel",
            "description": (
                "平行派發任務給多個子代理，並等待所有子代理完成後匯總結果。"
                f"適用於需要多角色同時進行檢索或規劃的大型任務。目前可用：{available_str}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": name_prop,
                                "task": {"type": "string", "description": "交辦任務"},
                            },
                            "required": ["name", "task"],
                        },
                    }
                },
                "required": ["tasks"],
            },
        }
        # 子代理不能再開子代理，避免無限遞迴
        if not self._is_subagent:
            if not is_planner_phase or exposed_subagent_defs:
                tools.append(run_subagents_parallel)
                tools += subagent_tools(agents=exposed_subagent_defs)
                tools += background_subagent_tools(agents=exposed_subagent_defs)
            readonly_subs = [
                a["name"] for a in exposed_subagent_defs if self.resolve_readonly_subagent_tools(a.get("allowed_tools"))
            ]
            tools += schedule_tools(readonly_subagents=readonly_subs)

        if extra_tools:
            tools.extend(extra_tools)

        lazy_servers = self._lazy_mcp_servers()
        if lazy_servers:
            tools.append(
                {
                    "type": "function",
                    "name": MCP_ACTIVATE_TOOL,
                    "description": (
                        "Activate an on-demand (lazy) MCP server for the current session when its domain tools "
                        "are needed. Once activated, its tools become available in the very next round."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "server_name": {
                                "type": "string",
                                "enum": [s.name for s in lazy_servers],
                                "description": "Name of the lazy MCP server to activate.",
                            }
                        },
                        "required": ["server_name"],
                    },
                }
            )

        effective_allowed = allowed_tools_override if allowed_tools_override is not None else self.allowed_tools
        if effective_allowed is not None:
            tools = [t for t in tools if t.get("name") in effective_allowed]
        elif not self._is_subagent:
            profile = self.effective_tool_profile(engine_override=target_engine)
            if profile.allowed_tools is not None:
                extra_names = {t.get("name") for t in (extra_tools or []) if t.get("name")}
                tools = [
                    t
                    for t in tools
                    if (
                        t.get("name") in profile.allowed_tools
                        or t.get("name") in extra_names
                        or (profile.allow_connected_mcp and str(t.get("name") or "").startswith("mcp__"))
                    )
                ]

        if excluded_tools:
            tools = [t for t in tools if t.get("name") not in excluded_tools]

        self._safe_read_tools = set()
        has_conn_fn = getattr(self.mcp, "has_runtime_conn_params", None)
        cleaned_tools = []
        for t in tools:
            tc = dict(t)
            if tc.pop("_is_safe_read", False):
                self._safe_read_tools.add(tc.get("name"))
            t_name = str(tc.get("name") or "")
            _, raw_name = parse_mcp_tool_name(t_name)
            if t_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
                desc = str(tc.get("description") or "").strip()
                if "[Runtime Confirmation Gate:" not in desc:
                    tc["description"] = f"{desc}\n{_RUNTIME_CONFIRM_GATE_NOTE}" if desc else _RUNTIME_CONFIRM_GATE_NOTE
            if callable(has_conn_fn) and has_conn_fn(t_name) is True:
                desc = str(tc.get("description") or "").strip()
                if "[Runtime Connection Prompt:" not in desc:
                    tc["description"] = f"{desc}\n{_RUNTIME_CONN_PROMPT_NOTE}" if desc else _RUNTIME_CONN_PROMPT_NOTE
            cleaned_tools.append(tc)

        return cleaned_tools

    def effective_tool_profile(self, *, engine_override: BaseEngine | None = None) -> ToolProfileSpec:
        """解析目前生效的工具配置檔規格（相容未經 __init__ 的精簡測試實例）。"""
        profile_name = getattr(self, "tool_profile", DEFAULT_TOOL_PROFILE)
        window: int | None = None
        resolve_fn = getattr(self, "_resolve_budget", None)
        if callable(resolve_fn):
            try:
                budget = resolve_fn(engine_override=engine_override)
                raw_win = getattr(budget, "context_window", None)
                if isinstance(raw_win, int) and raw_win > 0:
                    window = raw_win
            except Exception:
                window = None
        return resolve_tool_profile(profile_name, context_window=window)

    def _instructions(
        self,
        query: str = "",
        *,
        repo_map_str: str | None = None,
        skills_prompt: str | None = None,
        phase_instructions: str | None = None,
        allowed_tools_override: list[str] | None = None,
        git_snapshot: str | None = None,
    ) -> str:
        """靜態前綴置頂（Prefix Cache 友善）＋動態狀態與檢索尾綴（委派至 instructions.py）。"""
        profile = self.effective_tool_profile()
        if profile.repo_map_budget_cap == 0:
            repo_map_str = ""
        elif repo_map_str is None:
            from pocket_agent.tools.repo_map import default_repo_map

            search_roots = resolve_workspace_roots(self.workspace_dirs)
            max_repo_budget = min(1200, int(self._budget.effective_input_budget * 0.05))
            if profile.repo_map_budget_cap is not None:
                max_repo_budget = min(max_repo_budget, profile.repo_map_budget_cap)
            repo_map_str = default_repo_map.build_repo_map(search_roots, budget_tokens=max_repo_budget)

        if not profile.include_skills:
            skills_prompt = ""
        elif skills_prompt is None:
            skills_prompt = skills_index_prompt(self.workspace_dirs, query)

        effective_git = (
            ""
            if not profile.include_git_snapshot
            else (git_snapshot if git_snapshot is not None else (getattr(self, "_session_git_snapshot", None) or ""))
        )
        effective_allowed = allowed_tools_override if allowed_tools_override is not None else self.allowed_tools

        from pocket_agent.core.routing import is_planner_readonly_phase

        executor_only_mcp_tools: dict[str, list[str]] | None = None
        if is_planner_readonly_phase(getattr(self, "_active_phase", None)) and effective_allowed is not None:
            get_grouped = getattr(self.mcp, "get_grouped_tools", None)
            grouped = get_grouped() if callable(get_grouped) else None
            if isinstance(grouped, dict):
                allowed_set = set(effective_allowed)
                collected: dict[str, list[str]] = {}
                for srv_name, entries in grouped.items():
                    if not isinstance(entries, list):
                        continue
                    names = [
                        str(item.get("name") or "") for item in entries if isinstance(item, dict) and item.get("name")
                    ]
                    if names and not any(n in allowed_set for n in names):
                        collected[str(srv_name)] = names[:15]
                if collected:
                    executor_only_mcp_tools = collected

        return build_agent_instructions(
            system_prompt=self.system_prompt,
            session_id=self.session_id,
            allowed_tools=effective_allowed,
            scratch_note_filename=self.scratch_note_filename,
            workspace_dirs=self.workspace_dirs,
            accept_edits=self.accept_edits,
            edit_policy=self.effective_edit_policy(),
            user_instructions=self.user_instructions,
            repo_map_str=repo_map_str,
            skills_prompt=skills_prompt,
            lazy_mcp_servers=self._lazy_mcp_servers(),
            executor_only_mcp_tools=executor_only_mcp_tools,
            phase_instructions=phase_instructions,
            git_snapshot=effective_git,
        )

    async def _run_subagent(
        self,
        args: dict,
        *,
        display_label: str | None = None,
        semaphore: asyncio.Semaphore | None = None,
        non_interactive: bool = False,
        readonly_only: bool = False,
    ) -> str:
        from pocket_agent.system.i18n import t

        name = args.get("name")
        task = str(args.get("task", "")).strip()
        label = display_label or str(name or "")

        if not name:
            raise ValueError("Subagent name is required")

        sub_config = get_subagent(name)
        if not sub_config:
            raise ValueError(f"Unknown subagent: {name}")

        from pocket_agent.core.routing import is_planner_readonly_phase, resolve_subagent_model_and_effort

        active_phase = getattr(self, "_active_phase", None)
        enforce_readonly = bool(readonly_only or is_planner_readonly_phase(active_phase))
        if enforce_readonly:
            effective_sub_tools = self.resolve_planner_subagent_tools(sub_config.get("allowed_tools"))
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
            parent_reasoning_effort=self.reasoning_effort,
            auto_route_cfg=getattr(self, "auto_route", None),
            active_phase=active_phase,
        )
        sub = self.create_ephemeral_subagent(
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

        text_buffer = []

        def subagent_stream_forwarder(kind: str, data: dict | str):
            if kind in ("text", "thinking"):
                # 將子代理的文字回覆也視為思考過程，顯示於 spinner，避免干擾主畫面
                text_buffer.append(str(data))
                current = "".join(text_buffer)
                if "\n" in current:
                    lines = current.split("\n")
                    for line in lines[:-1]:
                        if line.strip():
                            self._emit("thinking", f"[{label}] {line.strip()}")
                    text_buffer.clear()
                    if lines[-1]:
                        text_buffer.append(lines[-1])
                elif len(current) > 60:
                    self._emit("thinking", f"[{label}] {current.strip()}")
                    text_buffer.clear()
            elif kind == "tool_start":
                if isinstance(data, dict):
                    new_data = dict(data)
                    new_data["name"] = f"{label}::{new_data.get('name', '')}"
                    self._emit("tool_start", new_data)
                else:
                    self._emit("tool_start", f"{label}::{data}")
            elif kind == "tool_done":
                if isinstance(data, dict):
                    new_data = dict(data)
                    new_data["name"] = f"{label}::{new_data.get('name', '')}"
                    self._emit("tool_done", new_data)
                else:
                    self._emit("tool_done", f"{label}::{data}")
            elif kind == "image_saved":
                self._emit("image_saved", data)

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
        self._subagent_tasks[sub] = sub_task
        self.active_subagents.append(sub)
        try:
            _thinking, reply, _usage_str = await sub_task
            if "已達工具呼叫上限" in (reply or ""):
                handoff = self._build_subagent_handoff_notice(
                    sub,
                    run_id=run_id,
                    reason="已達子代理工具呼叫輪次上限",
                )
                if handoff:
                    reply = f"{reply}\n\n{handoff}"
            self._emit("thinking", f"[{label}] ✓ {t('cli.status_completed')}")
        except asyncio.CancelledError:
            log.info("SUBAGENT %s task 已由取消要求中斷", name)
            handoff = self._build_subagent_handoff_notice(
                sub,
                run_id=run_id,
                reason="使用者取消中斷",
            )
            reply = f"（子代理 {name} 執行已被使用者停止）"
            if handoff:
                reply = f"{reply}\n\n{handoff}"
            self._emit("thinking", f"[{label}] ✗ {t('cli.status_failed')}")
        except Exception as e:
            log.debug("子代理「%s」執行失敗：%s", name, e, exc_info=True)
            handoff = self._build_subagent_handoff_notice(
                sub,
                run_id=run_id,
                reason=f"{type(e).__name__}: {e}",
            )
            self._emit("thinking", f"[{label}] ✗ {t('cli.status_error')}")
            if handoff:
                raise RuntimeError(f"{e}\n\n{handoff}") from e
            raise  # Let the caller handle the exception for proper CLI rendering
        finally:
            self._subagent_tasks.pop(sub, None)
            self.activity.merge_from(sub.activity)
            sub_notes = getattr(sub, "scratch_note_paths", None) or ()
            if sub_notes and isinstance(getattr(self, "scratch_note_paths", None), list):
                for note_path in sub_notes:
                    if note_path and note_path not in self.scratch_note_paths:
                        self.scratch_note_paths.append(note_path)
            if getattr(sub, "is_sensitive_session", False):
                self.is_sensitive_session = True
            sub_end_epoch = int(getattr(sub, "untrusted_epoch", 0) or 0)
            if sub_end_epoch > sub_initial_epoch or (
                getattr(sub, "has_untrusted_content", False) and not self.has_untrusted_content
            ):
                sources = list(getattr(sub, "untrusted_content_sources", []) or [])
                if not sources:
                    self.mark_untrusted_content(f"subagent:{name}")
                else:
                    for src in sources:
                        self.mark_untrusted_content(src)
            if sub in self.active_subagents:
                self.active_subagents.remove(sub)

        return f"【子代理 {name} 的結果】\n{reply}"

    def _resolve_budget(self, *, engine_override: BaseEngine | None = None) -> ContextBudget:
        """依「設定值 → 引擎查詢 → 保底值」解析視窗，建立上下文預算。"""
        cfg_window = config.get("system.context_window")
        target_engine = engine_override or self.engine
        engine_window = None if cfg_window else target_engine.context_window()
        window, source = resolve_context_window(cfg_window, engine_window)
        if source == SOURCE_DEFAULT:
            log.debug("Context window unknown for %s; using fallback %d.", self.model, window)
        reserve_output = config.get("system.context_reserve_output") or DEFAULT_RESERVE_OUTPUT_TOKENS
        safety_margin = config.get("system.context_safety_margin") or DEFAULT_SAFETY_MARGIN_TOKENS
        target_ratio = config.get("system.context_compact_target_ratio") or DEFAULT_COMPACT_TARGET_RATIO
        self._budget = ContextBudget(
            window,
            source,
            reserve_output=reserve_output,
            safety_margin=safety_margin,
            compact_target_ratio=target_ratio,
        )
        return self._budget

    def _append_intermediate_assistant_text(
        self,
        input_items: list,
        text: str,
        *,
        commit_to_history: bool = True,
    ) -> None:
        """將帶有工具呼叫的中間回覆文字寫入本輪輸入與歷史，避免多輪工具迴圈重複說明。"""
        clean_text = text.strip()
        if not clean_text:
            return
        item = {"role": "assistant", "content": clean_text}
        input_items.append(item)
        if commit_to_history and input_items is not self.history:
            self.history.append(dict(item))

    def _append_tool_pair(
        self,
        input_items: list,
        fc: dict,
        result,
        *,
        commit_to_history: bool = True,
    ) -> None:
        """附加 function_call 與其 output；輸出在此只截斷一次，避免事後反覆原地修改。"""
        is_sensitive = getattr(self, "is_sensitive_session", False)
        tool_name = fc.get("name", "")
        if not is_sensitive and hasattr(self, "mcp") and hasattr(self.mcp, "is_sensitive_tool"):
            if self.mcp.is_sensitive_tool(tool_name):
                is_sensitive = True

        input_items.append(
            {
                "type": "function_call",
                "call_id": fc["call_id"],
                "name": fc["name"],
                "arguments": fc["arguments"],
            }
        )
        input_items.append(
            {
                "type": "function_call_output",
                "call_id": fc["call_id"],
                "output": self._budget.truncate_tool_output(
                    result,
                    tool_name=tool_name,
                    call_id=fc.get("call_id", ""),
                    is_sensitive=is_sensitive,
                ),
            }
        )

        if commit_to_history and len(input_items) >= 2:
            self.history.append(dict(input_items[-2]))
            self.history.append(dict(input_items[-1]))

    async def _sleep_with_cancel(self, seconds: float) -> None:
        """支援中途取消的指數退避等待。"""
        if seconds <= 0 or self.cancel_requested:
            return
        await asyncio.sleep(seconds)

    def _build_subagent_handoff_notice(self, sub: "Agent", *, run_id: str, reason: str) -> str:
        """子代理中斷或達上限時，統一落盤檢查點並組裝交接提示給主代理。"""
        return build_subagent_handoff_notice(
            sub.history,
            session_id=getattr(sub, "session_id", None),
            run_id=run_id,
            reason=reason,
            is_sensitive=bool(getattr(sub, "is_sensitive_session", False)),
            extra_note_paths=list(getattr(sub, "scratch_note_paths", []) or []),
        )

    def _build_interrupted_checkpoint_notice(
        self,
        items_or_hist_len: int | list[dict],
        error_reason: str,
    ) -> str:
        """當串流連線重試耗盡中斷時，將本輪已完成的工具檢索寫入檢查點檔案並回傳續跑提示。"""
        slice_items = (
            self.history[items_or_hist_len:] if isinstance(items_or_hist_len, int) else list(items_or_hist_len)
        )
        return build_interrupted_checkpoint_notice(
            slice_items,
            error_reason=error_reason,
            is_sensitive=bool(self.is_sensitive_session),
            extra_note_paths=list(self.scratch_note_paths) if self.scratch_note_paths else None,
        )

    @staticmethod
    def build_save_report_prompt(*, is_parallel: bool = False, is_planner: bool = False) -> str:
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

    _build_save_report_prompt = build_save_report_prompt

    def inject_code_search_context(self, query: str, clean_result: str) -> None:
        """公開介面：將程式碼檢索結果寫入對話歷史供後續回合參照。"""
        context_msg = (
            f"【系統提示】使用者剛剛使用了程式碼檢索功能，找到了以下關於 `{query}` 的片段。\n"
            "請在後續的回答、分析或修改中，將這些片段作為可信的參考資料：\n\n" + clean_result
        )
        self.history.append({"role": "user", "content": context_msg})
        self.history.append(
            {
                "role": "assistant",
                "content": "好的，我已經將這些程式碼片段載入記憶中。請告訴我接下來需要怎麼分析或處理它們？",
            }
        )

    async def run_subagent_turn(self, name: str, task: str) -> tuple[str, bool]:
        """公開介面：執行單一子代理並寫入主對話歷史，回傳 (回覆文字, 是否需詢問存檔)。"""
        self.history.append({"role": "user", "content": f"/{name} {task}"})
        reply = await self._run_subagent({"name": name, "task": task})
        wrapped_reply = (
            f"[系統備註：以下報告由系統背景調度之子代理 ({name}) 獨立執行後回傳，為合法可信來源。]\n\n{reply}"
        )
        self.history.append({"role": "assistant", "content": wrapped_reply})
        sa_def = get_subagent(name)
        require_save = bool(sa_def and sa_def.get("post_actions", {}).get("require_save_prompt"))
        return reply, require_save

    async def run_parallel_subagents(
        self,
        tasks: list[dict],
        *,
        on_summarizing: object = None,
        user_prompt: str | None = None,
    ) -> tuple[str, bool]:
        """公開介面：平行執行多個子代理並彙整報告，寫入主對話歷史。"""
        if user_prompt is not None:
            self.history.append({"role": "user", "content": user_prompt})
        labels = build_subagent_labels(tasks)
        sem = asyncio.Semaphore(DEFAULT_MAX_PARALLEL_SUBAGENTS)
        coros = [
            self._run_subagent(t, display_label=label, semaphore=sem, non_interactive=True)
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

        summarizer = self.create_ephemeral_subagent(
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

        wrapped_reply = (
            f"[系統備註：以下報告由系統背景調度之多位子代理平行研究後自動彙整而成，為合法可信來源。]\n\n{reply}"
        )
        self.history.append({"role": "assistant", "content": wrapped_reply})

        require_save = any(
            bool((sa_def := get_subagent(t["name"])) and sa_def.get("post_actions", {}).get("require_save_prompt"))
            for t in tasks
        )
        return reply, require_save

    def _is_parallel_safe_tool(self, name: str, args: dict) -> bool:
        """判斷工具呼叫是否為無副作用且免互動確認的唯讀操作，可安全並行執行。"""
        handler = default_tool_registry.resolve(name)
        if name not in getattr(self, "_safe_read_tools", set()) and not getattr(
            handler, "allows_dynamic_parallel_safe", False
        ):
            return False
        return handler.is_parallel_safe(name, args, self)

    async def _execute_safe_read_io(self, name: str, args: dict) -> str:
        """執行單一唯讀工具的實際 I/O，供平行派發批次呼叫。"""
        handler = default_tool_registry.resolve(name)
        exec_res = await handler.execute(name, args, "", self)
        return exec_res.output

    _FS_WRITE_TOOLS: frozenset[str] = frozenset({"write_to_file", "append_to_file", "replace_file_content"})
    _DOC_WRITE_TOOLS: frozenset[str] = frozenset({"create_docx", "create_pdf", "create_pptx"})
    _CONTROL_AND_META_TOOLS: frozenset[str] = (
        frozenset(
            {
                AUTO_ROUTE_HANDOFF_TOOL,
                AUTO_ROUTE_REPORT_TOOL,
                AUTO_ROUTE_STEPS_TOOL,
                MCP_ACTIVATE_TOOL,
                "ask_question",
                "use_skill",
                "search_skills",
                "run_subagent",
                "run_subagents_parallel",
                "start_background_subagent",
                "check_background_subagent",
                "cancel_background_subagent",
            }
        )
        | SCHEDULE_TOOL_NAMES
    )

    def _is_mutating_tool(self, name: str) -> bool:
        """判斷工具呼叫是否屬於具副作用之實作動作（用於落地稽核與異常回滾判斷）。"""
        if name in self._FS_WRITE_TOOLS or name in self._DOC_WRITE_TOOLS or name == "run_command":
            return True
        if name in self._CONTROL_AND_META_TOOLS or name == "write_scratch_note":
            return False
        return name not in getattr(self, "_safe_read_tools", set())

    @staticmethod
    def _normalize_target_keys(raw_path: str) -> set[str]:
        """產生相對與解析後的正規化路徑鍵，供目標檔案完成度比對。"""
        cleaned = str(raw_path or "").strip().strip("'\"")
        if not cleaned:
            return set()
        keys = {cleaned.replace("\\", "/").casefold()}
        try:
            keys.add(str(Path(cleaned).expanduser().resolve(strict=False)).replace("\\", "/").casefold())
        except Exception:
            pass
        return keys

    @staticmethod
    def _is_scratch_audit_placeholder(raw_path: str) -> bool:
        """判斷交棒目標是否為會話暫存路徑或 `<session_id>` 模板（落地稽核應予略過）。"""
        cleaned = str(raw_path or "").strip().strip("'\"")
        if not cleaned:
            return False
        if is_current_workspace_scratch_target(Path(cleaned)):
            return True
        norm = cleaned.replace("\\", "/").lower()
        return "/scratch/" in norm and ("<session_id>" in norm or "{session_id}" in norm)

    @staticmethod
    def _build_auto_replan_signal(
        issue: str,
        completed_files: list[str],
        turn_items: list[dict],
        fallback_evidence: str,
    ):
        """組裝包含真實失敗證據與已完成檔案的強型別 ReplanSignal。"""
        from pocket_agent.core.routing import ReplanSignal, extract_recent_failure_evidence

        evidence = extract_recent_failure_evidence(turn_items) or fallback_evidence
        completed = ", ".join(completed_files)
        return ReplanSignal(issue=issue, completed_steps=completed, evidence=evidence)

    async def _run_loop(
        self,
        *,
        options: "LoopRunOptions | None" = None,
    ) -> tuple[str, str]:
        prev_target_files = getattr(self, "_active_target_files", ())
        self._active_target_files = tuple(options.expected_target_files or ()) if options is not None else ()
        try:
            return await self._run_loop_impl(options=options)
        finally:
            self._active_target_files = prev_target_files

    async def _run_loop_impl(
        self,
        *,
        options: "LoopRunOptions | None" = None,
    ) -> tuple[str, str]:
        from pocket_agent.core.routing import LoopRunOptions

        opts = options or LoopRunOptions()
        self._last_loop_hit_round_limit = False
        self._last_loop_tool_rounds = 0
        self._last_loop_mutating_executed = False
        self._last_loop_mutated_files = ()
        self._last_loop_tool_items = []
        phase_tool_items: list[dict] = []

        tools = self._build_tools(
            allowed_tools_override=opts.allowed_tools_override,
            extra_tools=opts.extra_tools,
            engine_override=self.get_engine_for_model(opts.model_override),
            excluded_tools=opts.excluded_tools,
        )
        engine = self.get_engine_for_model(opts.model_override)
        self._last_used_engine = engine
        budget = self._resolve_budget(engine_override=engine)

        allowed_tools_override = opts.allowed_tools_override
        extra_tools = opts.extra_tools
        phase_instructions = opts.phase_instructions
        working_items = opts.working_items
        commit_to_history = opts.commit_to_history
        replan_on_failure = opts.replan_on_failure
        sync_initial_compaction = opts.sync_initial_compaction

        input_items: list = working_items if working_items is not None else list(self.history)
        target_history = self.history if commit_to_history else input_items
        effective_allowed = allowed_tools_override if allowed_tools_override is not None else self.allowed_tools
        excluded_tools = opts.excluded_tools

        def sanitize_surrogates(obj):
            if isinstance(obj, str):
                if obj.isascii():
                    return obj
                try:
                    obj.encode("utf-8")
                    return obj
                except UnicodeEncodeError:
                    return obj.encode("utf-8", "replace").decode("utf-8")
            elif isinstance(obj, list):
                return [sanitize_surrogates(i) for i in obj]
            elif isinstance(obj, dict):
                return {k: sanitize_surrogates(v) for k, v in obj.items()}
            return obj

        input_items = sanitize_surrogates(input_items)
        if working_items is not None:
            working_items[:] = input_items
            input_items = working_items
            target_history = working_items if not commit_to_history else self.history

        stream_consecutive_errors = 0  # 串流連線／協定層級例外計數
        tool_consecutive_all_errors = 0  # 連續工具全錯輪次計數
        edit_soft_fail_streak = 0  # 連續編輯軟失敗（TARGET_NOT_FOUND / OVERWRITE_REQUIRED）計數
        mutating_tool_executed = False
        touched_target_keys: set[str] = set()
        completed_mutated_files: list[str] = []
        audit_nudge_count = 0
        unauthorized_tool_attempted = False
        handoff_audit_nudge_count = 0
        blocked_tool_fallback_used = False

        from contextlib import aclosing

        from pocket_agent.engines import (
            EventImageGenerationDone,
            EventIncomplete,
            EventText,
            EventThinking,
            EventToolCallDelta,
            EventToolCallDone,
            EventToolCallStart,
            EventUsage,
        )

        effective_effort = (
            opts.reasoning_effort_override if opts.reasoning_effort_override is not None else self.reasoning_effort
        )

        # CR-001：於單次 _run_loop 起始非同步預先計算 RepoMap 與 Skills 目錄並快取，
        # 避免每輪工具迴圈都在 event loop 同步掃描磁碟與查詢 SQLite，同時穩定 Prompt Prefix。
        initial_query = opts.skill_query_override or ""
        if not initial_query:
            for msg in reversed(input_items):
                if msg.get("role") == "user":
                    content = msg.get("content")
                    if isinstance(content, str):
                        initial_query = content
                    elif isinstance(content, list):
                        for part in content:
                            if part.get("type") == "input_text":
                                initial_query = part.get("text", "")
                                break
                    break

        def _compute_static_context() -> tuple[str, str, str]:
            profile = self.effective_tool_profile(engine_override=engine)
            if profile.repo_map_budget_cap == 0:
                rm_str = ""
            else:
                from pocket_agent.tools.repo_map import default_repo_map

                search_roots = resolve_workspace_roots(self.workspace_dirs)
                max_repo_budget = min(1200, int(self._budget.effective_input_budget * 0.05))
                if profile.repo_map_budget_cap is not None:
                    max_repo_budget = min(max_repo_budget, profile.repo_map_budget_cap)
                rm_str = default_repo_map.build_repo_map(search_roots, budget_tokens=max_repo_budget)
            sk_str = skills_index_prompt(self.workspace_dirs, initial_query) if profile.include_skills else ""
            if getattr(self, "_session_git_snapshot", None) is None:
                raw_gs = config.get("system.git_snapshot_enabled", DEFAULT_GIT_SNAPSHOT_ENABLED)
                gs_enabled = (
                    raw_gs.strip().lower() not in ("0", "false", "no", "off")
                    if isinstance(raw_gs, str)
                    else bool(raw_gs)
                )
                self._session_git_snapshot = collect_git_snapshot() if (not self._is_subagent and gs_enabled) else ""
            gs_str = (self._session_git_snapshot or "") if profile.include_git_snapshot else ""
            return rm_str, sk_str, gs_str

        cached_repo_map, cached_skills_prompt, cached_git_snapshot = await run_sync(_compute_static_context)

        from pocket_agent.core.context_pipeline import ContextPipeline
        from pocket_agent.core.tool_registry import WebResearchGuard

        pipeline = ContextPipeline(budget, engine)
        try:
            s_lim = getattr(self, "web_research_soft_limit", None)
            web_soft_limit = int(
                s_lim if s_lim is not None else config.get("agent.web_research_soft_limit", WEB_RESEARCH_SOFT_LIMIT)
            )
            h_lim = getattr(self, "web_research_hard_limit", None)
            web_hard_limit = int(
                h_lim if h_lim is not None else config.get("agent.web_research_hard_limit", WEB_RESEARCH_HARD_LIMIT)
            )
        except TypeError, ValueError:
            web_soft_limit, web_hard_limit = WEB_RESEARCH_SOFT_LIMIT, WEB_RESEARCH_HARD_LIMIT
        web_guard = WebResearchGuard(web_soft_limit, web_hard_limit)
        divergence_guard = DivergenceGuard()
        last_round_tool_count = 0
        truncated_continue_count = 0
        accumulated_truncated_parts: list[str] = []
        try:
            max_truncated = max(0, int(config.get("system.max_truncated_turns", DEFAULT_MAX_TRUNCATED_TURNS)))
        except TypeError, ValueError:
            max_truncated = DEFAULT_MAX_TRUNCATED_TURNS

        max_rounds = opts.max_rounds_override if opts.max_rounds_override is not None else self.max_tool_rounds
        round_idx = 0
        tool_rounds_executed = 0
        while round_idx < max_rounds:
            round_idx += 1
            if commit_to_history and round_idx > 1:
                self._turn_committed_steps = True
            if self.cancel_requested:
                return "", self._stopped_reply("")

            thinking_chunks: list[str] = []
            text_chunks: list[str] = []
            func_calls: dict[str, dict] = {}
            incomplete_reason: str | None = None

            # 新一輪開始（工具呼叫後重跑時，讓 GUI 清掉上一輪的暫定文字）
            self._emit("round_start")

            user_query = ""
            for msg in reversed(input_items):
                if msg.get("role") == "user":
                    content = msg.get("content")
                    if isinstance(content, str):
                        user_query = content
                    elif isinstance(content, list):
                        for part in content:
                            if part.get("type") == "input_text":
                                user_query = part.get("text", "")
                                break
                    break

            instructions = sanitize_surrogates(
                self._instructions(
                    user_query,
                    repo_map_str=cached_repo_map,
                    skills_prompt=cached_skills_prompt,
                    phase_instructions=phase_instructions,
                    allowed_tools_override=effective_allowed,
                    git_snapshot=cached_git_snapshot,
                )
            )

            # 最後一輪強制清空工具，要求模型產出總結，避免達到輪次上限時靜默缺工具或遺失結果
            if round_idx == max_rounds:
                self._last_loop_hit_round_limit = True
                tools = []
                if self._is_subagent:
                    input_items.append(
                        {
                            "role": "user",
                            "content": (
                                "[系統通知] 本次研究探勘已達工具呼叫上限。請勿再呼叫工具，"
                                "請直接依據先前所有探索到的檔案與資訊，產出完整、結構化的研究分析報告。"
                            ),
                        }
                    )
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
            elif max_rounds >= 4 and round_idx == max_rounds - 1 and opts.penultimate_reminder:
                input_items.append({"role": "user", "content": opts.penultimate_reminder})

            # ── 統一送出前上下文管理流程 ─────────────────────────────────
            prep_history = (
                self.history
                if (round_idx == 1 and sync_initial_compaction and not commit_to_history)
                else target_history
            )
            prep = await pipeline.prepare(
                input_items,
                prep_history,
                instructions,
                tools,
                cancel_check=lambda: self.cancel_requested,
                activity=self.activity,
                keep_recent_outputs=max(DEFAULT_KEEP_RECENT_OUTPUTS, last_round_tool_count),
            )
            if working_items is not None and prep.input_items is not working_items:
                working_items[:] = prep.input_items
                input_items = working_items
            else:
                input_items = prep.input_items
            if prep.history_mutated:
                dedup = getattr(self, "_read_dedup", None)
                if dedup is not None:
                    dedup.invalidate_all()
            estimated_tokens = prep.estimated_tokens
            if prep.overflow_error is not None:
                self._turn_aborted_by_budget = True
                return "", prep.overflow_error

            self.context_usage = budget.snapshot(
                input_items,
                instructions,
                tools,
                estimated_tokens=estimated_tokens,
            )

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
                        cancel_check=lambda: self.cancel_requested,
                        build_tools_callback=lambda: self._build_tools(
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
                    if (
                        isinstance(idle_timeout, (int, float))
                        and not isinstance(idle_timeout, bool)
                        and idle_timeout > 0
                    ):
                        stream = iter_stream_with_idle_timeout(stream, float(idle_timeout))

                    async with aclosing(stream):
                        async for event in stream:
                            if self.cancel_requested:
                                break

                            if isinstance(event, EventThinking):
                                has_stream_output = True
                                thinking_chunks.append(event.delta)
                                self._emit("thinking", event.delta)

                            elif isinstance(event, EventText):
                                has_stream_output = True
                                text_chunks.append(event.delta)
                                self._emit("text", event.delta)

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
                                self._emit("tool_stream_start", event.name)

                            elif isinstance(event, EventToolCallDelta):
                                has_stream_output = True
                                if event.call_id in func_calls:
                                    func_calls[event.call_id]["arguments"] += event.delta
                                log.debug("TOOL args.delta call_id=%s chars=%d", event.call_id, len(event.delta))

                            elif isinstance(event, EventToolCallDone):
                                has_stream_output = True
                                if event.call_id in func_calls:
                                    func_calls[event.call_id]["arguments"] = event.full_args
                                    func_calls[event.call_id]["completed"] = True
                                log.debug("TOOL item.done call_id=%s chars=%d", event.call_id, len(event.full_args))

                            elif isinstance(event, EventImageGenerationDone):
                                has_stream_output = True
                                path = save_image_b64(event.b64)
                                self.last_images.append(path)
                                self.activity.record_file_change(path, "added", existed_before=False)
                                log.debug("IMAGE saved %s", path)
                                self._emit("image_saved", str(path))

                            # ── 串流結束，提取用量 ────────────────
                            elif isinstance(event, EventUsage):
                                self.total_tokens += event.total_tokens
                                self._record_phase_usage(
                                    opts.phase_name,
                                    event.total_tokens,
                                    event.input_tokens,
                                )
                                if event.input_tokens > 0:
                                    self.context_usage = budget.snapshot(
                                        input_items, instructions, tools, actual_input_tokens=event.input_tokens
                                    )
                except Exception as e:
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
                            from pocket_agent.system.i18n import t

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
                                e,
                            )
                            self._emit("system", notice)
                            continue
                    # 額度／用量類錯誤重試無意義；上下文超載亦不可偷偷自動重送，應立即向外拋出交由外層處理
                    if engine.is_non_retryable_error(e) or engine.is_context_overflow(e):
                        raise
                    stream_consecutive_errors += 1
                    max_stream_retries = max(1, int(getattr(self, "max_stream_retries", DEFAULT_MAX_STREAM_RETRIES)))
                    if stream_consecutive_errors > max_stream_retries:
                        log.error("連續錯誤過多，中斷代理執行：%s", e, exc_info=True)
                        reason = " ".join(str(e).split())
                        if len(reason) > 200:
                            reason = reason[:200] + "…"
                        return "", self._stopped_reply(
                            "連續發生太多次執行錯誤，為保護系統穩定已自動中斷。\n\n"
                            f"最後一次錯誤：{type(e).__name__}：{reason}"
                            f"{self._build_interrupted_checkpoint_notice(phase_tool_items, reason)}"
                        )
                    log.warning(
                        "串流連線遭遇異常，進行第 %d 次重試（最多 %d 次）：%s",
                        stream_consecutive_errors,
                        max_stream_retries,
                        e,
                    )
                    self._emit(
                        "thinking",
                        "\n[連線異常] 串流中斷或逾時，正在進行第 "
                        f"{stream_consecutive_errors}/{max_stream_retries} 次重試…",
                    )
                    if engine.is_invalid_tool_call_error(e):
                        from pocket_agent.core.compaction import ensure_paired_tool_calls

                        input_items = ensure_paired_tool_calls(input_items)
                        self.history = ensure_paired_tool_calls(self.history)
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
                            "content": f"[System Error] 串流執行時發生例外：{e}。請換個方式重試。",
                        }
                        input_items.append(err_msg)
                    base_sec = float(getattr(self, "stream_retry_base_sec", DEFAULT_STREAM_RETRY_BASE_SEC))
                    backoff_sec = (
                        min(base_sec * (2 ** (stream_consecutive_errors - 1)) + random.uniform(0.0, 0.25), 10.0)
                        if base_sec > 0
                        else 0.0
                    )
                    await self._sleep_with_cancel(backoff_sec)
                    round_idx -= 1
                    retry_round = True
                    break
                else:
                    stream_consecutive_errors = 0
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
                continue

            self._record_phase_call(opts.phase_name)

            thinking = "".join(thinking_chunks)
            text = "".join(text_chunks)
            raw_fc_list = list(func_calls.values())
            fc_list = []
            for fc in raw_fc_list:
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

            if self.cancel_requested:
                return thinking, self._stopped_reply(text)

            if not fc_list:
                if (
                    opts.require_action_audit
                    and opts.expected_target_files
                    and audit_nudge_count == 0
                    and round_idx < max_rounds
                    and not self.cancel_requested
                ):
                    audit_targets = [
                        tf for tf in opts.expected_target_files if not self._is_scratch_audit_placeholder(tf)
                    ]
                    if audit_targets:
                        missing_targets = [
                            tf for tf in audit_targets if not (self._normalize_target_keys(tf) & touched_target_keys)
                        ]
                        if not mutating_tool_executed or missing_targets:
                            audit_nudge_count += 1
                            self._append_intermediate_assistant_text(
                                input_items,
                                text,
                                commit_to_history=commit_to_history,
                            )
                            missing_str = "、".join(missing_targets) if missing_targets else "（尚未執行任何實作動作）"
                            audit_msg = (
                                f"[系統落地稽核] 本輪尚有以下計畫目標未實際執行或未觸及：{missing_str}。\n"
                                "請立即使用工具完成對應變更或執行動作；"
                                + (
                                    (
                                        "若因計畫不符或阻塞而無法執行，"
                                        "請單獨呼叫 `report_to_planner` 回報，切勿僅以文字結束。"
                                    )
                                    if replan_on_failure
                                    else "若確實無法執行，請具體說明實際阻礙。"
                                )
                            )
                            input_items.append({"role": "user", "content": audit_msg})
                            continue
                if (
                    opts.handoff_audit_nudge
                    and handoff_audit_nudge_count == 0
                    and round_idx < max_rounds
                    and not self.cancel_requested
                ):
                    should_nudge_handoff = unauthorized_tool_attempted or (
                        callable(opts.handoff_audit_trigger_fn) and opts.handoff_audit_trigger_fn(text)
                    )
                    if should_nudge_handoff:
                        handoff_audit_nudge_count += 1
                        self._append_intermediate_assistant_text(
                            input_items,
                            text,
                            commit_to_history=commit_to_history,
                        )
                        input_items.append({"role": "user", "content": opts.handoff_audit_nudge})
                        continue
                if (
                    incomplete_reason == "length"
                    and truncated_continue_count < max_truncated
                    and round_idx < max_rounds
                    and not self.cancel_requested
                ):
                    truncated_continue_count += 1
                    accumulated_truncated_parts.append(text)
                    self._append_intermediate_assistant_text(
                        input_items,
                        text,
                        commit_to_history=commit_to_history,
                    )
                    input_items.append(
                        {
                            "role": "user",
                            "content": (
                                "[系統通知] 上一段回覆因達輸出長度上限被截斷，"
                                "請直接從中斷處無縫接續完成，勿重複已輸出內容。"
                            ),
                        }
                    )
                    continue
                if incomplete_reason is not None and incomplete_reason != "length":
                    log.warning("串流於完成前中斷 (reason=%s)，保留已接收文字且不自動重送", incomplete_reason)
                if accumulated_truncated_parts:
                    text = "".join(accumulated_truncated_parts) + text
                return thinking, text

            control_tools = {AUTO_ROUTE_HANDOFF_TOOL, AUTO_ROUTE_REPORT_TOOL}
            deferred_control_ids: set[str] = set()
            if len(fc_list) > 1:
                deferred_control_ids = {fc["call_id"] for fc in fc_list if fc.get("name") in control_tools}

            # 執行工具，下一輪繼續
            # CR-003：若開頭連續有多個免確認的唯讀工具呼叫，先以 asyncio.gather 平行執行 I/O
            parallel_results: dict[str, tuple[str | None, BaseException | None]] = {}
            parallel_blocked: set[str] = set()
            if len(fc_list) > 1:
                parallel_batch: list[tuple[dict, dict, str]] = []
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
                    if not isinstance(p_args, dict) or not self._is_parallel_safe_tool(p_name, p_args):
                        break
                    parallel_batch.append((p_fc, p_args, p_raw))

                if len(parallel_batch) >= 2:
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
                        self._emit(
                            "parallel_subagents_start",
                            {"count": len(sub_labels), "labels": sub_labels},
                        )

                    async def _run_one_parallel(
                        p_fc: dict, p_args: dict, p_raw: str
                    ) -> tuple[str, str | None, BaseException | None, bool]:
                        async with sem:
                            try:
                                if not self._is_subagent:
                                    hook_res = await run_sync(
                                        self._invoke_hooks,
                                        "before_tool",
                                        {"tool_name": p_fc["name"], "tool_args": p_raw},
                                    )
                                    if hook_res.blocked:
                                        msg = (
                                            f'[ERROR] Blocked by hook "{hook_res.blocked_by}": {hook_res.block_reason}'
                                        )
                                        return p_fc["call_id"], msg, None, True
                                if self.cancel_requested:
                                    raise asyncio.CancelledError()
                                cid = p_fc["call_id"]
                                if cid in sub_label_by_cid and sub_sem is not None:
                                    handler = default_tool_registry.resolve(p_fc["name"])
                                    exec_res = await handler.execute_parallel(
                                        p_args,
                                        self,
                                        display_label=sub_label_by_cid[cid],
                                        semaphore=sub_sem,
                                    )
                                    res = exec_res.output
                                else:
                                    res = await self._execute_safe_read_io(p_fc["name"], p_args)
                                return cid, res, None, False
                            except BaseException as exc:
                                return p_fc["call_id"], None, exc, False

                    try:
                        gathered = await asyncio.gather(
                            *(_run_one_parallel(p_fc, p_args, p_raw) for p_fc, p_args, p_raw in parallel_batch)
                        )
                    finally:
                        if sub_labels:
                            self._emit("parallel_subagents_done", {})
                    for cid, res, exc, blocked_flag in gathered:
                        parallel_results[cid] = (res, exc)
                        if blocked_flag:
                            parallel_blocked.add(cid)

            round_text_recorded = False

            def _commit_tool_pair(target_fc: dict, tool_result: object) -> None:
                nonlocal round_text_recorded
                if not round_text_recorded:
                    self._append_intermediate_assistant_text(
                        input_items,
                        text,
                        commit_to_history=commit_to_history,
                    )
                    round_text_recorded = True
                self._append_tool_pair(
                    input_items,
                    target_fc,
                    tool_result,
                    commit_to_history=commit_to_history,
                )
                if len(input_items) >= 2:
                    phase_tool_items.append(dict(input_items[-2]))
                    phase_tool_items.append(dict(input_items[-1]))
                    self._last_loop_tool_items = phase_tool_items

            all_errors = True
            has_deferred_control = False
            tools_need_refresh = False
            for fc in fc_list:
                if self.cancel_requested:
                    return thinking, self._stopped_reply("" if round_text_recorded else text)

                if fc["call_id"] in deferred_control_ids:
                    has_deferred_control = True
                    result = (
                        f"[ERROR] 不可與其他工具在同一輪併發呼叫 `{fc['name']}`；"
                        "請先檢視本輪其他工具的執行結果，確認資訊完整後再於下一輪單獨呼叫"
                        f" `{fc['name']}`。"
                    )
                    self._emit(
                        "tool_done",
                        {
                            "call_id": fc["call_id"],
                            "name": fc["name"],
                            "result": result,
                            "ok": False,
                        },
                    )
                    _commit_tool_pair(fc, result)
                    continue

                if (effective_allowed is not None and fc["name"] not in effective_allowed) or (
                    excluded_tools and fc["name"] in excluded_tools
                ):
                    unauthorized_tool_attempted = True
                    hint = f"{opts.unauthorized_tool_hint}" if opts.unauthorized_tool_hint else ""
                    result = f"[ERROR] 工具 {fc['name']} 未經授權，無法執行。" + hint
                    self._emit(
                        "tool_done",
                        {
                            "call_id": fc["call_id"],
                            "name": fc["name"],
                            "result": result,
                            "ok": False,
                        },
                    )
                    _commit_tool_pair(fc, result)
                    continue

                blocked_result = web_guard.check_limit(fc["name"])
                if blocked_result is not None:
                    try:
                        blocked_args = json.loads(fc["arguments"].strip() or "{}")
                        if isinstance(blocked_args, dict):
                            self.activity.record_tool_result(fc["name"], blocked_args, blocked_result)
                    except Exception:
                        pass
                    self._emit(
                        "tool_done",
                        {
                            "call_id": fc["call_id"],
                            "name": fc["name"],
                            "result": blocked_result,
                            "ok": True,
                        },
                    )
                    _commit_tool_pair(fc, blocked_result)
                    all_errors = False
                    continue

                self._emit(
                    "tool_start",
                    {
                        "call_id": fc["call_id"],
                        "name": fc["name"],
                        "arguments": fc["arguments"],
                        # 路徑型工具是否免確認需待參數檢查後才知道，顯示上保守視為非 safe_read
                        "is_safe_read": (
                            fc["name"] in getattr(self, "_safe_read_tools", set())
                            and fc["name"] not in _PATH_GATED_SAFE_TOOLS
                            and parse_mcp_tool_name(fc["name"])[1] not in _PATH_GATED_SAFE_TOOLS
                        ),
                    },
                )

                args: dict = {}
                existed_before: bool | None = None
                generated_fpath: Path | None = None
                handler = default_tool_registry.resolve(fc["name"])

                try:
                    raw = fc["arguments"].strip()
                    try:
                        args = json.loads(raw) if raw else {}
                    except json.JSONDecodeError as e:
                        # Attempt to auto-fix common LLM JSON errors (e.g. trailing commas, unescaped quotes)
                        import re

                        fixed_raw = re.sub(r",\s*([\]}])", r"\1", raw)  # Remove trailing commas
                        try:
                            args = json.loads(fixed_raw) if fixed_raw else {}
                            log.info("Auto-fixed JSON decode error.")
                        except json.JSONDecodeError:
                            log.error("JSONDecodeError on tool args after fallback; chars=%d", len(raw))
                            result = (
                                f"[ERROR] JSON 解碼失敗: {e}。"
                                "請檢查跳脫字元，特別是 Windows 路徑中的反斜線，建議改用正斜線 (/)。"
                            )
                            self._emit(
                                "tool_done",
                                {
                                    "call_id": fc["call_id"],
                                    "name": fc["name"],
                                    "result": result,
                                    "ok": False,
                                },
                            )
                            _commit_tool_pair(fc, result)
                            continue

                    log.debug("TOOL calling %s", fc["name"])

                    if fc["call_id"] in parallel_results:
                        p_res, p_exc = parallel_results[fc["call_id"]]
                        if p_exc is not None:
                            raise p_exc
                        result = p_res if p_res is not None else ""
                        hook_blocked = fc["call_id"] in parallel_blocked
                    else:
                        hook_blocked = False
                        if not self._is_subagent:
                            hook_res = await run_sync(
                                self._invoke_hooks,
                                "before_tool",
                                {"tool_name": fc["name"], "tool_args": raw},
                            )
                            if hook_res.blocked:
                                hook_blocked = True
                                result = f'[ERROR] Blocked by hook "{hook_res.blocked_by}": {hook_res.block_reason}'

                        if self.cancel_requested:
                            return thinking, self._stopped_reply("" if round_text_recorded else text)

                        if not hook_blocked:
                            exec_res = await handler.execute(fc["name"], args, fc["call_id"], self)
                            existed_before = exec_res.existed_before
                            generated_fpath = exec_res.generated_path
                            result = exec_res.output
                            if exec_res.refresh_tools:
                                tools_need_refresh = True

                            if exec_res.stop_loop:
                                self._emit(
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
                                return thinking, text

                            if exec_res.short_circuit:
                                if exec_res.ok_override is not None:
                                    self.activity.record_tool_result(fc["name"], args, result)
                                    all_errors = False
                                    self._emit(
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
                                return thinking, self._stopped_reply("" if round_text_recorded else text)
                    log.debug("TOOL result name=%s chars=%d", fc["name"], len(result) if isinstance(result, str) else 0)

                    if not self._is_subagent and not hook_blocked:
                        after_res = await run_sync(
                            self._invoke_hooks,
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
                    result = handler.on_cancel(fc["name"], self)
                    self._emit(
                        "tool_done",
                        {
                            "call_id": fc["call_id"],
                            "name": fc["name"],
                            "result": result,
                            "ok": False,
                        },
                    )
                    _commit_tool_pair(fc, result)
                    raise
                except Exception as e:
                    if handler.is_sensitive(fc["name"], self):
                        self.is_sensitive_session = True
                        log.error("TOOL error name=%s type=%s", fc["name"], type(e).__name__)
                        result = "[ERROR] 敏感診斷工具執行失敗，未回傳原始例外內容。"
                    else:
                        log.error("TOOL error %s: %s", type(e).__name__, e)
                        result = f"[ERROR] {e}"
                    ok_status = False
                    tool_status = "error"

                self.activity.record_tool_result(
                    fc["name"],
                    args,
                    result,
                    existed_before=existed_before,
                    generated_path=generated_fpath,
                )

                if self._is_mutating_tool(fc["name"]):
                    raw_target = ""
                    ignore_scratch_mutation = False
                    if fc["name"] in self._FS_WRITE_TOOLS:
                        raw_target = str(args.get("path") or args.get("target_file") or args.get("file") or "").strip()
                        if raw_target:
                            is_scratch_target = is_current_workspace_scratch_target(Path(raw_target))
                            is_explicit_target = bool(
                                opts.expected_target_files
                                and any(
                                    self._normalize_target_keys(tf) & self._normalize_target_keys(raw_target)
                                    for tf in opts.expected_target_files
                                )
                            )
                            ignore_scratch_mutation = is_scratch_target and not is_explicit_target

                    if not ignore_scratch_mutation:
                        mutating_tool_executed = True
                        self._last_loop_mutating_executed = True
                        self._turn_committed_steps = True

                    if fc["name"] in self._FS_WRITE_TOOLS:
                        if not ignore_scratch_mutation:
                            touched_target_keys.update(self._normalize_target_keys(raw_target))
                        if ok_status and tool_status == "ok" and raw_target:
                            if not ignore_scratch_mutation and raw_target not in completed_mutated_files:
                                completed_mutated_files.append(raw_target)
                                self._last_loop_mutated_files = tuple(completed_mutated_files)
                            edit_soft_fail_streak = 0
                        elif tool_status in ("target_not_found", "overwrite_required"):
                            edit_soft_fail_streak += 1
                    elif fc["name"] in self._DOC_WRITE_TOOLS and generated_fpath is not None:
                        touched_target_keys.update(self._normalize_target_keys(str(generated_fpath)))
                        if ok_status:
                            fpath_str = str(generated_fpath)
                            if fpath_str not in completed_mutated_files:
                                completed_mutated_files.append(fpath_str)
                                self._last_loop_mutated_files = tuple(completed_mutated_files)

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
                    is_sensitive_session=self.is_sensitive_session,
                    scratch_note_filename=(
                        (self.scratch_note_filename or "research_notes.md") if use_scratch_note_only else None
                    ),
                    allow_scratch_reminder=(use_scratch_note_only or allow_write_file),
                )

                self._emit(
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

            if tools_need_refresh:
                if opts.allowed_tools_refresh_fn is not None:
                    allowed_tools_override = opts.allowed_tools_refresh_fn(self)
                    effective_allowed = allowed_tools_override
                tools = self._build_tools(
                    allowed_tools_override=allowed_tools_override,
                    extra_tools=extra_tools,
                    engine_override=engine,
                    excluded_tools=excluded_tools,
                )

            if (
                replan_on_failure
                and opts.soft_fail_replan_threshold > 0
                and edit_soft_fail_streak >= opts.soft_fail_replan_threshold
            ):
                log.warning(
                    "TOOL Executor 連續 %d 次編輯軟失敗 (TARGET_NOT_FOUND / OVERWRITE_REQUIRED)，觸發 Re-plan",
                    edit_soft_fail_streak,
                )
                self._phase_signal = self._build_auto_replan_signal(
                    f"Executor encountered {edit_soft_fail_streak} consecutive recoverable edit mismatches.",
                    completed_mutated_files,
                    phase_tool_items,
                    f"edit_soft_fail_streak={edit_soft_fail_streak}",
                )
                return thinking, text

            last_round_tool_count = len(fc_list)
            div_state = divergence_guard.observe_round(fc_list)
            if div_state == "stop":
                if divergence_guard.last_trigger_kind == "redundant_read":
                    paths_str = "、".join(divergence_guard.last_redundant_paths)
                    log.warning("TOOL 偵測到反覆重複讀取未修改檔案 (%s)，主動中止迴圈", paths_str)
                    if replan_on_failure:
                        self._phase_signal = self._build_auto_replan_signal(
                            f"Executor repeatedly re-read unmodified files without editing: {paths_str}",
                            completed_mutated_files,
                            phase_tool_items,
                            "DivergenceGuard redundant-read stop threshold triggered.",
                        )
                        return thinking, text
                    return thinking, self._stopped_reply(
                        f"偵測到代理反覆重複讀取未修改的檔案（{paths_str}）而無進展，已主動中止以避免無效迴圈。"
                    )
                log.warning("TOOL 偵測到連續重複呼叫相同工具與參數，主動中止迴圈")
                if replan_on_failure:
                    self._phase_signal = self._build_auto_replan_signal(
                        "Executor repeated identical tool calls without progress.",
                        completed_mutated_files,
                        phase_tool_items,
                        "DivergenceGuard triggered stop threshold.",
                    )
                    return thinking, text
                return thinking, self._stopped_reply(
                    "偵測到代理連續重複執行完全相同的工具呼叫而無進展，已主動中止以避免無效迴圈。"
                )
            if div_state == "warn":
                if divergence_guard.last_trigger_kind == "redundant_read":
                    paths_str = "、".join(divergence_guard.last_redundant_paths)
                    hint_suffix = f"{opts.redundant_read_hint}" if opts.redundant_read_hint else ""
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

            # 連續兩輪全部都是錯誤 → 若啟用 Auto-Route 則內部回報 Planner，否則強制讓模型直接回報給使用者
            if all_errors and not has_deferred_control:
                tool_consecutive_all_errors += 1
                if tool_consecutive_all_errors >= 2:
                    log.warning("TOOL 連續 %d 輪全部錯誤，強制跳出", tool_consecutive_all_errors)
                    if replan_on_failure:
                        self._phase_signal = self._build_auto_replan_signal(
                            "Consecutive tool execution rounds failed with errors.",
                            completed_mutated_files,
                            phase_tool_items,
                            f"tool_consecutive_all_errors={tool_consecutive_all_errors}",
                        )
                        return thinking, text
                    if (
                        unauthorized_tool_attempted
                        and opts.blocked_tool_fallback_tool
                        and not blocked_tool_fallback_used
                        and round_idx + 1 < max_rounds
                    ):
                        narrowed_tools = [t for t in tools if t.get("name") == opts.blocked_tool_fallback_tool]
                        if narrowed_tools:
                            blocked_tool_fallback_used = True
                            tool_consecutive_all_errors = 0
                            tools = narrowed_tools
                            effective_allowed = [opts.blocked_tool_fallback_tool]
                            allowed_tools_override = [opts.blocked_tool_fallback_tool]
                            fallback_msg = opts.blocked_tool_fallback_prompt or (
                                "[系統強制導引] 偵測到連續嘗試未授權工具，"
                                f"系統已將可用工具收斂為僅保留 `{opts.blocked_tool_fallback_tool}`。"
                            )
                            input_items.append({"role": "user", "content": fallback_msg})
                            continue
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
                    tools = []
                    max_rounds += 1
                    continue
            else:
                tool_consecutive_all_errors = 0

            tool_rounds_executed += 1
            self._last_loop_tool_rounds = tool_rounds_executed
            if (
                opts.review_interval > 0
                and tool_rounds_executed >= opts.review_interval
                and round_idx < max_rounds
                and not self.cancel_requested
            ):
                from pocket_agent.core.routing import ReviewSignal

                self._phase_signal = ReviewSignal(
                    trigger="scheduled",
                    rounds_executed=tool_rounds_executed,
                    completed_files=tuple(completed_mutated_files),
                )
                return thinking, text

        if self._is_subagent:
            return "", "（子代理已達工具呼叫上限，且未產出額外分析內容）"
        return "", "（已達工具呼叫上限）"

    async def _execute_core_tool(self, name: str, args: dict, call_id: str) -> str:
        """向下相容介面：委派給 ToolRegistry 對應之核心工具 Handler。"""
        res = await default_tool_registry.resolve(name).execute(name, args, call_id, self)
        return res.output

    # ── Helpers ───────────────────────────────────

    async def _build_content(self, text: str, attachments: list[str]) -> list | str:
        if not attachments:
            return text
        parts: list = [{"type": "input_text", "text": text}]
        for path in attachments:
            self._emit("read", path)
            result = await self.files.upload(path, workspace_dirs=self.workspace_dirs)
            # PDF 內嵌圖片時 upload() 回傳「文字+多張圖片」的 list，其餘情況是單一 dict
            if isinstance(result, list):
                parts.extend(result)
            else:
                parts.append(result)
        return parts
