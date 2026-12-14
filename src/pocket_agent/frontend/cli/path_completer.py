"""CLI 路徑自動補全前端互動協作者（TTL 快取、分流與顯示格式化）。"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit.completion import Completion

from pocket_agent.frontend.cli.render import plain
from pocket_agent.system.constants import (
    PATH_COMPLETION_CACHE_TTL_SEC,
    PATH_COMPLETION_MAX_RESULTS,
    PATH_COMPLETION_MAX_SCAN_ENTRIES,
    PATH_COMPLETION_SCAN_BUDGET_SEC,
)
from pocket_agent.system.i18n import t
from pocket_agent.tools.fs_search import score_fuzzy_filename
from pocket_agent.tools.workspace_paths import WorkspacePathEntry, WorkspaceScanResult, scan_workspace_paths

QUOTE = chr(34)


@dataclass(frozen=True)
class _WorkspaceIndexSnapshot:
    cache_key: tuple[str, tuple[str, ...]]
    built_at: float
    scan: WorkspaceScanResult


def _extract_workspace_dirs(agent: object | None) -> list[str] | None:
    """安全讀取 agent.workspace_dirs（防範 MagicMock 或未初始化替身）。"""
    if agent is None:
        return None
    raw = getattr(agent, "workspace_dirs", None)
    if not isinstance(raw, (list, tuple, set)):
        return None
    dirs = [str(d) for d in raw if isinstance(d, (str, Path)) and str(d).strip()]
    return dirs or None


def _is_explicit_path(value: str) -> bool:
    """判斷輸入是否為應回退單層掃描的顯式路徑或空前綴。"""
    if not value:
        return True
    norm = value.replace("\\", "/")
    if os.path.isabs(value) or norm.startswith("/"):
        return True
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        return True
    if norm == "~" or norm.startswith("~/"):
        return True
    if norm.startswith("./") or norm.startswith("../") or norm == "..":
        return True
    if norm.endswith("/") and Path(norm).is_dir():
        return True
    return False


def _format_candidate(raw_path: str, *, is_dir: bool, quoted: bool) -> str:
    """正規化為正斜線並在含空白或原已加引號時包裹雙引號。"""
    path = raw_path.replace("\\", "/")
    if is_dir and not path.endswith("/"):
        path += "/"
    if quoted or any(c.isspace() for c in path):
        return QUOTE + path + ("" if is_dir else QUOTE)
    return path


def _build_completion(candidate: str, prefix: str, display_text: str, *, is_dir: bool) -> Completion:
    """建置一致格式的 prompt_toolkit Completion 項目。"""
    return Completion(
        candidate,
        start_position=-len(prefix),
        display=plain(display_text),
        display_meta=t("cli.completion_dir") if is_dir else t("cli.completion_file"),
    )


class WorkspacePathCompleter:
    """支援 TTL 快取的工作區遞迴模糊路徑補全器，並保留顯式路徑單層回退。"""

    def __init__(
        self,
        *,
        ttl_sec: float = PATH_COMPLETION_CACHE_TTL_SEC,
        max_entries: int = PATH_COMPLETION_MAX_SCAN_ENTRIES,
        max_results: int = PATH_COMPLETION_MAX_RESULTS,
        scan_budget_sec: float = PATH_COMPLETION_SCAN_BUDGET_SEC,
    ) -> None:
        self._ttl_sec = ttl_sec
        self._max_entries = max_entries
        self._max_results = max_results
        self._scan_budget_sec = scan_budget_sec
        self._lock = threading.Lock()
        self._cache: _WorkspaceIndexSnapshot | None = None

    def invalidate_cache(self) -> None:
        """清除記憶體中的路徑索引快取。"""
        with self._lock:
            self._cache = None

    def _get_index(self, workspace_dirs: list[str] | None) -> _WorkspaceIndexSnapshot:
        try:
            cwd: Path | None = Path.cwd().resolve()
            cwd_str = str(cwd)
        except Exception:
            cwd = None
            cwd_str = os.getcwd()

        ws_key = tuple(str(Path(d).expanduser().resolve(strict=False)) for d in (workspace_dirs or []))
        cache_key = (cwd_str, ws_key)

        with self._lock:
            cached = self._cache
            if (
                cached is not None
                and cached.cache_key == cache_key
                and (time.monotonic() - cached.built_at) < self._ttl_sec
            ):
                return cached

        scan = scan_workspace_paths(
            cwd,
            workspace_dirs,
            max_entries=self._max_entries,
            scan_budget_sec=self._scan_budget_sec,
        )
        snapshot = _WorkspaceIndexSnapshot(cache_key=cache_key, built_at=time.monotonic(), scan=scan)
        with self._lock:
            self._cache = snapshot
        return snapshot

    def _complete_single_level(
        self,
        prefix: str,
        value: str,
        *,
        quoted: bool,
        dirs_only: bool,
    ) -> Iterator[Completion]:
        norm_val = value.replace("\\", "/")
        dirname, basename = os.path.split(norm_val)
        try:
            with os.scandir(os.path.expanduser(dirname or ".")) as entries:
                matched: list[tuple[str, bool]] = []
                low_base = basename.lower()
                for entry in entries:
                    if not entry.name.lower().startswith(low_base):
                        continue
                    try:
                        directory = entry.is_dir()
                    except OSError:
                        continue
                    if dirs_only and not directory:
                        continue
                    matched.append((entry.name, directory))
        except OSError:
            return

        matched.sort(key=lambda item: (not item[1], item[0].lower()))
        for entry_name, directory in matched:
            if not dirname:
                raw_path = entry_name
            elif dirname.endswith("/"):
                raw_path = dirname + entry_name
            else:
                raw_path = f"{dirname}/{entry_name}"
            candidate = _format_candidate(raw_path, is_dir=directory, quoted=quoted)
            display_text = entry_name + ("/" if directory else "")
            yield _build_completion(candidate, prefix, display_text, is_dir=directory)

    def complete(
        self,
        prefix: str,
        *,
        dirs_only: bool = False,
        fuzzy: bool = True,
        agent: object | None = None,
    ) -> Iterator[Completion]:
        """依據輸入前綴產生檔案或目錄補全候選（dirs_only 與 fuzzy 正交）。"""
        quoted = prefix.startswith(QUOTE)
        value = prefix[1:] if quoted else prefix
        if QUOTE in value:
            return

        if not fuzzy or _is_explicit_path(value):
            yield from self._complete_single_level(prefix, value, quoted=quoted, dirs_only=dirs_only)
            return

        norm_query = value.replace("\\", "/")
        workspace_dirs = _extract_workspace_dirs(agent)
        snapshot = self._get_index(workspace_dirs)

        yielded_keys: set[str] = set()
        yielded_count = 0

        # 顯式進入被 .gitignore 或排除規則忽略的子目錄時，自動補充該目錄下的單層項目
        if "/" in norm_query:
            dir_part, _ = norm_query.rsplit("/", 1)
            if dir_part and dir_part.rstrip("/").lower() not in snapshot.scan.indexed_dirs and Path(dir_part).is_dir():
                for comp in self._complete_single_level(prefix, norm_query, quoted=quoted, dirs_only=dirs_only):
                    key = os.path.normcase(comp.text)
                    if key not in yielded_keys:
                        yielded_keys.add(key)
                        yield comp
                        yielded_count += 1
                        if yielded_count >= self._max_results:
                            return

        scored: list[tuple[int, WorkspacePathEntry]] = []
        for entry in snapshot.scan.entries:
            if dirs_only and not entry.is_dir:
                continue
            sc = score_fuzzy_filename(entry.match_path, entry.name, norm_query)
            if sc is not None:
                scored.append((sc, entry))

        scored.sort(
            key=lambda item: (
                -item[0],
                item[1].is_extra_root,
                item[1].depth,
                item[1].is_dir,
                len(item[1].insert_path),
                item[1].insert_path.lower(),
            )
        )

        for _, entry in scored:
            if yielded_count >= self._max_results:
                break
            candidate = _format_candidate(entry.insert_path, is_dir=entry.is_dir, quoted=quoted)
            key = os.path.normcase(candidate)
            if key in yielded_keys:
                continue
            yielded_keys.add(key)
            yield _build_completion(candidate, prefix, entry.insert_path, is_dir=entry.is_dir)
            yielded_count += 1
