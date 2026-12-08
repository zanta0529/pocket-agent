"""局部檔案替換演算法與多階段診斷模組。"""

from dataclasses import dataclass

from pocket_agent.system.constants import (
    REPLACE_DIAGNOSTIC_MAX_MATCHES,
    REPLACE_SCOPE_DRIFT_LINES,
    TOOL_TARGET_NOT_FOUND_PREFIX,
)
from pocket_agent.system.i18n import t
from pocket_agent.tools.edit_recovery import format_edit_recovery_block


@dataclass(frozen=True)
class ReplacePlan:
    """封裝 replace_file_content 多策略匹配與診斷結果。"""

    matched: bool
    new_content: str = ""
    diagnostic: str = ""


def _find_exact_match_locations(content: str, target_str: str) -> list[tuple[int, int]]:
    """回傳 target_str 在全文中所有精確匹配的 (start_line, end_line)（1-based）。"""
    locations: list[tuple[int, int]] = []
    pos = 0
    step = max(len(target_str), 1)
    while True:
        idx = content.find(target_str, pos)
        if idx == -1:
            break
        start_ln = content.count("\n", 0, idx) + 1
        end_ln = content.count("\n", 0, idx + max(len(target_str) - 1, 0)) + 1
        locations.append((start_ln, max(start_ln, end_ln)))
        pos = idx + step
    return locations


def _find_trailing_ws_spans(lines: list[str], target_str: str) -> list[tuple[int, int]]:
    """忽略每行行尾空白與換行差異，回傳相符區間 [start_idx, end_idx)。"""
    target_lines = target_str.splitlines()
    if not target_lines:
        return []
    norm_target = [line.rstrip(" \t") for line in target_lines]
    if len(norm_target) == 1 and not norm_target[0]:
        return []

    norm_lines = [line.rstrip("\r\n").rstrip(" \t") for line in lines]
    span_len = len(norm_target)
    if span_len > len(norm_lines):
        return []

    spans: list[tuple[int, int]] = []
    idx = 0
    limit = len(norm_lines) - span_len
    while idx <= limit:
        if norm_lines[idx : idx + span_len] == norm_target:
            spans.append((idx, idx + span_len))
            idx += span_len
        else:
            idx += 1
    return spans


def _replace_line_spans(
    lines: list[str],
    spans: list[tuple[int, int]],
    target_str: str,
    replacement: str,
) -> str:
    """依行區間替換命中段落，並於必要時保留原末尾換行符號。"""
    target_ends_with_nl = target_str.endswith(("\n", "\r"))
    rep_ends_with_nl = replacement.endswith(("\n", "\r"))

    parts: list[str] = []
    cursor = 0
    for s_idx, e_idx in spans:
        parts.extend(lines[cursor:s_idx])
        span_text = "".join(lines[s_idx:e_idx])
        rep_text = replacement
        if span_text.endswith("\n") and not target_ends_with_nl and not rep_ends_with_nl:
            rep_text = replacement + "\n"
        parts.append(rep_text)
        cursor = e_idx
    parts.extend(lines[cursor:])
    return "".join(parts)


def _ambiguous_match_error(count: int, *, scoped: bool) -> str:
    if scoped:
        return (
            f"[ERROR] 在指定的行數範圍內找到 {count} 處相符的 target 字串，"
            "請設定 allow_multiple=true 或再縮小範圍以確保唯一性。"
        )
    return (
        f"[ERROR] 找到 {count} 處相符的 target 字串。"
        "請設定 allow_multiple=true、提供更多上下文，或指定 start_line/end_line 確保唯一性。"
    )


def _apply_replace_in_slice(
    lines: list[str],
    start_idx: int,
    end_idx: int,
    target_str: str,
    replacement: str,
    allow_multiple: bool,
    *,
    allow_ambiguous: bool = True,
    scoped_error: bool = True,
) -> tuple[str | None, str | None]:
    """在指定行切片嘗試精確匹配與忽略行尾空白兩階段替換。"""
    prefix = "".join(lines[:start_idx])
    scope_lines = lines[start_idx:end_idx]
    scope = "".join(scope_lines)
    suffix = "".join(lines[end_idx:])

    exact_count = scope.count(target_str)
    if exact_count == 1 or (exact_count > 1 and allow_multiple):
        return prefix + scope.replace(target_str, replacement) + suffix, None
    if exact_count > 1:
        if not allow_ambiguous:
            return None, None
        return None, _ambiguous_match_error(exact_count, scoped=scoped_error)

    ws_spans = _find_trailing_ws_spans(scope_lines, target_str)
    if len(ws_spans) == 1 or (len(ws_spans) > 1 and allow_multiple):
        new_scope = _replace_line_spans(scope_lines, ws_spans, target_str, replacement)
        return prefix + new_scope + suffix, None
    if len(ws_spans) > 1:
        if not allow_ambiguous:
            return None, None
        return None, _ambiguous_match_error(len(ws_spans), scoped=scoped_error)
    return None, None


def _format_match_locations(locations: list[tuple[int, int]]) -> str:
    """將行號區間清單格式化為簡潔的位置字串。"""
    shown = [f"L{s}" if s == e else f"L{s}-L{e}" for s, e in locations[:REPLACE_DIAGNOSTIC_MAX_MATCHES]]
    suffix = ", ..." if len(locations) > REPLACE_DIAGNOSTIC_MAX_MATCHES else ""
    return ", ".join(shown) + suffix


def _find_all_match_locations(content: str, lines: list[str], target_str: str) -> list[tuple[int, int]]:
    """搜尋全文所有精確或忽略行尾空白匹配的 1-based 行號區間。"""
    exact_locs = _find_exact_match_locations(content, target_str)
    if exact_locs:
        return exact_locs
    return [(s_idx + 1, e_idx) for s_idx, e_idx in _find_trailing_ws_spans(lines, target_str)]


def resolve_replace_content(
    content: str,
    target_str: str,
    replacement: str,
    start_line: int | None,
    end_line: int | None,
    allow_multiple: bool,
) -> ReplacePlan:
    """依序執行精確、容錯空白、有界偏移自動對齊與診斷回報四階段策略。"""
    lines = content.splitlines(keepends=True)
    total_lines = len(lines)

    if start_line or end_line:
        start_idx = min(total_lines, max(0, int(start_line) - 1)) if start_line else 0
        end_idx = min(total_lines, max(start_idx, int(end_line))) if end_line else total_lines

        new_content, err = _apply_replace_in_slice(
            lines,
            start_idx,
            end_idx,
            target_str,
            replacement,
            allow_multiple,
        )
        if err is not None:
            return ReplacePlan(matched=False, diagnostic=err)
        if new_content is not None:
            return ReplacePlan(matched=True, new_content=new_content)

        # 指定行數未命中時，僅於非多重替換且上下有界偏移範圍內唯一相符才自動對齊
        exp_start = max(0, start_idx - REPLACE_SCOPE_DRIFT_LINES)
        exp_end = min(total_lines, end_idx + REPLACE_SCOPE_DRIFT_LINES)
        if not allow_multiple and (exp_start, exp_end) != (start_idx, end_idx):
            aligned_content, _ = _apply_replace_in_slice(
                lines,
                exp_start,
                exp_end,
                target_str,
                replacement,
                allow_multiple=False,
                allow_ambiguous=False,
            )
            if aligned_content is not None:
                return ReplacePlan(matched=True, new_content=aligned_content)

        locations = _find_all_match_locations(content, lines, target_str)
        if locations:
            msg = t(
                "fs_tool.replace_target_not_found_elsewhere",
                start=start_idx + 1,
                end=end_idx,
                total_lines=total_lines,
                locations=_format_match_locations(locations),
            )
            recovery = ""
        else:
            msg = t(
                "fs_tool.replace_target_not_found_in_range",
                start=start_idx + 1,
                end=end_idx,
                total_lines=total_lines,
            )
            recovery = format_edit_recovery_block(content, target_str)
        return ReplacePlan(matched=False, diagnostic=f"{TOOL_TARGET_NOT_FOUND_PREFIX} {msg}{recovery}")

    new_content, err = _apply_replace_in_slice(
        lines,
        0,
        total_lines,
        target_str,
        replacement,
        allow_multiple,
        scoped_error=False,
    )
    if err is not None:
        return ReplacePlan(matched=False, diagnostic=err)
    if new_content is not None:
        return ReplacePlan(matched=True, new_content=new_content)

    msg = t("fs_tool.replace_target_not_found", total_lines=total_lines)
    recovery = format_edit_recovery_block(content, target_str)
    return ReplacePlan(matched=False, diagnostic=f"{TOOL_TARGET_NOT_FOUND_PREFIX} {msg}{recovery}")
