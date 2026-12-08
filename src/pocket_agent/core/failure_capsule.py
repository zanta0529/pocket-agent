"""超長錯誤輸出之失敗精煉摘要擷取器（Strategy Pattern）。

當 pytest、ruff 或 Python Traceback 輸出超過 Spillover 閾值時，
自動提煉關鍵失敗案例與斷言差異，避免傳統頭尾截斷遺漏中段錯誤細節。
"""

import re
from abc import ABC, abstractmethod

from pocket_agent.system.constants import DEFAULT_FAILURE_CAPSULE_MAX_CHARS

_RUFF_LINE_RE = re.compile(r"^[^\s].+?:\d+:\d+:\s+[A-Z]\d+\s+.+$")
_RUFF_FOUND_RE = re.compile(r"^Found\s+\d+\s+error", re.IGNORECASE)


class FailureCapsuleExtractor(ABC):
    """失敗精煉策略介面。"""

    @abstractmethod
    def matches(self, text: str) -> bool:
        """判斷輸出是否符合本策略負責的錯誤格式。"""

    @abstractmethod
    def extract(self, text: str, max_chars: int) -> str | None:
        """從全文萃取關鍵失敗摘要；無有效內容時回傳 None。"""


class PytestCapsuleExtractor(FailureCapsuleExtractor):
    """提煉 pytest FAILURES 區段中的失敗測試名稱、斷言行 (E ...) 與最終摘要。"""

    def matches(self, text: str) -> bool:
        return ("=== FAILURES ===" in text or "short test summary info" in text) and (
            "FAILED " in text or "\nE   " in text or text.startswith("E   ")
        )

    def extract(self, text: str, max_chars: int) -> str | None:
        lines = text.splitlines()
        picked: list[str] = []
        in_failures = False
        in_summary = False

        for line in lines:
            stripped = line.strip()
            if "=== FAILURES ===" in line:
                in_failures = True
                in_summary = False
                continue
            if "=== short test summary info ===" in line:
                in_failures = False
                in_summary = True
                picked.append(line)
                continue
            if in_summary:
                if stripped.startswith("=") and ("failed" in stripped.lower() or "error" in stripped.lower()):
                    picked.append(line)
                    break
                if stripped:
                    picked.append(line)
                continue
            if in_failures:
                if stripped.startswith("___ ") and stripped.endswith(" ___"):
                    picked.append(line)
                elif line.startswith("E   "):
                    picked.append(line)
                elif stripped.startswith(("FAILED ", "ERROR ")) or ": AssertionError" in line:
                    picked.append(line)
            elif stripped.startswith("FAILED "):
                picked.append(line)

        if not picked:
            return None
        return _bounded_join(picked, max_chars)


class RuffCapsuleExtractor(FailureCapsuleExtractor):
    """提煉 ruff check 違規行與最終錯誤統計。"""

    def matches(self, text: str) -> bool:
        hits = 0
        for line in text.splitlines():
            if _RUFF_LINE_RE.match(line):
                hits += 1
                if hits >= 2:
                    return True
        return False

    def extract(self, text: str, max_chars: int) -> str | None:
        picked = [line for line in text.splitlines() if _RUFF_LINE_RE.match(line) or _RUFF_FOUND_RE.match(line.strip())]
        if not picked:
            return None
        return _bounded_join(picked, max_chars)


class TracebackCapsuleExtractor(FailureCapsuleExtractor):
    """提煉 Python Traceback 最後一段呼叫堆疊與例外訊息。"""

    def matches(self, text: str) -> bool:
        return "Traceback (most recent call last):" in text

    def extract(self, text: str, max_chars: int) -> str | None:
        idx = text.rfind("Traceback (most recent call last):")
        if idx == -1:
            return None
        tail_lines = [line for line in text[idx:].splitlines() if line.strip()]
        if len(tail_lines) < 2:
            return None
        # 保留最後一個 Traceback 的完整末端（最多 25 行）
        return _bounded_join(tail_lines[-25:], max_chars)


def _bounded_join(lines: list[str], max_chars: int) -> str:
    out: list[str] = []
    used = 0
    for line in lines:
        add_len = len(line) + 1
        if used + add_len > max_chars:
            out.append("... [capsule truncated]")
            break
        out.append(line)
        used += add_len
    return "\n".join(out)


_EXTRACTORS: tuple[FailureCapsuleExtractor, ...] = (
    PytestCapsuleExtractor(),
    RuffCapsuleExtractor(),
    TracebackCapsuleExtractor(),
)


def extract_failure_capsule(
    text: str,
    *,
    max_chars: int = DEFAULT_FAILURE_CAPSULE_MAX_CHARS,
) -> str | None:
    """依序嘗試失敗精煉策略；符合格式時回傳濃縮摘要，否則回傳 None。"""
    if not text or max_chars <= 0:
        return None
    for extractor in _EXTRACTORS:
        if extractor.matches(text):
            body = extractor.extract(text, max_chars)
            if body:
                return body
    return None
