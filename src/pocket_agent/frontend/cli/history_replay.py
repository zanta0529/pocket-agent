"""歷史對話紀錄回放模組（Strategy / Handler 分派）。"""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rich.text import Text

from pocket_agent.core.instructions import extract_goal_display_text
from pocket_agent.core.tool_registry import classify_tool_result
from pocket_agent.extensions.mcp import parse_mcp_tool_name
from pocket_agent.frontend.cli.markdown_stream import create_cli_renderable
from pocket_agent.system.i18n import t

if TYPE_CHECKING:
    from pocket_agent.frontend.cli.render import CliRenderer

_CODE_SEARCH_PREFIX = "【系統提示】使用者剛剛使用了程式碼檢索功能"
_CODE_SEARCH_QUERY_RE = re.compile(r"關於 `([^`]+)` 的片段")
_ATTACHMENT_TITLE_RE = re.compile(r"^\[([^\]]+)\]")
_SUBAGENT_NOTE_RE = re.compile(r"^\[系統備註：以下報告由系統背景調度之[^\]]*\]\s*")


@dataclass
class _ReplayState:
    """追蹤單次歷史回放過程中的工具輸出對照與標頭輸出狀態。"""

    outputs_by_call_id: dict[str, str]
    assistant_header_printed: bool = False
    header_printed: bool = False

    def ensure_header(self, renderer: "CliRenderer") -> None:
        if self.header_printed:
            return
        renderer.console.print()
        renderer.console.print(Text(t("cli.history_replay_header"), style="dim"))
        self.header_printed = True


class _HistoryItemRenderer(ABC):
    """歷史訊息單一型態的渲染策略介面。"""

    @abstractmethod
    def matches(self, item: dict[str, Any]) -> bool:
        """判斷此策略是否負責渲染該筆歷史項目。"""

    @abstractmethod
    def render(
        self,
        item: dict[str, Any],
        renderer: "CliRenderer",
        state: _ReplayState,
    ) -> None:
        """將項目渲染至 CLI 終端機。"""


class _CompactionItemRenderer(_HistoryItemRenderer):
    """渲染對話壓縮摘要提示，避免當成一般使用者提問。"""

    def matches(self, item: dict[str, Any]) -> bool:
        return bool(item.get("is_compaction"))

    def render(
        self,
        item: dict[str, Any],
        renderer: "CliRenderer",
        state: _ReplayState,
    ) -> None:
        state.ensure_header(renderer)
        renderer.console.print()
        renderer.console.print(Text(t("cli.history_compacted_notice"), style="dim"))
        state.assistant_header_printed = False


class _CodeSearchContextRenderer(_HistoryItemRenderer):
    """將 /code-search 注入的程式碼片段折疊為精簡提示。"""

    def matches(self, item: dict[str, Any]) -> bool:
        content = item.get("content")
        return item.get("role") == "user" and isinstance(content, str) and content.startswith(_CODE_SEARCH_PREFIX)

    def render(
        self,
        item: dict[str, Any],
        renderer: "CliRenderer",
        state: _ReplayState,
    ) -> None:
        content = str(item.get("content") or "")
        match = _CODE_SEARCH_QUERY_RE.search(content)
        state.ensure_header(renderer)
        renderer.console.print()
        if match:
            msg = t("cli.history_code_search_notice", query=match.group(1))
        else:
            msg = t("cli.history_code_search_generic")
        renderer.console.print(Text(msg, style="dim"))
        state.assistant_header_printed = False


class _UserMessageRenderer(_HistoryItemRenderer):
    """渲染純文字與多模態使用者訊息（附件與圖片僅顯示精簡標籤）。"""

    def matches(self, item: dict[str, Any]) -> bool:
        return item.get("role") == "user"

    @staticmethod
    def _format_user_content(content: Any) -> str:
        if isinstance(content, str):
            raw = content.strip()
            goal_display = extract_goal_display_text(raw)
            return goal_display if goal_display is not None else raw
        if not isinstance(content, list):
            return str(content or "").strip()

        user_text = ""
        has_primary_text = False
        tags: list[str] = []
        image_count = 0

        for part in content:
            if not isinstance(part, dict):
                continue
            part_type = part.get("type")
            if part_type == "input_image":
                image_count += 1
                continue
            if part_type in ("input_text", "text"):
                text_val = str(part.get("text") or "").strip()
                if not has_primary_text:
                    goal_display = extract_goal_display_text(text_val)
                    user_text = goal_display if goal_display is not None else text_val
                    has_primary_text = True
                elif text_val:
                    title_match = _ATTACHMENT_TITLE_RE.match(text_val)
                    name = title_match.group(1).strip() if title_match else "file"
                    tags.append(t("cli.history_attachment_tag", name=name))

        if image_count > 0:
            tags.append(t("cli.history_images_tag", count=image_count))

        if user_text and tags:
            return f"{user_text}\n{' '.join(tags)}"
        return user_text or " ".join(tags)

    def render(
        self,
        item: dict[str, Any],
        renderer: "CliRenderer",
        state: _ReplayState,
    ) -> None:
        display_text = self._format_user_content(item.get("content"))
        if not display_text:
            return
        state.ensure_header(renderer)
        renderer.user(display_text)
        state.assistant_header_printed = False


class _ToolCallItemRenderer(_HistoryItemRenderer):
    """將工具呼叫與對應結果濃縮為單行軌跡，不展開原始輸出。"""

    def matches(self, item: dict[str, Any]) -> bool:
        return item.get("type") == "function_call"

    def render(
        self,
        item: dict[str, Any],
        renderer: "CliRenderer",
        state: _ReplayState,
    ) -> None:
        from pocket_agent.frontend.cli.render import (
            _SOFT_TOOL_STATUS_STYLES,
            _classify_tool_action,
            plain,
        )

        name = str(item.get("name") or "")
        args_raw = str(item.get("arguments") or "")
        call_id = str(item.get("call_id") or "")

        output = state.outputs_by_call_id.get(call_id, "")
        ok, status = classify_tool_result(output)

        real_name = name.split("::")[-1]
        sa_name = name.split("::", 1)[0] if "::" in name else None
        server_tag, real_name = parse_mcp_tool_name(real_name)
        action = _classify_tool_action(real_name.lower())
        target = renderer._extract_tool_target(name, args_raw)

        info = {
            "name": name,
            "real_name": real_name,
            "action": action,
            "action_color": "bold yellow",
            "name_color": "bold cyan" if server_tag else "bold green",
            "target": plain(target) if target else "",
            "summary": plain(target) if target else "",
            "sa_name": sa_name,
            "server_tag": server_tag,
        }

        if status == "error" or not ok:
            bullet_color = "bold red"
            status_note = ""
        elif status in _SOFT_TOOL_STATUS_STYLES:
            bullet_color, i18n_key = _SOFT_TOOL_STATUS_STYLES[status]
            status_note = t(i18n_key)
        else:
            bullet_color = "bold green"
            status_note = ""

        state.ensure_header(renderer)
        lines = renderer._format_tool_lines(("● ", bullet_color), info, status_note=status_note)
        for line in lines:
            renderer.console.print(line)


class _AssistantMessageRenderer(_HistoryItemRenderer):
    """渲染助理 Markdown 回覆，同輪次僅印一次標頭。"""

    def matches(self, item: dict[str, Any]) -> bool:
        return item.get("role") == "assistant"

    @staticmethod
    def _extract_assistant_text(content: Any) -> str:
        if isinstance(content, str):
            raw = content
        elif isinstance(content, list):
            parts = [
                str(p.get("text") or "")
                for p in content
                if isinstance(p, dict) and p.get("type") in ("output_text", "text", "input_text")
            ]
            raw = "\n".join(p for p in parts if p)
        else:
            raw = str(content or "")
        return _SUBAGENT_NOTE_RE.sub("", raw).strip()

    def render(
        self,
        item: dict[str, Any],
        renderer: "CliRenderer",
        state: _ReplayState,
    ) -> None:
        text = self._extract_assistant_text(item.get("content"))
        if not text:
            return
        state.ensure_header(renderer)
        renderer.console.print()
        if not state.assistant_header_printed:
            renderer.console.print(Text("● Pocket Agent", style="bold #B8860B"))
            state.assistant_header_printed = True
        renderer.console.print(create_cli_renderable(text))


_REPLAY_HANDLERS: tuple[_HistoryItemRenderer, ...] = (
    _CompactionItemRenderer(),
    _CodeSearchContextRenderer(),
    _UserMessageRenderer(),
    _ToolCallItemRenderer(),
    _AssistantMessageRenderer(),
)


def replay_session_history(renderer: "CliRenderer", history: list[dict[str, Any]]) -> None:
    """以精簡且捲動友善的格式回放既有對話歷史至終端機。"""
    if not history:
        return

    outputs_by_call_id: dict[str, str] = {}
    for item in history:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "function_call_output" and item.get("call_id"):
            outputs_by_call_id[str(item["call_id"])] = str(item.get("output") or "")

    state = _ReplayState(outputs_by_call_id=outputs_by_call_id)
    for item in history:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "function_call_output" or item.get("role") == "system":
            continue
        for handler in _REPLAY_HANDLERS:
            if handler.matches(item):
                handler.render(item, renderer, state)
                break

    if state.header_printed:
        renderer.console.print()
        renderer.console.print(Text(t("cli.history_replay_footer"), style="dim"))
