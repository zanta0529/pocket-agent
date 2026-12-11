import datetime
import fnmatch
import locale
import logging
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pocket_agent.core.cancellation import check_cancelled
from pocket_agent.system import paths
from pocket_agent.system.constants import (
    BINARY_SNIFF_BYTES,
    DEFAULT_READ_FILE_LINES,
    DEFAULT_SEARCH_LINE_MAX_CHARS,
    DEFAULT_SEARCH_MAX_RESULTS,
    DEFAULT_TOOL_OUTPUT_CHARS,
    MAX_FILE_SEARCH_SIZE_BYTES,
    MAX_READ_FILE_BYTES,
    SEARCH_FTS_THRESHOLD_FILES,
    SEARCH_MAX_REGEX_LENGTH,
    SEARCH_MAX_REGEX_LINE_CHARS,
    SEARCH_MAX_SCAN_FILES,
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
    is_current_workspace_scratch_target as _is_current_workspace_scratch_target,
)
from pocket_agent.tools.fs_backup import (
    record_active_turn_file as _record_active_turn_file,
)
from pocket_agent.tools.fs_replace import resolve_replace_content as _resolve_replace_content
from pocket_agent.tools.search_index import ScannedFile, SearchCandidateIndex, default_search_index

log = logging.getLogger("pocket-agent")

# 向後相容別名 (對齊 constants.py)
MAX_READ_LINES = DEFAULT_READ_FILE_LINES
MAX_READ_CHARS = DEFAULT_TOOL_OUTPUT_CHARS
SEARCH_MAX_RESULTS = DEFAULT_SEARCH_MAX_RESULTS

_ALLOWED_GLOBAL_SUBDIRS = frozenset({"workspaces", "scratch", "backups", "skills"})
_READONLY_GLOBAL_SUBDIRS = frozenset({"backups"})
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
_EXTERNAL_TAG_RE = re.compile(r"<\s*/?\s*external_content(?:\s+[^>]*)?\s*>", re.IGNORECASE)


def is_sensitive_part(part: str) -> bool:
    """不分大小寫檢查路徑區段是否為敏感版本控制或環境變數檔案（.git 或 .env*）。"""
    low = part.lower()
    return low == ".git" or low.startswith(".env")


# 向後相容別名
_is_sensitive_part = is_sensitive_part


def escape_external_content_tags(text: str) -> str:
    """跳脫文字中內嵌的偽造 <external_content> 標籤。"""
    return _EXTERNAL_TAG_RE.sub("[escaped_tag]", text)


def wrap_external_content(text: str, source: str | None = None) -> str:
    """將外部不可信內容包裹於 <external_content> 標籤中，並跳脫內嵌的偽造標籤。"""
    safe_text = escape_external_content_tags(text)
    open_tag = f'<external_content source="{source}">' if source else "<external_content>"
    return f"{open_tag}\n{safe_text}\n</external_content>"


FS_TOOLS = [
    {
        "type": "function",
        "name": "read_file",
        "description": (
            "Read the contents of a file. Optionally provide start_line and end_line "
            "to read a specific range. "
            "WARNING: Reading entire large files may cause context overflow. "
            "Always prefer using grep_search first, "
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
    cleaned = str(filename or "").strip().strip("'\"")
    if not cleaned:
        raise ValueError("filename 不可為空")
    rel = Path(cleaned)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("安全限制：僅允許相對於沙盒筆記目錄的檔案路徑")
    for part in rel.parts:
        if _is_sensitive_part(part):
            raise ValueError(f"安全限制：禁止使用敏感檔名 ({part})")

    notes_root = (paths.scratch_dir() / "notes").resolve(strict=False)
    target = (notes_root / rel).resolve(strict=False)
    if not target.is_relative_to(notes_root) or target == notes_root:
        raise ValueError("安全限制：路徑超出沙盒筆記目錄範圍")
    return target


def call_scratch_tool(name: str, args: dict) -> str:
    """執行沙盒專用筆記工具（僅寫入 scratch_dir()/notes，不碰觸工作區）。"""
    if name != "write_scratch_note":
        return f"[ERROR] 未知的沙盒工具名稱: {name}"
    try:
        filename = args.get("filename", "")
        content = args.get("content")
        if content is None:
            return "[ERROR] 缺少必填參數: content"
        append = bool(args.get("append", False))
        target = _resolve_scratch_note_path(str(filename))
        target.parent.mkdir(parents=True, exist_ok=True)
        text = str(content)
        if append and target.exists():
            with open(target, "a", encoding="utf-8") as f:
                f.write(text)
            return f"[SUCCESS] 已附加沙盒研究筆記至：{target}"
        target.write_text(text, encoding="utf-8")
        return f"[SUCCESS] 已將沙盒研究筆記寫入：{target}"
    except ValueError as e:
        log.warning("Scratch Tool %s 執行失敗: %s", name, e)
        return f"[ERROR] 沙盒筆記寫入失敗: {e}"
    except Exception as e:
        log.exception("Scratch Tool %s 執行發生未預期錯誤", name)
        return f"[ERROR] 沙盒筆記寫入發生未預期錯誤: {e}"


def validate_safe_path(
    requested_path: str,
    workspace_dirs: list[str] | None = None,
    *,
    is_write: bool = False,
) -> Path:
    """解析路徑並驗證是否在安全的工作區內，同時阻擋敏感檔案。"""
    try:
        # 使用 strict=False 允許解析尚不存在的檔案路徑
        target = Path(requested_path).expanduser().resolve(strict=False)
    except Exception as e:
        raise ValueError(f"無效的路徑格式: {e}")

    try:
        global_user_dir: Path | None = paths.user_dir().resolve()
    except Exception:
        global_user_dir = None

    # 黑名單：防止存取敏感設定或版本控制資料
    is_in_global = global_user_dir is not None and target.is_relative_to(global_user_dir)

    # 全域目錄 (~/.pocket-agent) 中僅允許 workspaces, scratch, backups, skills 等沙盒與產物
    # 根目錄下的系統設定檔 (如 allowlist.json, mcp_config.yaml, config.json) 均屬敏感保護範圍
    if is_in_global and global_user_dir is not None:
        rel = target.relative_to(global_user_dir)
        if len(rel.parts) == 0 or rel.parts[0] not in _ALLOWED_GLOBAL_SUBDIRS:
            raise ValueError(t("fs_tool.sensitive_path_blocked", part=USER_DATA_DIR_NAME))
        if is_write and rel.parts[0] in _READONLY_GLOBAL_SUBDIRS:
            raise ValueError(t("fs_tool.sensitive_path_blocked", part=rel.parts[0]))

    user_dir_name_lower = USER_DATA_DIR_NAME.lower()
    parts_lower = [p.lower() for p in target.parts]
    for idx, part in enumerate(target.parts):
        lower_part = parts_lower[idx]
        if _is_sensitive_part(part):
            raise ValueError(t("fs_tool.sensitive_path_blocked", part=part))
        # 僅當目標不在合法全域使用者目錄內時，才阻擋與使用者資料目錄同名之敏感目錄
        if lower_part == user_dir_name_lower and not is_in_global:
            if idx + 1 < len(parts_lower) and parts_lower[idx + 1] == "skills":
                raise ValueError(t("fs_tool.sensitive_path_skill_hint", part=part))
            raise ValueError(t("fs_tool.sensitive_path_blocked", part=part))

    # 工作區監禁 (Workspace Jail)
    # 將啟動目錄 (CWD) 與全域使用者目錄 (user_dir) 作為基礎工作區無條件加入
    allowed_roots: list[Path] = []
    try:
        allowed_roots.append(Path.cwd().resolve())
    except Exception:
        pass

    if global_user_dir is not None:
        allowed_roots.append(global_user_dir)

    try:
        bundled_skills = (paths.bundle_dir() / "skills").resolve()
        if bundled_skills.exists():
            if is_write and target.is_relative_to(bundled_skills):
                raise ValueError(t("fs_tool.sensitive_path_blocked", part="bundle/skills"))
            if not is_write:
                allowed_roots.append(bundled_skills)
    except ValueError:
        raise
    except Exception:
        pass

    # workspace_dirs 是使用者明確授權的額外工作目錄，疊加進去
    if workspace_dirs:
        for wd in workspace_dirs:
            try:
                allowed_roots.append(Path(wd).expanduser().resolve())
            except Exception:
                continue

    if not any(target.is_relative_to(root) for root in allowed_roots):
        allowed_display = ", ".join(str(r) for r in allowed_roots)
        raise ValueError(
            f"安全限制：路徑 {target} 超出允許的工作區範圍。"
            f"允許的根目錄為：{allowed_display}。"
            "如需存取其他目錄，請使用 /add-dir 指令將其加入工作區。"
        )

    return target


# 向後相容別名
_validate_safe_path = validate_safe_path


def _get_ignore_spec(target_dir: Path):
    """嘗試讀取目標目錄或上層之 .gitignore，回傳 (PathSpec, gitignore_root_dir)。若無則回傳 (None, None)。"""
    try:
        import pathspec
    except ImportError:
        return None, None

    curr = target_dir.resolve(strict=False)
    gitignore_path = curr / ".gitignore"
    while not gitignore_path.exists() and curr.parent != curr:
        curr = curr.parent
        gitignore_path = curr / ".gitignore"

    if gitignore_path.exists():
        try:
            with open(gitignore_path, "r", encoding="utf-8") as f:
                spec = pathspec.PathSpec.from_lines("gitignore", f)
                return spec, gitignore_path.parent
        except Exception:
            return None, None
    return None, None


def _should_skip_fs_confirm(target: Path, auto_allow_scratch: bool) -> bool:
    """檢查目前寫入目標是否符合當前會話暫存目錄的免確認條件。"""
    return auto_allow_scratch and _is_current_workspace_scratch_target(target)


def extract_refusal_instruction(decision: object) -> str:
    """從非 True 的確認回傳值（str 或 (False, str)）提取使用者自訂拒絕指示。"""
    if isinstance(decision, str):
        return decision.strip()
    if isinstance(decision, tuple) and len(decision) == 2 and decision[0] is not True:
        return str(decision[1]).strip()
    return ""


def evaluate_fs_confirmation(
    on_confirm: Callable[[str], bool | str | tuple[bool, str]] | None,
    action_desc: str,
    op_name: str,
) -> str | None:
    """執行人工確認，僅當回傳值為 True 時放行（回傳 None），否則回傳拒絕訊息。"""
    if on_confirm is None:
        return f"[ERROR] 缺乏使用者確認機制，拒絕執行{op_name}操作"
    try:
        decision = on_confirm(action_desc)
    except Exception:
        log.exception("FS confirm callback 失敗")
        decision = False

    if decision is True:
        return None
    custom_inst = extract_refusal_instruction(decision)
    if custom_inst:
        return (
            f"[使用者拒絕執行此檔案{op_name}操作，並提供後續指示：\n"
            f"「{custom_inst}」\n"
            "請立即並嚴格遵循使用者的上述指示繼續處理任務，切勿再次嘗試執行違背該指示的操作。]"
        )
    return f"[使用者拒絕執行此檔案{op_name}操作]"


# 向後相容別名
_evaluate_fs_confirmation = evaluate_fs_confirmation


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
    if not target.exists():
        return f"{TOOL_NOT_FOUND_PREFIX} {t('fs_tool.dir_not_found', path=rel_display_path)}"
    if target.is_file():
        return f"[ERROR] {target} 是一個檔案而非目錄。請改用 'read_file' 工具來讀取內容。"
    if not target.is_dir():
        return f"[ERROR] 路徑不是一個目錄: {target}"

    max_depth = args.get("depth", 2)
    if not isinstance(max_depth, int) or max_depth < 1:
        max_depth = 2

    def build_tree(dir_path: Path, current_depth: int, prefix: str = "") -> list[str]:
        if current_depth > max_depth:
            return [f"{prefix}└── ... (已達深度限制 {max_depth})"]

        try:
            raw_entries = list(dir_path.iterdir())
        except Exception as e:
            return [f"{prefix}└── [ERROR 讀取失敗: {e}]"]

        entries: list[Path] = []
        for entry in raw_entries:
            if _is_sensitive_part(entry.name):
                continue
            if entry.is_symlink():
                try:
                    resolved_link = entry.resolve(strict=False)
                    _validate_safe_path(str(resolved_link), workspace_dirs)
                except Exception:
                    continue
            entries.append(entry)

        # 目錄在前，檔案在後，並照名稱排序
        entries.sort(key=lambda x: (not x.is_dir(), x.name.lower()))
        tree_lines = []
        count = len(entries)
        for i, entry in enumerate(entries):
            is_last = i == count - 1
            connector = "└── " if is_last else "├── "
            child_prefix = "    " if is_last else "│   "

            if entry.is_dir():
                tree_lines.append(f"{prefix}{connector}[DIR] {entry.name}/")
                tree_lines.extend(build_tree(entry, current_depth + 1, prefix + child_prefix))
            else:
                tree_lines.append(f"{prefix}{connector}{entry.name}")
        return tree_lines

    lines = [f"[DIR] {target.name}/"] + build_tree(target, 1)
    return "\n".join(lines)


def _tool_get_file_info(target: Path, path_str: str, rel_display_path: str) -> str:
    """執行 get_file_info 工具。"""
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
        try:
            with target.open("r", encoding="utf-8") as f:
                line_count = sum(1 for _ in f)
            info.append(f"總行數: {line_count}")
        except UnicodeDecodeError:
            info.append("總行數: (無法讀取，可能為二進位檔案)")
        except Exception as e:
            info.append(f"總行數: (讀取失敗: {e})")

    info.append(f"最後修改時間: {mtime}")
    return "\n".join(info)


def _tool_read_file(target: Path, rel_display_path: str, args: dict) -> str:
    """執行 read_file 工具。"""
    if not target.exists():
        return f"{TOOL_NOT_FOUND_PREFIX} {t('fs_tool.file_not_found', path=rel_display_path)}"
    if target.is_dir():
        return f"[ERROR] {rel_display_path} 是一個目錄。請改用 'list_dir' 工具來查看該目錄內容。"
    if not target.is_file():
        return f"[ERROR] 不是一般檔案: {rel_display_path}"

    try:
        fsize = target.stat().st_size
        if isinstance(fsize, int) and fsize > MAX_READ_FILE_BYTES:
            return (
                f"[ERROR] 檔案過大 ({fsize:,} Bytes，超過 {MAX_READ_FILE_BYTES // (1024 * 1024)} MB 安全上限)。"
                "請改用 `search_files` 進行關鍵字檢索。"
            )
    except OSError:
        pass

    start = args.get("start_line")
    end = args.get("end_line")
    char_offset = args.get("char_offset")
    char_offset = max(0, int(char_offset)) if char_offset is not None else 0

    start_idx = max(0, int(start) - 1) if start else 0
    req_end_idx = int(end) if end else (MAX_READ_LINES if start is None else None)

    sliced: list[str] = []
    total_lines = 0
    try:
        with target.open("r", encoding="utf-8") as f:
            for idx, line in enumerate(f):
                total_lines += 1
                if idx >= start_idx and (req_end_idx is None or idx < req_end_idx):
                    sliced.append(line)
    except UnicodeDecodeError:
        return f"[ERROR] 無法以 UTF-8 解碼檔案（可能為二進位檔案或非 UTF-8 編碼）: {rel_display_path}"

    # 逐行組合並檢查字元數上限
    formatted_lines = []
    chars_count = 0
    char_truncated = False
    is_single_line_cut = False
    cut_end_char = 0
    last_rendered_line = start_idx

    for i, line in enumerate(sliced):
        current_line_no = start_idx + i + 1
        stripped = line.rstrip("\r\n")
        if i == 0 and char_offset > 0:
            stripped = stripped[char_offset:]
            line_prefix = f"{current_line_no:4}| [+{char_offset}] "
        else:
            line_prefix = f"{current_line_no:4}| "

        avail_chars = MAX_READ_CHARS - chars_count - len(line_prefix) - 1

        if avail_chars <= 0:
            char_truncated = True
            break

        if len(stripped) > avail_chars:
            line_str = line_prefix + stripped[:avail_chars]
            formatted_lines.append(line_str)
            chars_count += len(line_str) + 1
            last_rendered_line = current_line_no
            char_truncated = True
            is_single_line_cut = True
            cut_end_char = (char_offset if i == 0 else 0) + avail_chars
            break

        line_str = line_prefix + stripped
        formatted_lines.append(line_str)
        chars_count += len(line_str) + 1
        last_rendered_line = current_line_no

    inner = "\n".join(formatted_lines)

    # 截斷提示
    notice_parts = []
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
        inner += "\n\n" + "\n".join(notice_parts)

    return wrap_external_content(inner)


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


def read_text_file_safe(path: Path) -> tuple[str | None, str | None]:
    """安全讀取純文字檔內容，略過二進位與過大檔案，回傳 (內容, 使用編碼)。"""
    if path.suffix.lower() in _BINARY_EXTENSIONS:
        return None, None
    try:
        if path.stat().st_size > MAX_FILE_SEARCH_SIZE_BYTES:
            return None, None
        raw = path.read_bytes()
    except OSError:
        return None, None
    return _decode_text_bytes(raw)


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


def _is_ignored_by_spec(path_obj: Path, spec, gitignore_root: Path | None, *, is_dir: bool = False) -> bool:
    if spec is None or gitignore_root is None:
        return False
    try:
        rel = path_obj.resolve(strict=False).relative_to(gitignore_root).as_posix()
    except ValueError:
        return False
    if not rel or rel == ".":
        return False
    return bool(spec.match_file(rel + "/" if is_dir else rel))


def _is_path_allowed_for_search(
    path_obj: Path,
    global_user_dir: Path | None,
    user_dir_name_lower: str,
    workspace_dirs: list[str] | None,
) -> bool:
    if any(_is_sensitive_part(part) or part.lower() in _SEARCH_EXCLUDED_DIRS for part in path_obj.parts):
        return False
    in_global = global_user_dir is not None and path_obj.is_relative_to(global_user_dir)
    if in_global and global_user_dir is not None:
        rel_g = path_obj.relative_to(global_user_dir)
        if len(rel_g.parts) == 0 or rel_g.parts[0] not in _ALLOWED_GLOBAL_SUBDIRS:
            return False
    elif any(part.lower() == user_dir_name_lower for part in path_obj.parts):
        return False
    if path_obj.is_symlink():
        try:
            resolved = path_obj.resolve(strict=False)
            _validate_safe_path(str(resolved), workspace_dirs)
        except Exception:
            return False
    return True


def iter_workspace_files(
    roots: list[Path],
    workspace_dirs: list[str] | None,
    *,
    max_files: int = SEARCH_MAX_SCAN_FILES,
    is_explicit_file: bool = False,
    extensions: frozenset[str] | None = None,
) -> tuple[list[ScannedFile], bool]:
    """以 os.walk 原地剪枝走訪指定工作區根目錄，回傳 (ScannedFile 清單, 是否達掃描上限)。"""
    try:
        cwd = Path.cwd().resolve()
    except Exception:
        cwd = None
    try:
        global_user_dir: Path | None = paths.user_dir().resolve()
    except Exception:
        global_user_dir = None
    user_dir_name_lower = USER_DATA_DIR_NAME.lower()

    results: list[ScannedFile] = []
    seen_paths: set[Path] = set()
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
                if resolved not in seen_paths:
                    st = resolved.stat()
                    seen_paths.add(resolved)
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

        spec, gitignore_root = _get_ignore_spec(root)
        if _is_ignored_by_spec(root, spec, gitignore_root, is_dir=True):
            continue

        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            check_cancelled()
            cur_dir = Path(dirpath)
            kept_dirs: list[str] = []
            for dname in dirnames:
                d_path = cur_dir / dname
                if not _is_path_allowed_for_search(d_path, global_user_dir, user_dir_name_lower, workspace_dirs):
                    continue
                if _is_ignored_by_spec(d_path, spec, gitignore_root, is_dir=True):
                    continue
                kept_dirs.append(dname)
            kept_dirs.sort(key=str.lower)
            dirnames[:] = kept_dirs

            filenames.sort(key=str.lower)
            for fname in filenames:
                check_cancelled()
                if extensions is not None and Path(fname).suffix.lower() not in extensions:
                    continue
                f_path = cur_dir / fname
                if not _is_path_allowed_for_search(f_path, global_user_dir, user_dir_name_lower, workspace_dirs):
                    continue
                if _is_ignored_by_spec(f_path, spec, gitignore_root, is_dir=False):
                    continue
                try:
                    resolved = f_path.resolve()
                    if resolved in seen_paths or not resolved.is_file():
                        continue
                    st = resolved.stat()
                except OSError:
                    continue
                seen_paths.add(resolved)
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


def _tool_search_files(
    targets: list[Path],
    args: dict,
    workspace_dirs: list[str] | None,
    *,
    allow_disk_index: bool = True,
    is_explicit_file: bool = False,
    search_index: SearchCandidateIndex | None = None,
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

    scanned_files, _scan_truncated = iter_workspace_files(
        valid_targets,
        workspace_dirs,
        is_explicit_file=is_explicit_file,
    )

    name_filter = _create_filename_filter(file_pattern, fuzzy=fuzzy)
    filtered_files = name_filter.filter(scanned_files) if name_filter is not None else scanned_files
    header = t("fs_tool.search_results_header")

    if not query:
        results: list[str] = []
        for sf in filtered_files:
            results.append(sf.display_path)
            if len(results) >= DEFAULT_SEARCH_MAX_RESULTS:
                results.append(
                    f"... (結果過多，已自動截斷前 {DEFAULT_SEARCH_MAX_RESULTS} 筆)\n"
                    "[系統建議] 若要尋找特定內容，請利用 search_files 設定 `query`，\n"
                    "或利用 `file_pattern` 限縮範圍。"
                )
                break
        if not results:
            return t("fs_tool.search_no_file_match", pattern=file_pattern)
        return f"{header}\n" + "\n".join(results)

    # 全文檢索：僅當檔案數超過門檻、非 Regex 且查詢 >= 3 字元時啟用 FTS5 Trigram 預篩
    candidate_files = filtered_files
    active_index = search_index if search_index is not None else default_search_index
    if (
        allow_disk_index
        and not is_regex
        and len(query.strip()) >= 3
        and len(scanned_files) > SEARCH_FTS_THRESHOLD_FILES
    ):
        fts_candidates = active_index.sync_and_query_candidates(
            scanned_files,
            valid_targets,
            query,
            read_text_file_safe,
        )
        if fts_candidates is not None:
            if file_pattern:
                allowed_set = {sf.path for sf in filtered_files}
                candidate_files = [sf for sf in fts_candidates if sf.path in allowed_set]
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
                results.append(
                    f"... (結果過多，已自動截斷前 {DEFAULT_SEARCH_MAX_RESULTS} 筆)\n"
                    "[系統建議] 若要繼續閱讀特定檔案，"
                    "請使用 `read_file` 並設定 `start_line`/`end_line`；\n"
                    "若要精準搜尋，請在 `search_files` 設定更精確的 `query` 或 `file_pattern`。"
                )
                return wrap_external_content(f"{header}\n" + "\n".join(results))

    if not results:
        return t("fs_tool.search_no_content_match", query=query)
    return wrap_external_content(f"{header}\n" + "\n".join(results))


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


def _tool_write_to_file(ctx: _FsToolContext) -> str:
    """執行 write_to_file 工具。"""
    content = ctx.args.get("content", "")
    overwrite = bool(ctx.args.get("overwrite", False))
    display_path = format_display_path(str(ctx.target)) or ctx.path_str

    if ctx.target.exists() and ctx.target.is_dir():
        return f"[ERROR] {t('fs_tool.write_target_is_dir', path=display_path)}"

    existed = ctx.target.exists()
    in_workspace_scratch = _should_skip_fs_confirm(ctx.target, ctx.auto_allow_scratch)
    if existed and ctx.require_overwrite_flag and not overwrite and not in_workspace_scratch:
        return f"{TOOL_OVERWRITE_REQUIRED_PREFIX} {t('fs_tool.overwrite_required', path=display_path)}"

    if not in_workspace_scratch:
        action_desc = f"覆寫既有檔案：{display_path}" if existed else f"建立新檔：{display_path}"
        refusal = _evaluate_fs_confirmation(ctx.on_confirm, action_desc, "寫入")
        if refusal is not None:
            return refusal

    check_cancelled()
    bpath = _backup_file(ctx.target)
    if not in_workspace_scratch:
        _record_active_turn_file(
            ctx.target,
            existed_before=existed,
            backup_path=bpath if isinstance(bpath, Path) else None,
        )
    ctx.target.parent.mkdir(parents=True, exist_ok=True)
    ctx.target.write_text(content, encoding="utf-8")
    if existed:
        return f"[SUCCESS] 成功覆寫檔案 {ctx.target}"
    return f"[SUCCESS] 成功建立檔案 {ctx.target}"


def _tool_append_to_file(ctx: _FsToolContext) -> str:
    """執行 append_to_file 工具。"""
    content = ctx.args.get("content", "")

    if not ctx.target.exists():
        return "[ERROR] 檔案不存在，無法附加。請使用 write_to_file 建立新檔。"

    in_scratch = _should_skip_fs_confirm(ctx.target, ctx.auto_allow_scratch)
    if not in_scratch:
        refusal = _evaluate_fs_confirmation(ctx.on_confirm, f"附加內容至檔案：{ctx.target.name}", "寫入")
        if refusal is not None:
            return refusal

    check_cancelled()
    bpath = _backup_file(ctx.target)
    if not in_scratch:
        _record_active_turn_file(
            ctx.target,
            existed_before=True,
            backup_path=bpath if isinstance(bpath, Path) else None,
        )
    with ctx.target.open("a", encoding="utf-8") as f:
        f.write(content)
    return f"[SUCCESS] 成功附加內容至檔案 {ctx.target}"


def _tool_replace_file_content(ctx: _FsToolContext) -> str:
    """執行 replace_file_content 工具。"""
    if not ctx.target.exists() or not ctx.target.is_file():
        return f"[ERROR] 檔案不存在: {ctx.target}"

    target_str = ctx.args.get("target", "")
    replacement = ctx.args.get("replacement", "")
    start_line = ctx.args.get("start_line")
    end_line = ctx.args.get("end_line")
    allow_multiple = ctx.args.get("allow_multiple", False)

    if not target_str:
        return "[ERROR] 缺少必填參數 'target'"

    try:
        content = ctx.target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return f"[ERROR] 無法以 UTF-8 解碼檔案（可能為二進位檔案或非 UTF-8 編碼）: {ctx.rel_display_path}"

    plan = _resolve_replace_content(
        content,
        target_str,
        replacement,
        start_line,
        end_line,
        allow_multiple,
    )
    if not plan.matched:
        return plan.diagnostic

    in_scratch = _should_skip_fs_confirm(ctx.target, ctx.auto_allow_scratch)
    if not in_scratch:
        refusal = _evaluate_fs_confirmation(ctx.on_confirm, f"局部修改檔案：{ctx.target.name}", "替換")
        if refusal is not None:
            return refusal

    check_cancelled()
    bpath = _backup_file(ctx.target)
    if not in_scratch:
        _record_active_turn_file(
            ctx.target,
            existed_before=True,
            backup_path=bpath if isinstance(bpath, Path) else None,
        )
    ctx.target.write_text(plan.new_content, encoding="utf-8")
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

    except ValueError as e:
        log.warning(f"FS Tool {name} 執行失敗: {e}")
        return f"[ERROR] 檔案操作失敗: {e}"
    except Exception as e:
        log.exception(f"FS Tool {name} 執行發生未預期錯誤")
        return f"[ERROR] 檔案操作發生未預期錯誤: {e}"
