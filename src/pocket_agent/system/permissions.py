import json
import logging
import re
import shlex
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import List

from pocket_agent.system.constants import (
    ALWAYS_CONFIRM_MCP_TOOLS,
    DEFAULT_EDIT_POLICY,
    PERMISSIONS_FILENAME,
    VALID_EDIT_POLICIES,
    VALID_PERMISSION_LISTS,
)
from pocket_agent.system.paths import user_dir

log = logging.getLogger("pocket-agent")

ALLOWLIST_PATH = user_dir() / "allowlist.json"
ALLOWLIST_KEY = "allowed_commands"
PERMISSIONS_PATH = user_dir() / PERMISSIONS_FILENAME
_DANGEROUS_SHELL_CHARS: tuple[str, ...] = ("&", "|", ">", "<", ";", "$", "`", "\n", "\r", "%", "^")


class CommandVerdict(StrEnum):
    """指令安全分類結果。"""

    BLOCKED = "blocked"
    CAUTION = "caution"
    ALLOW = "allow"
    ASK = "ask"


@dataclass(frozen=True)
class CommandSafetyResult:
    """指令安全分類結果與原因說明。"""

    verdict: CommandVerdict
    reason: str = ""
    reason_key: str = ""


_HARD_BLOCK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\brm\s+(?:-{1,2}[a-z-]+\s+)*-[a-z]*r[a-z]*[fFv]*\s+(?:/[a-z0-9_]*|~|\$HOME|\*|\s*$)",
            re.IGNORECASE,
        ),
        "recursive delete of root or home directory",
    ),
    (
        re.compile(r"\brm\b[^\n|;&]*--no-preserve-root\b", re.IGNORECASE),
        "rm --no-preserve-root",
    ),
    (
        re.compile(r"\bdel\s+(?:/[sqf]\s*)+\s*(?:[a-z]:\\|\*)", re.IGNORECASE),
        "recursive/quiet delete on drive root or wildcard",
    ),
    (
        re.compile(r"\b(?:rd|rmdir)\s+(?:/[sq]\s*)+\s*[a-z]:\\?(?:\s|$)", re.IGNORECASE),
        "recursive directory removal on drive root",
    ),
    (
        re.compile(
            r"\bRemove-Item\b[^\n]*(?:-Recurse|-r\b)[^\n]*(?:-Force|-fo\b)[^\n]*(?:[a-z]:\\|/|~|\$HOME)(?:\s|$|\*)",
            re.IGNORECASE,
        ),
        "PowerShell recursive force removal on root or home",
    ),
    (
        re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE),
        "disk format command",
    ),
    (
        re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE),
        "filesystem format (mkfs)",
    ),
    (
        re.compile(r"\bdd\b[^\n]*\bof=\s*/dev/(?:sd|nvme|hd|disk|vd)[a-z0-9]*", re.IGNORECASE),
        "dd write to raw block device",
    ),
    (
        re.compile(r">\s*/dev/(?:sd|nvme|hd|disk|vd)[a-z0-9]*", re.IGNORECASE),
        "redirect output onto raw block device",
    ),
    (
        re.compile(r"\bshred\s+[^\n]*-[a-z]*[uzn][a-z]*\s+(?:/|[a-z]:\\|\*)", re.IGNORECASE),
        "shred on root or drive",
    ),
    (
        re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "fork bomb",
    ),
    (
        re.compile(
            r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|python3?|perl)\b",
            re.IGNORECASE,
        ),
        "pipe remote script directly into shell",
    ),
)

_CAUTION_GIT_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"\bgit\s+push\b[^\n|;&]*(?:\s--force\b|\s-f\b|\s--force-with-lease\b)", re.IGNORECASE),
        "git force-push may overwrite remote history",
        "confirmation.git_caution_force_push",
    ),
    (
        re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE),
        "git reset --hard discards uncommitted local changes",
        "confirmation.git_caution_reset_hard",
    ),
    (
        re.compile(r"\bgit\s+clean\b[^\n|;&]*\s-[a-z]*f", re.IGNORECASE),
        "git clean -f permanently deletes untracked files",
        "confirmation.git_caution_clean_f",
    ),
    (
        re.compile(r"\bgit\s+branch\b[^\n|;&]*\s-D\b"),
        "git branch -D force-deletes a branch regardless of merge status",
        "confirmation.git_caution_branch_delete",
    ),
    (
        re.compile(r"\bgit\s+checkout\s+--\s", re.IGNORECASE),
        "git checkout -- discards working-tree modifications",
        "confirmation.git_caution_checkout_discard",
    ),
)


_CAUTION_WINDOWS_LOLBIN_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"\bcertutil(?:\.exe)?\b[^\n]*(?:-urlcache|-decode|-encode|-split)", re.IGNORECASE),
        "certutil download or encoding operation may trigger EDR",
        "confirmation.lolbin_caution_certutil",
    ),
    (
        re.compile(r"\bbitsadmin(?:\.exe)?\b", re.IGNORECASE),
        "bitsadmin transfer utility may trigger EDR",
        "confirmation.lolbin_caution_bitsadmin",
    ),
    (
        re.compile(r"\b(?:mshta|rundll32|regsvr32)(?:\.exe)?\b", re.IGNORECASE),
        "Windows proxy execution binary (mshta/rundll32/regsvr32) may trigger EDR",
        "confirmation.lolbin_caution_exec_proxy",
    ),
    (
        re.compile(r"\bschtasks(?:\.exe)?\b|\bsc(?:\.exe)?\s+(?:create|config|delete)\b", re.IGNORECASE),
        "scheduled task or service modification may trigger EDR",
        "confirmation.lolbin_caution_persistence",
    ),
    (
        re.compile(r"\breg(?:\.exe)?\s+(?:add|delete|save|export)\b", re.IGNORECASE),
        "Windows registry modification or export may trigger EDR",
        "confirmation.lolbin_caution_registry",
    ),
    (
        re.compile(r"\b(?:icacls|takeown)(?:\.exe)?\b", re.IGNORECASE),
        "Windows ACL or ownership modification may trigger EDR",
        "confirmation.lolbin_caution_acl",
    ),
    (
        re.compile(r"\b(?:wmic|vssadmin)(?:\.exe)?\b", re.IGNORECASE),
        "high-risk Windows admin utility (wmic/vssadmin) may trigger EDR",
        "confirmation.lolbin_caution_admin_tool",
    ),
    (
        re.compile(
            r"\bnltest(?:\.exe)?\b|\bnet(?:\.exe)?\s+(?:user|localgroup|group)\b"
            r"|\bwhoami(?:\.exe)?\s+/(?:priv|all)\b",
            re.IGNORECASE,
        ),
        "Windows account or domain reconnaissance command may trigger EDR",
        "confirmation.lolbin_caution_recon",
    ),
)


def _normalize_floor_variants(command: str) -> tuple[str, ...]:
    """回傳多種正規化字串（原空白折疊、去引號、去 cmd.exe '^' 跳脫），防範拆字繞過。"""
    collapsed = " ".join(command.split())
    quote_stripped = " ".join(command.replace('"', "").replace("'", "").split())
    caret_stripped = " ".join(command.replace('"', "").replace("'", "").replace("^", "").split())
    return collapsed, quote_stripped, caret_stripped


def _match_hard_block(command: str) -> str | None:
    for variant in _normalize_floor_variants(command):
        for pattern, reason in _HARD_BLOCK_PATTERNS:
            if pattern.search(variant):
                return reason
    return None


def _match_caution_git(command: str) -> tuple[str, str] | None:
    for variant in _normalize_floor_variants(command):
        for pattern, reason, reason_key in _CAUTION_GIT_PATTERNS:
            if pattern.search(variant):
                return reason, reason_key
    return None


def _match_caution_command(command: str) -> tuple[str, str] | None:
    """比對高風險 Git 或企業 Windows LOLBin 警示指令（皆歸類為 CAUTION）。"""
    git_match = _match_caution_git(command)
    if git_match is not None:
        return git_match
    for variant in _normalize_floor_variants(command):
        for pattern, reason, reason_key in _CAUTION_WINDOWS_LOLBIN_PATTERNS:
            if pattern.search(variant):
                return reason, reason_key
    return None


# 內建唯讀 Git 子命令清單（實際嚴格比對見 _is_builtin_allowed）
BUILTIN_ALLOWLIST = [
    "git rev-parse",
    "git status",
    "git diff",
    "git log",
    "git show",
]


def _load_allowlist() -> List[str]:
    """讀取使用者的 allowlist.json"""
    if not ALLOWLIST_PATH.exists():
        return []
    try:
        data = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get(ALLOWLIST_KEY), list):
            return data[ALLOWLIST_KEY]
    except Exception as e:
        log.warning("讀取 allowlist.json 失敗: %s", e)
    return []


def _split_command(command: str) -> List[str]:
    """分詞指令。Windows 使用非 POSIX 模式，避免反斜線（路徑分隔）被當成跳脫字元吃掉。"""
    posix = sys.platform != "win32"
    parts = shlex.split(command, posix=posix)
    if not posix:
        # 非 POSIX 模式會保留引號，這裡移除成對的外層引號以便比對
        parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p for p in parts]
    return parts


def _normalize_command(command: str) -> str:
    """取得自訂白名單之嚴格原始命令鍵（保留引號、大小寫與參數邊界；語法異常時拒絕）。"""
    raw = command.strip()
    if not raw:
        return ""
    try:
        parts = _split_command(raw)
    except Exception:
        return ""
    if not parts:
        return ""
    in_quote: str | None = None
    for ch in raw:
        if in_quote is None:
            if ch in ('"', "'"):
                in_quote = ch
        elif ch == in_quote:
            in_quote = None
    if in_quote is not None:
        return ""
    return raw


# 這些旗標會寫出檔案、讀取任意檔案，或啟動外部程式（pager、外部 diff、textconv），不符合「唯讀」
_FORBIDDEN_GIT_FLAGS = ("--no-index", "--ext-diff", "--textconv", "--open-files-in-pager")


def _is_builtin_allowed(command: str) -> bool:
    try:
        parts = _split_command(command)
    except Exception:
        return False
    if not parts:
        return False

    cmd_lower = parts[0].lower()

    if cmd_lower == "git":
        if len(parts) < 2:
            return True
        subcmd = parts[1].lower()
        if subcmd in ("rev-parse", "status", "diff", "log", "show"):
            for p in parts[2:]:
                # 精確比對輸出旗標；-O<orderfile> 與 -O 亦拒絕
                if p == "-o" or p.startswith("--output") or p.startswith("-O") or ">" in p:
                    return False
                if p.startswith(_FORBIDDEN_GIT_FLAGS):
                    return False
            return True

    return False


class PermissionDecision(StrEnum):
    """統一權限規則引擎評估結果（優先序：Deny > Ask > Allow > Default）。"""

    DENY = "deny"
    ASK = "ask"
    ALLOW = "allow"
    DEFAULT = "default"


@dataclass(frozen=True)
class PermissionRule:
    """正規化後的權限規則項目。"""

    kind: str  # "mcp" | "shell"
    target: str
    raw: str


_PREFIX_SUBCMD_TOOLS: frozenset[str] = frozenset(
    {
        "git",
        "npm",
        "pnpm",
        "yarn",
        "pip",
        "uv",
        "cargo",
        "go",
        "docker",
        "kubectl",
        "ruff",
        "poetry",
        "gh",
    }
)
_GIT_NO_PREFIX_SUBCMDS: frozenset[str] = frozenset({"push", "reset", "clean", "rebase", "checkout", "branch", "config"})
_PYTHON_BINARIES: frozenset[str] = frozenset({"python", "python3", "python.exe", "python3.exe", "py", "py.exe"})
_DIRECT_PREFIX_TOOLS: frozenset[str] = frozenset({"pytest", "mypy", "flake8"})


def format_mcp_rule(server: str | None, raw_tool: str) -> str:
    """將 MCP 伺服器與工具名稱格式化為結構化規則字串（如 mcp(notion/notion-create-pages)）。"""
    tool = str(raw_tool or "").strip().lower()
    srv = str(server or "").strip().lower()
    if srv:
        return f"mcp({srv}/{tool})"
    return f"mcp({tool})"


def parse_permission_rule(raw: str) -> PermissionRule | None:
    """解析並正規化權限規則字串；語法無效或不安全時一律回傳 None（fail-closed）。"""
    text = str(raw or "").strip()
    if not text or not text.endswith(")"):
        return None
    lower = text.lower()
    if lower.startswith("mcp("):
        inner = text[4:-1].strip().lower()
        if not inner or any(ch.isspace() for ch in inner):
            return None
        if "/" in inner:
            parts = inner.split("/")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                return None
        return PermissionRule(kind="mcp", target=inner, raw=f"mcp({inner})")

    if lower.startswith("shell("):
        inner = text[6:-1].strip()
        if not inner or inner == "*" or any(ch in inner for ch in _DANGEROUS_SHELL_CHARS):
            return None
        if inner.endswith(" *"):
            prefix = inner[:-2].strip()
            if not prefix or prefix == "*":
                return None
            try:
                parts = _split_command(prefix)
            except Exception:
                return None
            if not parts or not _normalize_command(prefix):
                return None
            norm_target = f"{prefix} *"
            return PermissionRule(kind="shell", target=norm_target, raw=f"shell({norm_target})")
        norm_exact = _normalize_command(inner)
        if not norm_exact:
            return None
        return PermissionRule(kind="shell", target=norm_exact, raw=f"shell({norm_exact})")

    return None


def suggest_shell_prefix_rule(command: str) -> str | None:
    """將安全的開發指令泛化為 shell(<prefix> *) 規則，不安全或含重導向字元則回傳精確規則或 None。"""
    if _match_hard_block(command) or _match_caution_command(command):
        return None
    if any(ch in command for ch in _DANGEROUS_SHELL_CHARS):
        return None
    norm_exact = _normalize_command(command)
    if not norm_exact:
        return None
    try:
        parts = _split_command(norm_exact)
    except Exception:
        return None
    if not parts:
        return None

    bin_name = Path(parts[0]).name.lower()
    if bin_name in _PYTHON_BINARIES and len(parts) >= 3 and parts[1] == "-m":
        mod_name = parts[2].strip()
        if mod_name and not mod_name.startswith("-"):
            return f"shell({parts[0]} -m {mod_name} *)"

    if bin_name in _PREFIX_SUBCMD_TOOLS and len(parts) >= 2 and not parts[1].startswith("-"):
        subcmd = parts[1].lower()
        if bin_name == "git" and subcmd in _GIT_NO_PREFIX_SUBCMDS:
            return f"shell({norm_exact})"
        return f"shell({parts[0]} {parts[1]} *)"

    if bin_name in _DIRECT_PREFIX_TOOLS and len(parts) >= 2:
        return f"shell({parts[0]} *)"

    return f"shell({norm_exact})"


def is_hard_floor_mcp_rule(rule_str: str) -> bool:
    """判斷規則是否直接指向強制人工確認硬底線工具（ALWAYS_CONFIRM_MCP_TOOLS）。"""
    parsed = parse_permission_rule(rule_str)
    if parsed is None or parsed.kind != "mcp":
        return False
    target = parsed.target
    tool_part = target.split("/", 1)[1] if "/" in target else target
    lower_floor = {item.lower() for item in ALWAYS_CONFIRM_MCP_TOOLS}
    if tool_part in lower_floor:
        return True
    if "/" in target:
        srv, tl = target.split("/", 1)
        if f"mcp__{srv}__{tl}" in lower_floor:
            return True
    return False


def _empty_permission_rules() -> dict[str, list[str]]:
    return {name: [] for name in VALID_PERMISSION_LISTS}


def load_permission_rules() -> dict[str, list[str]]:
    """讀取 permissions.json 的三層規則清單（deny / ask / allow），損毀或無效條目自動略過。"""
    result = _empty_permission_rules()
    if not PERMISSIONS_PATH.exists():
        return result
    try:
        data = json.loads(PERMISSIONS_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("讀取 permissions.json 失敗: %s", e)
        return result
    if not isinstance(data, dict):
        return result
    for list_name in VALID_PERMISSION_LISTS:
        raw_items = data.get(list_name)
        if not isinstance(raw_items, list):
            continue
        seen: set[str] = set()
        for item in raw_items:
            parsed = parse_permission_rule(str(item))
            if parsed is not None and parsed.raw not in seen:
                seen.add(parsed.raw)
                result[list_name].append(parsed.raw)
    return result


def save_permission_rules(rules: dict[str, list[str]]) -> None:
    """將三層權限規則清單正規化後寫入 permissions.json。"""
    normalized = _empty_permission_rules()
    for list_name in VALID_PERMISSION_LISTS:
        seen: set[str] = set()
        for item in rules.get(list_name, []):
            parsed = parse_permission_rule(str(item))
            if parsed is not None and parsed.raw not in seen:
                seen.add(parsed.raw)
                normalized[list_name].append(parsed.raw)
    try:
        PERMISSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        PERMISSIONS_PATH.write_text(json.dumps(normalized, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("儲存 permissions.json 失敗: %s", e)


def add_permission_rule(list_name: str, rule_str: str) -> str:
    """將單一合法規則加入指定清單（deny / ask / allow），回傳正規化字串；無效則回傳空字串。"""
    key = str(list_name or "").strip().lower()
    if key not in VALID_PERMISSION_LISTS:
        return ""
    parsed = parse_permission_rule(rule_str)
    if parsed is None:
        return ""
    rules = load_permission_rules()
    if parsed.raw not in rules[key]:
        rules[key].append(parsed.raw)
        save_permission_rules(rules)
    return parsed.raw


def remove_permission_rule(rule_str: str, *, list_name: str | None = None) -> bool:
    """從指定清單（或全部清單）移除符合規則之條目，有變動時寫回並回傳 True。"""
    parsed = parse_permission_rule(rule_str)
    target_raw = parsed.raw if parsed is not None else str(rule_str or "").strip()
    if not target_raw:
        return False
    rules = load_permission_rules()
    target_lists = (
        (list_name.lower(),) if list_name and list_name.lower() in VALID_PERMISSION_LISTS else VALID_PERMISSION_LISTS
    )
    changed = False
    for name in target_lists:
        before = len(rules[name])
        rules[name] = [item for item in rules[name] if item != target_raw]
        if len(rules[name]) != before:
            changed = True
    if changed:
        save_permission_rules(rules)
    return changed


def matches_mcp_rule(rule_str: str, server: str | None, raw_tool: str) -> bool:
    """檢查 MCP 工具呼叫是否符合指定 mcp(...) 規則。"""
    parsed = parse_permission_rule(rule_str)
    if parsed is None or parsed.kind != "mcp":
        return False
    target = parsed.target
    srv = str(server or "").strip().lower()
    tool = str(raw_tool or "").strip().lower()
    if not tool:
        return False
    if target == "*":
        return True
    if "/" in target:
        rule_srv, rule_tool = target.split("/", 1)
        if not srv or rule_srv != srv:
            return False
        return rule_tool == "*" or rule_tool == tool
    return target == tool


def matches_shell_rule(rule_str: str, command: str, *, allow_unsafe_chars: bool = False) -> bool:
    """檢查 Shell 指令是否符合指定 shell(...) 規則（支援嚴格 token 邊界前綴與精確比對）。"""
    parsed = parse_permission_rule(rule_str)
    if parsed is None or parsed.kind != "shell":
        return False
    if not allow_unsafe_chars and any(ch in command for ch in _DANGEROUS_SHELL_CHARS):
        return False

    target = parsed.target
    if target.endswith(" *"):
        prefix = target[:-2].strip()
        try:
            prefix_parts = _split_command(prefix)
            cmd_parts = _split_command(command.strip())
        except Exception:
            return False
        if not prefix_parts or len(cmd_parts) < len(prefix_parts):
            return False
        return cmd_parts[: len(prefix_parts)] == prefix_parts

    cmd_norm = _normalize_command(command)
    if cmd_norm:
        return cmd_norm == target
    return allow_unsafe_chars and command.strip() == target


def evaluate_mcp_permission(
    server: str | None,
    raw_tool: str,
    *,
    rules: dict[str, list[str]] | None = None,
) -> PermissionDecision:
    """依 Deny > 硬底線 > Ask > Allow > Default 順序評估 MCP 工具權限。"""
    active_rules = rules if rules is not None else load_permission_rules()
    if any(matches_mcp_rule(r, server, raw_tool) for r in active_rules.get("deny", [])):
        return PermissionDecision.DENY

    srv = str(server or "").strip()
    tool = str(raw_tool or "").strip()
    if tool in ALWAYS_CONFIRM_MCP_TOOLS or (srv and f"mcp__{srv}__{tool}" in ALWAYS_CONFIRM_MCP_TOOLS):
        return PermissionDecision.ASK

    if any(matches_mcp_rule(r, server, raw_tool) for r in active_rules.get("ask", [])):
        return PermissionDecision.ASK
    if any(matches_mcp_rule(r, server, raw_tool) for r in active_rules.get("allow", [])):
        return PermissionDecision.ALLOW
    return PermissionDecision.DEFAULT


def evaluate_shell_permission(
    command: str,
    *,
    rules: dict[str, list[str]] | None = None,
) -> PermissionDecision:
    """依硬底線 > Deny > Caution Git > Ask > Allow / 舊白名單 > Default 順序評估 Shell 指令。"""
    if _match_hard_block(command):
        return PermissionDecision.DENY
    active_rules = rules if rules is not None else load_permission_rules()
    if any(matches_shell_rule(r, command, allow_unsafe_chars=True) for r in active_rules.get("deny", [])):
        return PermissionDecision.DENY
    if _match_caution_command(command):
        return PermissionDecision.ASK
    if any(matches_shell_rule(r, command, allow_unsafe_chars=True) for r in active_rules.get("ask", [])):
        return PermissionDecision.ASK
    if not any(ch in command for ch in _DANGEROUS_SHELL_CHARS):
        if any(matches_shell_rule(r, command) for r in active_rules.get("allow", [])):
            return PermissionDecision.ALLOW
    if is_command_allowed(command):
        return PermissionDecision.ALLOW
    return PermissionDecision.DEFAULT


def classify_command_safety(command: str) -> CommandSafetyResult:
    """依序執行硬性底線、permissions.json、高風險 Git 警示、白名單與一般確認分類。"""
    block_reason = _match_hard_block(command)
    if block_reason:
        return CommandSafetyResult(CommandVerdict.BLOCKED, block_reason)

    rules = load_permission_rules()
    if any(matches_shell_rule(r, command, allow_unsafe_chars=True) for r in rules.get("deny", [])):
        return CommandSafetyResult(CommandVerdict.BLOCKED, "blocked by permissions.json deny rule")

    caution_match = _match_caution_command(command)
    if caution_match:
        reason, reason_key = caution_match
        return CommandSafetyResult(CommandVerdict.CAUTION, reason, reason_key)

    if any(matches_shell_rule(r, command, allow_unsafe_chars=True) for r in rules.get("ask", [])):
        return CommandSafetyResult(CommandVerdict.ASK)

    if not any(ch in command for ch in _DANGEROUS_SHELL_CHARS):
        if any(matches_shell_rule(r, command) for r in rules.get("allow", [])):
            return CommandSafetyResult(CommandVerdict.ALLOW)

    if is_command_allowed(command):
        return CommandSafetyResult(CommandVerdict.ALLOW)

    return CommandSafetyResult(CommandVerdict.ASK)


def is_command_allowed(command: str) -> bool:
    """檢查指令是否符合白名單（包含嚴格內建與自訂完整比對）"""
    if _match_hard_block(command) or _match_caution_command(command):
        return False

    if any(char in command for char in _DANGEROUS_SHELL_CHARS):
        return False

    if _is_builtin_allowed(command):
        return True

    # 檢查使用者自訂
    user_list = _load_allowlist()

    cmd_normalized = _normalize_command(command)
    if not cmd_normalized:
        return False

    for allowed_cmd in user_list:
        # 嚴格原始命令比對（保留大小寫、引號與內部空白邊界）
        allowed_norm = _normalize_command(str(allowed_cmd))
        if allowed_norm and cmd_normalized == allowed_norm:
            return True

    return False


def add_command_to_allowlist(command: str) -> str:
    """將指令加入自訂白名單（完整指令比對，非前綴），回傳被加入的字串"""
    cmd_normalized = _normalize_command(command)

    if not cmd_normalized:
        return ""

    entry = command.strip()

    current_list = _load_allowlist()
    # 避免重複加入

    def normalize(cmd):
        return _normalize_command(str(cmd))

    if not any(normalize(item) == cmd_normalized for item in current_list):
        current_list.append(entry)
        try:
            ALLOWLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
            output = {ALLOWLIST_KEY: current_list}
            ALLOWLIST_PATH.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            log.warning("儲存 allowlist.json 失敗: %s", e)

    return entry


def normalize_edit_policy(raw: object) -> str:
    """正規化檔案編輯確認策略為 'auto'、'ask' 或 'strict'；無效值退回預設值。"""
    cleaned = str(raw or "").strip().lower()
    if cleaned in VALID_EDIT_POLICIES:
        return cleaned
    return DEFAULT_EDIT_POLICY


def next_edit_policy(current: object) -> str:
    """依序循環切換檔案編輯確認策略：auto -> ask -> strict -> auto。"""
    normalized = normalize_edit_policy(current)
    idx = VALID_EDIT_POLICIES.index(normalized)
    return VALID_EDIT_POLICIES[(idx + 1) % len(VALID_EDIT_POLICIES)]


def parse_trusted_mcp_servers(raw: object) -> frozenset[str]:
    """解析受信任本機 MCP 伺服器設定（支援 list/tuple/set 或逗號分隔字串），一律轉為小寫集合。"""
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(item or "") for item in raw]
    else:
        return frozenset()
    return frozenset(part.strip().lower() for part in items if isinstance(part, str) and part.strip())
