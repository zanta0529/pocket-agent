"""工作區根解析、純文字偵測、模糊評分、走訪剪枝與兩階段搜尋模組。"""

from __future__ import annotations

import fnmatch
import locale
import os
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from pocket_agent.core.cancellation import check_cancelled
from pocket_agent.system import paths
from pocket_agent.system.constants import (
    BINARY_SNIFF_BYTES,
    DEFAULT_SEARCH_LINE_MAX_CHARS,
    DEFAULT_SEARCH_MAX_RESULTS,
    MAX_FILE_SEARCH_SIZE_BYTES,
    SEARCH_FTS_THRESHOLD_FILES,
    SEARCH_MAX_REGEX_LENGTH,
    SEARCH_MAX_REGEX_LINE_CHARS,
    SEARCH_MAX_SCAN_FILES,
    USER_DATA_DIR_NAME,
)
from pocket_agent.system.i18n import t
from pocket_agent.tools.fs_security import (
    get_ignore_spec,
    is_path_visible_in_global,
    is_sensitive_part,
    load_gitignore_file,
    validate_safe_path,
    wrap_external_content,
)
from pocket_agent.tools.search_index import ScannedFile, SearchCandidateIndex, default_search_index

_SEARCH_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        ".eggs",
        "dist",
        "build",
        ".agents",
    }
)
_BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".svgz",
        ".mp3",
        ".wav",
        ".ogg",
        ".flac",
        ".mp4",
        ".avi",
        ".mkv",
        ".mov",
        ".webm",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".pyd",
        ".pyc",
        ".pyo",
        ".o",
        ".a",
        ".lib",
        ".pdb",
        ".class",
        ".jar",
        ".war",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".eot",
        ".dat",
        ".bin",
        ".iso",
    }
)


def resolve_workspace_roots(workspace_dirs: list[str] | None = None) -> list[Path]:
    """回傳去重後的作用中工作區根目錄清單（CWD + 額外授權 /add-dir，移除被外層涵蓋之子目錄）。"""
    candidates: list[Path] = []
    try:
        candidates.append(Path.cwd().resolve())
    except Exception:
        pass

    if workspace_dirs:
        for wd in workspace_dirs:
            try:
                rp = Path(wd).expanduser().resolve()
                if rp.exists():
                    candidates.append(rp)
            except Exception:
                continue

    unique: list[Path] = []
    for cand in candidates:
        if cand not in unique:
            unique.append(cand)

    # 若目錄 A 已是目錄 B 的子目錄，保留外層 B 避免重複掃描；單一檔案保留
    deduped: list[Path] = []
    for cand in unique:
        if cand.is_dir() and any(other != cand and other.is_dir() and cand.is_relative_to(other) for other in unique):
            continue
        deduped.append(cand)
    return deduped


def _has_binary_control_bytes(sample: bytes) -> bool:
    """檢查位元組樣本是否包含 Null-byte 或過高比例之非文字控制字元。"""
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    bad_ctrl = sum(1 for b in sample if b < 32 and b not in (9, 10, 12, 13, 8))
    return (bad_ctrl / len(sample)) > 0.10


def _decode_text_bytes(raw: bytes) -> tuple[str | None, str | None]:
    """安全解碼純文字位元組，支援 UTF-8（含 BOM）與系統預設編碼（如 Windows CP950）。"""
    if _has_binary_control_bytes(raw[:BINARY_SNIFF_BYTES]):
        return None, None

    encodings: list[str] = ["utf-8-sig"]
    try:
        pref = locale.getpreferredencoding(False)
        if pref and pref.lower() not in ("utf-8", "utf8", "utf-8-sig"):
            encodings.append(pref)
    except Exception:
        pass
    if os.name == "nt" and all(e.lower() != "cp950" for e in encodings):
        encodings.append("cp950")

    for enc in encodings:
        try:
            text = raw.decode(enc)
            return text, enc
        except UnicodeDecodeError, LookupError:
            continue
    return None, None


def is_text_file(path: Path) -> bool:
    """快速判定檔案是否為可檢索之純文字檔（副檔名黑名單 + 檔頭 Null-byte 探測）。"""
    if path.suffix.lower() in _BINARY_EXTENSIONS:
        return False
    try:
        if path.stat().st_size > MAX_FILE_SEARCH_SIZE_BYTES:
            return False
        with path.open("rb") as f:
            head = f.read(BINARY_SNIFF_BYTES)
        return not _has_binary_control_bytes(head)
    except OSError:
        return False


def read_text_file_for_index(path: Path) -> tuple[str | None, str | None]:
    """供全文索引同步使用的讀取函式：二進位／過大／無法解碼回傳 (None, None)，I/O 錯誤則拋出 OSError。"""
    if path.suffix.lower() in _BINARY_EXTENSIONS:
        return None, None
    if path.stat().st_size > MAX_FILE_SEARCH_SIZE_BYTES:
        return None, None
    raw = path.read_bytes()
    return _decode_text_bytes(raw)


def read_text_file_safe(path: Path) -> tuple[str | None, str | None]:
    """安全讀取純文字檔內容，略過二進位、過大與讀取失敗檔案，回傳 (內容, 使用編碼)。"""
    try:
        return read_text_file_for_index(path)
    except OSError:
        return None, None


_DEFAULT_READ_TEXT_FILE_SAFE = read_text_file_safe


def _subsequence_span(needle: str, haystack: str) -> int | None:
    """檢查 needle 是否為 haystack 之子序列，命中時回傳跨距長度，否則回傳 None。"""
    if not needle:
        return 0
    idx = 0
    first = -1
    last = -1
    n_len = len(needle)
    for pos, ch in enumerate(haystack):
        if ch == needle[idx]:
            if first == -1:
                first = pos
            last = pos
            idx += 1
            if idx == n_len:
                return last - first + 1
    return None


def score_fuzzy_filename(display_path: str, filename: str, pattern: str) -> int | None:
    """對路徑與檔名進行不分大小寫模糊評分，未命中回傳 None。"""
    q = pattern.strip().replace("\\", "/").lower()
    if not q:
        return 0
    fname = filename.lower()
    dpath = display_path.replace("\\", "/").lower()

    if fname == q:
        return 1000
    if fname.startswith(q):
        return 900 - min(len(fname), 80)
    sub_pos = fname.find(q)
    if sub_pos != -1:
        return 800 - sub_pos - min(len(fname) // 4, 40)
    path_pos = dpath.find(q)
    if path_pos != -1:
        return 700 - min(path_pos, 150)

    tokens = [tok for tok in q.split() if tok]
    if len(tokens) > 1 and all(tok in dpath for tok in tokens):
        return 600 - min(len(dpath) // 4, 80)

    f_span = _subsequence_span(q, fname)
    if f_span is not None:
        return 500 - min(f_span, 150)
    p_span = _subsequence_span(q, dpath)
    if p_span is not None:
        return 400 - min(p_span, 200)
    return None


def _is_ignored_by_specs(
    path_obj: Path,
    specs: list[tuple[Any, Path]],
    *,
    is_dir: bool = False,
    already_resolved: bool = False,
) -> bool:
    """檢查路徑是否命中任一層已載入之 .gitignore 規則。"""
    if not specs:
        return False
    resolved = path_obj if already_resolved else path_obj.resolve(strict=False)
    for spec, gitignore_root in specs:
        try:
            rel = resolved.relative_to(gitignore_root).as_posix()
        except ValueError:
            continue
        if not rel or rel == ".":
            continue
        if spec.match_file(rel + "/" if is_dir else rel):
            return True
    return False


def _is_path_allowed_for_search(
    path_obj: Path,
    global_user_dir: Path | None,
    user_dir_name_lower: str,
    workspace_dirs: list[str] | None,
) -> bool:
    """驗證檔案或目錄是否允許納入搜尋（僅檢查敏感區段、全域沙盒可見性與 symlink 安全邊界）。"""
    if any(is_sensitive_part(part) for part in path_obj.parts):
        return False
    if not is_path_visible_in_global(path_obj, global_user_dir, user_dir_name_lower):
        return False
    if path_obj.is_symlink():
        try:
            resolved = path_obj.resolve(strict=False)
            validate_safe_path(str(resolved), workspace_dirs)
        except Exception:
            return False
    return True


def _resolve_boundary_root(target: Path, ws_roots: list[Path]) -> Path | None:
    """找出包含目標路徑之最外層授權工作區根目錄，作為 .gitignore 向上探索邊界。"""
    resolved = target.resolve(strict=False)
    matches = [r for r in ws_roots if resolved.is_relative_to(r)]
    if not matches:
        return None
    return min(matches, key=lambda r: len(r.parts))


def _match_relative_specs(rel_path: str, spec_prefixes: list[tuple[Any, str]]) -> bool:
    """以預計算之目錄相對前綴比對已載入之 .gitignore 規則。"""
    for spec, prefix in spec_prefixes:
        rel = f"{prefix}{rel_path}" if prefix else rel_path
        if rel and spec.match_file(rel):
            return True
    return False


def iter_workspace_files(
    roots: list[Path],
    workspace_dirs: list[str] | None,
    *,
    max_files: int = SEARCH_MAX_SCAN_FILES,
    is_explicit_file: bool = False,
    extensions: frozenset[str] | None = None,
) -> tuple[list[ScannedFile], bool]:
    """以 os.scandir 迭代堆疊原地剪枝走訪指定工作區根目錄，回傳 (ScannedFile 清單, 是否達掃描上限)。"""
    try:
        cwd: Path | None = Path.cwd().resolve()
    except Exception:
        cwd = None
    try:
        global_user_dir: Path | None = paths.user_dir().resolve()
    except Exception:
        global_user_dir = None
    user_dir_name_lower = USER_DATA_DIR_NAME.lower()
    ws_roots = resolve_workspace_roots(workspace_dirs)

    results: list[ScannedFile] = []
    seen_paths: set[str] = set()
    truncated = False

    def _display_for(file_path: Path) -> str:
        if is_explicit_file:
            return file_path.name
        if cwd is not None and file_path.is_relative_to(cwd):
            return str(file_path.relative_to(cwd))
        return str(file_path)

    for root in roots:
        check_cancelled()
        if not root.exists():
            continue
        if root.is_file():
            if extensions is not None and root.suffix.lower() not in extensions:
                continue
            if not _is_path_allowed_for_search(root, global_user_dir, user_dir_name_lower, workspace_dirs):
                continue
            try:
                resolved = root.resolve()
                norm_key = os.path.normcase(str(resolved))
                if norm_key not in seen_paths:
                    st = resolved.stat()
                    seen_paths.add(norm_key)
                    results.append(
                        ScannedFile(
                            path=resolved,
                            root=root,
                            display_path=_display_for(resolved),
                            mtime=st.st_mtime,
                            size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                        )
                    )
            except OSError:
                continue
            continue

        if root.is_symlink() and not _is_path_allowed_for_search(
            root, global_user_dir, user_dir_name_lower, workspace_dirs
        ):
            continue
        try:
            resolved_root = root.resolve()
        except OSError:
            continue

        root_in_global = global_user_dir is not None and resolved_root.is_relative_to(global_user_dir)
        may_contain_global = global_user_dir is not None and global_user_dir.is_relative_to(resolved_root)
        if any(is_sensitive_part(part) for part in resolved_root.parts):
            continue
        if root_in_global:
            if resolved_root != global_user_dir and not is_path_visible_in_global(
                resolved_root, global_user_dir, user_dir_name_lower
            ):
                continue
        elif any(part.lower() == user_dir_name_lower for part in resolved_root.parts):
            continue

        boundary_root = _resolve_boundary_root(resolved_root, ws_roots)
        spec, gitignore_root = get_ignore_spec(resolved_root, boundary_root=boundary_root)
        base_specs: list[tuple[Any, Path]] = [(spec, gitignore_root)] if spec is not None and gitignore_root else []
        if _is_ignored_by_specs(resolved_root, base_specs, is_dir=True, already_resolved=True):
            continue

        stack: list[tuple[Path, list[tuple[Any, Path]]]] = [(resolved_root, base_specs)]
        while stack:
            check_cancelled()
            cur_dir, cur_specs = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    entries = list(it)
            except OSError:
                continue

            dir_entries: list[os.DirEntry[str]] = []
            file_entries: list[os.DirEntry[str]] = []
            gitignore_entry: os.DirEntry[str] | None = None
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dir_entries.append(entry)
                    else:
                        file_entries.append(entry)
                        if cur_dir != resolved_root and entry.name == ".gitignore" and not entry.is_symlink():
                            gitignore_entry = entry
                except OSError:
                    continue

            if gitignore_entry is not None:
                try:
                    if gitignore_entry.is_file(follow_symlinks=False) and all(
                        gi_root != cur_dir for _, gi_root in cur_specs
                    ):
                        nested_spec = load_gitignore_file(Path(gitignore_entry.path))
                        if nested_spec is not None:
                            cur_specs = [*cur_specs, (nested_spec, cur_dir)]
                except OSError:
                    pass

            spec_prefixes: list[tuple[Any, str]] = []
            if cur_specs:
                for gi_spec, gi_root in cur_specs:
                    try:
                        rel_dir = cur_dir.relative_to(gi_root).as_posix()
                    except ValueError:
                        continue
                    prefix = "" if rel_dir in ("", ".") else f"{rel_dir}/"
                    spec_prefixes.append((gi_spec, prefix))

            cur_rel_cwd: str | None = None
            if not is_explicit_file and cwd is not None and cur_dir.is_relative_to(cwd):
                rel_cwd = cur_dir.relative_to(cwd)
                cur_rel_cwd = "" if str(rel_cwd) == "." else f"{rel_cwd}{os.sep}"

            need_global_check = may_contain_global or (root_in_global and cur_dir == global_user_dir)

            kept_dirs: list[tuple[str, Path]] = []
            for d_entry in dir_entries:
                dname = d_entry.name
                dname_low = dname.lower()
                if dname_low in _SEARCH_EXCLUDED_DIRS:
                    continue
                if is_sensitive_part(dname):
                    continue
                try:
                    if d_entry.is_symlink():
                        continue
                except OSError:
                    continue
                d_path = cur_dir / dname
                if need_global_check:
                    if not is_path_visible_in_global(d_path, global_user_dir, user_dir_name_lower):
                        continue
                elif dname_low == user_dir_name_lower:
                    continue
                if spec_prefixes and _match_relative_specs(f"{dname}/", spec_prefixes):
                    continue
                kept_dirs.append((dname_low, d_path))

            kept_dirs.sort(key=lambda item: item[0])
            for _dname_low, d_path in reversed(kept_dirs):
                stack.append((d_path, cur_specs))

            file_entries.sort(key=lambda entry: entry.name.lower())
            for f_entry in file_entries:
                check_cancelled()
                fname = f_entry.name
                if extensions is not None and os.path.splitext(fname)[1].lower() not in extensions:
                    continue
                try:
                    is_link = f_entry.is_symlink()
                except OSError:
                    continue

                if is_link:
                    f_path = cur_dir / fname
                    if not _is_path_allowed_for_search(f_path, global_user_dir, user_dir_name_lower, workspace_dirs):
                        continue
                    if _is_ignored_by_specs(f_path, cur_specs, is_dir=False):
                        continue
                    try:
                        resolved = f_path.resolve()
                        norm_key = os.path.normcase(str(resolved))
                        if norm_key in seen_paths or not resolved.is_file():
                            continue
                        st = resolved.stat()
                    except OSError:
                        continue
                    seen_paths.add(norm_key)
                    results.append(
                        ScannedFile(
                            path=resolved,
                            root=root,
                            display_path=_display_for(resolved),
                            mtime=st.st_mtime,
                            size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                        )
                    )
                else:
                    if is_sensitive_part(fname):
                        continue
                    if need_global_check:
                        if not is_path_visible_in_global(cur_dir / fname, global_user_dir, user_dir_name_lower):
                            continue
                    elif fname.lower() == user_dir_name_lower:
                        continue
                    if spec_prefixes and _match_relative_specs(fname, spec_prefixes):
                        continue
                    try:
                        if not f_entry.is_file(follow_symlinks=False):
                            continue
                        norm_key = os.path.normcase(f_entry.path)
                        if norm_key in seen_paths:
                            continue
                        st = f_entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    seen_paths.add(norm_key)
                    if is_explicit_file:
                        disp = fname
                    elif cur_rel_cwd is not None:
                        disp = f"{cur_rel_cwd}{fname}"
                    else:
                        disp = f_entry.path
                    results.append(
                        ScannedFile(
                            path=Path(f_entry.path),
                            root=root,
                            display_path=disp,
                            mtime=st.st_mtime,
                            size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                        )
                    )
                if len(results) >= max_files:
                    truncated = True
                    return results, truncated
    return results, truncated


def _match_file_pattern(sf: ScannedFile, file_pattern: str) -> bool:
    """比對檔名／路徑 glob 模式（不分大小寫）。"""
    pat = file_pattern.strip()
    if not pat:
        return True
    pat_low = pat.lower()
    if "/" in pat_low or "\\" in pat_low:
        norm_pat = pat_low.replace("\\", "/")
        norm_path = sf.display_path.replace("\\", "/").lower()
        return fnmatch.fnmatch(norm_path, norm_pat)
    return fnmatch.fnmatch(sf.path.name.lower(), pat_low)


class _FileNameFilterStrategy(ABC):
    """檔名／路徑篩選策略介面。"""

    @abstractmethod
    def filter(self, files: list[ScannedFile]) -> list[ScannedFile]:
        """依策略篩選並排序檔案清單。"""


class _GlobFileNameFilter(_FileNameFilterStrategy):
    def __init__(self, pattern: str) -> None:
        self._pattern = pattern.strip().lower()

    def filter(self, files: list[ScannedFile]) -> list[ScannedFile]:
        return [sf for sf in files if _match_file_pattern(sf, self._pattern)]


class _FuzzyFileNameFilter(_FileNameFilterStrategy):
    def __init__(self, pattern: str) -> None:
        self._pattern = pattern

    def filter(self, files: list[ScannedFile]) -> list[ScannedFile]:
        scored: list[tuple[int, ScannedFile]] = []
        for sf in files:
            sc = score_fuzzy_filename(sf.display_path, sf.path.name, self._pattern)
            if sc is not None:
                scored.append((sc, sf))
        scored.sort(key=lambda item: (-item[0], item[1].display_path.lower()))
        return [item[1] for item in scored]


def _create_filename_filter(file_pattern: str, *, fuzzy: bool) -> _FileNameFilterStrategy | None:
    """檔名篩選策略工廠：依 fuzzy 旗標建立對應策略。"""
    if not file_pattern.strip():
        return None
    if fuzzy:
        return _FuzzyFileNameFilter(file_pattern)
    return _GlobFileNameFilter(file_pattern)


class _LineMatchStrategy(ABC):
    """純文字單行內容比對策略介面。"""

    @abstractmethod
    def matches(self, line: str) -> bool:
        """判斷單行文字是否命中查詢條件。"""


class _SubstringLineMatcher(_LineMatchStrategy):
    def __init__(self, query: str, *, case_sensitive: bool) -> None:
        self._case_sensitive = case_sensitive
        self._needle = query if case_sensitive else query.lower()

    def matches(self, line: str) -> bool:
        if self._case_sensitive:
            return self._needle in line
        return self._needle in line.lower()


class _RegexLineMatcher(_LineMatchStrategy):
    def __init__(self, compiled: re.Pattern[str]) -> None:
        self._compiled = compiled

    def matches(self, line: str) -> bool:
        return bool(self._compiled.search(line[:SEARCH_MAX_REGEX_LINE_CHARS]))


def _create_line_matcher(
    query: str,
    *,
    case_sensitive: bool,
    is_regex: bool,
) -> tuple[_LineMatchStrategy | None, str | None]:
    """單行內容比對策略工廠，並集中驗證正規表示式安全上限。"""
    if not is_regex:
        return _SubstringLineMatcher(query, case_sensitive=case_sensitive), None
    if len(query) > SEARCH_MAX_REGEX_LENGTH:
        return None, f"[ERROR] {t('fs_tool.search_regex_too_long', max_len=SEARCH_MAX_REGEX_LENGTH)}"
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        compiled = re.compile(query, flags)
    except re.error as exc:
        return None, f"[ERROR] {t('fs_tool.search_invalid_regex', error=exc)}"
    return _RegexLineMatcher(compiled), None


def search_files_in_targets(
    targets: list[Path],
    args: dict,
    workspace_dirs: list[str] | None,
    *,
    allow_disk_index: bool = True,
    is_explicit_file: bool = False,
    search_index: SearchCandidateIndex | None = None,
    fts_threshold: int | None = None,
) -> str:
    """執行 search_files 工具（跨工作區、模糊檔名搜尋與兩階段純文字檔全文檢索）。"""
    valid_targets = [tgt for tgt in targets if tgt.exists()]
    if not valid_targets:
        missing = str(targets[0]) if targets else "."
        return f"[ERROR] {t('fs_tool.search_target_not_found', path=missing)}"

    query = str(args.get("query") or "")
    file_pattern = str(args.get("file_pattern") or "")
    fuzzy = bool(args.get("fuzzy", False))
    case_sensitive = bool(args.get("case_sensitive", False))
    is_regex = bool(args.get("is_regex", False))

    line_matcher: _LineMatchStrategy | None = None
    if query:
        line_matcher, err_msg = _create_line_matcher(
            query,
            case_sensitive=case_sensitive,
            is_regex=is_regex,
        )
        if err_msg is not None:
            return err_msg

    scanned_files, scan_truncated = iter_workspace_files(
        valid_targets,
        workspace_dirs,
        is_explicit_file=is_explicit_file,
    )
    scan_trunc_notice = t("fs_tool.search_scan_truncated", max_files=SEARCH_MAX_SCAN_FILES) if scan_truncated else ""

    name_filter = _create_filename_filter(file_pattern, fuzzy=fuzzy)
    filtered_files = name_filter.filter(scanned_files) if name_filter is not None else scanned_files
    header = t("fs_tool.search_results_header")

    if not query:
        results: list[str] = []
        for sf in filtered_files:
            results.append(sf.display_path)
            if len(results) >= DEFAULT_SEARCH_MAX_RESULTS:
                results.append(t("fs_tool.search_files_truncated", max_results=DEFAULT_SEARCH_MAX_RESULTS))
                break
        if not results:
            return t("fs_tool.search_no_file_match", pattern=file_pattern) + scan_trunc_notice
        return wrap_external_content(f"{header}\n" + "\n".join(results) + scan_trunc_notice)

    # 全文檢索：僅當檔案數超過門檻、非 Regex 且查詢 >= 3 字元時啟用 FTS5 Trigram 預篩
    candidate_files = filtered_files
    active_index = search_index if search_index is not None else default_search_index
    effective_threshold = SEARCH_FTS_THRESHOLD_FILES if fts_threshold is None else fts_threshold
    if allow_disk_index and not is_regex and len(query.strip()) >= 3 and len(filtered_files) > effective_threshold:
        index_reader = (
            read_text_file_for_index if read_text_file_safe is _DEFAULT_READ_TEXT_FILE_SAFE else read_text_file_safe
        )
        fts_candidates = active_index.sync_and_query_candidates(
            scanned_files,
            valid_targets,
            query,
            index_reader,
            allow_prune=not scan_truncated,
        )
        if fts_candidates is not None:
            if file_pattern:
                fts_set = {sf.path for sf in fts_candidates}
                candidate_files = [sf for sf in filtered_files if sf.path in fts_set]
            else:
                candidate_files = fts_candidates

    results = []
    assert line_matcher is not None
    for sf in candidate_files:
        check_cancelled()
        text, _enc = read_text_file_safe(sf.path)
        if text is None:
            continue
        for i, line in enumerate(text.splitlines()):
            if i % 200 == 0:
                check_cancelled()
            if not line_matcher.matches(line):
                continue
            snippet = line.strip()
            if len(snippet) > DEFAULT_SEARCH_LINE_MAX_CHARS:
                snippet = snippet[:DEFAULT_SEARCH_LINE_MAX_CHARS] + "..."
            results.append(f"{sf.display_path}:{i + 1}: {snippet}")
            if len(results) >= DEFAULT_SEARCH_MAX_RESULTS:
                results.append(t("fs_tool.search_content_truncated", max_results=DEFAULT_SEARCH_MAX_RESULTS))
                return wrap_external_content(f"{header}\n" + "\n".join(results) + scan_trunc_notice)

    if not results:
        return t("fs_tool.search_no_content_match", query=query) + scan_trunc_notice
    return wrap_external_content(f"{header}\n" + "\n".join(results) + scan_trunc_notice)


# 向後相容別名
_tool_search_files = search_files_in_targets
