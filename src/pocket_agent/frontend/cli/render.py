"""Safe, scrollback-friendly CLI presentation."""

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from time import monotonic, time
from typing import Any

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from pocket_agent.extensions.mcp import parse_mcp_tool_name
from pocket_agent.frontend.cli.markdown_stream import (
    StreamTextStrategy,
    create_cli_renderable,
    create_stream_text_strategy,
)
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.system.constants import (
    AUTO_ROUTE_MAX_DISPLAY_STEPS,
    AUTO_ROUTE_STEPS_TOOL,
    DEFAULT_CONTEXT_WINDOW,
)
from pocket_agent.system.paths import format_display_path


class MultiStatus:
    """支援多個子代理平行執行的動態表格 Spinner。"""

    def __init__(self, title, task_names, console):
        from rich.live import Live

        from pocket_agent.core.subagents import build_subagent_labels
        from pocket_agent.system.i18n import t

        self.title = title
        self.console = console
        self.task_names = build_subagent_labels([{"name": n} for n in task_names])

        self._states = {name: t("cli.status_starting") for name in self.task_names}
        self._live = Live(self._build_table(), console=console, refresh_per_second=10)
        self.is_running = False

    def _build_table(self):
        from rich.console import Group
        from rich.spinner import Spinner
        from rich.table import Table
        from rich.text import Text

        from pocket_agent.system.i18n import t

        table = Table(show_header=False, show_edge=False, box=None)
        table.add_column("Spinner", width=3)
        table.add_column("Name", style="bold cyan", width=15)
        status_w = max(20, (getattr(self.console, "width", 80) or 80) - 22)
        table.add_column("Status", no_wrap=True, overflow="ellipsis", max_width=status_w)

        completed_word = t("cli.status_completed")
        error_word = t("cli.status_error")
        failed_word = t("cli.status_failed")

        for name in self.task_names:
            state = " ".join(str(self._states[name] or "").split())

            if "完成" in state or completed_word in state or "✓" in state:
                icon = Text("✓", style="bold green")
            elif "錯誤" in state or "失敗" in state or error_word in state or failed_word in state or "✗" in state:
                icon = Text("✗", style="bold red")
            else:
                icon = Spinner("dots")

            table.add_row(icon, Text(f"[{name}]", style="bold cyan"), state)

        return Group(Text(self.title, style="default"), table)

    def start(self):
        self._live.start()
        self.is_running = True

    def stop(self):
        if self.is_running:
            self._live.stop()
            self.is_running = False

    def print_above(self, renderable: Any) -> None:
        """在動態 Live 區塊上方印出已完成訊息，避免與 Live 游標重疊造成殘影。"""
        if self.is_running:
            self._live.console.print(renderable)
        else:
            self.console.print(renderable)

    def update(self, status: str, **kwargs):
        import re

        match = re.match(r"^\[(.*?)\]\s+(.*)", status)
        if match:
            name, real_status = match.groups()
            if name in self._states:
                cleaned = " ".join(real_status.split())
                self._states[name] = cleaned[:80]
        if self.is_running:
            self._live.update(self._build_table())


_PLAN_STEP_STYLES: dict[str, tuple[str, str, str]] = {
    "done": ("✓", "bold green", "dim"),
    "in_progress": ("●", "bold yellow", "bold yellow"),
    "failed": ("✗", "bold red", "bold red"),
    "skipped": ("–", "dim", "dim"),
    "pending": ("○", "dim", "dim"),
}


class TimedStatus:
    """帶獨立經過時間計時器與選配粗體標題的單行暫態 Live Spinner。"""

    def __init__(
        self,
        status_text: str,
        console: Console,
        *,
        heading: str = "",
    ) -> None:
        from rich.live import Live
        from rich.spinner import Spinner

        self.console = console
        self.status_text = status_text
        self._heading: str = plain(heading).strip()
        self._started_at: float = monotonic()
        self._spinner = Spinner("dots")
        self._live = Live(
            None,
            get_renderable=self._build_renderable,
            console=console,
            refresh_per_second=10,
            transient=True,
        )
        self.is_running = False

    def build_text(self) -> Text:
        """組裝單行狀態文字：無標題時僅顯示狀態與經過時間，有標題時依終端寬度優雅裁切。"""
        elapsed_str = format_elapsed_seconds(monotonic() - self._started_at)
        timer_suffix = f" ({elapsed_str})" if elapsed_str else ""
        base = plain(self.status_text).strip()
        term_w = getattr(self.console, "width", 80) or 80
        avail = term_w - 4 - cell_len(base) - cell_len(timer_suffix)
        if self._heading and avail >= 13:
            clipped_heading = clip(self._heading, avail - 3)
            return Text.assemble(
                (base, "default"),
                (" · ", "dim"),
                (clipped_heading, "dim"),
                (timer_suffix, "dim"),
            )
        max_base = max(10, term_w - 4 - cell_len(timer_suffix))
        return Text.assemble((clip(base, max_base), "default"), (timer_suffix, "dim"))

    def _build_renderable(self) -> Any:
        self._spinner.update(text=self.build_text())
        return self._spinner

    def start(self) -> None:
        self._live.start()
        self.is_running = True

    def stop(self) -> None:
        if self.is_running:
            self._live.stop()
            self.is_running = False

    def update(self, status_text: str, **_kwargs: Any) -> None:
        self.status_text = status_text
        self._heading = ""
        if self.is_running:
            self._live.refresh()

    def set_heading(self, heading: str) -> None:
        self._heading = plain(heading).strip()
        if self.is_running:
            self._live.refresh()


class PlanStepStatus:
    """Auto-Route Executor 執行期間的即時步驟進度樹 Live Spinner（協作者模式）。"""

    def __init__(
        self,
        status_text: str,
        steps: list[dict[str, Any]],
        console: Console,
        *,
        completed: int = 0,
        total: int | None = None,
    ) -> None:
        from rich.live import Live
        from rich.spinner import Spinner

        self.console = console
        self.status_text = status_text
        self._heading: str = ""
        self._started_at: float = monotonic()
        self._spinner = Spinner("dots")
        self._steps: list[dict[str, Any]] = [dict(s) for s in steps]
        self.completed = completed
        self.total = total if total is not None else len(self._steps)
        self._live = Live(
            None,
            get_renderable=self._build_renderable,
            console=console,
            refresh_per_second=10,
            transient=True,
        )
        self.is_running = False

    def _build_renderable(self) -> Any:
        from rich.console import Group

        from pocket_agent.system.i18n import t

        term_w = getattr(self.console, "width", 80) or 80
        title_budget = max(24, term_w - 8)
        elapsed_str = format_elapsed_seconds(monotonic() - self._started_at)
        timer_suffix = f" ({elapsed_str})" if elapsed_str else ""
        header_msg = t(
            "cli.plan_steps_progress",
            completed=self.completed,
            total=self.total,
            status=plain(self.status_text),
        )
        avail = term_w - 4 - cell_len(header_msg) - cell_len(timer_suffix)
        if self._heading and avail >= 13:
            clipped_heading = clip(self._heading, avail - 3)
            header_text = Text.assemble(
                (header_msg, "default"),
                (" · ", "dim"),
                (clipped_heading, "dim"),
                (timer_suffix, "dim"),
            )
        else:
            max_header = max(20, term_w - 4 - cell_len(timer_suffix))
            header_text = Text.assemble((clip(header_msg, max_header), "default"), (timer_suffix, "dim"))
        self._spinner.update(text=header_text)
        items: list[Any] = [self._spinner]
        visible = self._steps[:AUTO_ROUTE_MAX_DISPLAY_STEPS]
        for idx, step in enumerate(visible):
            status = str(step.get("status") or "pending").strip().lower()
            icon, icon_style, title_style = _PLAN_STEP_STYLES.get(status, _PLAN_STEP_STYLES["pending"])
            prefix = "  └ " if idx == 0 else "    "
            title = middle_truncate(plain(step.get("title") or ""), title_budget)
            items.append(Text.assemble((prefix, "dim"), (f"{icon} ", icon_style), (title, title_style)))
        remaining = len(self._steps) - len(visible)
        if remaining > 0:
            items.append(Text("    " + t("cli.plan_steps_more", remaining=remaining), style="dim"))
        return Group(*items)

    def start(self) -> None:
        self._live.start()
        self.is_running = True

    def stop(self) -> None:
        if self.is_running:
            self._live.stop()
            self.is_running = False

    def update(self, status_text: str, **_kwargs: Any) -> None:
        self.status_text = status_text
        self._heading = ""
        if self.is_running:
            self._live.refresh()

    def set_heading(self, heading: str) -> None:
        self._heading = plain(heading).strip()
        if self.is_running:
            self._live.refresh()

    def update_steps(self, steps: list[dict[str, Any]], completed: int, total: int) -> None:
        self._steps = [dict(s) for s in steps]
        self.completed = completed
        self.total = total
        if self.is_running:
            self._live.refresh()


def plain(value: object) -> str:
    return "".join(c if c.isprintable() else " " for c in str(value))


def middle_truncate(value: str, max_width: int) -> str:
    """中段智慧截斷：保留開頭與結尾關鍵資訊，中間以 ... 省略，保證末端檔名/副檔名不遺失。"""
    if max_width <= 0:
        return ""
    s = plain(value).strip()
    if cell_len(s) <= max_width:
        return s
    if max_width <= 5:
        return clip(s, max_width)

    target_len = max_width - 3
    # 路徑或指令的尾端通常更重要（如檔名、指令參數），預留 40% 給開頭，60% 給結尾
    head_budget = max(1, int(target_len * 0.4))
    tail_budget = max(1, target_len - head_budget)

    head_chars: list[str] = []
    cur = 0
    for ch in s:
        w = cell_len(ch)
        if cur + w > head_budget:
            break
        head_chars.append(ch)
        cur += w

    tail_chars: list[str] = []
    cur = 0
    for ch in reversed(s):
        w = cell_len(ch)
        if cur + w > tail_budget:
            break
        tail_chars.append(ch)
        cur += w
    tail_chars.reverse()

    return "".join(head_chars) + "..." + "".join(tail_chars)


def clip(value: str, width: int) -> str:
    if width <= 0:
        return ""
    text = Text(plain(value))
    text.truncate(width, overflow="ellipsis")
    return text.plain


_THINKING_HEADING_RE = re.compile(r"(?m)^[ \t]*\*\*([^*\r\n]+?)\*\*[ \t]*\r?\n")
_THINKING_HEADING_MAX_CHARS = 80


def format_elapsed_seconds(seconds: float) -> str:
    """將經過秒數格式化為精簡計時文字；未滿 1 秒時回傳空字串。"""
    secs = int(max(0.0, seconds))
    if secs < 1:
        return ""
    if secs < 60:
        return f"{secs}s"
    return f"{secs // 60}m {secs % 60:02d}s"


def extract_thinking_heading(text: str) -> str:
    """僅從思考內容萃取最後一個獨立成行且已閉合的 Markdown 粗體段落標題。"""
    if not text:
        return ""
    matches = list(_THINKING_HEADING_RE.finditer(text))
    for match in reversed(matches):
        candidate = " ".join(match.group(1).split())
        if candidate and len(candidate) <= _THINKING_HEADING_MAX_CHARS:
            return candidate
    return ""


_BG_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def _bg_status_badge(state: CliState | None) -> str:
    """組裝背景作業精簡狀態徽章字串；無活動工作時回傳空字串。"""
    if state is None:
        return ""
    from pocket_agent.system.i18n import t

    bg_running = getattr(state, "bg_jobs_running", 0)
    bg_done = getattr(state, "bg_jobs_done", 0)
    valid_run = isinstance(bg_running, int) and not isinstance(bg_running, bool) and bg_running > 0
    valid_done = isinstance(bg_done, int) and not isinstance(bg_done, bool) and bg_done > 0
    if valid_run and valid_done:
        return t("cli.toolbar_bg_both", running=bg_running, done=bg_done)
    if valid_run:
        return t("cli.toolbar_bg_running", running=bg_running)
    if valid_done:
        return t("cli.toolbar_bg_done", done=bg_done)
    return ""


def _format_bg_status_line(state: CliState, width: int) -> tuple[str, str] | None:
    """若存在執行中或待取回背景子代理，產生專屬高對比狀態列（方案 A）。"""
    from pocket_agent.system.i18n import t

    bg_running = getattr(state, "bg_jobs_running", 0)
    bg_done = getattr(state, "bg_jobs_done", 0)
    valid_run = isinstance(bg_running, int) and not isinstance(bg_running, bool) and bg_running > 0
    valid_done = isinstance(bg_done, int) and not isinstance(bg_done, bool) and bg_done > 0
    if not valid_run and not valid_done:
        return None

    summaries = getattr(state, "bg_job_summaries", None)
    parts: list[str] = []
    now_ts = time()
    if isinstance(summaries, list):
        for item in summaries:
            if not isinstance(item, dict):
                continue
            jid = str(item.get("job_id") or "")
            name = str(item.get("name") or "")
            status = str(item.get("status") or "")
            if not jid:
                continue
            if status == "running":
                created = item.get("created_at")
                elapsed = max(0.0, now_ts - float(created)) if isinstance(created, (int, float)) else 0.0
                prog = plain(item.get("progress") or "").strip()
                if len(prog) > 28:
                    prog = prog[:27] + "…"
                prog_str = f" {prog}" if prog else ""
                parts.append(f"{jid} [{name}]{prog_str} ({elapsed:.0f}s)")
            else:
                icon = "✓" if status == "completed" else "✗"
                parts.append(f"{jid} [{name}] {icon}")

    body = " │ ".join(parts)
    if valid_run:
        frame = _BG_SPINNER_FRAMES[int(monotonic() * 2) % len(_BG_SPINNER_FRAMES)]
        if valid_done:
            prefix = t("cli.toolbar_bg_bar_both", spinner=frame, running=bg_running, done=bg_done)
        else:
            prefix = t("cli.toolbar_bg_bar_running", spinner=frame, running=bg_running)
        return ("bold ansicyan", clip(f"{prefix}{body}", width))

    prefix = t("cli.toolbar_bg_bar_done", done=bg_done)
    hint = t("cli.toolbar_bg_bar_hint")
    suffix = f"{body}{hint}" if body else hint.lstrip(" ·")
    return ("bold ansigreen", clip(f"{prefix}{suffix}", width))


_EFFORT_SHORT_LABELS: dict[str, str] = {
    "auto": "A",
    "high": "H",
    "medium": "M",
    "low": "L",
    "none": "N",
}


def _short_effort(effort: str | None) -> str:
    return _EFFORT_SHORT_LABELS.get(str(effort or "auto").strip().lower(), "A")


def _format_compact_tokens(count: int) -> str:
    """將 Token 數格式化為精簡人類可讀字串（例如 12800 -> 12.8k、128000 -> 128k）。"""
    if count >= 1_000_000:
        val = f"{count / 1_000_000:.1f}".removesuffix(".0")
        return f"{val}M"
    if count >= 10_000:
        return f"{count // 1_000}k"
    if count >= 1_000:
        val = f"{count / 1_000:.1f}".removesuffix(".0")
        return f"{val}k"
    return str(count)


def _resolve_sandbox_status(state: CliState | None = None) -> tuple[str, str, str]:
    """回傳目前沙盒狀態的 (歡迎畫面文字, Rich 樣式, 狀態列徽章)。"""
    from pocket_agent.system.config import config
    from pocket_agent.system.i18n import t

    raw_mode = getattr(state, "sandbox_mode", None) if state is not None else None
    if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
        raw_mode = config.get("system.use_sandbox", "none")

    mode = str(raw_mode or "").strip().lower()
    if mode == "none":
        return t("cli.welcome_sandbox_none"), "dim", t("cli.toolbar_sandbox_none")
    if mode == "win-low-il":
        if sys.platform == "win32":
            return t("cli.welcome_sandbox_win_low_il"), "green", t("cli.toolbar_sandbox_win_low_il")
        return (
            t("cli.welcome_sandbox_win_low_il_unsupported"),
            "red",
            t("cli.toolbar_sandbox_win_low_il_unsupported"),
        )
    if mode == "docker":
        access = str(config.get("system.sandbox_access", "read-only") or "read-only").strip().lower()
        network = str(config.get("system.sandbox_network", "none") or "none").strip().lower()
        return (
            t("cli.welcome_sandbox_docker", access=access, network=network),
            "green",
            t("cli.toolbar_sandbox_docker"),
        )
    if mode == "wsl":
        return t("cli.welcome_sandbox_wsl"), "yellow", t("cli.toolbar_sandbox_wsl")
    return t("cli.welcome_sandbox_invalid", mode=mode or "<empty>"), "red", t("cli.toolbar_sandbox_invalid")


def _toolbar_display_width(text: str) -> int:
    """估算工具列在 Windows CJK 終端機的實際顯示寬度（含 East Asian Ambiguous 字元）。"""
    base = max(cell_len(text), get_cwidth(text))
    ambiguous_extra = sum(text.count(ch) for ch in ("→", "⏵"))
    return base + ambiguous_extra


def toolbar(state: CliState, width: int) -> FormattedText:
    from pocket_agent.engines.factory import provider_supports_reasoning
    from pocket_agent.system.i18n import t

    width = max(0, width)
    if width <= 0:
        return FormattedText([("", "")])

    supports_reasoning = provider_supports_reasoning(getattr(state, "provider", None))
    if getattr(state, "auto_route_enabled", False):
        p_m = getattr(state, "planner_model", "") or state.model
        e_m = getattr(state, "executor_model", "") or state.model
        if supports_reasoning:
            p_e = _short_effort(getattr(state, "planner_effort", "auto"))
            e_e = _short_effort(getattr(state, "executor_effort", "auto"))
            model_part = plain(f"⚡ {state.provider} · {p_m} ({p_e}) → {e_m} ({e_e})")
        else:
            model_part = plain(f"⚡ {state.provider} · {p_m} → {e_m}")
    else:
        if supports_reasoning:
            reasoning_val = str(getattr(state, "reasoning_effort", "auto") or "auto").strip().capitalize()
            model_part = plain(f"{state.provider} · {state.model} ({reasoning_val})")
        else:
            model_part = plain(f"{state.provider} · {state.model}")

    status_parts: list[str] = []
    ctx_used = getattr(state, "context_used_tokens", 0)
    has_ctx_used = isinstance(ctx_used, int) and not isinstance(ctx_used, bool) and ctx_used > 0
    display_tokens = ctx_used if has_ctx_used else state.session_tokens
    if display_tokens > 0:
        max_tokens = max(1, getattr(state, "context_window", DEFAULT_CONTEXT_WINDOW) or DEFAULT_CONTEXT_WINDOW)
        pct = min(100, int(round(display_tokens * 100 / max_tokens)))
        prefix_label = "ctx " if has_ctx_used else ""
        status_parts.append(
            f" · {prefix_label}{_format_compact_tokens(display_tokens)}/{_format_compact_tokens(max_tokens)} ({pct}%)"
        )

    if (
        getattr(state, "quota_supported", False)
        and getattr(state, "quota_limit", None) is not None
        and getattr(state, "quota_remaining", None) is not None
    ):
        used = state.quota_limit - state.quota_remaining
        status_parts.append(t("cli.toolbar_quota", used=used, limit=state.quota_limit))

    pending_count = len(state.pending_files) if state.pending_files else 0
    if pending_count > 0:
        status_parts.append(f" · {t('cli.toolbar_pending', count=pending_count)}")

    edit_policy = getattr(state, "edit_policy", None)
    accept_edits = getattr(state, "accept_edits", False)
    if edit_policy == "strict" and accept_edits is not True:
        status_parts.append(t("cli.toolbar_edit_strict"))
    elif accept_edits is True:
        status_parts.append(t("cli.toolbar_edit_auto"))
    else:
        status_parts.append(t("cli.toolbar_edit_ask"))

    _, _, sandbox_badge = _resolve_sandbox_status(state)
    if sandbox_badge:
        status_parts.append(sandbox_badge)

    if getattr(state, "staged_update_version", None):
        status_parts.append(t("cli.toolbar_update_ready", version=state.staged_update_version))

    sched_count = getattr(state, "active_schedules_count", 0)
    if isinstance(sched_count, int) and not isinstance(sched_count, bool) and sched_count > 0:
        next_time = str(getattr(state, "next_schedule_time", "") or "").strip()
        if next_time:
            status_parts.append(t("cli.toolbar_schedules_next", count=sched_count, next_time=next_time))
        else:
            status_parts.append(t("cli.toolbar_schedules", count=sched_count))

    status_suffix = plain("".join(status_parts))
    model_budget = max(0, width - cell_len(status_suffix))
    if model_budget > 0:
        left = f"{clip(model_part, model_budget)}{status_suffix}"
    else:
        left = clip(status_suffix.lstrip(" ·"), width)

    cwd_name = plain(Path.cwd().name)
    help_hint = plain(t("cli.toolbar_hint_help"))
    right_candidates = [cand for cand in (f"{cwd_name}{help_hint}", cwd_name, help_hint.lstrip(" ·")) if cand]

    line = clip(left, width)
    left_len = _toolbar_display_width(left)
    right_edge = max(0, width - 2)
    for cand in right_candidates:
        gap = right_edge - left_len - _toolbar_display_width(cand)
        if gap >= 2:
            line = f"{left}{' ' * gap}{cand}"
            break

    bg_line = _format_bg_status_line(state, width)
    if bg_line is not None:
        return FormattedText([bg_line, ("", "\n"), ("", clip(line, width))])
    return FormattedText([("", clip(line, width))])


_SOFT_TOOL_STATUS_STYLES: dict[str, tuple[str, str]] = {
    "not_found": ("bold green", "cli.tool_not_found_suffix"),
    "overwrite_required": ("bold yellow", "cli.tool_overwrite_required_suffix"),
    "target_not_found": ("bold yellow", "cli.tool_target_not_found_suffix"),
    "web_limit_blocked": ("bold yellow", "cli.tool_web_limit_suffix"),
}

TargetExtractor = Callable[[str, dict[str, Any]], tuple[str, bool] | None]

_SHELL_TOOL_KEYWORDS = ("run_command", "bash", "shell", "python", "powershell", "node", "cmd")
_FILE_WRITE_KEYWORDS = ("replace", "edit", "patch", "write", "create")
_FILE_READ_KEYWORDS = ("read", "view", "list", "find", "grep", "search")
_WEB_TOOL_KEYWORDS = ("web", "fetch", "curl", "url", "browser")

_TOOL_ACTION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Read", ("read", "list", "search", "view", "find", "grep", "get", "prepare")),
    ("Write", ("write", "replace", "edit", "patch", "delete", "create")),
)


def _classify_tool_action(name_lower: str) -> str:
    """依工具名稱關鍵字分類顯示動作（Read / Write / Action）。"""
    for action, keywords in _TOOL_ACTION_RULES:
        if any(kw in name_lower for kw in keywords):
            return action
    return "Action"


def _extract_github_target(_name_lower: str, parsed: dict[str, Any]) -> tuple[str, bool] | None:
    owner = parsed.get("owner")
    repo = parsed.get("repo")
    if not owner or not repo:
        return None
    base_repo = f"{owner}/{repo}"
    issue_no = parsed.get("issue_number")
    if issue_no is None or str(issue_no).strip() == "":
        issue_no = parsed.get("pull_number")
    if issue_no is not None and str(issue_no).strip() != "":
        return f"{base_repo}#{issue_no}", False
    if parsed.get("head") and str(parsed["head"]).strip():
        head_s = str(parsed["head"]).strip()
        base_s = str(parsed.get("base") or "").strip() or "default"
        return f"{base_repo} ({head_s} -> {base_s})", False
    if parsed.get("check_run_id") is not None and str(parsed["check_run_id"]).strip():
        return f"{base_repo} check#{parsed['check_run_id']}", False
    if parsed.get("run_id") is not None and str(parsed["run_id"]).strip():
        return f"{base_repo} run#{parsed['run_id']}", False
    if parsed.get("job_id") is not None and str(parsed["job_id"]).strip():
        return f"{base_repo} job#{parsed['job_id']}", False
    if parsed.get("path") and str(parsed["path"]).strip():
        path_s = str(parsed["path"]).strip()
        ref_s = str(parsed.get("ref") or "").strip()
        return f"{base_repo}:{path_s}" + (f"@{ref_s}" if ref_s else ""), False
    if parsed.get("ref") and str(parsed["ref"]).strip():
        return f"{base_repo}@{str(parsed['ref']).strip()}", False
    return base_repo, False


def _extract_shell_target(name_lower: str, parsed: dict[str, Any]) -> tuple[str, bool] | None:
    if not any(k in name_lower for k in _SHELL_TOOL_KEYWORDS):
        return None
    cmd = parsed.get("command") or parsed.get("cmd") or ""
    return " ".join(str(cmd).splitlines()).strip(), False


def _extract_file_write_target(name_lower: str, parsed: dict[str, Any]) -> tuple[str, bool] | None:
    if not any(k in name_lower for k in _FILE_WRITE_KEYWORDS):
        return None
    path_val = parsed.get("target_file") or parsed.get("file_path") or parsed.get("path") or ""
    return str(path_val), True


def _extract_file_read_target(name_lower: str, parsed: dict[str, Any]) -> tuple[str, bool] | None:
    if not any(k in name_lower for k in _FILE_READ_KEYWORDS):
        return None
    path_val = parsed.get("file_path") or parsed.get("path") or parsed.get("directory") or ""
    if not path_val:
        return str(parsed.get("query") or parsed.get("pattern") or ""), False
    val = str(path_val)
    start_l = parsed.get("start_line") or parsed.get("offset")
    end_l = parsed.get("end_line") or parsed.get("limit")
    if start_l is not None and end_l is not None:
        return f"{val}#L{start_l}-L{end_l}", True
    if start_l is not None:
        return f"{val}#L{start_l}", True
    start_p = parsed.get("start_page")
    end_p = parsed.get("end_page")
    if start_p is not None and end_p is not None:
        return f"{val}#p{start_p}-{end_p}", True
    if start_p is not None:
        return f"{val}#p{start_p}", True
    return val, True


def _extract_web_target(name_lower: str, parsed: dict[str, Any]) -> tuple[str, bool] | None:
    if not any(k in name_lower for k in _WEB_TOOL_KEYWORDS):
        return None
    return str(parsed.get("url") or parsed.get("endpoint") or ""), False


def _extract_subagent_target(name_lower: str, parsed: dict[str, Any]) -> tuple[str, bool] | None:
    if "subagent" not in name_lower:
        return None
    tasks = parsed.get("tasks")
    if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict):
        return str(tasks[0].get("task", "")), False
    return str(parsed.get("task", "")), False


def _extract_schedule_target(name_lower: str, parsed: dict[str, Any]) -> tuple[str, bool] | None:
    if name_lower == "schedule_task":
        parts: list[str] = []
        cron_val = str(parsed.get("cron_expression") or "").strip()
        dur_val = parsed.get("duration_seconds")
        if cron_val:
            parts.append(f'cron="{cron_val}"')
        elif dur_val is not None:
            parts.append(f"in={dur_val}s")
        mode = str(parsed.get("mode") or "").strip().lower()
        sub_name = str(parsed.get("subagent_name") or "").strip()
        if mode == "subagent" and sub_name:
            parts.append(f"mode=subagent:{sub_name}")
        elif mode:
            parts.append(f"mode={mode}")
        if parsed.get("max_iterations") is not None:
            parts.append(f"max={parsed['max_iterations']}")
        if parts:
            return " ".join(parts), False
        return str(parsed.get("prompt") or ""), False

    if name_lower == "manage_schedule":
        parts = []
        if parsed.get("action"):
            parts.append(f"action={parsed['action']}")
        if parsed.get("schedule_id"):
            parts.append(f"id={parsed['schedule_id']}")
        return " ".join(parts), False

    return None


_TOOL_TARGET_EXTRACTORS: tuple[TargetExtractor, ...] = (
    _extract_github_target,
    _extract_shell_target,
    _extract_file_write_target,
    _extract_file_read_target,
    _extract_web_target,
    _extract_schedule_target,
    _extract_subagent_target,
)


def reset_live_render_shape(status: object) -> None:
    """清除 Rich Live / Status 停止後殘留的 _live_render._shape，避免重啟時上移游標抹除既有輸出。"""
    from rich.live_render import LiveRender

    for candidate in (status, getattr(status, "_live", None)):
        if candidate is None:
            continue
        live_render = getattr(candidate, "_live_render", None)
        if isinstance(live_render, LiveRender):
            live_render._shape = None


class CliRenderer:
    def __init__(
        self,
        console: Console,
        *,
        render_markdown: bool = True,
        text_strategy: StreamTextStrategy | None = None,
    ):
        self.console = console
        # 串流狀態旗標：追蹤本輪是否已開始串流輸出
        self._stream_header_printed: bool = False
        self._round_text_printed: bool = False
        self._stream_has_content: bool = False
        # 思考中 spinner：由 send_turn 啟動，由 event("text") 或 send_turn 結束前停止
        self._active_status = None
        # 當前 CLI 狀態引用（啟動後由 cli.py 設定），用於標頭顯示 model 名稱
        self._state: CliState | None = None
        self._thinking_buffer: str = ""
        self._current_turn_thoughts: list[tuple[str, str]] = []
        self._last_turn_thoughts: list[tuple[str, str]] = []
        self._last_thinking_heading: str = ""
        self._turn_thoughts_finalized: bool = False
        self._pending_tools: dict[str, dict] = {}
        self._text_strategy: StreamTextStrategy = text_strategy or create_stream_text_strategy(
            render_markdown=render_markdown,
        )
        self._last_thinking_update: float = 0.0
        self._auto_multi_status: bool = False
        self._active_phase_label: str | None = None
        self._active_phase_model: str | None = None
        self._suppress_next_planner_banner: bool = False
        self._plan_steps: list[dict[str, Any]] = []
        self._plan_steps_completed: int = 0
        self._plan_steps_total: int = 0

    @property
    def last_turn_thoughts(self) -> list[tuple[str, str]]:
        """回傳上一輪保存之各階段思考內容複本。"""
        return list(self._last_turn_thoughts)

    def _archive_thinking_segment(self) -> None:
        """將目前累積的思考段落歸檔至本輪清單並重置暫存狀態。"""
        content = self._thinking_buffer.strip()
        if content:
            self._current_turn_thoughts.append((self._active_phase_label or "", content))
        self._thinking_buffer = ""
        self._last_thinking_heading = ""

    def begin_turn(self) -> None:
        """於新對話輪次開始前重置本輪思考緩衝，並啟動暫態計時 Spinner。"""
        self._current_turn_thoughts = []
        self._thinking_buffer = ""
        self._last_thinking_heading = ""
        self._turn_thoughts_finalized = False
        if self.console.is_terminal:
            self._start_phase_status(self._phase_spinner_message())

    def finalize_turn_thoughts(self) -> None:
        """定案本輪思考紀錄並同步至 CliState，供 /thought 按需檢視。"""
        if self._turn_thoughts_finalized and not self._thinking_buffer.strip():
            return
        self._archive_thinking_segment()
        self._last_turn_thoughts = list(self._current_turn_thoughts)
        self._turn_thoughts_finalized = True
        if self._state is not None and isinstance(getattr(self._state, "last_turn_thoughts", None), list):
            self._state.last_turn_thoughts = list(self._last_turn_thoughts)

    def clear_last_thoughts(self) -> None:
        """清空本輪與上一輪暫存之所有思考紀錄。"""
        self._current_turn_thoughts = []
        self._last_turn_thoughts = []
        self._thinking_buffer = ""
        self._last_thinking_heading = ""
        self._turn_thoughts_finalized = False

    def _stop_status(self) -> None:
        """停止思考中 spinner（若仍在執行），確保不與串流輸出衝突。"""
        if self._active_status is not None:
            try:
                self._active_status.stop()
                reset_live_render_shape(self._active_status)
            except Exception:
                pass
            self._active_status = None
        # 強制確保終端機光標恢復顯示，避免 Live / Status 異常中斷時隱藏光標殘留
        try:
            self.console.show_cursor(True)
        except Exception:
            pass

    def _flush_text_buffer(self) -> None:
        """將串流策略中尚未輸出的文字緩衝送往終端機渲染。"""
        if self._text_strategy.flush(self.console):
            self._stream_has_content = True

    def _ensure_newline(self) -> None:
        """若文字串流游標未換行，補一個換行確保後續輸出從行首開始。"""
        self._flush_text_buffer()
        if self._stream_has_content and self._text_strategy.needs_trailing_newline:
            self.console.print()
        self._stream_has_content = False

    def _extract_tool_target(self, name: str, args_raw: str, max_width: int | None = None) -> str:
        """從工具的 JSON arguments 字串萃取核心目標，並進行路徑相對化與中段智慧截斷。"""
        if max_width is None:
            term_w = getattr(self.console, "width", 80) or 80
            max_width = max(70, min(140, term_w - 10))

        raw_name = name.split("::")[-1]
        _, raw_name = parse_mcp_tool_name(raw_name)
        name_lower = raw_name.lower()
        parsed: dict | None = None
        if args_raw:
            try:
                parsed = json.loads(args_raw)
            except json.JSONDecodeError, ValueError, TypeError:
                parsed = None

        val = ""
        is_path = False

        if parsed and isinstance(parsed, dict):
            extracted: tuple[str, bool] | None = None
            for extractor in _TOOL_TARGET_EXTRACTORS:
                extracted = extractor(name_lower, parsed)
                if extracted is not None:
                    break
            if extracted is not None:
                val, is_path = extracted
            else:
                val = next((str(v) for v in parsed.values() if v), "")

        if not val and args_raw:
            val = args_raw

        if not val:
            return ""

        if is_path:
            if "#" in val:
                p_part, line_part = val.split("#", 1)
                val = f"{format_display_path(p_part)}#{line_part}"
            else:
                val = format_display_path(val)

        return middle_truncate(val, max_width)

    def _summarise_args(self, name: str, args_raw: str) -> str:
        """向後相容：從工具的 JSON arguments 字串萃取最有意義的單一摘要欄位。"""
        return self._extract_tool_target(name, args_raw, max_width=70)

    def _format_tool_lines(self, prefix: tuple[str, str], info: dict, status_note: str = "") -> list[Text]:
        """格式化工具行：未超過終端寬度時單行接續，超過時改為樹狀結構兩行。"""
        parts = [prefix, (info["action"], info["action_color"])]
        if info.get("sa_name"):
            parts.append((f" [{info['sa_name']}]", "bold magenta"))
        if info.get("server_tag"):
            parts.append((f" [{info['server_tag']}]", "bold cyan"))
        parts.extend([(" (", ""), (info["real_name"], info["name_color"]), (")", "")])

        target_text = info.get("target") or info.get("summary") or ""
        if not target_text:
            if status_note:
                parts.append((status_note, "dim"))
            return [Text.assemble(*parts)]

        term_w = getattr(self.console, "width", 80) or 80
        header_text = Text.assemble(*parts)
        header_w = cell_len(header_text.plain)
        target_w = cell_len(target_text) + cell_len(status_note)

        # 預留 1 格空白與 1 格終端右側緩衝
        if header_w + 1 + target_w <= max(20, term_w - 1):
            if target_text.startswith("【安全警告】"):
                parts.extend([(" ", ""), ("【安全警告】", "bold red"), (f" {target_text[6:]}", "dim")])
            else:
                parts.extend([(" ", ""), (target_text, "dim")])
            if status_note:
                parts.append((status_note, "dim"))
            return [Text.assemble(*parts)]

        # 超過寬度時降級為樹狀結構兩行
        if target_text.startswith("【安全警告】"):
            sub_parts = [
                ("  └─ ", "dim"),
                ("【安全警告】", "bold red"),
                (f" {target_text[6:]}", "dim"),
            ]
        else:
            sub_parts = [("  └─ ", "dim"), (target_text, "dim")]
        if status_note:
            sub_parts.append((status_note, "dim"))
        return [header_text, Text.assemble(*sub_parts)]

    def message(self, value: object, style: str = "dim") -> None:
        self.console.print(Text(plain(value), style=style))

    def banner(self) -> None:
        from pocket_agent.system.i18n import t
        from pocket_agent.system.paths import is_portable

        title_text = "Pocket Agent"
        if is_portable():
            from pocket_agent.system.updater import get_current_build_info

            info = get_current_build_info()
            if info.commit:
                title_text = f"Pocket Agent ({info.commit[:7]})"
            elif info.version:
                title_text = f"Pocket Agent {info.version}"

        width = self.console.width
        if width < 40:
            self.message(title_text, "bold #B8860B")
        else:
            # Pocket Agent 標誌與口號
            self.message("─" * min(width, 80), "")
            self.console.print(
                Text.assemble(
                    ("╭──────╮\n", ""),
                    ("│ >_   │  ", ""),
                    (f"{title_text}\n", "bold #B8860B"),
                    ("│      │  ", ""),
                    (f"{t('cli.banner_tagline')}\n", ""),
                    ("╰───╲──╯", ""),
                )
            )
        self.message(Path.cwd(), "")
        self.message("─" * min(width, 80), "")

    def welcome(self, state: CliState) -> None:
        from pocket_agent.system.i18n import t

        if getattr(state, "auto_route_enabled", False):
            self.message(
                t(
                    "cli.welcome_status_auto_route",
                    provider=state.provider,
                    planner=state.planner_model,
                    planner_effort=str(state.planner_effort or "auto").capitalize(),
                    executor=state.executor_model,
                    executor_effort=str(state.executor_effort or "auto").capitalize(),
                )
            )
        else:
            self.message(
                t(
                    "cli.welcome_status",
                    provider=state.provider,
                    model=state.model,
                )
            )
        sandbox_line, sandbox_style, _ = _resolve_sandbox_status(state)
        self.message(sandbox_line, sandbox_style)
        self.message(t("cli.welcome_shortcuts"))

    def user(self, raw: str) -> None:
        self.console.print()
        # Text keeps user markup literal while retaining intentional newlines.
        self.console.print(Text("› " + "\n".join(plain(line) for line in raw.split("\n")), style="bold blue"))

    def reply(self, reply: str, seconds: float, tokens: int, streamed: bool = False) -> None:
        self._flush_text_buffer()
        if not streamed or (streamed and not self._stream_has_content and reply):
            # 非串流模式（fallback）或沒有產生任何文字（例如純後補產出）：印標頭 + 完整 Markdown 回答
            if self._stream_has_content and self._text_strategy.needs_trailing_newline:
                self.console.print()
            self.console.print()
            self.message("● Pocket Agent", "bold #B8860B")
            self.console.print(create_cli_renderable(reply))
        else:
            # 串流模式且有印出文字：若策略未自帶換行則補印換行，確保 footer 從新行開始
            if self._stream_has_content and self._text_strategy.needs_trailing_newline:
                self.console.print()

        # 定案思考紀錄後重置串流狀態
        self.finalize_turn_thoughts()
        self._text_strategy.reset()
        self._stream_header_printed = False
        self._round_text_printed = False
        self._stream_has_content = False
        self._active_phase_label = None
        self._active_phase_model = None
        self._suppress_next_planner_banner = False
        self._plan_steps = []
        self._plan_steps_completed = 0
        self._plan_steps_total = 0
        from pocket_agent.system.i18n import t

        footer = t("cli.reply_footer", seconds=seconds, tokens=tokens)
        if self._state is not None:
            ctx_used = getattr(self._state, "context_used_tokens", 0)
            if isinstance(ctx_used, int) and not isinstance(ctx_used, bool) and ctx_used > 0:
                max_tokens = max(
                    1,
                    getattr(self._state, "context_window", DEFAULT_CONTEXT_WINDOW) or DEFAULT_CONTEXT_WINDOW,
                )
                pct = min(100, int(round(ctx_used * 100 / max_tokens)))
                footer += t(
                    "cli.reply_footer_context",
                    used=_format_compact_tokens(ctx_used),
                    window=_format_compact_tokens(max_tokens),
                    pct=pct,
                )
        if self._state is not None and getattr(self._state, "auto_route_enabled", False):
            route_summary = getattr(self._state, "last_turn_route_summary", "")
            if route_summary:
                p_tok = getattr(self._state, "last_turn_planner_tokens", 0)
                e_tok = getattr(self._state, "last_turn_executor_tokens", 0)
                p_ok = p_tok if isinstance(p_tok, int) and not isinstance(p_tok, bool) and p_tok > 0 else 0
                e_ok = e_tok if isinstance(e_tok, int) and not isinstance(e_tok, bool) and e_tok > 0 else 0
                total_role = p_ok + e_ok
                if total_role > 0:
                    e_pct = int(round(e_ok * 100 / total_role))
                    footer += t(
                        "cli.reply_footer_route_usage",
                        summary=route_summary,
                        planner=_format_compact_tokens(p_ok),
                        executor=_format_compact_tokens(e_ok),
                        executor_pct=e_pct,
                    )
                else:
                    footer += t("cli.reply_footer_route", summary=route_summary)
        bg_badge = _bg_status_badge(self._state)
        if bg_badge:
            footer += bg_badge
        self.message(footer)

    def _is_multi_status(self) -> bool:
        return self._active_status is not None and type(self._active_status).__name__ == "MultiStatus"

    def _on_system(self, data: object) -> None:
        self.message(data)

    def _on_error_panel(self, data: object) -> None:
        self._ensure_newline()
        self._stop_status()

        from rich.panel import Panel

        from pocket_agent.system.i18n import t

        default_err = t("cli.status_error")
        title = data.get("title", default_err) if isinstance(data, dict) else default_err
        text = data.get("text", str(data)) if isinstance(data, dict) else str(data)

        panel = Panel(
            Text(text, style="white"),
            title=f"⚠️ {title}",
            title_align="left",
            border_style="bold red",
            expand=False,
        )
        self.console.print()
        self.console.print(panel)
        self.console.print()

    def _on_file_saved(self, data: object) -> None:
        self._ensure_newline()
        from pocket_agent.system.i18n import t

        self.message(t("cli.file_saved", path=data), "green")

    def _on_round_start(self, _data: object) -> None:
        self._flush_text_buffer()
        # 工具呼叫後重跑：若策略未自帶換行，補印換行再開始新輪
        if self._stream_has_content and self._text_strategy.needs_trailing_newline:
            self.console.print()
        self._text_strategy.reset()
        # 不重置 self._stream_header_printed，讓主標頭保留
        self._round_text_printed = False
        self._stream_has_content = False
        self._archive_thinking_segment()

    def _on_text(self, data: object) -> None:
        # 判斷是否為「非首次」的後續輪次文字（例如工具執行完畢後的延續或最終回覆）
        is_intermediate = self._stream_header_printed and not self._round_text_printed
        is_first_token = not self._stream_header_printed or is_intermediate

        if not self._stream_header_printed:
            # 第一個 token 到來：先停止思考中 spinner，再印標頭
            self._stop_status()
            self.console.print()  # 與上一條訊息間隔
            if self._active_phase_label and self._active_phase_model:
                label = f"● Pocket Agent · {self._active_phase_label} ({self._active_phase_model})"
            elif self._state is not None:
                label = f"● Pocket Agent ({self._state.model})"
            else:
                label = "● Pocket Agent"
            self.console.print(Text(label, style="bold #B8860B"))
            self._stream_header_printed = True
            self._round_text_printed = True
        elif is_intermediate:
            # 工具迴圈後續輪次文字：停止 spinner 並空一行區隔，以正常前景顏色輸出
            self._stop_status()
            self.console.print()
            self._round_text_printed = True

        if self._text_strategy.write(str(data), self.console, is_first_chunk=is_first_token):
            self._stream_has_content = True

    def _on_parallel_subagents_start(self, data: object) -> None:
        labels = data.get("labels", []) if isinstance(data, dict) else []
        if self.console.is_terminal and labels and not self._is_multi_status():
            self._stop_status()
            self._ensure_newline()
            from pocket_agent.system.i18n import t

            title = (data.get("title") if isinstance(data, dict) else None) or t(
                "subagent_cmd.parallel_running", count=len(labels)
            )
            status = MultiStatus(title, labels, console=self.console)
            self._active_status = status
            self._auto_multi_status = True
            status.start()

    def _on_parallel_subagents_done(self, _data: object) -> None:
        if self._auto_multi_status:
            self._stop_status()
            self._auto_multi_status = False

    def _on_thinking(self, data: object) -> None:
        if self._is_multi_status():
            line = " ".join(str(data).splitlines()).strip()
            if line and self._active_status is not None:
                self._active_status.update(line)
            return
        self._thinking_buffer += str(data)
        self._turn_thoughts_finalized = False
        if not self._active_status:
            return
        now = monotonic()
        if (now - self._last_thinking_update) < 0.1:
            return
        self._last_thinking_update = now
        heading = extract_thinking_heading(self._thinking_buffer)
        if not heading or heading == self._last_thinking_heading:
            return
        self._last_thinking_heading = heading
        if isinstance(self._active_status, (TimedStatus, PlanStepStatus)):
            self._active_status.set_heading(heading)
            return
        if type(self._active_status).__name__ in (
            "Status",
            "MultiStatus",
            "Mock",
            "MagicMock",
            "AsyncMock",
        ):
            self._active_status.update(f"{self._phase_spinner_message()} · {clip(heading, 60)}")

    def _on_read(self, data: object) -> None:
        self._ensure_newline()
        self.console.print(Text.assemble(("● ", "bold green"), ("Read", "bold yellow"), (f" ({plain(data)})", "")))

    def _on_tool_stream_start(self, data: object) -> None:
        if str(data or "").strip() == AUTO_ROUTE_STEPS_TOOL:
            return
        self._ensure_newline()
        from pocket_agent.system.i18n import t

        msg = t("cli.tool_preparing", name=data)
        if self._active_status:
            self._active_status.update(msg)
            return
        if not self.console.is_terminal:
            return
        status = TimedStatus(msg, console=self.console)
        self._active_status = status
        status.start()

    def _build_tool_display_info(
        self,
        name: str,
        args_raw: str,
        *,
        is_safe_read: bool = False,
    ) -> dict[str, Any]:
        real_name = name.split("::")[-1]
        sa_name = name.split("::", 1)[0] if "::" in name else None
        server_tag, real_name = parse_mcp_tool_name(real_name)
        action = _classify_tool_action(real_name.lower())
        target = self._extract_tool_target(name, args_raw)
        return {
            "name": name,
            "real_name": real_name,
            "action": action,
            "action_color": "bold yellow",
            "name_color": "bold green" if is_safe_read else "bold cyan",
            "target": plain(target) if target else "",
            "summary": plain(target) if target else "",
            "sa_name": sa_name,
            "server_tag": server_tag,
        }

    def _on_tool_start(self, data: object) -> None:
        raw_input_name = data.get("name", str(data)) if isinstance(data, dict) else str(data)
        if raw_input_name.split("::")[-1] == AUTO_ROUTE_STEPS_TOOL:
            return

        is_multi = self._is_multi_status()
        if not is_multi:
            self._stop_status()
        self._ensure_newline()
        self._archive_thinking_segment()

        if isinstance(data, dict):
            name = data.get("name", str(data))
            args_raw = data.get("arguments", "") or ""
            is_safe_read = data.get("is_safe_read", False)
            call_id = data.get("call_id", name)
        else:
            name = str(data)
            args_raw = ""
            is_safe_read = False
            call_id = name

        info = self._build_tool_display_info(name, args_raw, is_safe_read=is_safe_read)
        action = info["action"]
        real_name = info["real_name"]
        sa_name = info["sa_name"]
        target = info["target"]

        # 暫存供 tool_done 使用
        self._pending_tools[call_id] = info

        if is_multi:
            if sa_name and self._active_status is not None:
                target_suffix = f" {plain(target)}" if target else ""
                self._active_status.update(f"[{sa_name}] {action} ({real_name}){target_suffix}")
            return
        if self.console.is_terminal:
            if self._plan_steps:
                self._stop_status()
                target_suffix = f" {plain(target)}" if target else ""
                tool_msg = f"{action} ({real_name}){target_suffix}"
                status_obj = PlanStepStatus(
                    tool_msg,
                    self._plan_steps,
                    self.console,
                    completed=self._plan_steps_completed,
                    total=self._plan_steps_total,
                )
                self._active_status = status_obj
                status_obj.start()
                return
            self._stop_status()
            from rich.console import Group
            from rich.live import Live
            from rich.spinner import Spinner

            from pocket_agent.system.i18n import t

            group_items = list(self._format_tool_lines(("  ", ""), self._pending_tools[call_id]))
            spinner = Spinner("dots", text=Text(t("cli.tool_running"), style="default"))
            group_items.append(spinner)

            self._active_status = Live(Group(*group_items), console=self.console, refresh_per_second=12, transient=True)
            self._active_status.start()

    def _on_ask_question(self, data: object) -> None:
        self._ensure_newline()
        self._stop_status()

        questions = data.get("questions", []) if isinstance(data, dict) else []
        callback = data.get("callback") if isinstance(data, dict) else None

        def _ask_worker() -> None:
            try:
                from prompt_toolkit import prompt
                from rich.panel import Panel

                from pocket_agent.system.i18n import t

                answers = []
                for q in questions:
                    text = q.get("question", "")
                    options = q.get("options", [])
                    is_multi = q.get("is_multi_select", False)

                    self.console.print()
                    self.console.print(
                        Panel(
                            Text(text),
                            title=t("cli.ask_question_title"),
                            title_align="left",
                            border_style="bold blue",
                        )
                    )
                    for i, opt in enumerate(options):
                        self.console.print(f"  [{i + 1}] {opt}")

                    hint = t("cli.ask_question_hint")
                    if is_multi:
                        hint += t("cli.ask_question_multi")

                    ans = prompt(f"👉 {hint}: ")

                    # 若輸入為編號，嘗試轉換為對應選項文字，讓模型更好理解
                    if ans.isdigit() and 1 <= int(ans) <= len(options):
                        ans = options[int(ans) - 1]

                    answers.append(ans)
                    self.console.print()

                if callback:
                    callback({"answers": answers})
            except BaseException as e:
                if callback:
                    callback({"error": str(e) or "User cancelled"})

        import threading

        threading.Thread(target=_ask_worker, daemon=True).start()

    def _on_tool_done(self, data: object) -> None:
        if isinstance(data, dict):
            done_name = str(data.get("name") or "").split("::")[-1]
            if done_name == AUTO_ROUTE_STEPS_TOOL and data.get("ok", True) and data.get("status") != "error":
                return

        is_multi = self._is_multi_status()
        if not is_multi:
            self._stop_status()

        def _print_line(renderable: Any = "") -> None:
            if is_multi and self._active_status is not None:
                self._active_status.print_above(renderable)
            else:
                self.console.print(renderable)

        if isinstance(data, dict):
            from pocket_agent.system.i18n import t

            name = data.get("name", "")
            call_id = data.get("call_id", name)
            ok = data.get("ok", True)
            status = data.get("status") or ("ok" if ok else "error")

            info = self._pending_tools.pop(call_id, None)
            if info is None and status in _SOFT_TOOL_STATUS_STYLES and name:
                info = self._build_tool_display_info(
                    name,
                    str(data.get("arguments") or ""),
                    is_safe_read=True,
                )
            if info:
                is_error = status == "error" or not ok
                if is_error:
                    bullet_color = "bold red"
                    status_note = ""
                elif status in _SOFT_TOOL_STATUS_STYLES:
                    bullet_color, i18n_key = _SOFT_TOOL_STATUS_STYLES[status]
                    status_note = t(i18n_key)
                else:
                    bullet_color = "bold green"
                    status_note = ""
                lines = self._format_tool_lines(("● ", bullet_color), info, status_note=status_note)
                for line in lines:
                    _print_line(line)

            if status == "error" or not ok:
                if is_multi and info and info.get("sa_name") and self._active_status is not None:
                    self._active_status.update(f"[{info['sa_name']}] ✗ {info['real_name']}")
                if "::" in name:
                    sa_name, inner_name = name.split("::", 1)
                    server_tag, real_name = parse_mcp_tool_name(inner_name)
                    if server_tag:
                        formatted_name = f"[{sa_name}] [{server_tag}] {real_name}"
                    else:
                        formatted_name = f"[{sa_name}] {real_name}"
                else:
                    server_tag, real_name = parse_mcp_tool_name(name)
                    formatted_name = f"[{server_tag}] {real_name}" if server_tag else name

                result_text = str(data.get("result", ""))

                from rich.panel import Panel
                from rich.syntax import Syntax

                # 嘗試以 Syntax 高亮，若為 JSON 格式
                is_json = False
                if result_text.strip().startswith("{") or result_text.strip().startswith("["):
                    try:
                        json.loads(result_text)
                        is_json = True
                    except Exception:
                        pass

                if is_json:
                    content = Syntax(result_text, "json", theme="monokai", background_color="default", word_wrap=True)
                else:
                    content = Text(result_text, style="red")

                _print_line()
                _print_line(
                    Panel(
                        content,
                        title=t("cli.tool_failed_title", name=formatted_name),
                        title_align="left",
                        border_style="bold red",
                        expand=False,
                    )
                )
            elif is_multi and info and info.get("sa_name") and self._active_status is not None:
                self._active_status.update(f"[{info['sa_name']}] {t('cli.status_thinking')}")

        is_cancelled = False
        if isinstance(data, dict):
            res = str(data.get("result", ""))
            is_cancelled = not data.get("ok", True) or "[操作已由使用者取消中斷" in res

        if self.console.is_terminal and not is_multi and not is_cancelled:
            self._start_phase_status(self._phase_spinner_message())

    def _start_phase_status(self, message: str) -> None:
        """依目前是否存在交棒步驟清單啟動對應之 Live Spinner（Status 或 PlanStepStatus）。"""
        self._stop_status()
        if not self.console.is_terminal:
            return
        if self._plan_steps:
            status_obj = PlanStepStatus(
                message,
                self._plan_steps,
                self.console,
                completed=self._plan_steps_completed,
                total=self._plan_steps_total,
            )
            self._active_status = status_obj
            status_obj.start()
            return
        self._active_status = TimedStatus(message, console=self.console)
        self._active_status.start()

    def _on_plan_steps_update(self, data: object) -> None:
        if not isinstance(data, dict):
            return
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            return
        self._plan_steps = [dict(s) for s in raw_steps if isinstance(s, dict)]
        self._plan_steps_completed = int(data.get("completed") or 0)
        self._plan_steps_total = int(data.get("total") or len(self._plan_steps))
        if type(self._active_status).__name__ == "PlanStepStatus":
            self._active_status.update_steps(
                self._plan_steps,
                self._plan_steps_completed,
                self._plan_steps_total,
            )

    def _phase_spinner_message(self) -> str:
        from pocket_agent.system.i18n import t

        phase = str(getattr(self._state, "active_phase", "") or "").strip().lower()
        if phase == "planner":
            return t("cli.status_planning")
        if phase == "executor":
            return t("cli.status_executing")
        if phase == "replan":
            return t("cli.status_replanning")
        if phase == "review":
            return t("cli.status_reviewing")
        return t("cli.status_thinking")

    def _on_phase_change(self, data: object) -> None:
        from pocket_agent.system.i18n import t

        self._ensure_newline()
        self._stop_status()
        self._text_strategy.reset()
        self._stream_header_printed = False
        self._round_text_printed = False
        self._stream_has_content = False
        self._archive_thinking_segment()

        info = data if isinstance(data, dict) else {}
        phase = str(info.get("phase") or "").strip().lower()
        model = str(info.get("model") or "")
        effort = str(info.get("effort") or "auto").capitalize()
        term_w = getattr(self.console, "width", 80) or 80
        if self._state is not None:
            self._state.active_phase = phase or None

        if phase == "planner":
            self._plan_steps = []
            self._plan_steps_completed = 0
            self._plan_steps_total = 0
            self._active_phase_label = "Planner"
            self._active_phase_model = model
            replan_count = int(info.get("replan_count") or 0)
            if self._suppress_next_planner_banner and replan_count > 0:
                self._suppress_next_planner_banner = False
                spinner_msg = t("cli.status_replanning")
            else:
                self._suppress_next_planner_banner = False
                self.console.print()
                self.message(t("cli.phase_planner_banner", model=model, effort=effort), "bold magenta")
                spinner_msg = t("cli.status_planning")
        elif phase == "executor":
            self._suppress_next_planner_banner = False
            self._active_phase_label = "Executor"
            self._active_phase_model = model
            self.console.print()
            self.message(t("cli.phase_executor_banner", model=model, effort=effort), "bold cyan")
            summary = str(info.get("summary") or "").strip()
            if summary:
                self.message(f"  └─ {middle_truncate(summary, max(40, term_w - 6))}", "dim")
            raw_steps = info.get("steps")
            if isinstance(raw_steps, list):
                self._plan_steps = [dict(s) for s in raw_steps if isinstance(s, dict)]
            else:
                self._plan_steps = []
            self._plan_steps_completed = 0
            self._plan_steps_total = len(self._plan_steps)
            if self._plan_steps:
                visible_steps = self._plan_steps[:AUTO_ROUTE_MAX_DISPLAY_STEPS]
                for step in visible_steps:
                    idx = step.get("index", "")
                    title = middle_truncate(plain(step.get("title") or ""), max(24, term_w - 10))
                    self.message(f"     {idx}. {title}", "dim")
                remaining = len(self._plan_steps) - len(visible_steps)
                if remaining > 0:
                    self.message("     " + t("cli.plan_steps_more", remaining=remaining), "dim")
            spinner_msg = t("cli.status_executing")
        elif phase == "replan":
            self._plan_steps = []
            self._plan_steps_completed = 0
            self._plan_steps_total = 0
            self._suppress_next_planner_banner = True
            self._active_phase_label = "Planner"
            self._active_phase_model = model
            attempt = int(info.get("attempt") or 1)
            max_replans = int(info.get("max_replans") or 3)
            self.console.print()
            self.message(
                t("cli.phase_replan_banner", attempt=attempt, max_replans=max_replans, model=model),
                "bold yellow",
            )
            reason = str(info.get("reason") or "").strip()
            if reason:
                self.message(f"  └─ {middle_truncate(reason, max(40, term_w - 6))}", "dim")
            spinner_msg = t("cli.status_replanning")
        elif phase == "review":
            self._plan_steps = []
            self._plan_steps_completed = 0
            self._plan_steps_total = 0
            self._suppress_next_planner_banner = False
            self._active_phase_label = "Planner Review"
            self._active_phase_model = model
            trigger = str(info.get("trigger") or "final").strip().lower()
            review_count = int(info.get("review_count") or 1)
            max_reviews = int(info.get("max_reviews") or 2)
            banner_key = (
                "cli.phase_review_scheduled_banner" if trigger == "scheduled" else "cli.phase_review_final_banner"
            )
            self.console.print()
            self.message(
                t(banner_key, review_count=review_count, max_reviews=max_reviews, model=model),
                "bold magenta",
            )
            spinner_msg = t("cli.status_reviewing")
        else:
            return

        self._start_phase_status(spinner_msg)

    _EVENT_HANDLERS: dict[str, Callable[["CliRenderer", object], None]] = {
        "system": _on_system,
        "error_panel": _on_error_panel,
        "image_saved": _on_file_saved,
        "file_saved": _on_file_saved,
        "round_start": _on_round_start,
        "phase_change": _on_phase_change,
        "plan_steps_update": _on_plan_steps_update,
        "text": _on_text,
        "parallel_subagents_start": _on_parallel_subagents_start,
        "parallel_subagents_done": _on_parallel_subagents_done,
        "thinking": _on_thinking,
        "read": _on_read,
        "tool_stream_start": _on_tool_stream_start,
        "tool_start": _on_tool_start,
        "ask_question": _on_ask_question,
        "tool_done": _on_tool_done,
    }

    def event(self, kind: str, data: object) -> None:
        handler = self._EVENT_HANDLERS.get(kind)
        if handler is not None:
            handler(self, data)

    def render_history(self, history: list[dict[str, Any]]) -> None:
        """回放指定對話歷史至終端機。"""
        from pocket_agent.frontend.cli.history_replay import replay_session_history

        replay_session_history(self, history)

    def exit_resume_hint(self, command: str) -> None:
        """於正常離開時印出快速恢復本次對話的指令提示。"""
        from pocket_agent.system.i18n import t

        self.console.print()
        self.console.print(Text(t("cli.exit_resume_hint"), style="dim"))
        self.console.print(Text(plain(command), style="bold cyan"))
