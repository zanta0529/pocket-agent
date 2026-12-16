"""唯讀資料庫 MCP 伺服器共用抽象層與工具（Adapter + Strategy Pattern）。"""

import json
import math
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from mcp_servers._shared.bootstrap import CONSTANTS, t
from mcp_servers._shared.redaction import (
    DEFAULT_REDACTION_POLICY,
    SENSITIVE_COL_RE,
    RedactionPolicy,
)


class SqlGuardStrategy(ABC):
    """SQL 方言唯讀語法驗證策略介面（由 SQLite / MySQL / MSSQL 各自封裝方言差異）。"""

    @abstractmethod
    def normalize_comments(self, sql: str) -> str:
        """正規化並移除註解，同時保留字面值與識別字邊界。"""

    @abstractmethod
    def validate_select(self, query: str) -> str:
        """驗證查詢為單一唯讀 SELECT / WITH / EXPLAIN 語句，違規時拋出 ValueError。"""


class ReadOnlyDatabaseAdapter(ABC):
    """唯讀資料庫連線與串流游標轉接器契約（Adapter Pattern）。"""

    @abstractmethod
    def connect(self, **params: Any) -> Any:
        """建立強制唯讀隔離的資料庫連線。"""

    def open_streaming_cursor(self, conn: Any) -> Any:
        """開啟查詢游標；具 unbuffered 串流能力的驅動可覆寫此方法。"""
        return conn.cursor()

    def close_safely(self, conn: Any) -> None:
        """強制 rollback 並安全關閉連線，絕不 commit。"""
        if conn is None:
            return
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    def abort_connection(self, conn: Any, cursor: Any = None) -> None:
        """提早截斷或讀取異常時中止連線；預設委派 close_safely，unbuffered 驅動可覆寫。"""
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        self.close_safely(conn)


@dataclass(frozen=True)
class QueryStreamResult:
    """分批串流查詢格式化結果。"""

    output: str
    shown_rows: int
    total_rows: int
    truncated: bool
    stream_completed: bool


VALID_SQL_OUTPUT_FORMATS: tuple[str, ...] = ("text", "jsonl", "json")


def match_error_hint(
    error_text: str,
    rules: Sequence[tuple[tuple[str, ...], str]],
) -> str:
    """依表驅動規則比對已遮罩錯誤訊息，命中時回傳本地化排障建議，否則回傳空字串。"""
    if not error_text:
        return ""
    lowered = error_text.lower()
    for patterns, locale_key in rules:
        if any(pat in lowered for pat in patterns):
            return t(locale_key)
    return ""


def append_error_hint(
    message: str,
    error_text: str,
    rules: Sequence[tuple[tuple[str, ...], str]],
) -> str:
    """若錯誤訊息命中排障規則，於原訊息後方換行附加本地化排障建議。"""
    hint = match_error_hint(error_text, rules)
    if hint:
        return f"{message}\n{hint}"
    return message


def validate_output_format(
    output_format: str,
    *,
    allowed: Sequence[str] = VALID_SQL_OUTPUT_FORMATS,
    default: str = "text",
) -> str:
    """驗證查詢輸出格式參數（忽略大小寫與前後空白，不合規時拋出 ValueError）。"""
    if not isinstance(output_format, str):
        raise ValueError(
            t(
                "mcp_shared.db_invalid_output_format",
                fmt=repr(output_format),
                allowed=", ".join(allowed),
            )
        )
    cleaned = output_format.strip().lower() or default
    if cleaned not in allowed:
        raise ValueError(
            t(
                "mcp_shared.db_invalid_output_format",
                fmt=repr(output_format),
                allowed=", ".join(allowed),
            )
        )
    return cleaned


def _dedupe_column_names(col_names: list[str]) -> list[str]:
    """為重複欄位名稱加上遞增後綴（如 id_2），避免 JSONL 鍵值覆蓋。"""
    used: set[str] = set()
    result: list[str] = []
    for name in col_names:
        candidate = name
        if candidate in used:
            idx = 2
            while f"{name}_{idx}" in used:
                idx += 1
            candidate = f"{name}_{idx}"
        used.add(candidate)
        result.append(candidate)
    return result


def format_json_cell_value(
    val: object,
    *,
    is_sensitive: bool = False,
    redaction_policy: RedactionPolicy = DEFAULT_REDACTION_POLICY,
) -> Any:
    """格式化單一欄位為 JSON 相容值：保留原生型別、遮罩敏感欄位與字串憑證。"""
    if is_sensitive:
        return "[REDACTED]"
    if val is None:
        return None
    if isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else str(val)
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, (bytes, bytearray, memoryview)):
        return f"<Binary len={len(val)}>"
    if isinstance(val, str):
        return redaction_policy.redact(val)
    return redaction_policy.redact(str(val))


def format_cell_value(
    val: object,
    *,
    is_sensitive: bool = False,
    redaction_policy: RedactionPolicy = DEFAULT_REDACTION_POLICY,
) -> str:
    """格式化單一欄位值：敏感欄強制遮罩、None 轉為 NULL、多行文字遮罩後單行化。"""
    if is_sensitive:
        return "[REDACTED]"
    if val is None:
        return "NULL"
    redacted = redaction_policy.redact(str(val))
    return redacted.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")


def _stream_jsonl_results(
    cursor: Any,
    col_names: list[str],
    sensitive_indices: set[int],
    *,
    budget: int,
    max_chars: int,
    batch_size: int,
    redaction_policy: RedactionPolicy,
) -> QueryStreamResult:
    unique_cols = _dedupe_column_names(col_names)
    lines: list[str] = []
    body_len = 0
    total_rows = 0
    truncated = False
    stream_completed = False

    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            stream_completed = True
            break
        for row in batch:
            total_rows += 1
            row_obj = {
                col: format_json_cell_value(
                    val,
                    is_sensitive=(idx in sensitive_indices),
                    redaction_policy=redaction_policy,
                )
                for idx, (col, val) in enumerate(zip(unique_cols, row, strict=False))
            }
            line = json.dumps(row_obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            next_len = len(line) if not lines else body_len + 1 + len(line)
            if next_len > budget:
                truncated = True
                break
            lines.append(line)
            body_len = next_len
        if truncated:
            break

    if total_rows == 0:
        return QueryStreamResult(
            output=t("mcp_shared.db_empty_result"),
            shown_rows=0,
            total_rows=0,
            truncated=False,
            stream_completed=True,
        )

    if not truncated:
        return QueryStreamResult(
            output="\n".join(lines),
            shown_rows=len(lines),
            total_rows=total_rows,
            truncated=False,
            stream_completed=stream_completed,
        )

    def _notice(n_rows: int) -> str:
        return t("mcp_shared.db_query_truncated", max_chars=max_chars, shown_rows=n_rows)

    while lines:
        shown_rows = len(lines)
        notice = _notice(shown_rows)
        if body_len + len(notice) <= budget:
            return QueryStreamResult(
                output="\n".join(lines) + notice,
                shown_rows=shown_rows,
                total_rows=total_rows,
                truncated=True,
                stream_completed=stream_completed,
            )
        removed = lines.pop()
        body_len = body_len - len(removed) - (1 if lines else 0)

    notice = _notice(0)
    if len(notice) >= budget:
        return QueryStreamResult(
            output=notice.lstrip()[:budget],
            shown_rows=0,
            total_rows=total_rows,
            truncated=True,
            stream_completed=stream_completed,
        )
    return QueryStreamResult(
        output=notice.lstrip(),
        shown_rows=0,
        total_rows=total_rows,
        truncated=True,
        stream_completed=stream_completed,
    )


def _stream_columnar_json_results(
    cursor: Any,
    col_names: list[str],
    sensitive_indices: set[int],
    *,
    budget: int,
    max_chars: int,
    batch_size: int,
    redaction_policy: RedactionPolicy,
) -> QueryStreamResult:
    cols_json = json.dumps(col_names, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    hint_json = json.dumps(
        t("mcp_shared.db_query_truncated_hint", max_chars=max_chars),
        ensure_ascii=False,
        allow_nan=False,
    )

    def _build_payload(rows_list: list[str], *, is_truncated: bool) -> str:
        rows_body = ",".join(rows_list)
        if is_truncated:
            return (
                f'{{"columns":{cols_json},"rows":[{rows_body}],'
                f'"truncated":true,"shown_rows":{len(rows_list)},"hint":{hint_json}}}'
            )
        return f'{{"columns":{cols_json},"rows":[{rows_body}],"truncated":false,"shown_rows":{len(rows_list)}}}'

    base_empty = _build_payload([], is_truncated=False)
    row_jsons: list[str] = []
    rows_char_len = 0
    total_rows = 0
    truncated = False
    stream_completed = False

    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            stream_completed = True
            break
        if len(base_empty) > budget:
            total_rows += 1
            truncated = True
            break
        for row in batch:
            total_rows += 1
            json_vals = [
                format_json_cell_value(
                    val,
                    is_sensitive=(idx in sensitive_indices),
                    redaction_policy=redaction_policy,
                )
                for idx, val in enumerate(row)
            ]
            row_json = json.dumps(json_vals, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            added = len(row_json) if not row_jsons else 1 + len(row_json)
            est_len = len(base_empty) + rows_char_len + added + len(str(len(row_jsons) + 1)) - 1
            if est_len > budget:
                truncated = True
                break
            row_jsons.append(row_json)
            rows_char_len += added
        if truncated:
            break

    if total_rows == 0:
        if len(base_empty) <= budget:
            return QueryStreamResult(
                output=base_empty,
                shown_rows=0,
                total_rows=0,
                truncated=False,
                stream_completed=True,
            )
        notice = t("mcp_shared.db_query_truncated", max_chars=max_chars, shown_rows=0).lstrip()
        return QueryStreamResult(
            output=notice[:budget],
            shown_rows=0,
            total_rows=0,
            truncated=True,
            stream_completed=True,
        )

    if not truncated:
        full_payload = _build_payload(row_jsons, is_truncated=False)
        if len(full_payload) <= budget:
            return QueryStreamResult(
                output=full_payload,
                shown_rows=len(row_jsons),
                total_rows=total_rows,
                truncated=False,
                stream_completed=stream_completed,
            )

    while row_jsons:
        trunc_payload = _build_payload(row_jsons, is_truncated=True)
        if len(trunc_payload) <= budget:
            return QueryStreamResult(
                output=trunc_payload,
                shown_rows=len(row_jsons),
                total_rows=total_rows,
                truncated=True,
                stream_completed=stream_completed,
            )
        row_jsons.pop()

    empty_trunc_with_hint = _build_payload([], is_truncated=True)
    if len(empty_trunc_with_hint) <= budget:
        return QueryStreamResult(
            output=empty_trunc_with_hint,
            shown_rows=0,
            total_rows=total_rows,
            truncated=True,
            stream_completed=stream_completed,
        )

    minimal_trunc = f'{{"columns":{cols_json},"rows":[],"truncated":true,"shown_rows":0}}'
    if len(minimal_trunc) <= budget:
        return QueryStreamResult(
            output=minimal_trunc,
            shown_rows=0,
            total_rows=total_rows,
            truncated=True,
            stream_completed=stream_completed,
        )

    notice = t("mcp_shared.db_query_truncated", max_chars=max_chars, shown_rows=0).lstrip()
    return QueryStreamResult(
        output=notice[:budget],
        shown_rows=0,
        total_rows=total_rows,
        truncated=True,
        stream_completed=stream_completed,
    )


def stream_query_results(
    cursor: Any,
    *,
    max_chars: int = CONSTANTS.max_output_chars,
    batch_size: int = 100,
    redaction_policy: RedactionPolicy = DEFAULT_REDACTION_POLICY,
    output_format: str = "text",
) -> QueryStreamResult:
    """以 fetchmany 分批串流提取查詢結果，防範大表 OOM、遮罩敏感欄位並支援 text / jsonl / json 格式。"""
    fmt = validate_output_format(output_format)
    if not cursor.description:
        return QueryStreamResult(
            output=t("mcp_shared.db_no_columns"),
            shown_rows=0,
            total_rows=0,
            truncated=False,
            stream_completed=True,
        )

    budget = max(0, int(max_chars))
    col_names = [str(desc[0]) for desc in cursor.description]
    sensitive_indices = {idx for idx, name in enumerate(col_names) if SENSITIVE_COL_RE.search(name)}

    if fmt == "jsonl":
        return _stream_jsonl_results(
            cursor,
            col_names,
            sensitive_indices,
            budget=budget,
            max_chars=max_chars,
            batch_size=batch_size,
            redaction_policy=redaction_policy,
        )
    if fmt == "json":
        return _stream_columnar_json_results(
            cursor,
            col_names,
            sensitive_indices,
            budget=budget,
            max_chars=max_chars,
            batch_size=batch_size,
            redaction_policy=redaction_policy,
        )

    header = ", ".join(col_names)
    header_fits = len(header) <= budget
    lines = [header]
    body_len = len(header)
    total_rows = 0
    truncated = False
    stream_completed = False

    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            stream_completed = True
            break
        if not header_fits:
            total_rows += 1
            truncated = True
            break
        for row in batch:
            total_rows += 1
            formatted_vals = [
                format_cell_value(
                    val,
                    is_sensitive=(idx in sensitive_indices),
                    redaction_policy=redaction_policy,
                )
                for idx, val in enumerate(row)
            ]
            row_str = ", ".join(formatted_vals)
            next_len = body_len + 1 + len(row_str)
            if next_len > budget:
                truncated = True
                break
            lines.append(row_str)
            body_len = next_len
        if truncated:
            break

    if total_rows == 0:
        return QueryStreamResult(
            output=t("mcp_shared.db_empty_result"),
            shown_rows=0,
            total_rows=0,
            truncated=False,
            stream_completed=True,
        )

    if not truncated:
        return QueryStreamResult(
            output="\n".join(lines),
            shown_rows=len(lines) - 1,
            total_rows=total_rows,
            truncated=False,
            stream_completed=stream_completed,
        )

    def _notice(n_rows: int) -> str:
        return t("mcp_shared.db_query_truncated", max_chars=max_chars, shown_rows=n_rows)

    while len(lines) > 1:
        shown_rows = len(lines) - 1
        notice = _notice(shown_rows)
        if body_len + len(notice) <= budget:
            return QueryStreamResult(
                output="\n".join(lines) + notice,
                shown_rows=shown_rows,
                total_rows=total_rows,
                truncated=True,
                stream_completed=stream_completed,
            )
        removed = lines.pop()
        body_len -= 1 + len(removed)

    notice = _notice(0)
    if len(notice) >= budget:
        return QueryStreamResult(
            output=notice.lstrip()[:budget],
            shown_rows=0,
            total_rows=total_rows,
            truncated=True,
            stream_completed=stream_completed,
        )
    avail_header = budget - len(notice)
    return QueryStreamResult(
        output=lines[0][:avail_header] + notice,
        shown_rows=0,
        total_rows=total_rows,
        truncated=True,
        stream_completed=stream_completed,
    )


def format_bytes(num_bytes: int | float | None) -> str:
    """將位元組數轉換為易讀之容量單位字串（B / KB / MB / GB）。"""
    if num_bytes is None:
        return "0 B"
    try:
        val = max(0.0, float(num_bytes))
    except (TypeError, ValueError) as _:
        return "0 B"
    if val < 1024:
        return f"{int(val)} B"
    if val < 1024 * 1024:
        return f"{val / 1024:.2f} KB"
    if val < 1024 * 1024 * 1024:
        return f"{val / (1024 * 1024):.2f} MB"
    return f"{val / (1024 * 1024 * 1024):.2f} GB"


def find_redundant_prefix_indexes(
    index_map: dict[str, tuple[bool, list[str]]],
) -> list[str]:
    """偵測單一資料表內具有相同前導欄位序列的冗餘／重複索引。"""
    items = [(name, is_uniq, cols) for name, (is_uniq, cols) in index_map.items() if cols]
    findings: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()
    for i, (name_a, uniq_a, cols_a) in enumerate(items):
        norm_a = [c.lower() for c in cols_a]
        for j, (name_b, uniq_b, cols_b) in enumerate(items):
            if i == j:
                continue
            norm_b = [c.lower() for c in cols_b]
            if len(norm_a) > len(norm_b) or norm_b[: len(norm_a)] != norm_a:
                continue
            if len(norm_a) == len(norm_b):
                pair_key = (min(name_a, name_b), max(name_a, name_b))
                if pair_key in seen_pairs:
                    continue
                if uniq_a and not uniq_b:
                    continue
                seen_pairs.add(pair_key)
                findings.append(
                    t(
                        "mcp_shared.db_redundant_exact",
                        name_a=name_a,
                        cols_a=", ".join(cols_a),
                        name_b=name_b,
                        cols_b=", ".join(cols_b),
                    )
                )
            elif not uniq_a:
                findings.append(
                    t(
                        "mcp_shared.db_redundant_prefix",
                        name_a=name_a,
                        cols_a=", ".join(cols_a),
                        name_b=name_b,
                        cols_b=", ".join(cols_b),
                    )
                )
    return findings


def truncate_health_report(
    lines: list[str],
    *,
    max_chars: int = CONSTANTS.max_output_chars,
    redaction_policy: RedactionPolicy = DEFAULT_REDACTION_POLICY,
) -> str:
    """將健康檢查報告合併並套用機密遮罩與字元上限截斷保護。"""
    budget = max(0, int(max_chars))
    text = redaction_policy.redact("\n".join(lines))
    if len(text) <= budget:
        return text
    notice = t("mcp_shared.db_health_truncated", max_chars=max_chars)
    if len(notice) >= budget:
        return notice.lstrip()[:budget]
    avail = budget - len(notice)
    cut = redaction_policy.safe_cut_index(text, avail)
    if "\n" in text[:cut]:
        clipped = text[:cut].rsplit("\n", 1)[0]
    else:
        clipped = text[:cut]
    return clipped + notice
