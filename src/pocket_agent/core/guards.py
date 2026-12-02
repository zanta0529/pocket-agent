"""Agent 工具迴圈發散防護模組。"""

import json

from pocket_agent.core.context_budget import parse_read_file_range
from pocket_agent.system.constants import (
    DIVERGENCE_REDUNDANT_READ_STOP_COUNT,
    DIVERGENCE_REDUNDANT_READ_WARN_COUNT,
    DIVERGENCE_STOP_REPEAT_COUNT,
    DIVERGENCE_WARN_REPEAT_COUNT,
)


class DivergenceGuard:
    """偵測連續重複相同工具與參數，以及未修改同一檔案重疊區段重複讀取的迴圈發散防護。"""

    _MUTATING_FS_TOOLS = ("write_to_file", "replace_file_content", "append_to_file")

    def __init__(
        self,
        warn_threshold: int = DIVERGENCE_WARN_REPEAT_COUNT,
        stop_threshold: int = DIVERGENCE_STOP_REPEAT_COUNT,
        redundant_read_warn: int = DIVERGENCE_REDUNDANT_READ_WARN_COUNT,
        redundant_read_stop: int = DIVERGENCE_REDUNDANT_READ_STOP_COUNT,
    ) -> None:
        self.warn_threshold = max(2, warn_threshold)
        self.stop_threshold = max(self.warn_threshold + 1, stop_threshold)
        self.redundant_read_warn = max(2, redundant_read_warn)
        self.redundant_read_stop = max(self.redundant_read_warn + 1, redundant_read_stop)
        self._last_sig: tuple[tuple[str, str], ...] | None = None
        self._repeat_count = 0
        self._read_intervals: dict[str, list[tuple[int, int]]] = {}
        self._redundant_read_counts: dict[str, int] = {}
        self.last_trigger_kind: str = "exact"
        self.last_redundant_paths: list[str] = []

    @staticmethod
    def _canonical_args(raw_args: str) -> str:
        stripped = (raw_args or "").strip()
        if not stripped:
            return "{}"
        try:
            parsed = json.loads(stripped)
            return json.dumps(parsed, sort_keys=True, ensure_ascii=False)
        except Exception:
            return stripped

    @staticmethod
    def _extract_fs_path(raw_args: str) -> str:
        try:
            parsed = json.loads((raw_args or "").strip() or "{}")
        except Exception:
            return ""
        if not isinstance(parsed, dict):
            return ""
        raw_path = str(parsed.get("path") or parsed.get("target_file") or parsed.get("file") or "").strip()
        return raw_path.replace("\\", "/") if raw_path else ""

    def observe_round(self, fc_list: list[dict]) -> str:
        """記錄本輪工具呼叫指紋與檔案讀取區段，回傳 'ok'、'warn' 或 'stop'。"""
        if not fc_list:
            self._last_sig = None
            self._repeat_count = 0
            self.last_trigger_kind = "exact"
            self.last_redundant_paths = []
            return "ok"
        sig = tuple((str(fc.get("name", "")), self._canonical_args(str(fc.get("arguments", "")))) for fc in fc_list)
        if sig == self._last_sig:
            self._repeat_count += 1
        else:
            self._last_sig = sig
            self._repeat_count = 1
        if self._repeat_count >= self.stop_threshold:
            self.last_trigger_kind = "exact"
            self.last_redundant_paths = []
            return "stop"
        if self._repeat_count >= self.warn_threshold:
            self.last_trigger_kind = "exact"
            self.last_redundant_paths = []
            return "warn"

        has_mutation = False
        mutated_paths: set[str] = set()
        for fc in fc_list:
            t_name = str(fc.get("name", ""))
            if t_name == "run_command":
                self._read_intervals.clear()
                self._redundant_read_counts.clear()
                has_mutation = True
            elif t_name in self._MUTATING_FS_TOOLS:
                m_path = self._extract_fs_path(str(fc.get("arguments", "")))
                if m_path:
                    mutated_paths.add(m_path)
                    self._read_intervals.pop(m_path, None)
                    self._redundant_read_counts.pop(m_path, None)
                has_mutation = True

        round_redundant_paths: list[str] = []
        for fc in fc_list:
            parsed_read = parse_read_file_range(str(fc.get("name", "")), str(fc.get("arguments", "")))
            if parsed_read is None:
                continue
            norm_path, start, end = parsed_read
            if norm_path not in mutated_paths:
                prev_ranges = self._read_intervals.get(norm_path, [])
                if any(start <= prev_end and prev_start <= end for prev_start, prev_end in prev_ranges):
                    self._redundant_read_counts[norm_path] = self._redundant_read_counts.get(norm_path, 0) + 1
                    round_redundant_paths.append(norm_path)
            self._read_intervals.setdefault(norm_path, []).append((start, end))

        if not has_mutation and round_redundant_paths:
            unique_paths = list(dict.fromkeys(round_redundant_paths))
            max_redundant = max(self._redundant_read_counts.get(p, 0) for p in unique_paths)
            if max_redundant >= self.redundant_read_stop:
                self.last_trigger_kind = "redundant_read"
                self.last_redundant_paths = [
                    p for p in unique_paths if self._redundant_read_counts.get(p, 0) >= self.redundant_read_stop
                ]
                return "stop"
            if max_redundant >= self.redundant_read_warn:
                self.last_trigger_kind = "redundant_read"
                self.last_redundant_paths = [
                    p for p in unique_paths if self._redundant_read_counts.get(p, 0) >= self.redundant_read_warn
                ]
                return "warn"

        self.last_trigger_kind = "exact"
        self.last_redundant_paths = []
        return "ok"
