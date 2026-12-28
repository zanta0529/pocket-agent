"""時光機檔案備份與備份映射原子寫入模組。"""

import hashlib
import json
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from pocket_agent.core.cancellation import check_cancelled
from pocket_agent.system import paths
from pocket_agent.system.constants import BACKUP_FILENAME_MAX_NAME_CHARS, TIME_MACHINE_BACKUP_MAX_BYTES

log = logging.getLogger("pocket-agent")

BACKUP_MAP_LOCK = threading.Lock()


@dataclass(frozen=True)
class TurnFileRecord:
    """單一 Turn 內首次修改某檔案前之原始狀態紀錄（Memento）。"""

    path: str
    existed_before: bool
    backup_path: str | None = None


@dataclass
class TurnSnapshot:
    """單一對話輪次（Prompt Turn）的程式碼與對話位置快照。"""

    turn_id: str
    prompt_preview: str
    history_index: int
    file_changes: list[TurnFileRecord] = field(default_factory=list)
    _recorded_paths: set[str] = field(default_factory=set, repr=False)

    def record_file_once(self, target: Path, *, existed_before: bool, backup_path: Path | None) -> None:
        """同一 Turn 內對同一檔案僅記錄首次修改前的原始狀態。"""
        resolved_str = str(target.expanduser().resolve(strict=False))
        dedup_key = os.path.normcase(resolved_str)
        if dedup_key in self._recorded_paths:
            return
        self._recorded_paths.add(dedup_key)
        self.file_changes.append(
            TurnFileRecord(
                path=resolved_str,
                existed_before=bool(existed_before),
                backup_path=str(backup_path.resolve(strict=False)) if backup_path is not None else None,
            )
        )


_active_turn_snapshot: ContextVar[TurnSnapshot | None] = ContextVar("pocket_agent_turn_snapshot", default=None)


@contextmanager
def turn_backup_scope(snapshot: TurnSnapshot | None) -> Iterator[None]:
    """於單一 Turn 執行期間綁定作用中之 TurnSnapshot，離開時自動還原。"""
    token = _active_turn_snapshot.set(snapshot)
    try:
        yield
    finally:
        _active_turn_snapshot.reset(token)


def record_active_turn_file(target: Path, *, existed_before: bool, backup_path: Path | None) -> None:
    """若目前處於 TurnSnapshot 作用域內，記錄該檔案首次修改前之狀態。"""
    snap = _active_turn_snapshot.get()
    if snap is not None:
        snap.record_file_once(target, existed_before=existed_before, backup_path=backup_path)


def restore_turn_files(records: list[TurnFileRecord]) -> tuple[list[str], list[str]]:
    """依 TurnFileRecord 清單還原舊檔或刪除該輪新建檔案，回傳 (restored, deleted)。"""
    restored: list[str] = []
    deleted: list[str] = []
    for rec in records:
        target = Path(rec.path)
        if target.is_symlink():
            log.warning("Time Machine: 目標已為符號連結，基於安全考量略過還原: %s", target)
            continue
        try:
            if rec.existed_before:
                if rec.backup_path:
                    bk = Path(rec.backup_path)
                    if bk.is_file() and not bk.is_symlink():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(bk, target)
                        restored.append(rec.path)
            else:
                if target.exists() and target.is_file():
                    target.unlink()
                    deleted.append(rec.path)
        except OSError as exc:
            log.warning("Time Machine: 還原或刪除檔案失敗 (%s): %s", target, exc)
    return restored, deleted


def write_backup_map_atomic(mapping_file: Path, mapping: dict[str, str]) -> None:
    """以原子替換方式寫入備份映射檔，避免讀寫競爭導致 JSON 損毀。"""
    mapping_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".latest_backup_map_", suffix=".tmp", dir=str(mapping_file.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(mapping, f, ensure_ascii=False)
        os.replace(tmp_path, mapping_file)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def is_current_workspace_scratch_target(target: Path) -> bool:
    """判定已驗證路徑是否位於目前會話專屬的隔離暫存目錄（scratch/<session_id>/）之下。"""
    try:
        scratch_root = paths.scratch_dir().resolve(strict=False)
        resolved = target.expanduser().resolve(strict=False)
        return resolved != scratch_root and resolved.is_relative_to(scratch_root)
    except Exception:
        return False


def _truncate_backup_leaf(name: str, suffix: str) -> str:
    """限制備份檔名中的原始檔名長度，並保留副檔名以免超過 OS 255 字元上限。"""
    if len(name) <= BACKUP_FILENAME_MAX_NAME_CHARS:
        return name
    keep_suffix = suffix[:32] if suffix and len(suffix) < BACKUP_FILENAME_MAX_NAME_CHARS else ""
    stem_budget = BACKUP_FILENAME_MAX_NAME_CHARS - len(keep_suffix)
    stem = name[: -len(suffix)] if suffix and name.endswith(suffix) else name
    return f"{stem[:stem_budget]}{keep_suffix}"


def backup_file(target: Path) -> Path | None:
    """時光機機制：在修改檔案前進行無感備份 (Native I/O)，回傳備份路徑或 None。"""
    check_cancelled()
    if not target.exists() or not target.is_file():
        return None
    if is_current_workspace_scratch_target(target):
        return None

    try:
        fsize = target.stat().st_size
        if isinstance(fsize, int) and fsize > TIME_MACHINE_BACKUP_MAX_BYTES:
            log.warning(
                "Time Machine: 檔案過大 (%d Bytes > %d Bytes)，略過自動備份: %s",
                fsize,
                TIME_MACHINE_BACKUP_MAX_BYTES,
                target,
            )
            return None

        user_root = paths.user_dir()
        backup_dir = user_root / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        # 使用不可碰撞的備份名稱：時間戳 + 隨機後綴 + 原始路徑雜湊
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        random_suffix = secrets.token_hex(4)
        # 為區分不同目錄的同名檔案，使用相對路徑的 hash
        try:
            rel = target.resolve().relative_to(user_root.resolve())
            path_hash = hashlib.sha256(str(rel).encode()).hexdigest()[:8]
        except Exception:
            path_hash = hashlib.sha256(str(target).encode()).hexdigest()[:8]

        safe_leaf = _truncate_backup_leaf(target.name, target.suffix)
        backup_name = f"{timestamp}_{random_suffix}_{path_hash}_{safe_leaf}"
        backup_path = backup_dir / backup_name

        shutil.copy2(target, backup_path)
        log.info("Time Machine: 已備份 %s 至 %s", target.name, backup_path)

        # 記錄最新的備份映射以便 /undo 指令還原
        mapping_file = backup_dir / "latest_backup_map.json"
        with BACKUP_MAP_LOCK:
            mapping: dict[str, str] = {}
            if mapping_file.exists():
                try:
                    loaded = json.loads(mapping_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        mapping = loaded
                except Exception:
                    mapping = {}

            mapping[str(target.resolve())] = str(backup_path.resolve())
            write_backup_map_atomic(mapping_file, mapping)
        return backup_path

    except Exception as e:
        log.warning("Time Machine: 備份檔案失敗 (%s): %s", target, e)
        return None
