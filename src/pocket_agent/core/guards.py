"""Agent 工具迴圈發散防護模組。"""

import json
import threading
from pathlib import Path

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


class ReadFileDeduplicator:
    """追蹤會話內未修改檔案的重複 read_file 呼叫，命中時回傳精簡一行提示以節省上下文。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, int, int | None, int], tuple[int, int]] = {}

    @staticmethod
    def _parse_range_args(args: dict) -> tuple[int, int | None, int]:
        raw_start = args.get("start_line")
        raw_end = args.get("end_line")
        raw_offset = args.get("char_offset")
        try:
            start = max(1, int(raw_start)) if raw_start is not None else 1
        except TypeError, ValueError:
            start = 1
        try:
            end = int(raw_end) if raw_end is not None else None
        except TypeError, ValueError:
            end = None
        try:
            offset = max(0, int(raw_offset)) if raw_offset is not None else 0
        except TypeError, ValueError:
            offset = 0
        return start, end, offset

    @staticmethod
    def _format_range_label(start: int, end: int | None, offset: int) -> str:
        base = f"lines {start}-{end}" if end is not None else f"from line {start}"
        if offset > 0:
            return f"{base}, char_offset={offset}"
        return base

    def _drop_path_locked(self, resolved_str: str) -> None:
        stale_keys = [k for k in self._entries if k[0] == resolved_str]
        for k in stale_keys:
            self._entries.pop(k, None)

    def check_unchanged(self, resolved_path: Path, display_path: str, args: dict) -> str | None:
        """若同一檔案區段仍在上下文中且 mtime/size 未變，回傳一行佔位提示；否則回傳 None。"""
        try:
            st = resolved_path.stat()
        except OSError:
            self.invalidate_path(resolved_path)
            return None

        resolved_str = str(resolved_path.resolve(strict=False))
        start, end, offset = self._parse_range_args(args)
        key = (resolved_str, start, end, offset)
        sig = (st.st_mtime_ns, st.st_size)

        with self._lock:
            cached = self._entries.get(key)
            if cached is None:
                return None
            if cached != sig:
                self._drop_path_locked(resolved_str)
                return None

        range_label = self._format_range_label(start, end, offset)
        return (
            f"[read_file: {display_path} ({range_label}) already in context, "
            f"unchanged since last read ({st.st_size:,} bytes). "
            "Edit the file or read a different line range if needed.]"
        )

    def record_read(self, resolved_path: Path, args: dict) -> None:
        """記錄成功讀取的檔案區段及其當下 mtime/size 簽章。"""
        try:
            st = resolved_path.stat()
        except OSError:
            return
        resolved_str = str(resolved_path.resolve(strict=False))
        start, end, offset = self._parse_range_args(args)
        key = (resolved_str, start, end, offset)
        with self._lock:
            self._entries[key] = (st.st_mtime_ns, st.st_size)

    def invalidate_path(self, path_or_str: Path | str) -> None:
        """清除指定檔案路徑的已讀快取（於檔案寫入或修改後呼叫）。"""
        raw = str(path_or_str or "").strip()
        if not raw:
            return
        try:
            resolved_str = str(Path(raw).expanduser().resolve(strict=False))
        except Exception:
            resolved_str = raw
        with self._lock:
            self._drop_path_locked(resolved_str)

    def invalidate_all(self) -> None:
        """清空全部已讀快取（於歷史壓縮、清除或執行 Shell 指令後呼叫）。"""
        with self._lock:
            self._entries.clear()
