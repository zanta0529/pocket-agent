"""檔案系統安全邊界、工作區監禁、外部內容隔離標籤與確認評估模組。"""

from __future__ import annotations

import html
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pocket_agent.system import paths
from pocket_agent.system.constants import USER_DATA_DIR_NAME
from pocket_agent.system.i18n import t
from pocket_agent.tools.fs_backup import is_current_workspace_scratch_target as _is_current_workspace_scratch_target

log = logging.getLogger("pocket-agent")

_ALLOWED_GLOBAL_SUBDIRS = frozenset({"workspaces", "scratch", "backups", "skills"})
_READONLY_GLOBAL_SUBDIRS = frozenset({"backups"})
_EXTERNAL_TAG_RE = re.compile(r"<\s*/?\s*external_content(?:\s+[^>]*)?\s*>", re.IGNORECASE)
# 代理自身自動載入之控制檔（不列舉各語言生態建置檔，由 run_command 閘門把關執行）
_AGENT_CONTROL_FILENAMES = frozenset(
    {
        "agents.md",
        "claude.md",
        "hooks.json",
        "mcp_config.yaml",
        "mcp_config.yml",
    }
)
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def is_unc_or_device_path(raw_path: str) -> bool:
    """檢查路徑字串是否為 UNC 或 Windows 裝置路徑（避免觸發 SMB/NTLM 連線）。"""
    cleaned = str(raw_path or "").strip()
    return cleaned.startswith(("\\\\", "//"))


def _split_raw_path_parts(raw_path: str) -> list[str]:
    stripped = _WINDOWS_DRIVE_PREFIX_RE.sub("", str(raw_path or "").strip())
    return [part for part in re.split(r"[\\/]+", stripped) if part]


def has_windows_ads(raw_path: str, *, is_windows: bool | None = None) -> bool:
    """檢查 Windows 路徑是否包含 NTFS Alternate Data Stream 冒號。"""
    active = (os.name == "nt") if is_windows is None else is_windows
    if not active:
        return False
    without_drive = _WINDOWS_DRIVE_PREFIX_RE.sub("", str(raw_path or "").strip())
    return ":" in without_drive


def has_windows_reserved_device_name(raw_path: str, *, is_windows: bool | None = None) -> bool:
    """檢查 Windows 路徑區段是否命中保留裝置名稱（CON、NUL、COM1..9 等）。"""
    active = (os.name == "nt") if is_windows is None else is_windows
    if not active:
        return False
    for part in _split_raw_path_parts(raw_path):
        base = part.split(":", 1)[0].rstrip(" .").split(".", 1)[0].lower()
        if base in _WINDOWS_RESERVED_DEVICE_NAMES:
            return True
    return False


def has_windows_trailing_dot_or_space(raw_path: str, *, is_windows: bool | None = None) -> bool:
    """檢查 Windows 路徑區段是否以句點或空白結尾（排除 '.' 與 '..'）。"""
    active = (os.name == "nt") if is_windows is None else is_windows
    if not active:
        return False
    stripped = _WINDOWS_DRIVE_PREFIX_RE.sub("", str(raw_path or ""))
    for part in re.split(r"[\\/]+", stripped):
        if not part or part in (".", ".."):
            continue
        if part.endswith((".", " ")):
            return True
    return False


def check_windows_unsafe_path(raw_orig: str, raw: str | None = None) -> None:
    """檢查並阻擋 NTFS ADS、Windows 保留裝置名稱及尾隨句點／空白。"""
    cleaned = raw if raw is not None else str(raw_orig or "").strip()
    if has_windows_ads(cleaned):
        raise ValueError(t("fs_tool.windows_unsafe_path_blocked", reason="NTFS ADS", path=cleaned))
    if has_windows_reserved_device_name(cleaned):
        raise ValueError(t("fs_tool.windows_unsafe_path_blocked", reason="reserved device name", path=cleaned))
    if has_windows_trailing_dot_or_space(raw_orig):
        raise ValueError(t("fs_tool.windows_unsafe_path_blocked", reason="trailing dot or space", path=cleaned))


def get_protected_global_write_part(target: Path, global_user_dir: Path | None) -> str | None:
    """若寫入目標落在 ~/.pocket-agent 受保護根目錄或唯讀子目錄，回傳被阻擋的區段名稱。"""
    if global_user_dir is None or not target.is_relative_to(global_user_dir):
        return None
    rel = target.relative_to(global_user_dir)
    top_sub = rel.parts[0].lower() if rel.parts else ""
    if not top_sub or top_sub not in _ALLOWED_GLOBAL_SUBDIRS:
        return USER_DATA_DIR_NAME
    if top_sub in _READONLY_GLOBAL_SUBDIRS:
        return rel.parts[0]
    return None


def is_sensitive_part(part: str) -> bool:
    """不分大小寫檢查路徑區段是否為敏感版本控制或環境變數檔案（.git、.git:* 或 .env*）。"""
    cleaned = part.rstrip(" .").lower()
    return cleaned == ".git" or cleaned.startswith(".git:") or cleaned.startswith(".env")


# 向後相容別名
_is_sensitive_part = is_sensitive_part


def escape_external_content_tags(text: str) -> str:
    """跳脫文字中內嵌的偽造 <external_content> 標籤。"""
    return _EXTERNAL_TAG_RE.sub("[escaped_tag]", text)


def wrap_external_content(text: str, source: str | None = None) -> str:
    """將外部不可信內容包裹於 <external_content> 標籤中，並跳脫內嵌的偽造標籤與 source 屬性。"""
    safe_text = escape_external_content_tags(text)
    if source:
        safe_source = html.escape(str(source), quote=True)
        open_tag = f'<external_content source="{safe_source}">'
    else:
        open_tag = "<external_content>"
    return f"{open_tag}\n{safe_text}\n</external_content>"


def is_path_visible_in_global(
    path_obj: Path,
    global_user_dir: Path | None,
    user_dir_name_lower: str,
) -> bool:
    """判定路徑在全域使用者目錄（~/.pocket-agent）與工作區內是否允許被列舉或搜尋。"""
    in_global = global_user_dir is not None and path_obj.is_relative_to(global_user_dir)
    if in_global and global_user_dir is not None:
        rel_g = path_obj.relative_to(global_user_dir)
        return len(rel_g.parts) > 0 and rel_g.parts[0].lower() in _ALLOWED_GLOBAL_SUBDIRS
    return not any(part.lower() == user_dir_name_lower for part in path_obj.parts)


def validate_safe_path(
    requested_path: str,
    workspace_dirs: list[str] | None = None,
    *,
    is_write: bool = False,
) -> Path:
    """解析路徑並驗證是否在安全的工作區內，同時阻擋敏感檔案與 Windows 危險路徑。"""
    raw_orig = str(requested_path or "")
    raw = raw_orig.strip()
    if is_unc_or_device_path(raw):
        raise ValueError(t("fs_tool.unc_path_blocked", path=raw))
    check_windows_unsafe_path(raw_orig, raw)

    try:
        # 使用 strict=False 允許解析尚不存在的檔案路徑
        target = Path(raw).expanduser().resolve(strict=False)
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
        if is_write:
            blocked_part = get_protected_global_write_part(target, global_user_dir)
            if blocked_part is not None:
                raise ValueError(t("fs_tool.sensitive_path_blocked", part=blocked_part))
        else:
            rel = target.relative_to(global_user_dir)
            top_sub = rel.parts[0].lower() if rel.parts else ""
            if not top_sub or top_sub not in _ALLOWED_GLOBAL_SUBDIRS:
                raise ValueError(t("fs_tool.sensitive_path_blocked", part=USER_DATA_DIR_NAME))

    user_dir_name_lower = USER_DATA_DIR_NAME.lower()
    parts_lower = [p.lower() for p in target.parts]
    for idx, part in enumerate(target.parts):
        lower_part = parts_lower[idx]
        if is_sensitive_part(part):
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


def classify_fs_write_risk(target: Path, *, cwd: Path | None = None) -> tuple[str, str]:
    """將檔案寫入目標分類為 ('normal', '') 或 ('elevated', reason_key)。"""
    try:
        active_cwd = (cwd or Path.cwd()).resolve(strict=False)
        resolved = target.expanduser().resolve(strict=False)
    except OSError, ValueError:
        return "elevated", "confirmation.fs_risk_outside_cwd"

    if not resolved.is_relative_to(active_cwd):
        return "elevated", "confirmation.fs_risk_outside_cwd"

    rel_parts = tuple(p.lower() for p in resolved.relative_to(active_cwd).parts)
    if len(rel_parts) >= 2 and any(part.startswith(".") for part in rel_parts[:-1]):
        return "elevated", "confirmation.fs_risk_sensitive_file"

    clean_name = resolved.name.split(":", 1)[0].rstrip(" .").lower()
    if clean_name in _AGENT_CONTROL_FILENAMES:
        return "elevated", "confirmation.fs_risk_sensitive_file"

    return "normal", ""


def load_gitignore_file(gitignore_path: Path) -> Any | None:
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


def get_ignore_spec(target_dir: Path, *, boundary_root: Path | None = None) -> tuple[Any | None, Path | None]:
    """嘗試於安全邊界內讀取目標目錄或上層之 .gitignore，回傳 (PathSpec, gitignore_root_dir)。"""
    curr = target_dir.resolve(strict=False)
    resolved_boundary = boundary_root.resolve(strict=False) if boundary_root is not None else None
    while True:
        gitignore_path = curr / ".gitignore"
        if gitignore_path.is_file():
            spec = load_gitignore_file(gitignore_path)
            if spec is not None:
                return spec, gitignore_path.parent
            return None, None
        if resolved_boundary is not None and curr == resolved_boundary:
            break
        if resolved_boundary is None and (curr / ".git").exists():
            break
        if curr.parent == curr:
            break
        curr = curr.parent
    return None, None


# 向後相容別名
_get_ignore_spec = get_ignore_spec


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
