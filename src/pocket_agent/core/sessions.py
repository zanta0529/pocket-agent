"""對話 session 持久化：~/.pocket-agent/sessions/*.json，一個檔案一個對話。"""

import hashlib
import hmac
import json
import logging
import secrets
import tempfile
import time
from abc import ABC, abstractmethod
from pathlib import Path

from pocket_agent.core.instructions import extract_goal_display_text
from pocket_agent.system import paths
from pocket_agent.system.constants import (
    DEFAULT_SESSION_TMP_STALE_SECONDS,
    SESSION_HMAC_KEYRING_NAME,
    SESSION_SIG_VERSION_CURRENT,
    SESSION_SIG_VERSION_LEGACY,
)

log = logging.getLogger("pocket-agent")

SESSIONS_DIR: Path | None = None
SESSION_SALT_PATH: Path | None = None
PBKDF2_ITERATIONS = 600_000
LEGACY_PBKDF2_ITERATIONS = 100_000

_CACHED_V2_HMAC_KEY: bytes | None = None
_CACHED_HMAC_KEY: bytes | None = None
_CACHED_LEGACY_HMAC_KEY: bytes | None = None


def _reset_hmac_key_cache() -> None:
    """清除會話 HMAC 金鑰記憶體快取（供測試隔離使用）。"""
    global _CACHED_V2_HMAC_KEY, _CACHED_HMAC_KEY, _CACHED_LEGACY_HMAC_KEY
    _CACHED_V2_HMAC_KEY = None
    _CACHED_HMAC_KEY = None
    _CACHED_LEGACY_HMAC_KEY = None


def _sessions_dir() -> Path:
    return SESSIONS_DIR if SESSIONS_DIR is not None else paths.user_dir() / "sessions"


def _session_salt_path() -> Path:
    return SESSION_SALT_PATH if SESSION_SALT_PATH is not None else paths.user_dir() / "session_salt"


def _get_hmac_key(iterations: int = PBKDF2_ITERATIONS) -> bytes:
    global _CACHED_HMAC_KEY, _CACHED_LEGACY_HMAC_KEY
    if iterations == PBKDF2_ITERATIONS and _CACHED_HMAC_KEY is not None:
        return _CACHED_HMAC_KEY
    if iterations == LEGACY_PBKDF2_ITERATIONS and _CACHED_LEGACY_HMAC_KEY is not None:
        return _CACHED_LEGACY_HMAC_KEY

    import getpass
    import platform

    salt_file = _session_salt_path()
    salt = None
    if salt_file.exists():
        try:
            salt = salt_file.read_bytes()
        except Exception:
            salt = None

    if not salt:
        salt_file.parent.mkdir(parents=True, exist_ok=True)
        new_salt = secrets.token_bytes(32)
        try:
            with salt_file.open("xb") as f:
                f.write(new_salt)
            salt = new_salt
        except FileExistsError:
            # 另一個行程搶先建立，讀取已初始化的 salt
            for _ in range(10):
                try:
                    salt = salt_file.read_bytes()
                    if len(salt) == 32:
                        break
                except Exception:
                    pass
                time.sleep(0.01)
            if not salt:
                salt = salt_file.read_bytes()
        except Exception:
            if salt_file.exists():
                salt = salt_file.read_bytes()
            else:
                salt_file.write_bytes(new_salt)
                salt = new_salt

    try:
        login = getpass.getuser()
    except Exception:
        login = "unknown_user"
    material = f"{platform.node()}-{login}-pocket-agent-session".encode("utf-8")

    # 使用 PBKDF2 進行 Key Stretching (預設 600,000 次)
    key = hashlib.pbkdf2_hmac("sha256", material, salt, iterations)
    if iterations == PBKDF2_ITERATIONS:
        _CACHED_HMAC_KEY = key
    elif iterations == LEGACY_PBKDF2_ITERATIONS:
        _CACHED_LEGACY_HMAC_KEY = key
    return key


class _SessionKeyStrategy(ABC):
    """會話 HMAC-SHA256 獨立金鑰取得策略介面（Strategy）。"""

    @abstractmethod
    def get_key(self, *, create_if_missing: bool) -> bytes | None:
        """取得 32-byte 隨機金鑰；無法取得時回傳 None，絕不阻塞免密功能。"""


class _KeyringSessionKeyStrategy(_SessionKeyStrategy):
    """優先使用作業系統原生 Keyring 保存獨立會話簽章金鑰。"""

    SERVICE_NAME = "pocket-agent"

    @staticmethod
    def _is_fail_backend() -> bool:
        try:
            import keyring

            backend = keyring.get_keyring()
            fail_cls = getattr(getattr(keyring, "backends", None), "fail", None)
            fail_keyring = getattr(fail_cls, "Keyring", None)
            return bool(fail_keyring is not None and isinstance(backend, fail_keyring))
        except Exception:
            return True

    def get_key(self, *, create_if_missing: bool) -> bytes | None:
        if self._is_fail_backend():
            return None
        try:
            import keyring

            raw = keyring.get_password(self.SERVICE_NAME, SESSION_HMAC_KEYRING_NAME)
            if raw:
                parsed = bytes.fromhex(raw.strip())
                if len(parsed) == 32:
                    return parsed
            if not create_if_missing:
                return None
            new_key = secrets.token_bytes(32)
            keyring.set_password(self.SERVICE_NAME, SESSION_HMAC_KEYRING_NAME, new_key.hex())
            return new_key
        except Exception as exc:
            log.debug("Keyring 會話金鑰存取略過 (%s): %s", type(exc).__name__, exc)
            return None


class _UnlockedVaultSessionKeyStrategy(_SessionKeyStrategy):
    """若主密碼 JWE 加密庫已於本會話解鎖，則複用其保存隨機簽章金鑰（未鎖定不主動彈窗阻塞）。"""

    def get_key(self, *, create_if_missing: bool) -> bytes | None:
        try:
            from pocket_agent.system.config import config

            ep = config.encrypted_provider
            if not getattr(ep, "_is_unlocked", False):
                return None
            raw = ep.get(SESSION_HMAC_KEYRING_NAME)
            if isinstance(raw, str) and raw.strip():
                parsed = bytes.fromhex(raw.strip())
                if len(parsed) == 32:
                    return parsed
            if not create_if_missing:
                return None
            new_key = secrets.token_bytes(32)
            ep.set(SESSION_HMAC_KEYRING_NAME, new_key.hex())
            ep.save_vault()
            return new_key
        except Exception as exc:
            log.debug("JWE 會話金鑰存取略過 (%s): %s", type(exc).__name__, exc)
            return None


def _get_v2_hmac_key(*, create_if_missing: bool) -> bytes | None:
    global _CACHED_V2_HMAC_KEY
    if _CACHED_V2_HMAC_KEY is not None:
        return _CACHED_V2_HMAC_KEY
    for strategy in (_KeyringSessionKeyStrategy(), _UnlockedVaultSessionKeyStrategy()):
        key = strategy.get_key(create_if_missing=create_if_missing)
        if key is not None:
            _CACHED_V2_HMAC_KEY = key
            return key
    return None


def _sign_data(data_str: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    return hmac.new(_get_hmac_key(iterations), data_str.encode("utf-8"), hashlib.sha256).hexdigest()


def _sign_payload(payload_str: str) -> tuple[str, int]:
    """依安全層級簽署會話 payload：優先使用獨立隨機金鑰 (v2)，無後端時非阻塞降級 v1。"""
    v2_key = _get_v2_hmac_key(create_if_missing=True)
    if v2_key is not None:
        return hmac.new(v2_key, payload_str.encode("utf-8"), hashlib.sha256).hexdigest(), SESSION_SIG_VERSION_CURRENT
    log.debug("無法取得獨立會話簽章金鑰，非阻塞降級使用 v1 簽章格式。")
    return _sign_data(payload_str, iterations=PBKDF2_ITERATIONS), SESSION_SIG_VERSION_LEGACY


def _verify_payload_signature(payload_str: str, signature: str, sig_version: int | None = None) -> bool:
    """驗證 payload 簽章：v2 嚴格禁止降級驗證，v1（含無版號舊檔）維持向下相容。"""
    if not isinstance(signature, str) or not signature:
        return False
    if sig_version == SESSION_SIG_VERSION_CURRENT:
        v2_key = _get_v2_hmac_key(create_if_missing=False)
        if v2_key is None:
            return False
        expected_v2 = hmac.new(v2_key, payload_str.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected_v2, signature)
    if sig_version is None or sig_version == SESSION_SIG_VERSION_LEGACY:
        expected_sig = _sign_data(payload_str)
        if hmac.compare_digest(expected_sig, signature):
            return True
        legacy_sig = _sign_data(payload_str, iterations=LEGACY_PBKDF2_ITERATIONS)
        return hmac.compare_digest(legacy_sig, signature)
    return False


def new_session_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def _path(session_id: str) -> Path:
    import re

    if not re.match(r"^[a-zA-Z0-9\-_]+$", session_id):
        raise ValueError(f"無效的 Session ID 格式: {session_id}")
    sessions_dir = _sessions_dir()
    path = (sessions_dir / f"{session_id}.json").resolve()
    try:
        path.relative_to(sessions_dir.resolve())
    except ValueError:
        raise ValueError(f"Session ID 超出安全路徑範圍: {session_id}")
    return path


def make_title(history: list[dict]) -> str:
    """用第一則使用者訊息當標題（/goal 訊息自動還原實際目標內容）。"""
    for msg in history:
        if msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if isinstance(content, list):
            content = next(
                (p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("input_text", "text")),
                "",
            )
        raw_text = str(content)
        goal_display = extract_goal_display_text(raw_text)
        text = (goal_display if goal_display is not None else raw_text).strip().replace("\n", " ")
        if text:
            return text[:40]
    return "（無標題）"


def save_session(
    session_id: str,
    history: list[dict],
    title: str | None = None,
    is_sensitive: bool = False,
) -> None:
    if is_sensitive:
        return
    for msg in history:
        if isinstance(msg, dict) and msg.get("is_sensitive"):
            return
    final_path = _path(session_id)
    final_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_title = title
    if not resolved_title:
        existing = load_session(session_id)
        existing_title = existing.get("title") if isinstance(existing, dict) else None
        if isinstance(existing_title, str) and existing_title.strip() and existing_title != "（無標題）":
            resolved_title = existing_title
        else:
            resolved_title = make_title(history)
    updated_at = time.time()
    payload = {
        "id": session_id,
        "title": resolved_title,
        "updated_at": updated_at,
        "history": history,
    }
    payload_str = json.dumps(payload, ensure_ascii=False)
    signature, sig_version = _sign_payload(payload_str)

    data = {
        "sig_version": sig_version,
        "signature": signature,
        "meta": {"id": session_id, "title": resolved_title, "updated_at": updated_at},
        "payload": payload_str,
    }
    tmp_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=final_path.parent, prefix=f"{session_id}-", suffix=".tmp", delete=False
        ) as stream:
            tmp_path = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
        tmp_path.replace(final_path)
    except Exception as e:
        import logging

        logging.getLogger("pocket-agent").error(f"Failed to atomic save session {session_id}: {e}")
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def load_session(session_id: str) -> dict | None:
    p = _path(session_id)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if "signature" in data and "payload" in data:
            if not _verify_payload_signature(data["payload"], data["signature"], sig_version=data.get("sig_version")):
                import logging

                logging.getLogger("pocket-agent").warning(
                    f"Session {session_id} signature mismatch. Data may be tampered."
                )
                return None
            payload_data = json.loads(data["payload"])
            if not isinstance(payload_data, dict) or payload_data.get("id") != session_id:
                import logging

                logging.getLogger("pocket-agent").warning(
                    f"Session {session_id} payload id mismatch. Data may be tampered."
                )
                return None
            return payload_data
        else:
            import logging

            logging.getLogger("pocket-agent").warning(
                f"Session {session_id} is missing signature and is rejected for security."
            )
            return None
    except Exception:
        return None


def list_sessions() -> list[dict]:
    """回傳 [{id, title, updated_at}]，新的在前，並驗證簽章完整性。"""
    sessions_dir = _sessions_dir()
    if not sessions_dir.exists():
        return []
    metas = []
    for f in sessions_dir.glob("*.json"):
        try:
            raw_data = json.loads(f.read_text(encoding="utf-8"))
            if "signature" not in raw_data or "payload" not in raw_data:
                continue
            if not _verify_payload_signature(
                raw_data["payload"],
                raw_data["signature"],
                sig_version=raw_data.get("sig_version"),
            ):
                continue

            d = json.loads(raw_data["payload"])
            if not isinstance(d, dict):
                continue
            sid = d.get("id")
            if not isinstance(sid, str) or sid != f.stem:
                continue
            raw_title = d.get("title")
            title = raw_title if isinstance(raw_title, str) and raw_title else "（無標題）"
            raw_updated_at = d.get("updated_at", 0)
            if isinstance(raw_updated_at, (int, float)) and not isinstance(raw_updated_at, bool):
                updated_at = raw_updated_at
            else:
                updated_at = 0
            metas.append(
                {
                    "id": sid,
                    "title": title,
                    "updated_at": updated_at,
                }
            )
        except Exception:
            continue
    return sorted(metas, key=lambda m: m["updated_at"], reverse=True)


def delete_session(session_id: str) -> None:
    _path(session_id).unlink(missing_ok=True)
    paths.delete_session_scratch(session_id)


def rename_session(session_id: str, new_title: str) -> bool:
    """重新命名指定的 session 標題。若該 session 檔案存在則更新並重新簽章回寫。"""
    clean_title = new_title.strip().replace("\n", " ")[:60]
    if not clean_title:
        raise ValueError("標題不得為空。")
    data = load_session(session_id)
    if data is None:
        return False
    save_session(session_id, data.get("history", []), title=clean_title)
    return True


def _session_file_size(session_id: str) -> int:
    try:
        return _path(session_id).stat().st_size
    except OSError, ValueError:
        return 0


def _session_total_size(session_id: str) -> int:
    return _session_file_size(session_id) + paths.get_session_scratch_size(session_id)


def _list_orphan_session_files(
    *,
    exclude_session_id: str | None = None,
    tmp_max_age_sec: int = DEFAULT_SESSION_TMP_STALE_SECONDS,
) -> list[dict]:
    """列出 sessions/ 下無法載入的異常/未簽章/毀損 .json 與逾時 .tmp 殘留檔。

    安全保護：當檔案為 sig_version == v2 且目前無法取得 v2 金鑰（如 JWE 未解鎖）時，
    絕不將其視為毀損或孤兒檔。
    """
    sessions_dir = _sessions_dir()
    if sessions_dir.is_symlink() or not sessions_dir.is_dir():
        return []

    now = time.time()
    tmp_threshold = now - max(0, tmp_max_age_sec)
    orphans: list[dict] = []

    for f in sessions_dir.iterdir():
        if f.is_symlink() or not f.is_file():
            continue
        try:
            st = f.stat()
        except OSError:
            continue

        if f.suffix == ".tmp":
            if st.st_mtime < tmp_threshold:
                orphans.append(
                    {
                        "id": f.name,
                        "filename": f.name,
                        "title": f.name,
                        "updated_at": st.st_mtime,
                        "size_bytes": st.st_size,
                        "is_orphan": True,
                        "orphan_kind": "tmp",
                    }
                )
        elif f.suffix == ".json":
            if exclude_session_id and f.stem == exclude_session_id:
                continue
            is_valid = False
            is_locked_v2 = False
            try:
                raw_data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(raw_data, dict):
                    if (
                        raw_data.get("sig_version") == SESSION_SIG_VERSION_CURRENT
                        and _get_v2_hmac_key(create_if_missing=False) is None
                    ):
                        is_locked_v2 = True
                    elif "signature" in raw_data and "payload" in raw_data:
                        if _verify_payload_signature(
                            raw_data["payload"],
                            raw_data["signature"],
                            sig_version=raw_data.get("sig_version"),
                        ):
                            d = json.loads(raw_data["payload"])
                            if isinstance(d, dict) and isinstance(d.get("id"), str) and d["id"] == f.stem:
                                is_valid = True
            except Exception:
                pass
            if is_valid or is_locked_v2:
                continue
            sz = st.st_size
            try:
                sz += paths.get_session_scratch_size(f.stem)
            except ValueError:
                pass
            orphans.append(
                {
                    "id": f.name,
                    "filename": f.name,
                    "title": f.name,
                    "updated_at": st.st_mtime,
                    "size_bytes": sz,
                    "is_orphan": True,
                    "orphan_kind": "json",
                }
            )

    return sorted(orphans, key=lambda m: m["updated_at"], reverse=True)


def find_prunable_sessions(
    *,
    days: int | None = None,
    keep: int | None = None,
    exclude_session_id: str | None = None,
) -> tuple[list[dict], int, int]:
    """依天數或保留筆數找出可清理的歷史對話與殘留孤兒檔，永遠排除指定進行中之對話。

    回傳 (候選清單[{id, title, updated_at, size_bytes, ...}], 對話總數, 對話總位元組數)。
    """
    if days is None and keep is None:
        raise ValueError("必須指定 days 或 keep 其中一項條件。")
    if days is not None and days < 1:
        raise ValueError("days 必須大於等於 1。")
    if keep is not None and keep < 0:
        raise ValueError("keep 不得為負數。")

    all_sessions = list_sessions()
    orphan_files = _list_orphan_session_files(exclude_session_id=exclude_session_id)
    total_count = len(all_sessions) + len(orphan_files)
    total_bytes = 0
    enriched: list[dict] = []
    for s in all_sessions:
        sz = _session_total_size(s["id"])
        total_bytes += sz
        enriched.append({**s, "size_bytes": sz})
    total_bytes += sum(item.get("size_bytes", 0) for item in orphan_files)

    candidates: list[dict] = []
    if days is not None:
        cutoff = time.time() - (days * 86400)
        for item in enriched:
            if exclude_session_id and item["id"] == exclude_session_id:
                continue
            if item.get("updated_at", 0) < cutoff:
                candidates.append(item)
        for item in orphan_files:
            if item.get("orphan_kind") == "tmp" or item.get("updated_at", 0) < cutoff:
                candidates.append(item)
    elif keep is not None:
        kept = 0
        for item in enriched:
            if exclude_session_id and item["id"] == exclude_session_id:
                continue
            if kept < keep:
                kept += 1
            else:
                candidates.append(item)
        candidates.extend(orphan_files)

    return candidates, total_count, total_bytes


def prune_sessions(session_ids: list[str], exclude_session_id: str | None = None) -> tuple[int, int]:
    """刪除指定的歷史對話或孤兒殘留檔清單（跳過進行中對話），回傳 (已刪除數, 釋放位元組數)。"""
    deleted = 0
    freed = 0
    for sid in session_ids:
        if sid.endswith(".json") or sid.endswith(".tmp"):
            if Path(sid).name != sid or Path(sid).is_absolute():
                continue
            sessions_dir = _sessions_dir()
            try:
                sessions_root = sessions_dir.resolve()
                raw_target = sessions_dir / sid
                if raw_target.is_symlink() or not raw_target.is_file():
                    continue
                target = raw_target.resolve()
                if target.parent != sessions_root:
                    continue
                if exclude_session_id and target.stem == exclude_session_id:
                    continue
                sz = target.stat().st_size
                target.unlink()
            except OSError, ValueError:
                continue
            if target.suffix == ".json":
                try:
                    sz += paths.delete_session_scratch(target.stem)
                except ValueError:
                    pass
            deleted += 1
            freed += sz
            continue
        if exclude_session_id and sid == exclude_session_id:
            continue
        sz = _session_total_size(sid)
        try:
            delete_session(sid)
            deleted += 1
            freed += sz
        except OSError, ValueError:
            continue
    return deleted, freed
