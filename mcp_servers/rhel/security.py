"""RHEL MCP 安全驗證、遠端路徑守衛與多行 fail-closed 輸出遮罩策略（Strategy Pattern）。"""

import os
import posixpath
import re
import shlex

from mcp_servers._shared import CONSTANTS, RedactionPolicy, t
from mcp_servers._shared import validate_host as shared_validate_host

MAX_OUTPUT_CHARS = CONSTANTS.max_output_chars

_IDENT_RE = re.compile(r"^[a-zA-Z0-9_.@-]+$")
_SINCE_RE = re.compile(r"^[a-zA-Z0-9_.:+\- ]+$")
_SEARCH_RE = re.compile(r"^[a-zA-Z0-9_.:@/+\- ]+$")
_SAFE_PATH_RE = re.compile(r"^/[a-zA-Z0-9_./+\-]+$")

VALID_SORT_KEYS = frozenset({"cpu", "mem", "memory"})
VALID_PRIORITIES = frozenset(
    {
        "emerg",
        "alert",
        "crit",
        "err",
        "warning",
        "notice",
        "info",
        "debug",
        "0",
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
        "7",
    }
)

_ALLOWED_CONFIG_PREFIXES = (
    "/etc/",
    "/opt/",
    "/run/systemd/",
    "/srv/",
    "/usr/lib/systemd/",
    "/usr/local/",
    "/usr/share/",
    "/var/log/",
)

_ALLOWED_CERT_PREFIXES = (
    "/etc/pki/tls/certs/",
    "/etc/pki/ca-trust/source/anchors/",
    "/etc/nginx/ssl/",
    "/etc/httpd/conf/ssl.crt/",
)

_DENIED_PATH_KEYWORDS = (
    "shadow",
    "gshadow",
    "sudoers",
    "private",
    "secret",
    "key",
    "token",
    "password",
    "passwd-",
    "opasswd",
    ".ssh",
    ".env",
    "kubeconfig",
    "admin.conf",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "secure",
    "audit",
    "wtmp",
    "btmp",
    "lastlog",
    ".netrc",
    "history",
    ".my.cnf",
    ".pgpass",
    ".aws",
    ".gnupg",
    "authorized_keys",
    "credentials",
)
_BLOCKED_EXTRA_ROOTS = frozenset({"root", "proc", "sys", "dev", "boot"})

_REDACT_KV_RE = re.compile(
    r"(?i)(\b(?:password|passwd|secret|token|api_key|apikey|client_secret|passphrase"
    r"|private_key|privatekey|preshared_key|presharedkey)\b"
    r"\s*[:=]\s*)([^\s#;\"']+|\"[^\"]*\"|'[^']*')"
)
_REDACT_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)")
_REDACT_SECRET_LINE_RE = re.compile(
    r"(?im)\b(?:[\w-]*(?:password|passwd|secret|token|passphrase|api[_-]?key)[\w-]*"
    r"|psk|authorization|database_url|aws_access_key_id|private_key|preshared_key)\b[^\r\n\x00]*"
)
_REDACT_URL_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@")
_SAFE_SSHD_DIRECTIVE_RE = re.compile(
    r"^(?:PasswordAuthentication|PermitEmptyPasswords)\s+(?:yes|no)$"
    r"|^PermitRootLogin\s+(?:yes|no|prohibit-password|without-password|forced-commands-only)$",
    re.IGNORECASE,
)


def validate_host(value: str) -> str:
    return shared_validate_host(value, "RHEL_HOST", bracket_ipv6=True)


def validate_identifier(value: str, field_name: str) -> str:
    clean = value.strip()
    if not clean or clean.startswith("-") or not _IDENT_RE.match(clean):
        raise ValueError(f"非法的 {field_name} 參數格式（僅允許英數字、點、底線、連字號與 @，且不得以連字號開頭）")
    return clean


def validate_search_pattern(value: str, field_name: str, max_len: int = 50) -> str:
    clean = value.strip()
    if not clean or clean.startswith("-") or not _SEARCH_RE.match(clean) or len(clean) > max_len:
        raise ValueError(
            f"非法的 {field_name} 參數格式（僅允許英數字、斜線、冒號、點、空白等安全符號，且限 {max_len} 字元以內）"
        )
    return clean


def validate_port(value: str) -> str:
    clean = value.strip()
    if not clean.isdigit() or not (1 <= int(clean) <= 65535):
        raise ValueError("非法的連接埠數值（必須為 1~65535 之間的整數）")
    return clean


def validate_pid(value: str | int) -> str:
    clean = str(value).strip()
    if not clean.isdigit() or int(clean) <= 0:
        raise ValueError("非法的行程 PID 數值（必須為正整數）")
    return clean


def validate_since(value: str) -> str:
    clean = value.strip()
    if not _SINCE_RE.match(clean) or len(clean) > 40:
        raise ValueError("非法的 since 時間格式（僅允許安全字元集且限 40 字元以內）")
    return clean


def denied_path_glob_pattern() -> str:
    """回傳供遠端 shell case 比對之敏感路徑萬用字元模式。"""
    return "|".join(f"*{keyword}*" for keyword in _DENIED_PATH_KEYWORDS)


def denied_path_keywords_csv() -> str:
    """回傳逗號分隔之敏感保護關鍵字清單（供遠端 awk 檢查）。"""
    return ",".join(_DENIED_PATH_KEYWORDS)


def contains_denied_path_keyword(value: str) -> bool:
    """判斷路徑或設定值是否包含敏感保護關鍵字（大小寫不敏感）。"""
    low = value.lower()
    return any(kw in low for kw in _DENIED_PATH_KEYWORDS)


def _allowed_glob_pattern(prefixes: tuple[str, ...], *, include_roots: bool = True) -> str:
    allowed = [f"{prefix.rstrip('/')}/*" for prefix in prefixes]
    if include_roots:
        allowed.extend(prefix.rstrip("/") for prefix in prefixes)
    return "|".join(allowed)


def get_extra_allowed_config_prefixes() -> tuple[str, ...]:
    """解析 Opt-in 環境變數 RHEL_EXTRA_ALLOWED_PATHS（預設空、強制 /home/ 三層深度）。"""
    raw_env = (os.getenv("RHEL_EXTRA_ALLOWED_PATHS") or "").strip()
    if not raw_env:
        return ()
    result: list[str] = []
    for item in [part.strip() for part in raw_env.split(",") if part.strip()][: CONSTANTS.rhel_max_extra_allowed_paths]:
        try:
            norm = validate_path_syntax(item)
        except ValueError:
            continue
        if norm == "/" or contains_denied_path_keyword(norm):
            continue
        segs = [seg for seg in norm.split("/") if seg]
        if len(segs) < 2 or segs[0] in _BLOCKED_EXTRA_ROOTS:
            continue
        if segs[0] == "home" and len(segs) < 3:
            continue
        prefix = norm.rstrip("/") + "/"
        if prefix not in result:
            result.append(prefix)
    return tuple(result)


def get_metadata_allowed_prefixes() -> tuple[str, ...]:
    """回傳元資料探測工具允許之目錄前綴（預設白名單加上 Opt-in 額外授權前綴）。"""
    return tuple(dict.fromkeys((*_ALLOWED_CONFIG_PREFIXES, *get_extra_allowed_config_prefixes())))


def allowed_config_glob_pattern(*, include_roots: bool = True) -> str:
    """回傳供遠端 shell case 比對之設定檔目錄白名單萬用字元模式。"""
    return _allowed_glob_pattern(_ALLOWED_CONFIG_PREFIXES, include_roots=include_roots)


def allowed_metadata_glob_pattern(*, include_roots: bool = True) -> str:
    """回傳供遠端 shell case 比對之元資料探測目錄白名單萬用字元模式。"""
    return _allowed_glob_pattern(get_metadata_allowed_prefixes(), include_roots=include_roots)


def validate_path_syntax(file_path: str) -> str:
    """驗證絕對路徑基本語法（不含 '..' 與非法字元）並正規化，不檢查白名單或關鍵字。"""
    raw = file_path.strip()
    if not raw.startswith("/"):
        raise ValueError("設定檔路徑必須為絕對路徑（以 / 開頭）。")
    if ".." in raw.split("/"):
        raise ValueError("拒絕存取：路徑不得包含 '..' 跳躍符號。")
    if not _SAFE_PATH_RE.match(raw):
        raise ValueError("拒絕存取：路徑包含不允許的特殊字元。")
    return posixpath.normpath(raw)


def _validate_path_against_prefixes(
    file_path: str,
    prefixes: tuple[str, ...],
    error_prefix: str,
) -> str:
    norm = validate_path_syntax(file_path)
    if not any(norm.startswith(prefix) or norm == prefix.rstrip("/") for prefix in prefixes):
        allowed_str = "、".join(prefixes)
        raise ValueError(f"{error_prefix}（{allowed_str}）。")

    lower_path = norm.lower()
    for kw in _DENIED_PATH_KEYWORDS:
        if kw in lower_path:
            raise ValueError("拒絕存取：路徑包含敏感保護關鍵字，禁止讀取。")
    return norm


def validate_config_path(file_path: str) -> str:
    return _validate_path_against_prefixes(
        file_path,
        _ALLOWED_CONFIG_PREFIXES,
        "拒絕存取：指定路徑不在允許的唯讀探查目錄白名單內",
    )


def validate_metadata_path(file_path: str) -> str:
    return _validate_path_against_prefixes(
        file_path,
        get_metadata_allowed_prefixes(),
        "拒絕存取：指定路徑不在允許的唯讀元資料探查目錄白名單內",
    )


def validate_cert_dir(dir_path: str) -> str:
    return _validate_path_against_prefixes(
        dir_path,
        _ALLOWED_CERT_PREFIXES,
        "拒絕存取：指定目錄不在允許的公開憑證目錄白名單內",
    )


def _build_remote_path_guard(
    path: str,
    prefixes: tuple[str, ...],
    *,
    directory: bool | None = False,
) -> str:
    """以同一套規則在遠端檢查實際解析後路徑。"""
    denied = denied_path_glob_pattern()
    allowed_pat = _allowed_glob_pattern(prefixes, include_roots=(directory is True or directory is None))
    if directory is True:
        type_check = '[ -d "$real" ]'
    elif directory is False:
        type_check = '[ -f "$real" ]'
    else:
        type_check = '( [ -f "$real" ] || [ -d "$real" ] )'
    return (
        f"real=$(realpath -e -- {shlex.quote(path)} 2>/dev/null) || "
        "{ echo '[ERROR] 路徑不存在或無法解析'; exit 1; }; "
        "lower=$(printf '%s' \"$real\" | LC_ALL=C tr '[:upper:]' '[:lower:]') || exit 1; "
        f'case "$lower" in {denied}) '
        "echo '[ERROR] 拒絕存取：解析後路徑包含敏感關鍵字'; exit 1 ;; esac; "
        f'case "$real" in {allowed_pat}) ;; '
        "*) echo '[ERROR] 拒絕存取：解析後路徑不在目錄白名單內'; exit 1 ;; esac; "
        f"{type_check} || "
        "{ echo '[ERROR] 不支援的檔案類型'; exit 1; }; "
    )


def remote_path_guard(path: str, *, directory: bool | None = False) -> str:
    """以同一套規則在遠端檢查實際解析後路徑。"""
    return _build_remote_path_guard(path, _ALLOWED_CONFIG_PREFIXES, directory=directory)


def remote_metadata_path_guard(path: str, *, directory: bool | None = False) -> str:
    """在遠端檢查元資料探測目標路徑（含 Opt-in 額外授權前綴）。"""
    return _build_remote_path_guard(path, get_metadata_allowed_prefixes(), directory=directory)


def remote_cert_dir_guard(path: str) -> str:
    """在遠端檢查憑證目錄真實路徑仍位於公開憑證目錄白名單且不含敏感關鍵字。"""
    return _build_remote_path_guard(path, _ALLOWED_CERT_PREFIXES, directory=True)


def diagnostic_command(command: str) -> str:
    """使用 RHEL Bash 保存管線錯誤；限量顯示仍排空上游，避免 head 的 SIGPIPE。"""
    script = (
        "export LC_ALL=C; set -E -o pipefail; "
        'trap \'rc=$?; printf "[ERROR] 查詢區段失敗 (exit %s)\\n" "$rc" >&2\' ERR; ' + command
    )
    return "bash -c " + shlex.quote(script)


class RhelRedactionPolicy(RedactionPolicy):
    """RHEL 專屬嚴格輸出檢查（二進位／多行未知敏感邊界整份 fail-closed 拒收）與安全截斷。"""

    @staticmethod
    def check_fail_closed(text: str) -> str | None:
        if any(ord(char) < 32 and char not in "\n\r\t" for char in text) or "\ufffd" in text:
            return "[ERROR] 輸出包含二進位或無法安全解碼的內容，已捨棄。"
        if re.search(
            r"(?im)\b(?:[\w-]*(?:password|passwd|secret|token|passphrase|api[_-]?key)[\w-]*"
            r"|psk|authorization|private_key|preshared_key)\b[\"']?\s*[:=][ \t]*"
            r"(?:[|>][^\r\n]*|\"[^\"\r\n]*|'[^'\r\n]*|[ \t]*)(?:\r?\n|\Z)",
            text,
        ):
            return "[ERROR] 偵測到無法安全判定範圍的敏感欄位，已捨棄內容。"
        if re.search(
            r"(?im)^[^\r\n]*(?:password|passwd|secret|token|passphrase|api[_-]?key|psk)"
            r"[^\r\n]*[:=][^\r\n]*\r?\n[ \t]+\S",
            text,
        ):
            return "[ERROR] 敏感欄位後含縮排延續內容，已捨棄內容。"
        if re.search(r"(?im)^\s*(?:machine|default|login|password)\s*$", text):
            return "[ERROR] 偵測到跨行憑證格式，已捨棄內容。"
        return None

    def redact(self, text: str, *, extra_secret: str = "") -> str:
        if not text:
            return text
        out = text.replace(extra_secret, "[REDACTED]") if extra_secret else text
        out = _REDACT_PEM_RE.sub("[REDACTED PRIVATE KEY]", out)
        out = _REDACT_KV_RE.sub(r"\1[REDACTED]", out)
        out = "".join(
            seg if _SAFE_SSHD_DIRECTIVE_RE.match(seg.strip()) else _REDACT_SECRET_LINE_RE.sub("[REDACTED]", seg)
            for seg in out.splitlines(keepends=True)
        )
        return _REDACT_URL_RE.sub(r"\1[REDACTED]@", out)

    def redact_and_truncate_with_meta(self, text: str) -> tuple[str, bool]:
        if not text:
            return "(沒有輸出)", False
        blocked = self.check_fail_closed(text)
        if blocked is not None:
            return blocked, False
        redacted = self.redact(text)
        if len(redacted) <= MAX_OUTPUT_CHARS:
            return redacted, False
        cut = self.safe_cut_index(redacted, MAX_OUTPUT_CHARS)
        if cut >= len(redacted):
            return redacted, False
        notice = t("rhel_mcp.output_truncated", max_chars=MAX_OUTPUT_CHARS)
        return redacted[:cut] + notice, True


RHEL_REDACTION_POLICY = RhelRedactionPolicy()


def redact_and_truncate_with_meta(text: str) -> tuple[str, bool]:
    """執行 RHEL 嚴格遮罩與截斷，並回傳 (處理後文字, 是否已截斷)。"""
    return RHEL_REDACTION_POLICY.redact_and_truncate_with_meta(text)


def redact_and_truncate(text: str) -> str:
    """RHEL 專屬嚴格輸出檢查（二進位／多行未知敏感邊界整份 fail-closed 拒收）與截斷。"""
    return RHEL_REDACTION_POLICY.redact_and_truncate_with_meta(text)[0]
