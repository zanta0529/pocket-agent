"""局部替換失敗時之唯讀結構化候選證據產生器（絕不自動模糊寫檔）。"""

import json
import re
from dataclasses import dataclass

from pocket_agent.system.constants import (
    EDIT_RECOVERY_MAX_CANDIDATES,
    EDIT_RECOVERY_MAX_COMPARISONS,
    EDIT_RECOVERY_MAX_FILE_CHARS,
    EDIT_RECOVERY_MAX_FUZZY_COMPARISONS,
    EDIT_RECOVERY_MAX_PAYLOAD_CHARS,
    EDIT_RECOVERY_MAX_SEARCH_CHARS,
    EDIT_RECOVERY_MAX_SEARCH_LINES,
    EDIT_RECOVERY_MIN_SIGNAL_CHARS,
)

_TOKEN_RE = re.compile(r"[\w$]+|[^\w\s]")
_SIGNAL_RE = re.compile(r"[A-Za-z0-9_$]")


@dataclass(frozen=True)
class EditRecoveryCandidate:
    """單一唯讀候選區間證據。"""

    start_line: int
    end_line: int
    match_kind: str
    differences: tuple[str, ...]
    actual_text: str | None = None
    truncated: bool = False

    def to_dict(self, *, include_text: bool = True) -> dict[str, object]:
        item: dict[str, object] = {
            "start_line": self.start_line,
            "end_line": self.end_line,
            "match_kind": self.match_kind,
            "differences": list(self.differences),
            "truncated": self.truncated or (not include_text and self.actual_text is not None),
        }
        if include_text and self.actual_text is not None:
            item["actual_text"] = self.actual_text
        return item


@dataclass(frozen=True)
class EditRecoveryPayload:
    """Edit Recovery 結構化荷載。"""

    status: str
    candidates: tuple[EditRecoveryCandidate, ...]
    next_action: str

    def to_json(self) -> str:
        """序列化為受嚴格字元預算限制的 JSON 字串。"""
        base = {
            "version": 1,
            "reason": "search_not_found",
            "status": self.status,
            "candidates": [c.to_dict(include_text=True) for c in self.candidates],
            "next_action": self.next_action,
        }
        raw = json.dumps(base, ensure_ascii=False)
        if len(raw) <= EDIT_RECOVERY_MAX_PAYLOAD_CHARS:
            return raw

        trimmed = {
            "version": 1,
            "reason": "search_not_found",
            "status": self.status,
            "candidates": [c.to_dict(include_text=False) for c in self.candidates],
            "next_action": self.next_action,
        }
        raw_trimmed = json.dumps(trimmed, ensure_ascii=False)
        if len(raw_trimmed) <= EDIT_RECOVERY_MAX_PAYLOAD_CHARS:
            return raw_trimmed
        return json.dumps(
            {
                "version": 1,
                "reason": "search_not_found",
                "status": self.status,
                "candidates": [],
                "next_action": self.next_action,
            },
            ensure_ascii=False,
        )


def _line_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    words_a = set(_TOKEN_RE.findall(a))
    words_b = set(_TOKEN_RE.findall(b))
    union = len(words_a | words_b)
    if union == 0:
        return 0.0
    return len(words_a & words_b) / union


def _classify_candidate(
    raw_actual_lines: list[str],
    raw_search_lines: list[str],
    *,
    normalized_match: bool,
) -> tuple[str, tuple[str, ...]]:
    diffs: list[str] = []
    has_crlf_diff = any(line.endswith(("\r\n", "\r")) for line in raw_actual_lines) != any(
        line.endswith(("\r\n", "\r")) for line in raw_search_lines
    )
    if has_crlf_diff:
        diffs.append("line_endings_crlf_lf")

    actual_nonblank = [line.rstrip("\r\n") for line in raw_actual_lines if line.strip()]
    search_nonblank = [line.rstrip("\r\n") for line in raw_search_lines if line.strip()]
    if len(raw_actual_lines) != len(raw_search_lines) or len(actual_nonblank) != len(raw_actual_lines):
        diffs.append("blank_lines_differ")

    ws_diff = any(a != b and a.strip() == b.strip() for a, b in zip(actual_nonblank, search_nonblank))
    if ws_diff:
        diffs.append("indentation_or_trailing_whitespace")

    if not normalized_match:
        diffs.append("minor_token_differences")
        return "fuzzy", tuple(diffs)
    if "blank_lines_differ" in diffs:
        return "blank_lines", tuple(diffs)
    if "indentation_or_trailing_whitespace" in diffs:
        return "whitespace", tuple(diffs)
    if "line_endings_crlf_lf" in diffs:
        return "line_endings", tuple(diffs)
    return "whitespace", ("whitespace_or_formatting",)


def build_edit_recovery(file_content: str, target_str: str) -> EditRecoveryPayload:
    """在不修改任何檔案的前提下，分析失敗的 target_str 並回傳有界候選區間證據。"""
    default_action = "Read the indicated line range with read_file and copy exact text before retrying."
    if (
        len(file_content) > EDIT_RECOVERY_MAX_FILE_CHARS
        or len(target_str) > EDIT_RECOVERY_MAX_SEARCH_CHARS
        or len(target_str.splitlines()) > EDIT_RECOVERY_MAX_SEARCH_LINES
    ):
        return EditRecoveryPayload(
            status="budget_exceeded",
            candidates=(),
            next_action="Search or file exceeds analysis budget; read target range directly and retry smaller.",
        )

    if len(_SIGNAL_RE.findall(target_str)) < EDIT_RECOVERY_MIN_SIGNAL_CHARS:
        return EditRecoveryPayload(status="no_candidate", candidates=(), next_action=default_action)

    raw_lines_keepends = file_content.splitlines(keepends=True)
    search_lines_keepends = target_str.splitlines(keepends=True)
    raw_lines = [line.rstrip("\r\n") for line in raw_lines_keepends]
    search_lines = [line.rstrip("\r\n") for line in search_lines_keepends]
    wanted = [line.strip() for line in search_lines if line.strip()]
    if not wanted:
        return EditRecoveryPayload(status="no_candidate", candidates=(), next_action=default_action)

    nonblank: list[tuple[int, str]] = [(idx, line.strip()) for idx, line in enumerate(raw_lines) if line.strip()]
    win_len = len(wanted)
    if win_len > len(nonblank):
        return EditRecoveryPayload(status="no_candidate", candidates=(), next_action=default_action)

    ranked: list[tuple[float, EditRecoveryCandidate]] = []
    comparisons = 0
    fuzzy_comparisons = 0

    for start in range(len(nonblank) - win_len + 1):
        score = 0.0
        exact = 0
        plausible = True
        for i in range(win_len):
            comparisons += 1
            if comparisons > EDIT_RECOVERY_MAX_COMPARISONS:
                return EditRecoveryPayload(
                    status="budget_exceeded",
                    candidates=(),
                    next_action="Comparison budget exceeded; read target range directly and retry smaller.",
                )
            actual = nonblank[start + i][1]
            if len(actual) > EDIT_RECOVERY_MAX_SEARCH_CHARS:
                plausible = False
                break
            if actual == wanted[i]:
                similarity = 1.0
                exact += 1
            elif (
                len(actual) <= 512 and len(wanted[i]) <= 512 and fuzzy_comparisons < EDIT_RECOVERY_MAX_FUZZY_COMPARISONS
            ):
                fuzzy_comparisons += 1
                similarity = _line_similarity(wanted[i], actual)
            else:
                similarity = 0.0
            if similarity < 0.6:
                plausible = False
                break
            score += similarity

        if not plausible:
            continue
        avg_score = score / win_len
        normalized_match = exact == win_len
        if not normalized_match and (exact < 2 or avg_score < 0.85):
            continue

        first_idx = nonblank[start][0]
        last_idx = nonblank[start + win_len - 1][0]
        span_lines_keepends = raw_lines_keepends[first_idx : last_idx + 1]
        span_lines = raw_lines[first_idx : last_idx + 1]
        match_kind, diffs = _classify_candidate(
            span_lines_keepends,
            search_lines_keepends,
            normalized_match=normalized_match,
        )
        too_tall = len(span_lines) > EDIT_RECOVERY_MAX_SEARCH_LINES
        actual_text = None if too_tall else "\n".join(span_lines)
        ranked.append(
            (
                avg_score,
                EditRecoveryCandidate(
                    start_line=first_idx + 1,
                    end_line=last_idx + 1,
                    match_kind=match_kind,
                    differences=diffs,
                    actual_text=actual_text,
                    truncated=too_tall,
                ),
            )
        )

    if not ranked:
        return EditRecoveryPayload(status="no_candidate", candidates=(), next_action=default_action)

    ranked.sort(key=lambda pair: (pair[0], -pair[1].start_line), reverse=True)
    selected: list[tuple[float, EditRecoveryCandidate]] = []
    for score_val, cand in ranked:
        overlaps = any(cand.start_line <= prev.end_line and prev.start_line <= cand.end_line for _, prev in selected)
        if overlaps:
            continue
        selected.append((score_val, cand))
        if len(selected) >= EDIT_RECOVERY_MAX_CANDIDATES:
            break

    status = "candidate_found"
    if len(selected) > 1 and abs(selected[0][0] - selected[1][0]) < 0.05:
        status = "ambiguous"
    return EditRecoveryPayload(
        status=status,
        candidates=tuple(c for _, c in selected),
        next_action=default_action,
    )


def format_edit_recovery_block(file_content: str, target_str: str) -> str:
    """產出可附加於 [TARGET_NOT_FOUND] 尾端的結構化證據區塊；無有效線索時回傳空字串。"""
    payload = build_edit_recovery(file_content, target_str)
    if not payload.candidates and payload.status != "budget_exceeded":
        return ""
    return f"\n[EDIT_RECOVERY]\n{payload.to_json()}"
