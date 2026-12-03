"""上下文預算：解析模型視窗、估算用量、在寫入時截斷工具輸出、超限時清除舊工具結果。

與供應商無關：視窗大小依「使用者設定 → 引擎查詢 → 保底值」解析，預算邏輯只依賴解析出的數字。
"""

import json
import logging
from dataclasses import dataclass
from typing import Any

from pocket_agent.system.constants import (
    CHARS_PER_TOKEN_ESTIMATE,
    DEFAULT_COMPACT_RATIO,
    DEFAULT_COMPACT_TARGET_RATIO,
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_KEEP_RECENT_OUTPUTS,
    DEFAULT_READ_FILE_LINES,
    DEFAULT_RESERVE_OUTPUT_TOKENS,
    DEFAULT_SAFETY_MARGIN_TOKENS,
    DEFAULT_TOOL_OUTPUT_RATIO,
    ESTIMATED_IMAGE_TOKENS,
)

log = logging.getLogger("pocket-agent")

# 向後相容別名 (對齊 constants.py)
COMPACT_RATIO = DEFAULT_COMPACT_RATIO
COMPACT_TARGET_RATIO = DEFAULT_COMPACT_TARGET_RATIO
TOOL_OUTPUT_RATIO = DEFAULT_TOOL_OUTPUT_RATIO
CHARS_PER_TOKEN = CHARS_PER_TOKEN_ESTIMATE
KEEP_RECENT_OUTPUTS = DEFAULT_KEEP_RECENT_OUTPUTS
DEFAULT_RESERVE_OUTPUT = DEFAULT_RESERVE_OUTPUT_TOKENS
DEFAULT_SAFETY_MARGIN = DEFAULT_SAFETY_MARGIN_TOKENS

# 使用率顏色分界
WARN_RATIO = 0.7
CRITICAL_RATIO = 0.85

_PLACEHOLDER = "[舊工具輸出已清除以節省上下文。請依已取得之既有結論繼續完成任務，避免重複檢索相同資料。]"


def format_compact_placeholder(tool_name: str = "", tool_args: str = "") -> str:
    """產生富含語意但不誘導模型重新發起相同查詢的佔位文字。"""
    if not tool_name:
        return _PLACEHOLDER
    args_snippet = " ".join(str(tool_args).split())
    if len(args_snippet) > 60:
        args_snippet = args_snippet[:57] + "..."
    if args_snippet and args_snippet != "{}":
        return (
            f"[舊工具輸出已清除以節省上下文（工具：{tool_name}，參數：{args_snippet}）。"
            "請依既有結論與推論繼續產出，避免重複發起相同檢索。]"
        )
    return f"[舊工具輸出已清除以節省上下文（工具：{tool_name}）。請依既有結論與推論繼續產出，避免重複發起相同檢索。]"


def parse_read_file_range(tool_name: str, tool_args: str) -> tuple[str, int, int] | None:
    """從 read_file 參數解析正規化後的 (path, start_line, end_line)；非 read_file 或無路徑回傳 None。"""
    if tool_name != "read_file":
        return None
    try:
        parsed = json.loads((tool_args or "").strip() or "{}")
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    raw_path = str(parsed.get("path") or parsed.get("target_file") or parsed.get("file") or "").strip()
    if not raw_path:
        return None
    norm_path = raw_path.replace("\\", "/")
    raw_start = parsed.get("start_line")
    raw_end = parsed.get("end_line")
    start = raw_start if isinstance(raw_start, int) and not isinstance(raw_start, bool) and raw_start >= 1 else 1
    if isinstance(raw_end, int) and not isinstance(raw_end, bool) and raw_end >= start:
        end = raw_end
    elif raw_start is not None:
        end = start + DEFAULT_READ_FILE_LINES - 1
    else:
        end = 10**9
    return norm_path, start, end


SOURCE_CONFIG = "設定值"
SOURCE_ENGINE = "供應商查詢"
SOURCE_DEFAULT = "保底值（未設定，供應商未提供）"

_str_token_cache: dict[str, int] = {}
_MAX_TOKEN_CACHE_SIZE = 512


def is_image_part(obj: dict) -> bool:
    """判斷物件是否為多模態圖片項目（避免將 Base64 圖片資料當成純文字估算）。"""
    if obj.get("type") in ("input_image", "image_url"):
        return True
    img_url = obj.get("image_url")
    if isinstance(img_url, str) and img_url.startswith("data:image/"):
        return True
    if isinstance(img_url, dict) and str(img_url.get("url") or "").startswith("data:image/"):
        return True
    return False


def estimate_tokens(obj: Any) -> int:
    """估算 token 數：圖片採固定多模態估算，文字採字元數保守推估並快取。"""
    if isinstance(obj, dict):
        if is_image_part(obj):
            return ESTIMATED_IMAGE_TOKENS
        content = obj.get("content")
        if isinstance(content, list):
            return 10 + sum(estimate_tokens(part) for part in content)
    elif isinstance(obj, list):
        if not obj:
            return 1
        return sum(estimate_tokens(item) for item in obj)

    text = obj if isinstance(obj, str) else str(obj)
    cached = _str_token_cache.get(text)
    if cached is not None:
        return cached
    result = len(text) // CHARS_PER_TOKEN + 1
    if len(text) <= 200_000:
        if len(_str_token_cache) >= _MAX_TOKEN_CACHE_SIZE:
            _str_token_cache.clear()
        _str_token_cache[text] = result
    return result


def resolve_context_window(configured: Any, engine_value: int | None) -> tuple[int, str]:
    """回傳 (視窗 tokens, 來源說明)。無效或非正數的值一律略過。"""
    for value, source in ((configured, SOURCE_CONFIG), (engine_value, SOURCE_ENGINE)):
        try:
            number = int(value) if value is not None else 0
        except TypeError, ValueError:
            number = 0
        if number > 0:
            return number, source
    return DEFAULT_CONTEXT_WINDOW, SOURCE_DEFAULT


@dataclass(frozen=True)
class ContextUsage:
    """某一時間點的上下文使用快照。"""

    used_tokens: int
    window: int
    source: str
    is_estimate: bool
    effective_budget: int = 0

    @property
    def ratio(self) -> float:
        return self.used_tokens / self.window if self.window > 0 else 0.0

    @property
    def effective_ratio(self) -> float:
        return self.used_tokens / self.effective_budget if self.effective_budget > 0 else 0.0

    @property
    def level(self) -> str:
        """回傳 ok／warn／critical，供前端決定顏色。"""
        if self.ratio >= CRITICAL_RATIO:
            return "critical"
        if self.ratio >= WARN_RATIO:
            return "warn"
        return "ok"

    def display_lines(self) -> list[str]:
        from pocket_agent.system.i18n import t

        kind = t("context_usage.kind_estimate") if self.is_estimate else t("context_usage.kind_actual")
        prefix = t("context_usage.prefix_estimate") if self.is_estimate else ""
        lines = [
            t(
                "context_usage.summary_line",
                prefix=prefix,
                used=self.used_tokens,
                window=self.window,
                ratio=self.ratio,
                kind=kind,
            ),
        ]
        if self.effective_budget > 0:
            lines.append(
                t(
                    "context_usage.effective_budget_line",
                    prefix=prefix,
                    used=self.used_tokens,
                    budget=self.effective_budget,
                    ratio=self.effective_ratio,
                )
            )
        source_map = {
            SOURCE_CONFIG: t("context_usage.source_config"),
            SOURCE_ENGINE: t("context_usage.source_engine"),
            SOURCE_DEFAULT: t("context_usage.source_default"),
        }
        lines.append(
            t(
                "context_usage.window_source_line",
                source=source_map.get(self.source, self.source),
            )
        )
        return lines


class ContextBudget:
    """依視窗大小計算預算，並提供截斷與清除工具。"""

    def __init__(
        self,
        window: int,
        source: str = SOURCE_DEFAULT,
        reserve_output: int = DEFAULT_RESERVE_OUTPUT,
        safety_margin: int = DEFAULT_SAFETY_MARGIN,
        compact_target_ratio: float = COMPACT_TARGET_RATIO,
    ):
        self.window = max(1, int(window))
        self.source = source
        self.reserve_output = max(0, int(reserve_output))
        self.safety_margin = max(0, int(safety_margin))
        self.compact_target_ratio = float(compact_target_ratio)

    @property
    def effective_input_budget(self) -> int:
        """可用輸入預算 ＝ 有效視窗 － 預留輸出空間 － 安全餘裕。最低不小於 1000 tokens。"""
        budget = self.window - self.reserve_output - self.safety_margin
        return max(1000, budget)

    @property
    def compact_threshold(self) -> int:
        """超過可用輸入預算的 COMPACT_RATIO 時觸發清除工具輸出。"""
        return int(self.effective_input_budget * COMPACT_RATIO)

    @property
    def compact_target_tokens(self) -> int:
        """清除舊工具輸出時的目標水位，低於觸發門檻以避免頻繁觸發。"""
        return int(self.effective_input_budget * self.compact_target_ratio)

    @property
    def max_tool_output_chars(self) -> int:
        return max(500, int(self.effective_input_budget * TOOL_OUTPUT_RATIO * CHARS_PER_TOKEN))

    def truncate_tool_output(
        self,
        text: Any,
        tool_name: str = "",
        call_id: str = "",
        is_sensitive: bool = False,
    ) -> Any:
        """工具輸出寫入 history 前進行動態檢查；超限時啟動落盤虛擬化與雙端切片。"""
        if not isinstance(text, str):
            return text
        limit = self.max_tool_output_chars
        if len(text) <= limit:
            return text
        log.warning("Tool output truncated on append (from %d to %d chars).", len(text), limit)
        from pocket_agent.core.spillover import default_spillover

        return default_spillover.spill_or_pass(
            text,
            tool_name=tool_name,
            call_id=call_id,
            max_chars=limit,
            is_sensitive=is_sensitive,
        )

    def estimate_items(self, items: list, instructions: str = "", tools: list | None = None) -> int:
        """估算送出內容（含 instructions 與 tools schema）的 token 數。"""
        total = sum(estimate_tokens(item) for item in items)
        total += estimate_tokens(instructions) if instructions else 0
        total += estimate_tokens(tools) if tools else 0
        return total

    def snapshot(
        self,
        items: list,
        instructions: str = "",
        tools: list | None = None,
        actual_input_tokens: int = 0,
        estimated_tokens: int | None = None,
    ) -> ContextUsage:
        """有供應商回報的實際 input tokens 時採用實際值，否則沿用既有的估算值或重新估算。"""
        if actual_input_tokens > 0:
            return ContextUsage(
                actual_input_tokens,
                self.window,
                self.source,
                False,
                effective_budget=self.effective_input_budget,
            )
        resolved_tokens = (
            estimated_tokens if estimated_tokens is not None else self.estimate_items(items, instructions, tools)
        )
        return ContextUsage(
            resolved_tokens,
            self.window,
            self.source,
            True,
            effective_budget=self.effective_input_budget,
        )

    def compact_and_estimate(
        self,
        items: list,
        instructions: str = "",
        tools: list | None = None,
        *,
        keep_recent_outputs: int | None = None,
    ) -> tuple[int, int]:
        """超過門檻時，優先清除已被較新重疊讀取取代的舊輸出，再由舊到新替換，回傳 (清除筆數, 估算 tokens)。

        最近 keep_recent 筆輸出不清除（至少保留 KEEP_RECENT_OUTPUTS 筆）。關鍵指引與技能輸出受白名單保護。
        """
        total = self.estimate_items(items, instructions, tools)
        if total <= self.compact_threshold:
            return 0, total

        # 建立 call_id -> function_call 映射，識別產生輸出的工具名稱與參數
        call_map: dict[str, dict] = {
            m.get("call_id"): m
            for m in items
            if isinstance(m, dict) and m.get("type") == "function_call" and m.get("call_id")
        }

        output_idx = [
            i for i, item in enumerate(items) if isinstance(item, dict) and item.get("type") == "function_call_output"
        ]
        keep_recent = (
            KEEP_RECENT_OUTPUTS if keep_recent_outputs is None else max(KEEP_RECENT_OUTPUTS, int(keep_recent_outputs))
        )
        candidates = output_idx[:-keep_recent] if keep_recent else output_idx

        read_ranges: dict[int, tuple[str, int, int]] = {}
        for idx in output_idx:
            out_val = items[idx].get("output")
            if isinstance(out_val, str) and out_val.startswith("[舊工具輸出已清除"):
                continue
            fc = call_map.get(items[idx].get("call_id"), {})
            parsed = parse_read_file_range(fc.get("name", ""), str(fc.get("arguments", "")))
            if parsed is not None:
                read_ranges[idx] = parsed

        cleared = 0

        def _try_clear(idx: int) -> bool:
            nonlocal total, cleared
            old = items[idx].get("output")
            if not isinstance(old, str) or old.startswith("[舊工具輸出已清除"):
                return False
            # 保護白名單：避免 use_skill 或核心規範 (AGENTS.md/PROJECT_INSTRUCTIONS.md) 被清除導致失憶死循環
            fc = call_map.get(items[idx].get("call_id"), {})
            tool_name = fc.get("name", "")
            tool_args = str(fc.get("arguments", ""))
            if tool_name == "use_skill" or any(p in tool_args for p in ("AGENTS.md", "PROJECT_INSTRUCTIONS.md")):
                return False
            placeholder_text = format_compact_placeholder(tool_name, tool_args)
            total -= max(0, estimate_tokens(old) - estimate_tokens(placeholder_text))
            items[idx]["output"] = placeholder_text
            cleared += 1
            return True

        # Pass 1：優先清除已被後續同檔案重疊讀取取代的舊 read_file 輸出，避免洗掉唯一且仍需使用的檔案內容
        for i in candidates:
            if total <= self.compact_target_tokens:
                break
            rng = read_ranges.get(i)
            if rng is None:
                continue
            path_i, s1, e1 = rng
            if any(j > i and path_j == path_i and s1 <= e2 and s2 <= e1 for j, (path_j, s2, e2) in read_ranges.items()):
                _try_clear(i)

        # Pass 2：若仍高於目標水位，依既有由舊到新順序繼續清除
        for i in candidates:
            if total <= self.compact_target_tokens:
                break
            _try_clear(i)

        if cleared:
            log.info("Context compaction: cleared %d old tool outputs (est. %d tokens now).", cleared, total)
        return cleared, total

    def compact(
        self,
        items: list,
        instructions: str = "",
        tools: list | None = None,
        *,
        keep_recent_outputs: int | None = None,
    ) -> int:
        """超過門檻時，由舊到新把工具輸出換成佔位文字（保留 call／output 成對）。回傳清除筆數。"""
        cleared, _ = self.compact_and_estimate(
            items,
            instructions,
            tools,
            keep_recent_outputs=keep_recent_outputs,
        )
        return cleared
