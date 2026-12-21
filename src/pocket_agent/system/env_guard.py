"""專案 .env 危險環境變數防毒化與子行程環境變數清理守衛（Security Guard）。"""

import logging
import os
import re
from pathlib import Path

from dotenv import dotenv_values

from pocket_agent.system.constants import (
    BLOCKED_DOTENV_EXACT_KEYS,
    BLOCKED_DOTENV_PREFIXES,
    DEFAULT_SUBPROCESS_ENV_MODE,
    MINIMAL_SAFE_ENV_KEYS,
    SENSITIVE_ENV_EXACT_KEYS,
    SENSITIVE_ENV_PREFIXES,
    SENSITIVE_ENV_SUFFIXES,
    SUBPROCESS_ENV_MODES,
    URL_CREDENTIAL_ENV_SUFFIXES,
)

log = logging.getLogger("pocket-agent")

_URL_CREDENTIALS_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s@]+:[^/\s@]*@")


def is_blocked_dotenv_key(key: str) -> bool:
    """檢查環境變數名稱是否屬於 .env 禁止覆寫的危險系統鍵。"""
    cleaned = str(key or "").strip().upper()
    if not cleaned:
        return True
    if cleaned in BLOCKED_DOTENV_EXACT_KEYS:
        return True
    return cleaned.startswith(BLOCKED_DOTENV_PREFIXES)


def load_safe_dotenv(dotenv_path: Path | str, *, override: bool = False) -> list[str]:
    """安全載入 .env 檔案，過濾可能劫持直譯器、Shell 或 TLS 的危險鍵並回傳被略過的鍵名。"""
    path = Path(dotenv_path)
    if not path.is_file():
        return []

    raw_values = dotenv_values(path)
    skipped: list[str] = []

    for raw_key, value in raw_values.items():
        if not raw_key:
            continue
        if is_blocked_dotenv_key(raw_key):
            skipped.append(raw_key)
            log.warning("略過 .env 中受安全政策封鎖之環境變數：%s", raw_key)
            continue
        if value is None:
            continue
        if override or raw_key not in os.environ:
            os.environ[raw_key] = value

    return skipped


def _has_embedded_url_credentials(key_upper: str, value: str) -> bool:
    """檢查 PROXY／URL／URI／DSN 等變數值是否內嵌帳密憑證。"""
    if not value or not key_upper.endswith(URL_CREDENTIAL_ENV_SUFFIXES):
        return False
    return _URL_CREDENTIALS_RE.search(value.strip()) is not None


def _parse_allowlist_upper(raw: object) -> set[str]:
    """將環境變數白名單設定解析為去空白的大寫集合。"""
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(item) for item in raw]
    else:
        return set()
    return {item.strip().upper() for item in items if item.strip()}


def scrub_subprocess_env(
    base_env: dict[str, str] | None = None,
    *,
    extra_allowlist: list[str] | tuple[str, ...] | None = None,
    mode: str | None = None,
) -> dict[str, str]:
    """複製並清理子行程環境變數（支援 scrub 增強黑名單與 allowlist 最小白名單模式）。"""
    env = dict(base_env if base_env is not None else os.environ)
    allow_upper = _parse_allowlist_upper(extra_allowlist)

    cfg_mode = mode
    try:
        from pocket_agent.system.config import config

        allow_upper.update(_parse_allowlist_upper(config.get("system.subprocess_env_allowlist", [])))
        if cfg_mode is None:
            cfg_mode = config.get("system.subprocess_env_mode", DEFAULT_SUBPROCESS_ENV_MODE)
    except Exception:
        if cfg_mode is None:
            cfg_mode = DEFAULT_SUBPROCESS_ENV_MODE

    resolved_mode = str(cfg_mode or "").strip().lower()
    if resolved_mode not in SUBPROCESS_ENV_MODES:
        # 無效模式採 fail-closed 退回最小白名單模式
        resolved_mode = "allowlist"

    if resolved_mode == "allowlist":
        filtered: dict[str, str] = {}
        for key, value in env.items():
            key_upper = key.upper()
            if key_upper in allow_upper:
                filtered[key] = value
                continue
            if key_upper in MINIMAL_SAFE_ENV_KEYS and not _has_embedded_url_credentials(key_upper, str(value)):
                filtered[key] = value
        return filtered

    for key in list(env.keys()):
        key_upper = key.upper()
        if key_upper in allow_upper:
            continue
        if (
            key_upper in SENSITIVE_ENV_EXACT_KEYS
            or key_upper.startswith(SENSITIVE_ENV_PREFIXES)
            or key_upper.endswith(SENSITIVE_ENV_SUFFIXES)
            or _has_embedded_url_credentials(key_upper, str(env.get(key, "")))
        ):
            env.pop(key, None)
    return env
