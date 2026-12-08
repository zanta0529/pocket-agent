"""專案 .env 危險環境變數防毒化載入守衛（Security Guard）。"""

import logging
import os
from pathlib import Path

from dotenv import dotenv_values

from pocket_agent.system.constants import BLOCKED_DOTENV_EXACT_KEYS, BLOCKED_DOTENV_PREFIXES

log = logging.getLogger("pocket-agent")


def is_blocked_dotenv_key(key: str) -> bool:
    """檢查環境變數名稱是否屬於 .env 禁止覆寫的危險系統鍵。"""
    cleaned = str(key or "").strip().upper()
    if not cleaned:
        return True
    if cleaned in BLOCKED_DOTENV_EXACT_KEYS:
        return True
    return cleaned.startswith(BLOCKED_DOTENV_PREFIXES)


def load_safe_dotenv(dotenv_path: Path | str, *, override: bool = False) -> list[str]:
    """安全載入 .env 檔案，過濾可能劫持直譯器、Shell 或 TLS 的危險鍵並回傳被略過的鍵名。"""
    path = Path(dotenv_path)
    if not path.is_file():
        return []

    raw_values = dotenv_values(path)
    skipped: list[str] = []

    for raw_key, value in raw_values.items():
        if not raw_key:
            continue
        if is_blocked_dotenv_key(raw_key):
            skipped.append(raw_key)
            log.warning("略過 .env 中受安全政策封鎖之環境變數：%s", raw_key)
            continue
        if value is None:
            continue
        if override or raw_key not in os.environ:
            os.environ[raw_key] = value

    return skipped
