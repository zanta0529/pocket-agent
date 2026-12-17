"""Agent 主迴圈：Responses API + 反思推理能力。"""

import asyncio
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
from pocket_agent.core.guards import ReadFileDeduplicator
from pocket_agent.core.instructions import (
    build_agent_instructions,
    collect_git_snapshot,  # noqa: F401
)
from pocket_agent.core.scheduler import ScheduledJob, ScheduleManager
from pocket_agent.core.security_state import (
    acknowledge_untrusted_content,
    effective_edit_policy,
    inherit_security_state,
    is_target_file_in_active_plan,
    is_untrusted_escalation_active,
    mark_untrusted_content,
    reset_untrusted_state,
    set_accept_edits,
    set_edit_policy,
    should_escalate_confirmation,
    untrusted_source_summary,
)
from pocket_agent.core.subagents import (
    BackgroundJob,
    BackgroundSubagentManager,
    build_save_report_prompt,
    get_subagent,  # noqa: F401
    run_foreground_subagent,
    run_parallel_subagents,
    run_subagent_turn,
)
from pocket_agent.core.tool_catalog import (
    build_agent_tools,
    is_mutating_tool,
    is_readonly_subagent,
    needs_mcp_confirm,
    readonly_safe_tool_set,
    resolve_planner_subagent_tools,
    resolve_readonly_subagent_tools,
)
from pocket_agent.core.tool_profiles import ToolProfileSpec, normalize_tool_profile, resolve_tool_profile
from pocket_agent.core.tool_registry import default_tool_registry
from pocket_agent.core.turn_loop import TurnLoopRunner
from pocket_agent.engines.base import (
    BaseEngine,
    iter_stream_with_idle_timeout,  # noqa: F401
)
from pocket_agent.extensions.hooks import HookExecutionResult, run_hooks, run_hooks_with_result
from pocket_agent.extensions.mcp import MCPManager
from pocket_agent.extensions.skills import (
    call_skill_tool,  # noqa: F401
    skills_index_prompt,  # noqa: F401
)
from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    DEFAULT_COMPACT_TARGET_RATIO,
    DEFAULT_EDIT_POLICY,
    DEFAULT_MAX_STREAM_RETRIES,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_RESERVE_OUTPUT_TOKENS,
    DEFAULT_SAFETY_MARGIN_TOKENS,
    DEFAULT_STREAM_RETRY_BASE_SEC,
    DEFAULT_TOOL_PROFILE,
    PROVIDER_OPENAI,
    VALID_REASONING_EFFORTS,
)
from pocket_agent.system.logging_setup import log, setup_logging
from pocket_agent.system.permissions import normalize_edit_policy
from pocket_agent.tools.doc import call_doc_tool  # noqa: F401
from pocket_agent.tools.document import call_document_tool  # noqa: F401
from pocket_agent.tools.fs import call_fs_tool, resolve_workspace_roots  # noqa: F401
from pocket_agent.tools.fs_backup import (
    TurnFileRecord,
    TurnSnapshot,
    is_current_workspace_scratch_target,
    restore_turn_files,
    turn_backup_scope,
)
from pocket_agent.tools.image import save_image_b64  # noqa: F401
from pocket_agent.tools.shell import call_shell_tool  # noqa: F401
from pocket_agent.tools.web import call_web_tool  # noqa: F401

_default_run_hooks = run_hooks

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

        # 互動確認回呼：callable(*args) -> bool | str | tuple[bool, str]。
        # None 時檔案寫入與需確認之 MCP 工具一律 fail-closed 拒絕；CLI/GUI 會掛上確認實作。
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
        reset_untrusted_state(self)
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
        reset_untrusted_state(self)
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
        return effective_edit_policy(self)

    def set_edit_policy(self, policy: str) -> str:
        """統一設定主代理與所有執行中子代理的檔案編輯確認策略。"""
        return set_edit_policy(self, policy)

    def set_accept_edits(self, enabled: bool) -> None:
        """統一設定主代理與所有執行中子代理的 Accept-edits 模式。"""
        set_accept_edits(self, enabled)

    def mark_untrusted_content(self, source: str) -> None:
        """標記目前會話已讀入不可信外部內容並推進污染世代，用於動態升級後續寫入／執行確認。"""
        mark_untrusted_content(self, source)

    def acknowledge_untrusted_content(self) -> None:
        """將目前污染世代標記為已由使用者確認過，並同步至進行中之子代理。"""
        acknowledge_untrusted_content(self)

    def is_untrusted_escalation_active(self) -> bool:
        """目前會話是否因接觸不可信外部內容而啟用安全升級保護。"""
        return is_untrusted_escalation_active(self)

    def should_escalate_confirmation(self, *, for_fs_edit: bool = False) -> bool:
        """是否因已接觸不可信外部內容而須強制升級為人工確認。"""
        return should_escalate_confirmation(self, for_fs_edit=for_fs_edit)

    def is_target_file_in_active_plan(self, target: Path | str) -> bool | None:
        """在 Auto-Route Executor 階段檢查目標檔案是否屬於交棒計畫之 target_files。"""
        return is_target_file_in_active_plan(self, target)

    def untrusted_source_summary(self) -> str:
        """回傳最近接觸之不可信外部來源簡短摘要，供確認面板提示。"""
        return untrusted_source_summary(self)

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
        sub.user_instructions = list(self.user_instructions)
        inherit_security_state(self, sub)
        return sub

    def _readonly_safe_tool_set(self) -> set[str]:
        """回傳背景／平行唯讀子代理允許使用的免確認唯讀工具集合。"""
        return readonly_safe_tool_set(self)

    def resolve_readonly_subagent_tools(self, configured_tools: list[str] | None) -> list[str]:
        """過濾子代理設定之工具清單，僅保留唯讀免確認工具。"""
        return resolve_readonly_subagent_tools(self, configured_tools)

    def resolve_planner_subagent_tools(self, configured_tools: list[str] | None) -> list[str]:
        """檢查並回傳 Planner 階段可安全使用的唯讀子代理工具清單。"""
        return resolve_planner_subagent_tools(self, configured_tools)

    def is_readonly_subagent(self, name: str) -> bool:
        """判斷指定子代理是否明確宣告為純唯讀免確認工具集。"""
        return is_readonly_subagent(self, name)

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
        """判斷 MCP 工具是否需要人工確認；強制確認工具不可豁免，路徑型工具僅工作區內免確認。"""
        return needs_mcp_confirm(self, name, args)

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
        return build_agent_tools(
            self,
            allowed_tools_override=allowed_tools_override,
            extra_tools=extra_tools,
            engine_override=engine_override,
            excluded_tools=excluded_tools,
        )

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
        return await run_foreground_subagent(
            self,
            args,
            display_label=display_label,
            semaphore=semaphore,
            non_interactive=non_interactive,
            readonly_only=readonly_only,
        )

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
        return build_save_report_prompt(is_parallel=is_parallel, is_planner=is_planner)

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
        return await run_subagent_turn(self, name, task)

    async def run_parallel_subagents(
        self,
        tasks: list[dict],
        *,
        on_summarizing: object = None,
        user_prompt: str | None = None,
    ) -> tuple[str, bool]:
        """公開介面：平行執行多個子代理並彙整報告，寫入主對話歷史。"""
        return await run_parallel_subagents(
            self,
            tasks,
            on_summarizing=on_summarizing,
            user_prompt=user_prompt,
        )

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

    def _is_mutating_tool(self, name: str) -> bool:
        """判斷工具呼叫是否屬於具副作用之實作動作（用於落地稽核與異常回滾判斷）。"""
        return is_mutating_tool(self, name)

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
        return await TurnLoopRunner(self, options).run()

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
