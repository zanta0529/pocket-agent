"""Windows RDP MCP 安全驗證、熱鍵集合防護、路徑守衛與輸出遮罩策略（Strategy Pattern）。"""

import ntpath
import re

from mcp_servers._shared import CONSTANTS, DEFAULT_REDACTION_POLICY, AuditLogger, t
from mcp_servers._shared import validate_host as shared_validate_host
from mcp_servers._shared import validate_port as shared_validate_port

MAX_OUTPUT_CHARS = CONSTANTS.max_output_chars
AUDIT = AuditLogger("win-rdp-ops")

_USER_RE = re.compile(r"^[a-zA-Z0-9_.@\\\-]+$")
_SERVICE_RE = re.compile(r"^[a-zA-Z0-9_.\-]+$")

VALID_EVENT_LOGS = {
    "system": "System",
    "application": "Application",
    "security": "Security",
    "setup": "Setup",
}

VALID_EVENT_LEVELS = {
    "critical": "1",
    "error": "2",
    "warning": "3",
    "info": "4",
    "information": "4",
    "1": "1",
    "2": "2",
    "3": "3",
    "4": "4",
}

_ALLOWED_WIN_CONFIG_DIR_PREFIXES = (
    "c:\\windows\\system32\\drivers\\etc\\",
    "c:\\inetpub\\wwwroot\\",
    "c:\\programdata\\",
)

_ALLOWED_WIN_CONFIG_EXACT_FILES = frozenset(
    {
        "c:\\windows\\win.ini",
        "c:\\windows\\system.ini",
    }
)

_ALLOWED_WIN_CONFIG_PREFIXES = (
    *_ALLOWED_WIN_CONFIG_DIR_PREFIXES,
    *sorted(_ALLOWED_WIN_CONFIG_EXACT_FILES),
)

_DENIED_WIN_PATH_KEYWORDS = (
    "sam",
    "security",
    "system32\\config",
    "ntds.dit",
    "private",
    "secret",
    "key",
    "token",
    "password",
    "passwd",
    ".ssh",
    ".env",
    ".pfx",
    ".p12",
    ".pem",
    "id_rsa",
    "id_ed25519",
    "unattend.xml",
    "web.config",
)

BLOCKED_HOTKEYS = frozenset(
    {
        "ctrl+alt+del",
        "ctrl+alt+delete",
        "alt+tab",
        "win+l",
    }
)

_MODIFIER_CANONICAL_VK: dict[int, int] = {
    0xA2: 0x11,  # LCONTROL -> CTRL
    0xA3: 0x11,  # RCONTROL -> CTRL
    0xA4: 0x12,  # LMENU -> ALT
    0xA5: 0x12,  # RMENU -> ALT
    0xA0: 0x10,  # LSHIFT -> SHIFT
    0xA1: 0x10,  # RSHIFT -> SHIFT
    0x5C: 0x5B,  # RWIN -> LWIN
}

BLOCKED_HOTKEY_VK_SETS: tuple[frozenset[int], ...] = (
    frozenset({0x11, 0x12, 0x2E}),  # Ctrl+Alt+Del
    frozenset({0x12, 0x09}),  # Alt+Tab（含 Alt+Shift+Tab）
    frozenset({0x5B, ord("L")}),  # Win+L
    frozenset({0x12, 0x1B}),  # Alt+Esc
    frozenset({0x5B, 0x09}),  # Win+Tab
)


def validate_host(value: str) -> str:
    """驗證 WIN_HOST 為合法 IPv4、IPv6 或主機名稱。"""
    return shared_validate_host(value, field_name="WIN_HOST")


def validate_port(value: str) -> str:
    """驗證 WIN_RDP_PORT 為 1~65535 整數並正規化。"""
    return shared_validate_port(value, env_name="WIN_RDP_PORT")


def validate_user(value: str) -> str:
    """驗證 Windows 登入帳號格式（支援 User、Domain\\User 與 User@Domain）。"""
    clean = value.strip()
    if not clean or clean.startswith("-") or not _USER_RE.match(clean):
        raise ValueError(t("win_rdp_mcp.invalid_user", value=repr(value)))
    return clean


def validate_service_name(value: str) -> str:
    """驗證 Windows Service 名稱格式，防範命令注入。"""
    clean = value.strip()
    if not clean or clean.startswith("-") or not _SERVICE_RE.match(clean):
        raise ValueError(t("win_rdp_mcp.invalid_service_name", value=repr(value)))
    return clean


def validate_mouse_bounds(x: int, y: int, width: int, height: int) -> None:
    """驗證相對座標必須落於 RDP 視窗客戶區內部。"""
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError(
            t(
                "win_rdp_mcp.mouse_out_of_bounds",
                x=x,
                y=y,
                max_x=width - 1,
                max_y=height - 1,
            )
        )


def validate_hotkey_vks(vks: list[int], raw_combo: str) -> None:
    """以正規化虛擬鍵碼集合子集比對封鎖系統保護熱鍵（防範別名、順序與修飾鍵繞過）。"""
    canonical_set = frozenset(_MODIFIER_CANONICAL_VK.get(vk, vk) for vk in vks)
    for blocked_set in BLOCKED_HOTKEY_VK_SETS:
        if blocked_set <= canonical_set:
            raise ValueError(t("win_rdp_mcp.blocked_hotkey", combo=repr(raw_combo)))


def validate_win_config_path(file_path: str) -> str:
    """驗證 Windows 設定檔路徑符合白名單，並阻擋穿越、ADS、8.3 短檔名與敏感關鍵字。"""
    if "\x00" in file_path:
        raise ValueError(t("win_rdp_mcp.config_path_invalid_chars"))
    raw = file_path.strip().replace("/", "\\")
    if not re.match(r"^[a-zA-Z]:\\", raw):
        raise ValueError(t("win_rdp_mcp.config_path_not_absolute"))
    if ":" in raw[2:]:
        raise ValueError(t("win_rdp_mcp.config_path_ads_blocked"))
    if ".." in raw.split("\\"):
        raise ValueError(t("win_rdp_mcp.config_path_traversal"))

    forbidden_chars = (
        "'",
        '"',
        "`",
        ";",
        "$",
        "&",
        "|",
        "\r",
        "\n",
        "\x00",
        "%",
        "^",
        "<",
        ">",
        "{",
        "}",
        "\u2018",
        "\u2019",
        "\u201a",
        "\u201b",
        "\u201c",
        "\u201d",
        "\u201e",
        "\u201f",
        "\u00ab",
        "\u00bb",
    )
    if any(ch in raw for ch in forbidden_chars):
        raise ValueError(t("win_rdp_mcp.config_path_invalid_chars"))

    norm = ntpath.normpath(raw)
    if any("~" in seg for seg in norm.split("\\")):
        raise ValueError(t("win_rdp_mcp.config_path_short_name_blocked"))

    lower_path = norm.lower()
    is_allowed = lower_path in _ALLOWED_WIN_CONFIG_EXACT_FILES or any(
        lower_path.startswith(prefix) for prefix in _ALLOWED_WIN_CONFIG_DIR_PREFIXES
    )
    if not is_allowed:
        allowed_str = "、".join(_ALLOWED_WIN_CONFIG_PREFIXES)
        raise ValueError(t("win_rdp_mcp.config_path_not_allowed", path=norm, allowed=allowed_str))

    for kw in _DENIED_WIN_PATH_KEYWORDS:
        if kw in lower_path:
            raise ValueError(t("win_rdp_mcp.config_path_sensitive_keyword", keyword=repr(kw)))
    return norm


def redact_and_truncate(text: str, *, extra_secret: str = "") -> str:
    """執行機密遮罩並以 safe_cut_index 安全裁切，避免切斷 [REDACTED] 標記。"""
    if not text:
        return t("win_rdp_mcp.no_output")
    redacted = DEFAULT_REDACTION_POLICY.redact(text, extra_secret=extra_secret)
    total_len = len(redacted)
    if total_len > MAX_OUTPUT_CHARS:
        cut = DEFAULT_REDACTION_POLICY.safe_cut_index(redacted, MAX_OUTPUT_CHARS)
        if cut < total_len:
            return redacted[:cut] + t("win_rdp_mcp.output_truncated", max_chars=MAX_OUTPUT_CHARS, total=total_len)
    return redacted
