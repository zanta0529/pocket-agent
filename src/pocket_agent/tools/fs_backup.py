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
from pathlib import Path

from pocket_agent.core.cancellation import check_cancelled
from pocket_agent.system import paths
from pocket_agent.system.constants import TIME_MACHINE_BACKUP_MAX_BYTES

log = logging.getLogger("pocket-agent")

BACKUP_MAP_LOCK = threading.Lock()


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
        resolved = target.resolve(strict=False)
        return resolved != scratch_root and resolved.is_relative_to(scratch_root)
    except Exception:
        return False


def backup_file(target: Path) -> None:
    """時光機機制：在修改檔案前進行無感備份 (Native I/O)，不觸發 Shell 子行程。"""
    check_cancelled()
    if not target.exists() or not target.is_file():
        return
    if is_current_workspace_scratch_target(target):
        return

    try:
        fsize = target.stat().st_size
        if isinstance(fsize, int) and fsize > TIME_MACHINE_BACKUP_MAX_BYTES:
            log.warning(
                "Time Machine: 檔案過大 (%d Bytes > %d Bytes)，略過自動備份: %s",
                fsize,
                TIME_MACHINE_BACKUP_MAX_BYTES,
                target,
            )
            return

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

        backup_name = f"{timestamp}_{random_suffix}_{path_hash}_{target.name}"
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

    except Exception as e:
        log.warning("Time Machine: 備份檔案失敗 (%s): %s", target, e)
