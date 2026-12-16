"""MongoDB BSON 文件遞迴機密遮罩與串流安全截斷序列化器（Strategy Pattern）。"""

import json
from datetime import date, datetime
from typing import Any

from mcp_servers._shared import (
    CONSTANTS,
    DEFAULT_REDACTION_POLICY,
    SENSITIVE_COL_RE,
    RedactionPolicy,
    t,
    validate_output_format,
)

VALID_MONGO_OUTPUT_FORMATS: tuple[str, ...] = ("jsonl", "json")


class MongoDocumentSerializer:
    """遞迴遮罩 BSON 文件內嵌敏感鍵值、摘要二進位資料並安全串流截斷輸出。"""

    def __init__(
        self,
        *,
        redaction_policy: RedactionPolicy = DEFAULT_REDACTION_POLICY,
        max_depth: int = CONSTANTS.mongodb_max_query_depth,
    ) -> None:
        self.redaction_policy = redaction_policy
        self.max_depth = max_depth

    def redact_value(self, val: Any, *, depth: int = 0) -> Any:
        """遞迴清洗文件與巢狀結構中的敏感欄位、Private Key 與 URI 憑證。"""
        if depth > self.max_depth:
            return "[MAX_DEPTH]"
        if val is None or isinstance(val, (bool, int, float)):
            return val
        if isinstance(val, (bytes, bytearray, memoryview)) or hasattr(val, "subtype"):
            try:
                length = len(val)
            except TypeError:
                length = 0
            return f"<Binary len={length}>"
        if isinstance(val, (datetime, date)):
            return val.isoformat()
        if isinstance(val, str):
            return self.redaction_policy.redact(val)
        if isinstance(val, dict):
            cleaned: dict[str, Any] = {}
            for key, sub_val in val.items():
                key_str = str(key)
                if SENSITIVE_COL_RE.search(key_str):
                    cleaned[key_str] = "[REDACTED]"
                else:
                    cleaned[key_str] = self.redact_value(sub_val, depth=depth + 1)
            return cleaned
        if isinstance(val, (list, tuple)):
            return [self.redact_value(item, depth=depth + 1) for item in val]
        return self.redaction_policy.redact(str(val))

    def format_document(self, doc: Any) -> str:
        """將單一文件遞迴遮罩後序列化為緊湊單行 JSON。"""
        safe_obj = self.redact_value(doc)
        return json.dumps(safe_obj, ensure_ascii=False, default=str)

    def _stream_json_envelope(
        self,
        cursor: Any,
        *,
        budget: int,
        max_chars: int,
    ) -> tuple[str, int, bool]:
        hint_json = json.dumps(
            t("mcp_shared.db_query_truncated_hint", max_chars=max_chars),
            ensure_ascii=False,
        )

        def _build_payload(docs_list: list[str], *, is_truncated: bool) -> str:
            docs_body = ",".join(docs_list)
            if is_truncated:
                return (
                    f'{{"documents":[{docs_body}],"truncated":true,"shown_docs":{len(docs_list)},"hint":{hint_json}}}'
                )
            return f'{{"documents":[{docs_body}],"truncated":false,"shown_docs":{len(docs_list)}}}'

        base_empty = _build_payload([], is_truncated=False)
        doc_jsons: list[str] = []
        docs_char_len = 0
        total_docs = 0
        truncated = False

        for doc in cursor:
            total_docs += 1
            if len(base_empty) > budget:
                truncated = True
                break
            safe_obj = self.redact_value(doc)
            doc_json = json.dumps(safe_obj, ensure_ascii=False, separators=(",", ":"), default=str)
            added = len(doc_json) if not doc_jsons else 1 + len(doc_json)
            est_len = len(base_empty) + docs_char_len + added + len(str(len(doc_jsons) + 1)) - 1
            if est_len > budget:
                truncated = True
                break
            doc_jsons.append(doc_json)
            docs_char_len += added

        if total_docs == 0:
            if len(base_empty) <= budget:
                return base_empty, 0, False
            notice = t("mcp_shared.db_query_truncated", max_chars=max_chars, shown_rows=0).lstrip()
            return notice[:budget], 0, True

        if not truncated:
            full_payload = _build_payload(doc_jsons, is_truncated=False)
            if len(full_payload) <= budget:
                return full_payload, len(doc_jsons), False

        while doc_jsons:
            trunc_payload = _build_payload(doc_jsons, is_truncated=True)
            if len(trunc_payload) <= budget:
                return trunc_payload, len(doc_jsons), True
            doc_jsons.pop()

        empty_trunc = _build_payload([], is_truncated=True)
        if len(empty_trunc) <= budget:
            return empty_trunc, 0, True

        minimal_trunc = '{"documents":[],"truncated":true,"shown_docs":0}'
        if len(minimal_trunc) <= budget:
            return minimal_trunc, 0, True

        notice = t("mcp_shared.db_query_truncated", max_chars=max_chars, shown_rows=0).lstrip()
        return notice[:budget], 0, True

    def stream_documents(
        self,
        cursor: Any,
        *,
        max_chars: int = CONSTANTS.max_output_chars,
        output_format: str = "jsonl",
    ) -> tuple[str, int, bool]:
        """逐筆串流格式化文件（支援 jsonl 與 json 封包），於超出字元上限時立即停止提取。"""
        fmt = validate_output_format(output_format, allowed=VALID_MONGO_OUTPUT_FORMATS, default="jsonl")
        budget = max(0, int(max_chars))
        if fmt == "json":
            return self._stream_json_envelope(cursor, budget=budget, max_chars=max_chars)
        lines: list[str] = []
        body_len = 0
        total_docs = 0
        truncated = False

        for doc in cursor:
            total_docs += 1
            line = self.format_document(doc)
            next_len = len(line) if not lines else body_len + 1 + len(line)
            if next_len > budget:
                truncated = True
                break
            lines.append(line)
            body_len = next_len

        if total_docs == 0:
            return t("mcp_shared.db_empty_result"), 0, False

        if not truncated:
            return "\n".join(lines), len(lines), False

        def _notice(n_docs: int) -> str:
            return t("mcp_shared.db_query_truncated", max_chars=max_chars, shown_rows=n_docs)

        while lines:
            shown = len(lines)
            notice = _notice(shown)
            if body_len + len(notice) <= budget:
                return "\n".join(lines) + notice, shown, True
            removed = lines.pop()
            body_len = body_len - len(removed) - (1 if lines else 0)

        notice = _notice(0)
        if len(notice) >= budget:
            return notice.lstrip()[:budget], 0, True
        return notice.lstrip(), 0, True

    def summarize_command(
        self,
        cmd: Any,
        *,
        max_chars: int = CONSTANTS.mongodb_current_op_info_max_chars,
    ) -> str:
        """將指令文件遞迴遮罩後壓縮為單行並裁切至安全長度。"""
        if cmd is None:
            return ""
        text = self.format_document(cmd) if isinstance(cmd, dict) else self.redaction_policy.redact(str(cmd))
        single = " ".join(text.splitlines()).strip()
        return self.redaction_policy.clip_text(single, max_chars)


MONGO_SERIALIZER = MongoDocumentSerializer()
