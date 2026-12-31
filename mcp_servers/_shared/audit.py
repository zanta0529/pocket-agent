"""集中化 MCP 稽核日誌寫入模組（含防日誌注入清洗與機密遮罩）。"""

import os
import re
import threading
import time
from pathlib import Path

from mcp_servers._shared.bootstrap import ensure_project_paths, load_constants
from mcp_servers._shared.redaction import DEFAULT_REDACTION_POLICY, RedactionPolicy

_AUDIT_TARGET_SANITIZE_RE = re.compile(r"[\s='\"\\]+")
_MAX_AUDIT_FIELD_CHARS = 300
_MAX_AUDIT_DETAIL_CHARS = 1000
_MCP_CONSTANTS = load_constants()
_AUDIT_ROTATE_LOCK = threading.Lock()


def _resolve_audit_log_dir() -> Path:
    """解析集中化 MCP 稽核日誌目錄（支援 POCKET_AGENT_LOG_DIR 覆寫）。"""
    env_dir = (os.getenv("POCKET_AGENT_LOG_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    try:
        from pocket_agent.system.paths import log_dir

        return log_dir()
    except ImportError:
        ensure_project_paths()
        try:
            from pocket_agent.system.paths import log_dir

            return log_dir()
        except ImportError:
            return Path.home() / ".pocket-agent" / "logs"


def get_audit_log_path() -> Path:
    """解析集中化稽核日誌 (mcp_audit_YYYY-MM-DD.log) 路徑，保留 POCKET_AGENT_LOG_FILE 顯式覆寫。"""
    env_log = (os.getenv("POCKET_AGENT_LOG_FILE") or "").strip()
    if env_log:
        return Path(env_log).expanduser().resolve()
    base_dir = _resolve_audit_log_dir()
    return base_dir / f"mcp_audit_{time.strftime('%Y-%m-%d')}.log"


def _rotate_audit_log_if_needed(
    log_path: Path,
    *,
    max_bytes: int,
    backup_count: int,
) -> bool:
    """寫入前檢查單日稽核日誌大小並執行 .1 ~ .N 輪轉；Windows 鎖檔時安全降級不拋錯。"""
    if max_bytes <= 0 or backup_count <= 0:
        return False
    with _AUDIT_ROTATE_LOCK:
        try:
            if not log_path.is_file():
                return False
            if log_path.stat().st_size < max_bytes:
                return False
            for idx in range(backup_count - 1, 0, -1):
                src = Path(f"{log_path}.{idx}")
                dst = Path(f"{log_path}.{idx + 1}")
                if src.exists():
                    src.replace(dst)
            log_path.replace(Path(f"{log_path}.1"))
            return True
        except OSError:
            return False


class AuditLogger:
    """將 MCP 工具操作以統一不可翻譯格式寫入 mcp_audit_YYYY-MM-DD.log（自動遮罩機密、防注入並支援輪轉）。"""

    def __init__(
        self,
        mcp_tag: str,
        *,
        redaction_policy: RedactionPolicy = DEFAULT_REDACTION_POLICY,
        max_bytes: int | None = None,
        backup_count: int | None = None,
    ) -> None:
        self.mcp_tag = mcp_tag
        self.redaction_policy = redaction_policy
        self.max_bytes = _MCP_CONSTANTS.log_file_max_bytes if max_bytes is None else max_bytes
        self.backup_count = _MCP_CONSTANTS.log_backup_count if backup_count is None else backup_count

    def log(
        self,
        tool_name: str,
        command: str,
        *,
        target: str = "",
        status: str = "OK",
        detail: str = "",
        extra_secret: str = "",
    ) -> None:
        """寫入單筆稽核紀錄；失敗時靜默忽略以免中斷工具執行。"""
        try:
            log_path = get_audit_log_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_audit_log_if_needed(
                log_path,
                max_bytes=self.max_bytes,
                backup_count=self.backup_count,
            )
            now_t = time.time()
            lt = time.localtime(now_t)
            ms = int((now_t - int(now_t)) * 1000)
            ts = f"{time.strftime('%Y-%m-%d %H:%M:%S', lt)},{ms:03d}"

            policy = self.redaction_policy
            raw_cmd = " ".join(policy.redact(command, extra_secret=extra_secret).splitlines()).strip()
            safe_cmd = policy.clip_text(raw_cmd, _MAX_AUDIT_FIELD_CHARS)

            raw_target = " ".join(policy.redact(target, extra_secret=extra_secret).splitlines()).strip()
            safe_target = policy.clip_text(
                _AUDIT_TARGET_SANITIZE_RE.sub("_", raw_target),
                _MAX_AUDIT_FIELD_CHARS,
            )

            raw_detail = " ".join(policy.redact(detail, extra_secret=extra_secret).splitlines()).strip()
            safe_detail = policy.clip_text(raw_detail, _MAX_AUDIT_DETAIL_CHARS)

            parts = [f"{ts} [AUDIT] [MCP:{self.mcp_tag}] tool={tool_name} status={status}"]
            if safe_target:
                parts.append(f"target={safe_target}")
            if safe_cmd:
                parts.append(f"command={safe_cmd!r}")
            if safe_detail:
                parts.append(f"detail={safe_detail!r}")

            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(" ".join(parts) + "\n")
        except Exception:
            pass
