import datetime
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pocket_agent.core.cancellation import OperationCancelled, check_cancelled
from pocket_agent.system import paths
from pocket_agent.system.constants import (
    BINARY_SNIFF_BYTES,
    DEFAULT_READ_FILE_LINES,
    DEFAULT_SEARCH_MAX_RESULTS,
    DEFAULT_TOOL_OUTPUT_CHARS,
    LINE_ENDING_SNIFF_BYTES,
    LIST_DIR_DEFAULT_DEPTH,
    LIST_DIR_MAX_DEPTH,
    LIST_DIR_MAX_ENTRIES,
    MAX_READ_FILE_BYTES,
    SCRATCH_NOTE_MAX_CHARS,
    SEARCH_FTS_THRESHOLD_FILES,  # noqa: F401
    TOOL_NOT_FOUND_PREFIX,
    TOOL_OVERWRITE_REQUIRED_PREFIX,
    USER_DATA_DIR_NAME,
)
from pocket_agent.system.i18n import t
from pocket_agent.system.paths import format_display_path
from pocket_agent.tools.fs_backup import (
    backup_file as _backup_file,
)
from pocket_agent.tools.fs_backup import (
    record_active_turn_file as _record_active_turn_file,
)
from pocket_agent.tools.fs_replace import resolve_replace_content as _resolve_replace_content
from pocket_agent.tools.fs_search import (  # noqa: F401
    _BINARY_EXTENSIONS,
    _SEARCH_EXCLUDED_DIRS,
    _has_binary_control_bytes,
    _tool_search_files,
    is_text_file,
    iter_workspace_files,
    read_text_file_safe,
    resolve_workspace_roots,
    score_fuzzy_filename,
)
from pocket_agent.tools.fs_security import (  # noqa: F401
    _ALLOWED_GLOBAL_SUBDIRS,
    _READONLY_GLOBAL_SUBDIRS,
    _evaluate_fs_confirmation,
    _get_ignore_spec,
    _is_sensitive_part,
    _should_skip_fs_confirm,
    _validate_safe_path,
    check_windows_unsafe_path,
    classify_fs_write_risk,
    escape_external_content_tags,
    evaluate_fs_confirmation,
    extract_refusal_instruction,
    is_path_visible_in_global,
    is_sensitive_part,
    validate_safe_path,
    wrap_external_content,
)
from pocket_agent.tools.search_index import (  # noqa: F401
    ScannedFile,
    SearchCandidateIndex,
    default_search_index,
)

log = logging.getLogger("pocket-agent")

# 向後相容別名 (對齊 constants.py)
MAX_READ_LINES = DEFAULT_READ_FILE_LINES
MAX_READ_CHARS = DEFAULT_TOOL_OUTPUT_CHARS
SEARCH_MAX_RESULTS = DEFAULT_SEARCH_MAX_RESULTS

FS_TOOLS = [
    {
        "type": "function",
        "name": "read_file",
        "description": (
            "Read the contents of a file. Optionally provide start_line and end_line "
            "to read a specific range. "
            "WARNING: Reading entire large files may cause context overflow. "
            "Always prefer using search_files first, "
            "or use start_line/end_line to read only the necessary chunks. "
            "If truncated, do NOT rewrite blindly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the file."},
                "start_line": {"type": "integer", "description": "Start line number (inclusive)."},
                "end_line": {"type": "integer", "description": "End line number (inclusive)."},
                "char_offset": {
                    "type": "integer",
                    "description": "Optional character offset within start_line to continue reading long lines.",
                },
            },
            "required": ["path"],
        },
        "_is_safe_read": True,
    },
    {
        "type": "function",
        "name": "write_to_file",
        "description": (
            "Create a new file or completely overwrite an existing file with new content. "
            "For partial edits to an existing file, prefer replace_file_content. "
            "When overwriting an existing file, set overwrite=true "
            "(required in Accept-edits mode; in manual confirmation mode, "
            "the user will be prompted directly to confirm overwriting)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the file."},
                "content": {"type": "string", "description": "The full content to write."},
                "overwrite": {
                    "type": "boolean",
                    "description": (
                        "Set to true to overwrite an existing file in full "
                        "(required when overwriting in Accept-edits mode)."
                    ),
                },
            },
            "required": ["path", "content"],
        },
    },
    {
        "type": "function",
        "name": "append_to_file",
        "description": "Append content to the end of an existing file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the file."},
                "content": {"type": "string", "description": "The content to append."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "type": "function",
        "name": "replace_file_content",
        "description": (
            "Safely replace a specific target string within a file. The target must match EXACTLY "
            "(including whitespace). If allow_multiple is true, all occurrences will be replaced. "
            "If you encounter a mismatch error, DO NOT guess again. "
            "Use read_file with start_line/end_line to capture the exact spaces and indentation first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the file."},
                "target": {"type": "string", "description": "The exact string sequence to replace."},
                "replacement": {"type": "string", "description": "The new content to replace the target with."},
                "allow_multiple": {
                    "type": "boolean",
                    "description": "If true, replaces all occurrences. If false, errors on multiple matches.",
                },
                "start_line": {
                    "type": "integer",
                    "description": "Optional start line to narrow the search scope (1-indexed).",
                },
                "end_line": {
                    "type": "integer",
                    "description": "Optional end line to narrow the search scope (1-indexed).",
                },
            },
            "required": ["path", "target", "replacement"],
        },
    },
    {
        "type": "function",
        "name": "list_dir",
        "description": "List the contents (files and folders) of a directory as a tree structure.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the directory."},
                "depth": {
                    "type": "integer",
                    "description": "Maximum depth of the directory tree to display (default: 2).",
                },
            },
            "required": ["path"],
        },
        "_is_safe_read": True,
    },
    {
        "type": "function",
        "name": "get_file_info",
        "description": "Get basic information about a file, such as size, line count, and last modification time.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Absolute or relative path to the file."}},
            "required": ["path"],
        },
        "_is_safe_read": True,
    },
    {
        "type": "function",
        "name": "search_files",
        "description": (
            "Search for files by name/pattern (supports fuzzy matching) and/or full-text content "
            "(text files only; binary files are automatically skipped). "
            "When `path` is omitted, searches across the current working directory AND all authorized "
            "/add-dir workspace directories."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Optional directory or specific file to limit the search scope. "
                        "Omit to search all authorized workspaces (CWD + /add-dir)."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "Text or regex query to search inside text files. Leave empty to search file names.",
                },
                "file_pattern": {
                    "type": "string",
                    "description": "Glob pattern (e.g., '*.py') or fuzzy filename/path query when fuzzy=true.",
                },
                "fuzzy": {
                    "type": "boolean",
                    "description": "Enable case-insensitive fuzzy filename/path matching and relevance ranking.",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Whether text content search is case-sensitive (default: false).",
                },
                "is_regex": {
                    "type": "boolean",
                    "description": "Treat `query` as a regular expression during text search (default: false).",
                },
            },
            "required": [],
        },
        "_is_safe_read": True,
    },
]


SAFE_READ_FS_TOOLS = frozenset(tool["name"] for tool in FS_TOOLS if tool.get("_is_safe_read"))


def is_fs_tool(name: str) -> bool:
    return any(t["name"] == name for t in FS_TOOLS)


def is_safe_read_fs_tool(name: str) -> bool:
    return name in SAFE_READ_FS_TOOLS


SCRATCH_TOOLS = [
    {
        "type": "function",
        "name": "write_scratch_note",
        "description": (
            "Write or append research notes to the isolated sandbox scratch directory "
            "(never modifies workspace files and requires no confirmation)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "Relative filename under scratch/notes/ (e.g., 'research_123.md').",
                },
                "content": {
                    "type": "string",
                    "description": "Markdown or plain text note content.",
                },
                "append": {
                    "type": "boolean",
                    "description": "If true, append to existing note instead of overwriting.",
                },
            },
            "required": ["filename", "content"],
        },
    }
]


def is_scratch_tool(name: str) -> bool:
    return any(t["name"] == name for t in SCRATCH_TOOLS)


def _resolve_scratch_note_path(filename: str) -> Path:
    """解析並驗證沙盒筆記路徑，強制隔離於 scratch_dir()/notes 之下。"""
    raw_orig = str(filename or "")
    cleaned = raw_orig.strip().strip("'\"")
    if not cleaned:
        raise ValueError("filename 不可為空")
    check_windows_unsafe_path(raw_orig, cleaned)
    rel = Path(cleaned)
    if rel.is_absolute() or bool(rel.drive) or bool(rel.root) or ".." in rel.parts:
        raise ValueError("安全限制：僅允許相對於沙盒筆記目錄的檔案路徑")
    for part in rel.parts:
        if is_sensitive_part(part):
            raise ValueError(f"安全限制：禁止使用敏感檔名 ({part})")

    notes_root = (paths.scratch_dir() / "notes").resolve(strict=False)
    target = (notes_root / rel).resolve(strict=False)
    if not target.is_relative_to(notes_root) or target == notes_root:
        raise ValueError("安全限制：路徑超出沙盒筆記目錄範圍")
    for part in target.relative_to(notes_root).parts:
        if is_sensitive_part(part):
            raise ValueError(f"安全限制：禁止使用敏感檔名 ({part})")
    return target


def call_scratch_tool(name: str, args: dict) -> str:
    """執行沙盒專用筆記工具（僅寫入 scratch_dir()/notes，不碰觸工作區）。"""
    if name != "write_scratch_note":
        return f"[ERROR] 未知的沙盒工具名稱: {name}"
    try:
        check_cancelled()
        filename = args.get("filename", "")
        content = args.get("content")
        if content is None:
            return "[ERROR] 缺少必填參數: content"
        if not isinstance(content, str):
            return "[ERROR] 參數 'content' 必須為字串"
        if len(content) > SCRATCH_NOTE_MAX_CHARS:
            return f"[ERROR] 筆記內容過長（上限 {SCRATCH_NOTE_MAX_CHARS:,} 字元）"
        append = bool(args.get("append", False))
        target = _resolve_scratch_note_path(str(filename))
        if target.exists() and target.is_dir():
            return f"[ERROR] 目標路徑是一個目錄: {target}"
        target.parent.mkdir(parents=True, exist_ok=True)
        normalized = content.replace("\r\n", "\n")
        if append and target.exists():
            with open(target, "a", encoding="utf-8", newline="\n") as f:
                f.write(normalized)
            return f"[SUCCESS] 已附加沙盒研究筆記至：{target}"
        with open(target, "w", encoding="utf-8", newline="\n") as f:
            f.write(normalized)
        return f"[SUCCESS] 已將沙盒研究筆記寫入：{target}"
    except OperationCancelled as e:
        log.info("Scratch Tool %s 已取消: %s", name, e)
        return f"[ERROR] {e}"
    except ValueError as e:
        log.warning("Scratch Tool %s 執行失敗: %s", name, e)
        return f"[ERROR] 沙盒筆記寫入失敗: {e}"
    except Exception as e:
        log.exception("Scratch Tool %s 執行發生未預期錯誤", name)
        return f"[ERROR] 沙盒筆記寫入發生未預期錯誤: {e}"


def _resolve_skill_reference_path(path_str: str, workspace_dirs: list[str] | None = None) -> Path | None:
    """若相對路徑在目前工作區不存在，嘗試在已註冊之合法技能目錄中尋找對應檔案。

    支援格式：
    1. 包含技能名稱：<skill_name>/reference/ref1.md
    2. 省略技能名稱：reference/ref1.md 或 ref1.md
    """
    cleaned = path_str.strip().strip("'\"")
    if not cleaned:
        return None

    path_obj = Path(cleaned)
    if path_obj.is_absolute() or any(p in ("..", "/", "\\") for p in path_obj.parts):
        return None

    try:
        from pocket_agent.extensions.skills import REPO_SKILLS_DIR, USER_SKILLS_DIR, _get_workspace_skill_dirs

        search_roots = [USER_SKILLS_DIR, REPO_SKILLS_DIR] + _get_workspace_skill_dirs(workspace_dirs)
    except Exception:
        return None

    target_rel = path_obj
    if len(target_rel.parts) > 1 and target_rel.parts[0].lower() == "skills":
        target_rel = Path(*target_rel.parts[1:])

    valid_roots = [r.resolve() for r in search_roots if r.exists() and r.is_dir()]

    # 1. 直接匹配：若路徑開頭即為某技能名稱（如 abc/reference/ref1.md）
    for root in valid_roots:
        try:
            candidate = (root / target_rel).resolve()
            if candidate.exists() and candidate.is_relative_to(root):
                return candidate
        except Exception:
            continue

    # 2. 次層比對：若路徑省略技能名稱，直接指向內部子路徑（如 reference/ref1.md）
    for root in valid_roots:
        try:
            for skill_dir in root.iterdir():
                if skill_dir.is_dir():
                    resolved_skill = skill_dir.resolve()
                    candidate = (resolved_skill / target_rel).resolve()
                    if candidate.exists() and candidate.is_relative_to(resolved_skill):
                        return candidate
        except Exception:
            continue

    return None


def _tool_list_dir(
    target: Path,
    rel_display_path: str,
    args: dict,
    workspace_dirs: list[str] | None,
) -> str:
    """執行 list_dir 工具。"""
    check_cancelled()
    if not target.exists():
        return f"{TOOL_NOT_FOUND_PREFIX} {t('fs_tool.dir_not_found', path=rel_display_path)}"
    if target.is_file():
        return f"[ERROR] {target} 是一個檔案而非目錄。請改用 'read_file' 工具來讀取內容。"
    if not target.is_dir():
        return f"[ERROR] 路徑不是一個目錄: {target}"

    raw_depth = args.get("depth", LIST_DIR_DEFAULT_DEPTH)
    if isinstance(raw_depth, bool) or not isinstance(raw_depth, int) or raw_depth < 1:
        max_depth = LIST_DIR_DEFAULT_DEPTH
    else:
        max_depth = min(raw_depth, LIST_DIR_MAX_DEPTH)

    try:
        global_user_dir: Path | None = paths.user_dir().resolve()
    except Exception:
        global_user_dir = None
    user_dir_name_lower = USER_DATA_DIR_NAME.lower()

    visited_dirs: set[Path] = {target.resolve(strict=False)}
    total_entries = 0
    truncated_entries = False

    def build_tree(dir_path: Path, current_depth: int, prefix: str = "") -> list[str]:
        nonlocal total_entries, truncated_entries
        check_cancelled()
        if current_depth > max_depth:
            return [f"{prefix}└── ... (已達深度限制 {max_depth})"]

        try:
            raw_entries = list(dir_path.iterdir())
        except Exception as e:
            return [f"{prefix}└── [ERROR 讀取失敗: {e}]"]

        entries: list[Path] = []
        for entry in raw_entries:
            if is_sensitive_part(entry.name):
                continue
            resolved_entry = entry.resolve(strict=False)
            if not is_path_visible_in_global(resolved_entry, global_user_dir, user_dir_name_lower):
                continue
            if entry.is_symlink():
                try:
                    _validate_safe_path(str(resolved_entry), workspace_dirs)
                except Exception:
                    continue
            entries.append(entry)

        # 目錄在前，檔案在後，並照名稱排序
        entries.sort(key=lambda x: (not x.is_dir(), x.name.lower()))
        tree_lines = []
        count = len(entries)
        for i, entry in enumerate(entries):
            if total_entries >= LIST_DIR_MAX_ENTRIES:
                truncated_entries = True
                tree_lines.append(f"{prefix}└── ... (已達單次列舉上限 {LIST_DIR_MAX_ENTRIES} 筆)")
                break
            total_entries += 1
            is_last = i == count - 1
            connector = "└── " if is_last else "├── "
            child_prefix = "    " if is_last else "│   "

            is_sym = entry.is_symlink()
            if entry.is_dir():
                if is_sym:
                    tree_lines.append(f"{prefix}{connector}[DIR] {entry.name}/ (symlink)")
                    continue
                resolved_dir = entry.resolve(strict=False)
                if resolved_dir in visited_dirs:
                    tree_lines.append(f"{prefix}{connector}[DIR] {entry.name}/ (已略過循環連結)")
                    continue
                visited_dirs.add(resolved_dir)
                tree_lines.append(f"{prefix}{connector}[DIR] {entry.name}/")
                tree_lines.extend(build_tree(entry, current_depth + 1, prefix + child_prefix))
            else:
                tree_lines.append(f"{prefix}{connector}{entry.name}")
        return tree_lines

    lines = [f"[DIR] {target.name}/"] + build_tree(target, 1)
    if truncated_entries:
        lines.append("\n[系統建議] 目錄項目過多，請指定更深層的子目錄路徑或改用 `search_files`。")
    rendered = "\n".join(lines)
    if len(rendered) > MAX_READ_CHARS:
        rendered = rendered[:MAX_READ_CHARS] + f"\n\n...（目錄輸出過長，已截斷至 {MAX_READ_CHARS} 字元）"
    return wrap_external_content(rendered)


def _tool_get_file_info(target: Path, path_str: str, rel_display_path: str) -> str:
    """執行 get_file_info 工具。"""
    check_cancelled()
    if not target.exists():
        return f"{TOOL_NOT_FOUND_PREFIX} {t('fs_tool.path_not_found', path=path_str)}"

    stat = target.stat()
    size_bytes = stat.st_size
    mtime = datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")

    info = [f"路徑: {rel_display_path}"]
    if target.is_dir():
        info.append("類型: 目錄")
    else:
        info.append("類型: 一般檔案")
        info.append(f"大小: {size_bytes} Bytes")
        if isinstance(size_bytes, int) and size_bytes > MAX_READ_FILE_BYTES:
            limit_mb = MAX_READ_FILE_BYTES // (1024 * 1024)
            info.append(f"總行數: (檔案超過 {limit_mb} MB 上限，略過計數)")
        else:
            try:
                line_count = 0
                with target.open("r", encoding="utf-8") as f:
                    for line_count, _ in enumerate(f, 1):
                        if line_count % 4096 == 0:
                            check_cancelled()
                info.append(f"總行數: {line_count}")
            except UnicodeDecodeError:
                info.append("總行數: (無法讀取，可能為二進位檔案)")
            except OperationCancelled:
                raise
            except Exception as e:
                info.append(f"總行數: (讀取失敗: {e})")

    info.append(f"最後修改時間: {mtime}")
    return "\n".join(info)


def _coerce_fs_optional_int(raw: object, name: str, *, min_value: int) -> int | None:
    """嚴格驗證可選整數參數，拒絕布林值與低於下限的數值。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"參數 '{name}' 必須為整數")
    try:
        val = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"參數 '{name}' 必須為整數") from exc
    if val < min_value:
        raise ValueError(f"參數 '{name}' 不可小於 {min_value}")
    return val


def _select_read_encoding(target: Path, rel_display_path: str) -> str:
    """偵測適合 read_file 的純文字編碼，避免非 UTF-8 二進位檔案以單字節編碼誤解。"""
    try:
        with target.open("rb") as fb:
            head = fb.read(BINARY_SNIFF_BYTES)
    except OSError as exc:
        raise ValueError(f"無法讀取檔案: {exc}") from exc

    if _has_binary_control_bytes(head):
        raise ValueError(f"無法以 UTF-8 解碼檔案（可能為二進位檔案或非 UTF-8 編碼）: {rel_display_path}")

    try:
        with target.open("r", encoding="utf-8-sig") as ft:
            for _ in range(256):
                if not ft.readline():
                    break
        return "utf-8-sig"
    except UnicodeDecodeError:
        if os.name == "nt" and target.suffix.lower() not in _BINARY_EXTENSIONS:
            try:
                with target.open("r", encoding="cp950") as ft_cp:
                    for _ in range(256):
                        if not ft_cp.readline():
                            break
                return "cp950"
            except UnicodeDecodeError:
                pass
        raise ValueError(f"無法以 UTF-8 解碼檔案（可能為二進位檔案或非 UTF-8 編碼）: {rel_display_path}") from None


def _check_read_file_size_limit(target: Path, *, hint: str = "") -> str | None:
    """檢查檔案大小是否超過 MAX_READ_FILE_BYTES，超限時回傳 [ERROR] 字串。"""
    try:
        fsize = target.stat().st_size
        if isinstance(fsize, int) and fsize > MAX_READ_FILE_BYTES:
            limit_mb = MAX_READ_FILE_BYTES // (1024 * 1024)
            return f"[ERROR] 檔案過大 ({fsize:,} Bytes，超過 {limit_mb} MB 安全上限)。{hint}"
    except OSError:
        pass
    return None


def _tool_read_file(target: Path, rel_display_path: str, args: dict) -> str:
    """執行 read_file 工具。"""
    check_cancelled()
    if not target.exists():
        return f"{TOOL_NOT_FOUND_PREFIX} {t('fs_tool.file_not_found', path=rel_display_path)}"
    if target.is_dir():
        return f"[ERROR] {rel_display_path} 是一個目錄。請改用 'list_dir' 工具來查看該目錄內容。"
    if not target.is_file():
        return f"[ERROR] 不是一般檔案: {rel_display_path}"

    size_err = _check_read_file_size_limit(target, hint="請改用 `search_files` 進行關鍵字檢索。")
    if size_err is not None:
        return size_err

    start = _coerce_fs_optional_int(args.get("start_line"), "start_line", min_value=1)
    end = _coerce_fs_optional_int(args.get("end_line"), "end_line", min_value=1)
    char_offset = _coerce_fs_optional_int(args.get("char_offset"), "char_offset", min_value=0) or 0
    if start is not None and end is not None and end < start:
        return f"[ERROR] 無效的行號範圍：end_line ({end}) 不可小於 start_line ({start})。"

    try:
        encoding = _select_read_encoding(target, rel_display_path)
    except ValueError as exc:
        return f"[ERROR] {exc}"

    start_idx = (start - 1) if start is not None else 0
    req_end_idx = end if end is not None else (MAX_READ_LINES if start is None else None)

    formatted_lines: list[str] = []
    chars_count = 0
    char_truncated = False
    is_single_line_cut = False
    cut_end_char = 0
    last_rendered_line = start_idx
    total_lines = 0
    char_offset_oob = False

    try:
        with target.open("r", encoding=encoding) as f:
            for idx, line in enumerate(f):
                if idx % 2000 == 0:
                    check_cancelled()
                total_lines += 1
                if char_truncated or idx < start_idx:
                    continue
                if req_end_idx is not None and idx >= req_end_idx:
                    continue

                current_line_no = idx + 1
                stripped = line.rstrip("\r\n")
                if idx == start_idx and char_offset > 0:
                    if char_offset >= len(stripped):
                        char_offset_oob = True
                    stripped = stripped[char_offset:]
                    line_prefix = f"{current_line_no:4}| [+{char_offset}] "
                else:
                    line_prefix = f"{current_line_no:4}| "

                avail_chars = MAX_READ_CHARS - chars_count - len(line_prefix) - 1
                if avail_chars <= 0:
                    char_truncated = True
                    continue

                if len(stripped) > avail_chars:
                    line_str = line_prefix + stripped[:avail_chars]
                    formatted_lines.append(line_str)
                    chars_count += len(line_str) + 1
                    last_rendered_line = current_line_no
                    char_truncated = True
                    is_single_line_cut = True
                    cut_end_char = (char_offset if idx == start_idx else 0) + avail_chars
                    continue

                line_str = line_prefix + stripped
                formatted_lines.append(line_str)
                chars_count += len(line_str) + 1
                last_rendered_line = current_line_no
    except UnicodeDecodeError:
        return f"[ERROR] 無法以 UTF-8 解碼檔案（可能為二進位檔案或非 UTF-8 編碼）: {rel_display_path}"

    inner = "\n".join(formatted_lines)

    # 截斷與邊界提示
    notice_parts = []
    if total_lines > 0 and start_idx >= total_lines:
        notice_parts.append(f"[系統提示] 指定的 start_line ({start_idx + 1}) 超出檔案總行數（共 {total_lines} 行）。")
    elif char_offset_oob:
        notice_parts.append(f"[系統提示] 指定的 char_offset ({char_offset}) 已超出第 {start_idx + 1} 行長度。")

    if char_truncated:
        notice_parts.append(
            f"...（內容過長，已達單次讀取上限 {MAX_READ_CHARS} 字元，"
            f"僅呈現至第 {last_rendered_line} 行 / 共 {total_lines} 行。）"
        )
        if is_single_line_cut:
            notice_parts.append(
                f"[系統提示] 第 {last_rendered_line} 行為超長單行，已被字元截斷。"
                f"若要閱讀該行剩餘內容，請設定 `start_line={last_rendered_line}`, "
                f"`char_offset={cut_end_char}`；"
                f"若要閱讀後續行，可設定 `start_line={last_rendered_line + 1}`；"
                "若要尋找特定字串，請優先改用 `search_files` 進行精準檢索。"
            )
        else:
            notice_parts.append(
                f"[系統建議] 若要繼續閱讀後續內容，請呼叫 `read_file` 並設定 "
                f"`start_line={last_rendered_line + 1}`；"
                "若要尋找特定字串，請改用 `search_files` 進行精準檢索。"
            )
    elif start is None and end is None and total_lines > MAX_READ_LINES:
        notice_parts.append(f"...（內容過長，共 {total_lines} 行，已自動截斷前 {MAX_READ_LINES} 行。）")
        notice_parts.append(
            "[系統建議] 若要繼續閱讀後續內容，請呼叫 `read_file` 並設定 "
            f"`start_line={MAX_READ_LINES + 1}`；"
            "若要尋找特定字串，請改用 `search_files` 進行精準檢索。"
        )

    if notice_parts:
        inner = f"{inner}\n\n" + "\n".join(notice_parts) if inner else "\n".join(notice_parts)

    return wrap_external_content(inner)


@dataclass(frozen=True)
class _FsToolContext:
    """檔案操作工具之統一執行上下文。"""

    target: Path
    path_str: str
    rel_display_path: str
    args: dict
    on_confirm: Callable[[str], bool | str | tuple[bool, str]] | None
    workspace_dirs: list[str] | None
    require_overwrite_flag: bool
    auto_allow_scratch: bool
    allow_disk_index: bool


def _detect_line_ending(target: Path) -> str:
    """偵測既有檔案的換行風格（僅取樣檔頭有界位元組），新檔案預設回傳 LF。"""
    if not target.is_file():
        return "\n"
    try:
        with target.open("rb") as f:
            raw = f.read(LINE_ENDING_SNIFF_BYTES)
    except OSError:
        return "\n"
    crlf_count = raw.count(b"\r\n")
    lf_only_count = raw.count(b"\n") - crlf_count
    return "\r\n" if crlf_count > 0 and crlf_count >= lf_only_count else "\n"


def _write_text_with_newline(target: Path, text: str, newline_style: str) -> None:
    """以指定換行風格寫入 UTF-8 文字檔，避免 Windows 預設轉譯破壞 LF。"""
    normalized = text.replace("\r\n", "\n")
    with open(target, "w", encoding="utf-8", newline=newline_style) as f:
        f.write(normalized)


def _append_text_with_newline(target: Path, text: str, newline_style: str) -> None:
    """以指定換行風格附加 UTF-8 文字至檔案尾端。"""
    normalized = text.replace("\r\n", "\n")
    with open(target, "a", encoding="utf-8", newline=newline_style) as f:
        f.write(normalized)


def _confirm_and_prepare_write(
    ctx: _FsToolContext,
    action_desc: str,
    op_name: str,
    *,
    existed_before: bool,
) -> str | None:
    """寫入型工具共用防禦骨架：確認閘門 -> 取消檢查 -> 時光機備份 -> Turn 快照紀錄。"""
    in_scratch = _should_skip_fs_confirm(ctx.target, ctx.auto_allow_scratch)
    if not in_scratch:
        refusal = _evaluate_fs_confirmation(ctx.on_confirm, action_desc, op_name)
        if refusal is not None:
            return refusal

    check_cancelled()
    bpath = _backup_file(ctx.target)
    if not in_scratch:
        _record_active_turn_file(
            ctx.target,
            existed_before=existed_before,
            backup_path=bpath if isinstance(bpath, Path) else None,
        )
    return None


def _tool_write_to_file(ctx: _FsToolContext) -> str:
    """執行 write_to_file 工具。"""
    if "content" not in ctx.args or ctx.args.get("content") is None:
        return "[ERROR] 缺少必填參數 'content'"
    content = ctx.args.get("content")
    if not isinstance(content, str):
        return "[ERROR] 參數 'content' 必須為字串"

    overwrite = bool(ctx.args.get("overwrite", False))
    display_path = format_display_path(str(ctx.target)) or ctx.path_str

    if ctx.target.exists() and ctx.target.is_dir():
        return f"[ERROR] {t('fs_tool.write_target_is_dir', path=display_path)}"

    existed = ctx.target.exists()
    in_workspace_scratch = _should_skip_fs_confirm(ctx.target, ctx.auto_allow_scratch)
    if existed and ctx.require_overwrite_flag and not overwrite and not in_workspace_scratch:
        return f"{TOOL_OVERWRITE_REQUIRED_PREFIX} {t('fs_tool.overwrite_required', path=display_path)}"

    action_desc = f"覆寫既有檔案：{display_path}" if existed else f"建立新檔：{display_path}"
    refusal = _confirm_and_prepare_write(ctx, action_desc, "寫入", existed_before=existed)
    if refusal is not None:
        return refusal

    newline_style = _detect_line_ending(ctx.target) if existed else "\n"
    ctx.target.parent.mkdir(parents=True, exist_ok=True)
    _write_text_with_newline(ctx.target, content, newline_style)
    if existed:
        return f"[SUCCESS] 成功覆寫檔案 {ctx.target}"
    return f"[SUCCESS] 成功建立檔案 {ctx.target}"


def _tool_append_to_file(ctx: _FsToolContext) -> str:
    """執行 append_to_file 工具。"""
    if "content" not in ctx.args or ctx.args.get("content") is None:
        return "[ERROR] 缺少必填參數 'content'"
    content = ctx.args.get("content")
    if not isinstance(content, str):
        return "[ERROR] 參數 'content' 必須為字串"

    display_path = format_display_path(str(ctx.target)) or ctx.path_str
    if not ctx.target.exists():
        return "[ERROR] 檔案不存在，無法附加。請使用 write_to_file 建立新檔。"
    if ctx.target.is_dir():
        return f"[ERROR] {t('fs_tool.write_target_is_dir', path=display_path)}"

    refusal = _confirm_and_prepare_write(ctx, f"附加內容至檔案：{display_path}", "寫入", existed_before=True)
    if refusal is not None:
        return refusal

    newline_style = _detect_line_ending(ctx.target)
    _append_text_with_newline(ctx.target, content, newline_style)
    return f"[SUCCESS] 成功附加內容至檔案 {ctx.target}"


def _tool_replace_file_content(ctx: _FsToolContext) -> str:
    """執行 replace_file_content 工具。"""
    if not ctx.target.exists() or not ctx.target.is_file():
        return f"[ERROR] 檔案不存在: {ctx.target}"

    size_err = _check_read_file_size_limit(ctx.target, hint="請縮小範圍或以指令工具處理。")
    if size_err is not None:
        return size_err

    target_str = ctx.args.get("target")
    replacement = ctx.args.get("replacement")
    allow_multiple = ctx.args.get("allow_multiple", False)

    if not isinstance(target_str, str) or not target_str:
        return "[ERROR] 缺少必填參數 'target'"
    if not isinstance(replacement, str):
        return "[ERROR] 缺少或無效的必填參數 'replacement'"
    if not isinstance(allow_multiple, bool):
        return "[ERROR] 參數 'allow_multiple' 必須為布林值"

    try:
        start_line = _coerce_fs_optional_int(ctx.args.get("start_line"), "start_line", min_value=1)
        end_line = _coerce_fs_optional_int(ctx.args.get("end_line"), "end_line", min_value=1)
    except ValueError as exc:
        return f"[ERROR] {exc}"
    if start_line is not None and end_line is not None and end_line < start_line:
        return f"[ERROR] 無效的行號範圍：end_line ({end_line}) 不可小於 start_line ({start_line})。"

    newline_style = _detect_line_ending(ctx.target)
    try:
        content = ctx.target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return f"[ERROR] 無法以 UTF-8 解碼檔案（可能為二進位檔案或非 UTF-8 編碼）: {ctx.rel_display_path}"

    strip_bom = content.startswith("\ufeff") and not target_str.startswith("\ufeff")
    match_content = content[1:] if strip_bom else content

    plan = _resolve_replace_content(
        match_content,
        target_str,
        replacement,
        start_line,
        end_line,
        allow_multiple,
    )
    if not plan.matched:
        return plan.diagnostic

    display_path = format_display_path(str(ctx.target)) or ctx.path_str
    refusal = _confirm_and_prepare_write(ctx, f"局部修改檔案：{display_path}", "替換", existed_before=True)
    if refusal is not None:
        return refusal

    final_content = ("\ufeff" + plan.new_content) if strip_bom else plan.new_content
    _write_text_with_newline(ctx.target, final_content, newline_style)
    return f"[SUCCESS] 成功替換檔案 {ctx.target} 的局部內容"


def _dispatch_list_dir(ctx: _FsToolContext) -> str:
    return _tool_list_dir(ctx.target, ctx.rel_display_path, ctx.args, ctx.workspace_dirs)


def _dispatch_get_file_info(ctx: _FsToolContext) -> str:
    return _tool_get_file_info(ctx.target, ctx.path_str, ctx.rel_display_path)


def _dispatch_read_file(ctx: _FsToolContext) -> str:
    return _tool_read_file(ctx.target, ctx.rel_display_path, ctx.args)


def _dispatch_search_files(ctx: _FsToolContext) -> str:
    return _tool_search_files(
        [ctx.target],
        ctx.args,
        ctx.workspace_dirs,
        allow_disk_index=ctx.allow_disk_index,
        is_explicit_file=ctx.target.is_file(),
        search_index=default_search_index,
        fts_threshold=SEARCH_FTS_THRESHOLD_FILES,
    )


_FS_TOOL_HANDLERS: dict[str, Callable[[_FsToolContext], str]] = {
    "list_dir": _dispatch_list_dir,
    "get_file_info": _dispatch_get_file_info,
    "read_file": _dispatch_read_file,
    "write_to_file": _tool_write_to_file,
    "append_to_file": _tool_append_to_file,
    "replace_file_content": _tool_replace_file_content,
    "search_files": _dispatch_search_files,
}


def call_fs_tool(
    name: str,
    args: dict,
    on_confirm: Callable[[str], bool | str | tuple[bool, str]] | None,
    workspace_dirs: list[str] | None = None,
    *,
    require_overwrite_flag: bool = False,
    auto_allow_scratch: bool = False,
    allow_disk_index: bool = True,
) -> str:
    """執行檔案操作工具。"""
    try:
        path_str = args.get("path") or args.get("target_file") or args.get("file") or ""
        if not path_str and name != "replace_file_content":
            path_str = args.get("target") or ""
        if not path_str and name == "search_files":
            roots = resolve_workspace_roots(workspace_dirs)
            return _tool_search_files(
                roots,
                args,
                workspace_dirs,
                allow_disk_index=allow_disk_index,
                is_explicit_file=False,
                search_index=default_search_index,
                fts_threshold=SEARCH_FTS_THRESHOLD_FILES,
            )
        if not path_str:
            return "[ERROR] 缺少必填參數 'path'"

        handler = _FS_TOOL_HANDLERS.get(name)
        if handler is None:
            return f"[ERROR] 未知的工具名稱: {name}"

        is_readonly_op = name in SAFE_READ_FS_TOOLS
        target = None
        # 唯讀操作支援技能參考路徑回退解析
        if name in ("read_file", "get_file_info", "list_dir"):
            try:
                candidate_target = _validate_safe_path(path_str, workspace_dirs)
                if candidate_target.exists():
                    target = candidate_target
            except ValueError:
                pass

            if target is None:
                skill_path = _resolve_skill_reference_path(path_str, workspace_dirs)
                if skill_path is not None:
                    try:
                        target = _validate_safe_path(str(skill_path), workspace_dirs)
                    except ValueError:
                        pass

        if target is None:
            target = _validate_safe_path(path_str, workspace_dirs, is_write=not is_readonly_op)

        cwd = Path.cwd().resolve()
        rel_display_path = str(target.relative_to(cwd)) if target.is_relative_to(cwd) else path_str

        ctx = _FsToolContext(
            target=target,
            path_str=path_str,
            rel_display_path=rel_display_path,
            args=args,
            on_confirm=on_confirm,
            workspace_dirs=workspace_dirs,
            require_overwrite_flag=require_overwrite_flag,
            auto_allow_scratch=auto_allow_scratch,
            allow_disk_index=allow_disk_index,
        )
        return handler(ctx)

    except OperationCancelled as e:
        log.info("FS Tool %s 已取消: %s", name, e)
        return f"[ERROR] {e}"
    except ValueError as e:
        log.warning(f"FS Tool {name} 執行失敗: {e}")
        return f"[ERROR] 檔案操作失敗: {e}"
    except Exception as e:
        log.exception(f"FS Tool {name} 執行發生未預期錯誤")
        return f"[ERROR] 檔案操作發生未預期錯誤: {e}"
