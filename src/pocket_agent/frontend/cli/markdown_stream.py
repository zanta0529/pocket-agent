"""CLI 段落級串流 Markdown 切分與策略模組（Strategy / Factory / Template Method）。"""

import copy
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from time import monotonic
from typing import Any

from rich.console import Console, ConsoleOptions, RenderableType, RenderResult
from rich.markdown import Heading, Markdown, MarkdownContext, MarkdownElement
from rich.syntax import Syntax
from rich.text import Text

from pocket_agent.system.constants import CLI_MARKDOWN_STREAM_MAX_BLOCK_LINES

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")
_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+")
_HR_RE = re.compile(r"^[ ]{0,3}(?:[-*_][ \t]*){3,}$")
_HTML_BLOCK_RE = re.compile(r"^\s*<(?:!DOCTYPE|/?[A-Za-z][A-Za-z0-9-]*(?:\s|>|/))", re.IGNORECASE)

_HEADING_STYLES: dict[str, str] = {
    "h1": "bold underline",
    "h2": "bold cyan",
}


class _CompactHeading(Heading):
    """靠左且不畫大方框的緊湊型 Markdown 標題元件（Template Method）。"""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        _ = console, options
        text = self.text.copy()
        text.justify = "left"
        text.stylize(_HEADING_STYLES.get(self.tag, "bold"))
        yield text


class _RawHtmlBlock(MarkdownElement):
    """保留原始 HTML 區塊內容，避免 Rich Markdown 以 UnknownElement 靜默忽略（Template Method）。"""

    def __init__(self) -> None:
        self._chunks: list[str] = []

    def on_text(self, context: MarkdownContext, text: str) -> None:
        _ = context
        self._chunks.append(text)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        _ = console, options
        raw = "".join(self._chunks).strip("\n")
        if raw:
            yield Text(raw)


class CliMarkdown(Markdown):
    """CLI 專用的緊湊型 Rich Markdown 渲染器（Template Method）。"""

    elements = {
        **Markdown.elements,
        "heading_open": _CompactHeading,
        "html_block": _RawHtmlBlock,
    }

    def _flatten_tokens(self, tokens: Iterable[Any]) -> Iterable[Any]:
        for token in super()._flatten_tokens(tokens):
            if token.type == "html_inline" and token.content not in ("<kbd>", "</kbd>"):
                copied = copy.copy(token)
                copied.type = "text"
                yield copied
            else:
                yield token


def create_cli_markdown(text: str) -> Markdown:
    """建立供 CLI 即時串流與歷史回放共用的 Markdown 物件（Factory）。"""
    return CliMarkdown(text)


class BlockRenderStrategy(ABC):
    """CLI 單一輸出區塊的格式偵測與渲染策略介面（Strategy Pattern）。"""

    @abstractmethod
    def supports(self, text: str) -> bool:
        """判斷此策略是否適用於給定的輸出區塊。"""

    @abstractmethod
    def render(self, text: str) -> RenderableType:
        """將輸出區塊轉換為 Rich Renderable 物件。"""


class JsonBlockRenderStrategy(BlockRenderStrategy):
    """純 JSON 區塊渲染策略：以 JSON 語法高亮與縮排顯示（不吞字元）。"""

    def supports(self, text: str) -> bool:
        stripped = text.strip()
        if not stripped or stripped[0] not in "{[":
            return False
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return False
        return isinstance(parsed, (dict, list))

    def render(self, text: str) -> RenderableType:
        return Syntax(text.strip(), "json", word_wrap=True)


class HtmlBlockRenderStrategy(BlockRenderStrategy):
    """純 HTML 區塊渲染策略：保留標籤並以 HTML 語法高亮顯示。"""

    def supports(self, text: str) -> bool:
        stripped = text.strip()
        if not _HTML_BLOCK_RE.match(stripped):
            return False
        return "</" in stripped or stripped.upper().startswith("<!DOCTYPE")

    def render(self, text: str) -> RenderableType:
        return Syntax(text.strip(), "html", word_wrap=True)


class MarkdownBlockRenderStrategy(BlockRenderStrategy):
    """預設 Markdown 區塊渲染策略（含混排 HTML 的安全保留）。"""

    def supports(self, text: str) -> bool:
        _ = text
        return True

    def render(self, text: str) -> RenderableType:
        return create_cli_markdown(text)


_BLOCK_RENDER_STRATEGIES: tuple[BlockRenderStrategy, ...] = (
    JsonBlockRenderStrategy(),
    HtmlBlockRenderStrategy(),
    MarkdownBlockRenderStrategy(),
)


def create_cli_renderable(text: str) -> RenderableType:
    """依區塊內容自動選擇最合適的 Rich Renderable 渲染物件（Factory）。"""
    for strategy in _BLOCK_RENDER_STRATEGIES:
        if strategy.supports(text):
            return strategy.render(text)
    return create_cli_markdown(text)


class StreamingMarkdownBuffer:
    """將逐字元串流文字依 Markdown 區塊邊界切分為可獨立渲染的完整段落。"""

    def __init__(self, max_block_lines: int = CLI_MARKDOWN_STREAM_MAX_BLOCK_LINES) -> None:
        self._max_block_lines = max(1, max_block_lines)
        self._lines: list[str] = []
        self._partial: str = ""
        self._in_fence: bool = False
        self._fence_char: str = ""
        self._fence_len: int = 0

    def has_pending(self) -> bool:
        """回傳是否尚有未輸出的緩衝內容。"""
        return bool(self._lines or self._partial.strip())

    def reset(self) -> None:
        """清空所有內部緩衝與圍欄狀態。"""
        self._lines.clear()
        self._partial = ""
        self._in_fence = False
        self._fence_char = ""
        self._fence_len = 0

    def _emit_lines(self) -> str | None:
        if not self._lines:
            return None
        block = "\n".join(self._lines)
        self._lines.clear()
        return block if block.strip() else None

    def _is_table_block(self) -> bool:
        return bool(self._lines) and all("|" in item for item in self._lines)

    def _is_json_like_block(self) -> bool:
        return bool(self._lines) and self._lines[0].lstrip().startswith(("{", "["))

    def _process_line(self, line: str, emitted: list[str]) -> None:
        if self._in_fence:
            self._lines.append(line)
            close_match = _FENCE_CLOSE_RE.match(line)
            if close_match:
                marker = close_match.group(1)
                if marker[0] == self._fence_char and len(marker) >= self._fence_len:
                    self._in_fence = False
                    self._fence_char = ""
                    self._fence_len = 0
                    if block := self._emit_lines():
                        emitted.append(block)
            return

        open_match = _FENCE_OPEN_RE.match(line)
        if open_match:
            marker, info = open_match.group(1), open_match.group(2)
            if not (marker[0] == "`" and "`" in info):
                if block := self._emit_lines():
                    emitted.append(block)
                self._in_fence = True
                self._fence_char = marker[0]
                self._fence_len = len(marker)
                self._lines.append(line)
                return

        if not line.strip():
            if block := self._emit_lines():
                emitted.append(block)
            return

        if _ATX_HEADING_RE.match(line):
            if block := self._emit_lines():
                emitted.append(block)
            emitted.append(line)
            return

        if _HR_RE.match(line) and not self._is_table_block():
            if block := self._emit_lines():
                emitted.append(block)
            emitted.append(line)
            return

        self._lines.append(line)
        if not self._is_table_block() and not self._is_json_like_block() and len(self._lines) >= self._max_block_lines:
            if block := self._emit_lines():
                emitted.append(block)

    def feed(self, chunk: str) -> list[str]:
        """吸收新的串流片段，回傳本次已完成定稿的 Markdown 區塊清單。"""
        if not chunk:
            return []
        normalized = chunk.replace("\r\n", "\n").replace("\r", "\n")
        self._partial += normalized
        emitted: list[str] = []
        while "\n" in self._partial:
            line, self._partial = self._partial.split("\n", 1)
            self._process_line(line, emitted)
        return emitted

    def flush(self) -> str | None:
        """強制結束並輸出目前剩餘的所有緩衝內容。"""
        if self._partial:
            self._lines.append(self._partial)
            self._partial = ""
        self._in_fence = False
        self._fence_char = ""
        self._fence_len = 0
        return self._emit_lines()


class StreamTextStrategy(ABC):
    """CLI 串流文字輸出策略介面（Strategy Pattern）。"""

    needs_trailing_newline: bool = False

    @abstractmethod
    def write(self, chunk: str, console: Console, *, is_first_chunk: bool = False) -> bool:
        """處理傳入的串流文字片段，回傳本次是否實際輸出內容至 console。"""

    @abstractmethod
    def flush(self, console: Console) -> bool:
        """將尚未輸出的緩衝內容印出至 console，回傳是否實際輸出。"""

    @abstractmethod
    def reset(self) -> None:
        """重置策略內部狀態。"""


class BlockMarkdownStreamStrategy(StreamTextStrategy):
    """段落級串流 Markdown 渲染策略（方案 A1）：完成一個區塊即渲染印出。"""

    needs_trailing_newline: bool = False

    def __init__(self, max_block_lines: int = CLI_MARKDOWN_STREAM_MAX_BLOCK_LINES) -> None:
        self._buffer = StreamingMarkdownBuffer(max_block_lines=max_block_lines)
        self._blocks_emitted: int = 0

    def _print_block(self, block: str, console: Console) -> None:
        if self._blocks_emitted > 0:
            console.print()
        console.print(create_cli_renderable(block))
        self._blocks_emitted += 1

    def write(self, chunk: str, console: Console, *, is_first_chunk: bool = False) -> bool:
        _ = is_first_chunk
        blocks = self._buffer.feed(chunk)
        for block in blocks:
            self._print_block(block, console)
        return bool(blocks)

    def flush(self, console: Console) -> bool:
        block = self._buffer.flush()
        if block is None:
            return False
        self._print_block(block, console)
        return True

    def reset(self) -> None:
        self._buffer.reset()
        self._blocks_emitted = 0


class PlainTextStreamStrategy(StreamTextStrategy):
    """純文字微批次即時串流後備策略。"""

    needs_trailing_newline: bool = True

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._chunk_len: int = 0
        self._last_flush: float = 0.0

    def write(self, chunk: str, console: Console, *, is_first_chunk: bool = False) -> bool:
        self._chunks.append(chunk)
        self._chunk_len += len(chunk)
        now = monotonic()
        if is_first_chunk or "\n" in chunk or self._chunk_len >= 16 or (now - self._last_flush) >= 0.04:
            return self.flush(console)
        return False

    def flush(self, console: Console) -> bool:
        if not self._chunks:
            return False
        text_str = "".join(self._chunks)
        self._chunks.clear()
        self._chunk_len = 0
        self._last_flush = monotonic()
        console.print(text_str, end="", highlight=False, markup=False)
        return True

    def reset(self) -> None:
        self._chunks.clear()
        self._chunk_len = 0
        self._last_flush = 0.0


def create_stream_text_strategy(*, render_markdown: bool = True) -> StreamTextStrategy:
    """依渲染模式建立對應的串流輸出策略（Factory Pattern）。"""
    if render_markdown:
        return BlockMarkdownStreamStrategy()
    return PlainTextStreamStrategy()
