"""長期記憶 MCP 安全策略與驗證模組（Strategy Pattern）。"""

import os

from mcp_servers._shared import CONSTANTS, SENSITIVE_COL_RE, DefaultRedactionPolicy, t

MAX_ENTRIES_PER_SCOPE = CONSTANTS.memory_max_entries_per_scope
MAX_KEY_CHARS = CONSTANTS.memory_max_key_chars
MAX_VALUE_CHARS = CONSTANTS.memory_max_value_chars
DEFAULT_TOP_K = CONSTANTS.memory_default_top_k
MAX_TOP_K = CONSTANTS.memory_max_top_k
MAX_RETRIEVE_ITEMS = CONSTANTS.memory_max_retrieve_items
MAX_FILE_BYTES = CONSTANTS.memory_max_file_bytes
MAX_TRACKED_FILES = CONSTANTS.memory_max_tracked_files
TRACKED_FILE_MAX_BYTES = CONSTANTS.memory_tracked_file_max_bytes
MAX_OUTPUT_CHARS = CONSTANTS.max_output_chars

WRITE_SCOPES = frozenset({"workspace", "global"})
READ_SCOPES = frozenset({"workspace", "global", "all"})
_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})
_MAX_QUERY_CHARS = 200


def is_memory_enabled() -> bool:
    """檢查 MEMORY_ENABLED 環境變數是否啟用（預設啟用；設為 false/0/no/off 停用）。"""
    raw = (os.getenv("MEMORY_ENABLED") or "").strip().lower()
    return raw not in _DISABLED_VALUES


def validate_scope(scope: str, *, allow_all: bool = False) -> str:
    """驗證並正規化記憶範圍參數。"""
    norm = (scope or "").strip().lower()
    allowed = READ_SCOPES if allow_all else WRITE_SCOPES
    if norm not in allowed:
        opts = " / ".join(sorted(allowed))
        raise ValueError(t("memory_mcp.invalid_scope", scope=scope, allowed=opts))
    return norm


def validate_key(key: str) -> str:
    """驗證記憶鍵名（不可為空、不可含換行或控制字元，且不得超過上限）。"""
    if not isinstance(key, str):
        raise ValueError(t("memory_mcp.invalid_key", max_chars=MAX_KEY_CHARS))
    cleaned = key.strip()
    if not cleaned or len(cleaned) > MAX_KEY_CHARS or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError(t("memory_mcp.invalid_key", max_chars=MAX_KEY_CHARS))
    return cleaned


def validate_value(value: str) -> str:
    """驗證記憶內容（不可為空、不可含空字元，且不得超過上限）。"""
    if not isinstance(value, str):
        raise ValueError(t("memory_mcp.invalid_value", max_chars=MAX_VALUE_CHARS))
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_VALUE_CHARS or "\x00" in cleaned:
        raise ValueError(t("memory_mcp.invalid_value", max_chars=MAX_VALUE_CHARS))
    return cleaned


def validate_query(query: str) -> list[str]:
    """驗證搜尋關鍵字並拆分為小寫詞彙清單。"""
    if not isinstance(query, str):
        raise ValueError(t("memory_mcp.invalid_query"))
    cleaned = query.strip()
    if not cleaned or len(cleaned) > _MAX_QUERY_CHARS or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError(t("memory_mcp.invalid_query"))
    keywords = [kw.strip().lower() for kw in cleaned.split() if kw.strip()]
    if not keywords:
        raise ValueError(t("memory_mcp.invalid_query"))
    return keywords


class MemoryRedactionPolicy(DefaultRedactionPolicy):
    """長期記憶雙向機密防護策略（寫入攔截 ＋ 讀取遮罩截斷）。"""

    def check_write_secret(self, key: str, value: str) -> str | None:
        """於寫入前檢查鍵名與內容是否疑似包含機密或憑證。"""
        if SENSITIVE_COL_RE.search(key):
            return "敏感欄位鍵名"
        if self.redact(value) != value:
            return "疑似包含憑證或金鑰"
        return None

    def sanitize_output(self, text: str, *, hint: str = "") -> tuple[str, bool]:
        """先對讀取結果執行機密遮罩，再安全截斷至單次輸出上限。"""
        redacted = self.redact(text)
        return self.truncate_output(redacted, max_chars=MAX_OUTPUT_CHARS, hint=hint)


MEMORY_REDACTION = MemoryRedactionPolicy()
