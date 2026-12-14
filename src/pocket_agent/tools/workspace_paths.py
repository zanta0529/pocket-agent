"""工作區檔案與目錄有界走訪、.gitignore 過濾及安全白名單共用模組。"""

from __future__ import annotations

import os
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pocket_agent.system import paths
from pocket_agent.system.constants import (
    PATH_COMPLETION_MAX_SCAN_ENTRIES,
    PATH_COMPLETION_SCAN_BUDGET_SEC,
    USER_DATA_DIR_NAME,
)
from pocket_agent.tools.fs_search import _SEARCH_EXCLUDED_DIRS, resolve_workspace_roots
from pocket_agent.tools.fs_security import (
    _ALLOWED_GLOBAL_SUBDIRS,
    _get_ignore_spec,
    is_sensitive_part,
    validate_safe_path,
)

IgnoreStack = list[tuple[Any, str, str]]


@dataclass(frozen=True)
class WorkspacePathEntry:
    """工作區路徑索引中的單一檔案或目錄項目。"""

    insert_path: str
    match_path: str
    name: str
    is_dir: bool
    depth: int
    is_extra_root: bool


@dataclass(frozen=True)
class WorkspaceScanResult:
    """單次工作區路徑走訪結果（項目清單與已納入索引之目錄集合）。"""

    entries: tuple[WorkspacePathEntry, ...]
    indexed_dirs: frozenset[str]


def _load_gitignore_file(gitignore_path: Path) -> Any | None:
    """載入單一 .gitignore 檔案並回傳 PathSpec，失敗時回傳 None。"""
    try:
        import pathspec
    except ImportError:
        return None
    try:
        with gitignore_path.open("r", encoding="utf-8") as f:
            return pathspec.PathSpec.from_lines("gitignore", f)
    except Exception:
        return None


def _is_ignored(rel_from_root: str, is_dir: bool, ignore_stack: IgnoreStack) -> bool:
    """檢查相對於工作區根目錄的路徑是否命中任一層 .gitignore 規則。"""
    for spec, gi_base_prefix, scope_prefix in ignore_stack:
        if scope_prefix:
            target_rel = rel_from_root.removeprefix(scope_prefix)
        else:
            target_rel = f"{gi_base_prefix}/{rel_from_root}" if gi_base_prefix else rel_from_root
        if target_rel and spec.match_file(target_rel + "/" if is_dir else target_rel):
            return True
    return False


def _is_global_root_allowed(root: Path, global_user_dir: Path) -> tuple[bool, bool]:
    """檢查全域使用者目錄（~/.pocket-agent）內的根路徑是否允許納入掃描。"""
    if root == global_user_dir:
        return True, True
    rel = root.relative_to(global_user_dir)
    if len(rel.parts) == 0 or rel.parts[0] not in _ALLOWED_GLOBAL_SUBDIRS:
        return False, False
    return True, False


def _format_entry_insert_path(
    entry_path: str,
    rel_from_root: str,
    root_posix: str,
    root_name: str,
    *,
    is_dir: bool,
    is_cwd_root: bool,
    cwd_under_root: bool,
    cwd: Path | None,
) -> tuple[str, str, bool]:
    """計算統一正斜線的插入路徑與評分相對路徑，並標記是否為額外工作區項目。"""
    suffix = "/" if is_dir else ""
    if is_cwd_root:
        insert_path = rel_from_root + suffix
        return insert_path, insert_path, False
    if cwd_under_root and cwd is not None:
        try:
            rel_cwd = Path(entry_path).relative_to(cwd).as_posix()
            insert_path = rel_cwd + suffix
            return insert_path, insert_path, False
        except ValueError:
            pass
    insert_path = f"{root_posix}/{rel_from_root}{suffix}"
    match_path = f"{root_name}/{rel_from_root}{suffix}" if root_name else f"{rel_from_root}{suffix}"
    return insert_path, match_path, True


def scan_workspace_paths(
    cwd: Path | None,
    workspace_dirs: list[str] | None,
    *,
    max_entries: int = PATH_COMPLETION_MAX_SCAN_ENTRIES,
    scan_budget_sec: float = PATH_COMPLETION_SCAN_BUDGET_SEC,
) -> WorkspaceScanResult:
    """以有界廣度優先（BFS）掃描工作區與額外授權目錄下的安全路徑。"""
    try:
        global_user_dir: Path | None = paths.user_dir().resolve()
    except Exception:
        global_user_dir = None

    roots = resolve_workspace_roots(workspace_dirs)
    deadline = time.monotonic() + max(0.05, scan_budget_sec)
    user_dir_name_lower = USER_DATA_DIR_NAME.lower()

    entries: list[WorkspacePathEntry] = []
    indexed_dirs: set[str] = set()
    seen_insert: set[str] = set()

    for root in roots:
        if len(entries) >= max_entries or time.monotonic() > deadline:
            break
        if not root.exists():
            continue

        root_in_global = global_user_dir is not None and root.is_relative_to(global_user_dir)
        if root_in_global and global_user_dir is not None:
            allowed, is_global_exact = _is_global_root_allowed(root, global_user_dir)
            if not allowed:
                continue
        else:
            is_global_exact = False

        if root.is_file():
            if is_sensitive_part(root.name) or (root.name.lower() == user_dir_name_lower and not root_in_global):
                continue
            if root.is_symlink():
                try:
                    validate_safe_path(str(root), workspace_dirs)
                except Exception:
                    continue
            if cwd is not None and root.is_relative_to(cwd):
                insert_path = root.relative_to(cwd).as_posix()
                match_path = insert_path
                is_extra = False
            else:
                insert_path = root.as_posix()
                match_path = root.name
                is_extra = True
            norm_key = os.path.normcase(insert_path)
            if norm_key not in seen_insert:
                seen_insert.add(norm_key)
                entries.append(
                    WorkspacePathEntry(
                        insert_path=insert_path,
                        match_path=match_path,
                        name=root.name,
                        is_dir=False,
                        depth=0,
                        is_extra_root=is_extra,
                    )
                )
            continue

        root_spec, gi_root = _get_ignore_spec(root)
        ignore_stack: IgnoreStack = []
        if root_spec is not None and gi_root is not None:
            try:
                rel_root = root.relative_to(gi_root).as_posix()
                if rel_root == ".":
                    rel_root = ""
            except ValueError:
                rel_root = ""
            ignore_stack.append((root_spec, rel_root, ""))

        is_cwd_root = cwd is not None and root == cwd
        cwd_under_root = cwd is not None and not is_cwd_root and cwd.is_relative_to(root)
        global_under_root = global_user_dir is not None and not root_in_global and global_user_dir.is_relative_to(root)
        root_posix = root.as_posix().rstrip("/")

        initial = (root, "", 0, ignore_stack, is_global_exact)
        queue: deque[tuple[Path, str, int, IgnoreStack, bool]] = deque([initial])
        while queue:
            if len(entries) >= max_entries or time.monotonic() > deadline:
                break
            cur_dir, rel_dir, depth, cur_ignores, at_global_root = queue.popleft()

            if rel_dir:
                nested_gi = cur_dir / ".gitignore"
                if nested_gi.is_file():
                    nested_spec = _load_gitignore_file(nested_gi)
                    if nested_spec is not None:
                        cur_ignores = [*cur_ignores, (nested_spec, "", f"{rel_dir}/")]

            try:
                with os.scandir(cur_dir) as it:
                    raw_entries = list(it)
            except OSError:
                continue

            raw_entries.sort(key=lambda e: e.name.lower())
            for entry in raw_entries:
                name = entry.name
                if is_sensitive_part(name):
                    continue

                if at_global_root and name not in _ALLOWED_GLOBAL_SUBDIRS:
                    continue

                try:
                    is_sym = entry.is_symlink()
                except OSError:
                    continue

                if is_sym:
                    try:
                        validate_safe_path(entry.path, workspace_dirs)
                        is_dir = entry.is_dir(follow_symlinks=True)
                    except Exception:
                        continue
                else:
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue

                child_at_global_root = False
                if not at_global_root and name.lower() == user_dir_name_lower:
                    is_actual_global = (
                        global_under_root
                        and is_dir
                        and global_user_dir is not None
                        and Path(entry.path).resolve(strict=False) == global_user_dir
                    )
                    if is_actual_global:
                        child_at_global_root = True
                    else:
                        continue

                if is_dir and name.lower() in _SEARCH_EXCLUDED_DIRS:
                    continue

                rel_from_root = f"{rel_dir}/{name}" if rel_dir else name
                if _is_ignored(rel_from_root, is_dir, cur_ignores):
                    continue

                insert_path, match_path, is_extra = _format_entry_insert_path(
                    entry.path,
                    rel_from_root,
                    root_posix,
                    root.name,
                    is_dir=is_dir,
                    is_cwd_root=is_cwd_root,
                    cwd_under_root=cwd_under_root,
                    cwd=cwd,
                )

                norm_key = os.path.normcase(insert_path)
                if norm_key in seen_insert:
                    continue
                seen_insert.add(norm_key)

                entries.append(
                    WorkspacePathEntry(
                        insert_path=insert_path,
                        match_path=match_path,
                        name=name,
                        is_dir=is_dir,
                        depth=depth,
                        is_extra_root=is_extra,
                    )
                )
                if is_dir:
                    indexed_dirs.add(insert_path.rstrip("/").lower())
                    if not is_sym:
                        queue.append((Path(entry.path), rel_from_root, depth + 1, cur_ignores, child_at_global_root))

                if len(entries) >= max_entries:
                    break

    return WorkspaceScanResult(entries=tuple(entries), indexed_dirs=frozenset(indexed_dirs))
