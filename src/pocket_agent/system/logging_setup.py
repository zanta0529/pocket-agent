"""PocketAgent 全域日誌設定與終端機柔和格式器。"""

from __future__ import annotations

import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from typing import Any

from pocket_agent.system.config import config
from pocket_agent.system.constants import LOG_BACKUP_COUNT, LOG_FILE_MAX_BYTES
from pocket_agent.system.paths import log_dir

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
_logging_setup_done = False


class ConsoleFormatter(logging.Formatter):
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
            # 若目前 sys.stderr 已被 Rich.Live 導向 FileProxy，Live 會自動在區塊上方新行印出，無須前置換行
            if getattr(sys.stderr, "rich_proxied_file", None) is not None:
                return body
            # 在前置補上換行，確保日誌不與即時 Spinner (如「⠸ 思考中…」) 擠在同一行
            return f"\n{body}"
        finally:
            record.exc_info, record.exc_text, record.stack_info = exc_info, exc_text, stack_info


class DynamicStderrHandler(logging.StreamHandler):
    """動態解析目前 sys.stderr 的終端機日誌處理器，確保自動跟隨 Rich.Live 的 FileProxy。"""

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self) -> Any:
        return sys.stderr

    @stream.setter
    def stream(self, _value: Any) -> None:
        pass

    def emit(self, record: logging.LogRecord) -> None:
        if self.stream is None:
            return
        super().emit(record)


def setup_logging() -> None:
    """初始化檔案輪轉與終端機日誌處理器（單次冪等）。"""
    global _logging_setup_done
    if _logging_setup_done:
        return
    _logging_setup_done = True

    log_name = f"agent_{time.strftime('%Y-%m-%d')}.log"
    log_path = log_dir() / log_name

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=LOG_FILE_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handlers: list[logging.Handler] = [file_handler]

    if sys.stderr is not None:
        console_handler = DynamicStderrHandler()
        console_handler.setFormatter(ConsoleFormatter(LOG_FORMAT))
        handlers.append(console_handler)

    log_level = str(config.get("system.log_level", "WARNING")).upper()

    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format=LOG_FORMAT,
        handlers=handlers,
    )

    for noisy in (
        "httpx",
        "httpcore",
        "openai",
        "PIL",
        "urllib3",
        "asyncio",
        "keyring",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)


log = logging.getLogger("pocket-agent")
