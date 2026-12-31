"""自動管家維護模組 (Housekeeping Manager)。

負責定時或手動清理 `~/.pocket-agent/logs/`、`~/.pocket-agent/scratch/<session_id>/`
及舊版 `workspaces/` 下的過期日誌、溢出落盤檔案 (Spillover outputs)、截圖暫存與根目錄舊日誌，
防止磁碟空間隨時間耗盡。具備白名單保護、TTL 過期淘汰、檔案數量上限與容量配額防護。
"""

import json
import logging
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    DEFAULT_HOUSEKEEPING_ACTIVE_BACKUP_TTL_MULTIPLIER,
    DEFAULT_HOUSEKEEPING_BACKUP_MAX_SIZE_MB,
    DEFAULT_HOUSEKEEPING_COOLDOWN_SECONDS,
    DEFAULT_HOUSEKEEPING_LOG_TTL_MULTIPLIER,
    DEFAULT_HOUSEKEEPING_MAX_FILES,
    DEFAULT_HOUSEKEEPING_MAX_SIZE_MB,
    DEFAULT_HOUSEKEEPING_SESSION_TTL_DAYS,
    DEFAULT_HOUSEKEEPING_TTL_DAYS,
    DEFAULT_SANDBOX_TMP_STALE_SECONDS,
    DEFAULT_SESSION_TMP_STALE_SECONDS,
    SEARCH_FTS_MAX_DB_SIZE_MB,
)
from pocket_agent.system.paths import (
    delete_session_scratch,
    get_active_session_id,
    log_dir,
    scratch_dir,
    user_dir,
)
from pocket_agent.system.win_low_il import get_low_il_sandbox_tmp_root

log = logging.getLogger("pocket-agent")

# 向後相容別名 (統一維護於 constants.py)
DEFAULT_TTL_DAYS = DEFAULT_HOUSEKEEPING_TTL_DAYS
DEFAULT_MAX_FILES = DEFAULT_HOUSEKEEPING_MAX_FILES
DEFAULT_MAX_SIZE_MB = DEFAULT_HOUSEKEEPING_MAX_SIZE_MB
COOLDOWN_SECONDS = DEFAULT_HOUSEKEEPING_COOLDOWN_SECONDS

_PROTECTED_SCRATCH_FILES = frozenset({"notes.md", "todo.md"})
_TRUE_STRINGS = {"1", "true", "yes", "on"}
_FALSE_STRINGS = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class ScratchTargetSpec:
    """暫存清理與統計目標之單一真實來源規格。"""

    key: str
    subdir: str
    pattern: str
    label: str
    protected_names: frozenset[str] = frozenset()
    protect_keep_suffix: bool = False

    def resolve_dir(self, scratch_root: Path) -> Path:
        return scratch_root / self.subdir if self.subdir else scratch_root


@dataclass(frozen=True)
class _CleanupStep:
    """單一 Housekeeping 清理管線步驟。"""

    name: str
    runner: Callable[[], tuple[int, int]]
    enabled: bool = True


_SCRATCH_TARGET_SPECS: tuple[ScratchTargetSpec, ...] = (
    ScratchTargetSpec(
        key="outputs",
        subdir="outputs",
        pattern="*.log",
        label="暫存",
        protected_names=_PROTECTED_SCRATCH_FILES,
        protect_keep_suffix=True,
    ),
    ScratchTargetSpec(
        key="clipboard",
        subdir="clipboard",
        pattern="screenshot_*.png",
        label="截圖暫存",
    ),
    ScratchTargetSpec(
        key="checkpoints",
        subdir="",
        pattern="research_checkpoint*.md",
        label="研究檢查點",
        protected_names=_PROTECTED_SCRATCH_FILES,
    ),
    ScratchTargetSpec(
        key="notes",
        subdir="notes",
        pattern="*.md",
        label="研究筆記",
        protected_names=_PROTECTED_SCRATCH_FILES,
    ),
)
_SCRATCH_SPECS_BY_KEY: dict[str, ScratchTargetSpec] = {spec.key: spec for spec in _SCRATCH_TARGET_SPECS}
_RESERVED_SCRATCH_SUBDIRS: frozenset[str] = frozenset(
    {*(spec.subdir for spec in _SCRATCH_TARGET_SPECS if spec.subdir), "sandbox_tmp"}
)


def _parse_bool_config(val: Any, default: bool = True) -> bool:
    """解析設定值為布林值，正確處理環境變數常見的文字型態。"""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        normalized = val.strip().lower()
        if normalized in _TRUE_STRINGS:
            return True
        if normalized in _FALSE_STRINGS:
            return False
        log.warning("無效的布林設定值 '%s'，退回預設值 %s", val, default)
        return default
    return bool(val)


def _parse_int_config(val: Any, default: int, min_value: int = 1, name: str = "") -> int:
    """解析設定值為整數，無效時退回預設值並套用下限保護。"""
    if val is None:
        return default
    try:
        parsed = int(val)
    except ValueError, TypeError:
        log.warning("無效的整數設定值 %s='%s'，退回預設值 %d", name or "config", val, default)
        return default
    if parsed < min_value:
        log.warning("設定值 %s=%d 低於下限 %d，已自動調整為 %d", name or "config", parsed, min_value, min_value)
        return min_value
    return parsed


def _extract_session_timestamp(session_file: Path, fallback_mtime: float) -> float:
    """從會話 payload 讀取可信 updated_at；無效、毀損或檔名不符時退回檔案 mtime（不採信未受保護 meta）。"""
    try:
        raw = json.loads(session_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("payload"), str):
            payload = json.loads(raw["payload"])
            if isinstance(payload, dict) and payload.get("id") == session_file.stem:
                ts = payload.get("updated_at")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
                    return float(ts)
    except Exception:
        pass
    return fallback_mtime


class Housekeeper:
    """自動維護管家，負責日誌與暫存檔案的生命週期管理。"""

    def __init__(
        self,
        target_log_dir: Path | None = None,
        target_scratch_dir: Path | None = None,
        cwd: Path | None = None,
        timestamp_file: Path | None = None,
        target_sessions_dir: Path | None = None,
    ):
        self._custom_log_dir = target_log_dir
        self._custom_scratch_dir = target_scratch_dir
        self._custom_cwd = cwd
        self._custom_timestamp_file = timestamp_file
        self._custom_sessions_dir = target_sessions_dir
        self._is_custom_scratch = target_scratch_dir is not None
        self._lock = threading.Lock()

    @property
    def log_dir(self) -> Path:
        return self._custom_log_dir if self._custom_log_dir is not None else log_dir()

    @property
    def scratch_dir(self) -> Path:
        return self._custom_scratch_dir if self._custom_scratch_dir is not None else scratch_dir()

    @property
    def sessions_dir(self) -> Path:
        return self._custom_sessions_dir if self._custom_sessions_dir is not None else (user_dir() / "sessions")

    @property
    def cwd(self) -> Path:
        return self._custom_cwd if self._custom_cwd is not None else Path.cwd()

    @property
    def is_enabled(self) -> bool:
        return _parse_bool_config(config.get("system.housekeeping_enabled"), True)

    @property
    def ttl_days(self) -> int:
        return _parse_int_config(
            config.get("system.housekeeping_ttl_days"),
            DEFAULT_TTL_DAYS,
            min_value=1,
            name="housekeeping_ttl_days",
        )

    @property
    def session_ttl_days(self) -> int:
        return _parse_int_config(
            config.get("system.housekeeping_session_ttl_days"),
            DEFAULT_HOUSEKEEPING_SESSION_TTL_DAYS,
            min_value=1,
            name="housekeeping_session_ttl_days",
        )

    @property
    def max_files(self) -> int:
        return _parse_int_config(
            config.get("system.housekeeping_max_files"),
            DEFAULT_MAX_FILES,
            min_value=1,
            name="housekeeping_max_files",
        )

    @property
    def max_size_mb(self) -> int:
        return _parse_int_config(
            config.get("system.housekeeping_max_size_mb"),
            DEFAULT_MAX_SIZE_MB,
            min_value=1,
            name="housekeeping_max_size_mb",
        )

    @property
    def backup_max_size_mb(self) -> int:
        return _parse_int_config(
            config.get("system.housekeeping_backup_max_size_mb"),
            DEFAULT_HOUSEKEEPING_BACKUP_MAX_SIZE_MB,
            min_value=1,
            name="housekeeping_backup_max_size_mb",
        )

    def _get_timestamp_file(self) -> Path:
        if self._custom_timestamp_file is not None:
            return self._custom_timestamp_file
        if self._is_custom_scratch:
            return self.scratch_dir / ".last_housekeeping.timestamp"
        cache_dir = user_dir() / "cache"
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            return cache_dir / "last_housekeeping.timestamp"
        except OSError:
            return self.scratch_dir / ".last_housekeeping.timestamp"

    def is_in_cooldown(self) -> bool:
        """檢查是否仍在 24 小時冷卻期內。"""
        ts_file = self._get_timestamp_file()
        if not ts_file.exists():
            return False
        try:
            last_ts = float(ts_file.read_text(encoding="utf-8").strip())
            return (time.time() - last_ts) < COOLDOWN_SECONDS
        except ValueError, OSError:
            return False

    def mark_executed(self) -> None:
        """更新最後執行時間戳記。"""
        ts_file = self._get_timestamp_file()
        try:
            ts_file.parent.mkdir(parents=True, exist_ok=True)
            ts_file.write_text(str(time.time()), encoding="utf-8")
        except OSError as e:
            log.debug("無法寫入 housekeeping 時間戳記: %s", e)

    def _clean_legacy_root_logs_with_bytes(self) -> tuple[int, int]:
        """清理專案根目錄下遺留的舊 agent.log，回傳 (刪除數, 釋放位元組數)。"""
        cleaned = 0
        freed_bytes = 0
        root_log = self.cwd / "agent.log"
        # 僅當 root_log 不是目前的 log_dir/agent.log 時才清理
        if root_log.exists() and root_log.resolve() != (self.log_dir / "agent.log").resolve():
            try:
                size = root_log.stat().st_size
                root_log.unlink()
                cleaned += 1
                freed_bytes += size
                log.info("已清理根目錄遺留之舊日誌: %s", root_log)
            except OSError as e:
                log.warning("清理根目錄舊日誌失敗: %s", e)
        return cleaned, freed_bytes

    def clean_legacy_root_logs(self) -> int:
        """清理專案根目錄下遺留的舊 agent.log。"""
        cleaned, _ = self._clean_legacy_root_logs_with_bytes()
        return cleaned

    def _clean_dir_with_quota(
        self,
        target_dir: Path,
        pattern: str,
        *,
        protected_names: set[str] | None = None,
        protect_keep_suffix: bool = False,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
        label: str = "暫存",
    ) -> tuple[int, int]:
        """依 TTL、檔案數上限與 80% 容量配額清理指定目錄，回傳 (刪除數, 釋放位元組數)。"""
        if not target_dir.exists():
            return (0, 0)

        effective_ttl = ttl_days if ttl_days is not None else self.ttl_days
        effective_max_files = max_files if max_files is not None else self.max_files
        effective_max_bytes = (max_size_mb if max_size_mb is not None else self.max_size_mb) * 1024 * 1024

        now = time.time()
        ttl_threshold = now - (effective_ttl * 86400)

        deleted_count = 0
        freed_bytes = 0

        files_info: list[tuple[Path, float, int]] = []
        for p in target_dir.glob(pattern):
            if not p.is_file():
                continue
            if protected_names and p.name.lower() in protected_names:
                continue
            if protect_keep_suffix and p.suffix == ".keep":
                continue
            try:
                st = p.stat()
                files_info.append((p, st.st_mtime, st.st_size))
            except OSError:
                continue

        # 1. 第一階段：刪除超過 TTL 的過期檔案
        surviving_files: list[tuple[Path, float, int]] = []
        for p, mtime, size in files_info:
            if mtime < ttl_threshold:
                try:
                    p.unlink()
                    deleted_count += 1
                    freed_bytes += size
                except OSError as e:
                    log.warning("刪除過期%s失敗: %s: %s", label, p, e)
            else:
                surviving_files.append((p, mtime, size))

        surviving_files.sort(key=lambda x: x[1])

        # 2. 第二階段：檔案數量上限防護
        while len(surviving_files) > effective_max_files:
            oldest, _, size = surviving_files.pop(0)
            try:
                oldest.unlink()
                deleted_count += 1
                freed_bytes += size
            except OSError as e:
                log.warning("超出%s數量上限刪除失敗: %s: %s", label, oldest, e)

        # 3. 第三階段：容量配額上限防護 (超出則清理至 80% 安全水位)
        total_size = sum(sz for _, _, sz in surviving_files)
        if total_size > effective_max_bytes:
            target_size = int(effective_max_bytes * 0.8)
            while total_size > target_size and surviving_files:
                oldest, _, size = surviving_files.pop(0)
                try:
                    oldest.unlink()
                    deleted_count += 1
                    freed_bytes += size
                    total_size -= size
                except OSError as e:
                    log.warning("超出%s容量配額刪除失敗: %s: %s", label, oldest, e)

        return (deleted_count, freed_bytes)

    def _clean_scratch_target(
        self,
        spec: ScratchTargetSpec,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """依 ScratchTargetSpec 清理對應暫存子目錄。"""
        return self._clean_dir_with_quota(
            spec.resolve_dir(self.scratch_dir),
            spec.pattern,
            protected_names=spec.protected_names or None,
            protect_keep_suffix=spec.protect_keep_suffix,
            ttl_days=ttl_days,
            max_files=max_files,
            max_size_mb=max_size_mb,
            label=spec.label,
        )

    def clean_scratch_outputs(
        self,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理 `scratch/outputs/` 下的工具溢出落盤日誌。

        回傳 (已刪除檔案數, 釋放位元組數)。
        """
        return self._clean_scratch_target(_SCRATCH_SPECS_BY_KEY["outputs"], ttl_days, max_files, max_size_mb)

    def clean_scratch_clipboard(
        self,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理 `scratch/clipboard/` 下的剪貼簿暫存截圖檔案。

        回傳 (已刪除檔案數, 釋放位元組數)。
        """
        return self._clean_scratch_target(_SCRATCH_SPECS_BY_KEY["clipboard"], ttl_days, max_files, max_size_mb)

    def clean_scratch_notes(
        self,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理 `scratch/notes/` 下的過期研究筆記暫存檔（保護 notes.md／todo.md）。"""
        return self._clean_scratch_target(_SCRATCH_SPECS_BY_KEY["notes"], ttl_days, max_files, max_size_mb)

    def clean_scratch_checkpoints(
        self,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理 `scratch/` 下超過 TTL 或配額的研究檢查點暫存檔（保護 notes.md／todo.md）。"""
        return self._clean_scratch_target(_SCRATCH_SPECS_BY_KEY["checkpoints"], ttl_days, max_files, max_size_mb)

    def clean_logs(self, ttl_days: int | None = None) -> tuple[int, int]:
        """清理 `logs/` 下的過期舊日誌（保護當日 agent/mcp_stdio/mcp_audit 按日日誌與其同日滾動檔）。

        回傳 (已刪除檔案數, 釋放位元組數)。
        """
        if not self.log_dir.exists():
            return (0, 0)

        base_ttl = ttl_days if ttl_days is not None else self.ttl_days
        effective_ttl = base_ttl * DEFAULT_HOUSEKEEPING_LOG_TTL_MULTIPLIER
        now = time.time()
        ttl_threshold = now - (effective_ttl * 86400)
        today_str = time.strftime("%Y-%m-%d")
        protected_today_bases = (
            f"agent_{today_str}.log",
            f"mcp_stdio_{today_str}.log",
            f"mcp_audit_{today_str}.log",
        )

        deleted_count = 0
        freed_bytes = 0

        for p in self.log_dir.iterdir():
            if not p.is_file():
                continue
            # 絕對白名單保護：當日作用中按日日誌（含同日滾動備份檔）不可刪除
            if any(p.name == base or p.name.startswith(f"{base}.") for base in protected_today_bases):
                continue
            try:
                st = p.stat()
                if st.st_mtime < ttl_threshold:
                    p.unlink()
                    deleted_count += 1
                    freed_bytes += st.st_size
            except OSError as e:
                log.warning("刪除過期日誌失敗: %s: %s", p, e)

        return (deleted_count, freed_bytes)

    def clean_sessions(
        self,
        ttl_days: int | None = None,
        sessions_dir: Path | None = None,
        exclude_session_id: str | None = None,
        tmp_max_age_sec: int | None = None,
    ) -> tuple[int, int]:
        """清理 `~/.pocket-agent/sessions/` 下超過 TTL 的歷史對話（無總筆數保留下限）與逾時 `.tmp` 殘留檔。

        永遠排除目前作用中的會話，並於刪除 `.json` 後同步移除對應之 `scratch/<session_id>/`。
        """
        target_dir = sessions_dir if sessions_dir is not None else self.sessions_dir
        if target_dir.is_symlink() or not target_dir.is_dir():
            return (0, 0)

        eff_ttl = max(1, ttl_days) if ttl_days is not None else self.session_ttl_days
        eff_tmp_age = DEFAULT_SESSION_TMP_STALE_SECONDS if tmp_max_age_sec is None else max(0, int(tmp_max_age_sec))
        active_sid = exclude_session_id if exclude_session_id is not None else get_active_session_id()
        now = time.time()
        session_threshold = now - (eff_ttl * 86400)
        tmp_threshold = now - eff_tmp_age

        deleted_count = 0
        freed_bytes = 0

        for p in list(target_dir.iterdir()):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue

            if p.suffix == ".tmp":
                if st.st_mtime < tmp_threshold:
                    try:
                        p.unlink()
                        deleted_count += 1
                        freed_bytes += st.st_size
                    except OSError as e:
                        log.warning("刪除過期會話暫存檔失敗: %s: %s", p, e)
            elif p.suffix == ".json":
                if active_sid and p.stem == active_sid:
                    continue
                eff_ts = _extract_session_timestamp(p, st.st_mtime)
                if eff_ts < session_threshold:
                    try:
                        p.unlink()
                        deleted_count += 1
                        freed_bytes += st.st_size
                    except OSError as e:
                        log.warning("刪除過期歷史對話失敗: %s: %s", p, e)
                        continue
                    try:
                        freed_bytes += delete_session_scratch(p.stem)
                    except ValueError:
                        pass

        return (deleted_count, freed_bytes)

    def clean_backups(
        self,
        ttl_days: int | None = None,
        active_ttl_days: int | None = None,
        max_size_mb: int | None = None,
        backup_dir: Path | None = None,
    ) -> tuple[int, int]:
        """分級清理 `~/.pocket-agent/backups/` 時光機備份。

        - 孤兒備份（未被 latest_backup_map.json 引用）：依 ttl_days（預設 7 天）清理。
        - 活躍備份（仍在 latest_backup_map.json 中）：依 active_ttl_days（預設 28 天）清理。
        - 目錄總容量超過 max_size_mb（預設 200 MB）時，依 mtime 由舊至新淘汰至 80% 安全水位，
          並優先淘汰孤兒備份；若有活躍備份被刪除，同步更新 latest_backup_map.json。
        """
        target_dir = backup_dir if backup_dir is not None else (user_dir() / "backups")
        if not target_dir.is_dir():
            return (0, 0)

        from pocket_agent.tools.fs_backup import BACKUP_MAP_LOCK, write_backup_map_atomic

        base_ttl = ttl_days if ttl_days is not None else self.ttl_days
        eff_orphan_ttl = max(1, base_ttl)
        eff_active_ttl = (
            max(1, active_ttl_days)
            if active_ttl_days is not None
            else (eff_orphan_ttl * DEFAULT_HOUSEKEEPING_ACTIVE_BACKUP_TTL_MULTIPLIER)
        )
        eff_max_bytes = (max_size_mb if max_size_mb is not None else self.backup_max_size_mb) * 1024 * 1024

        now = time.time()
        orphan_threshold = now - (eff_orphan_ttl * 86400)
        active_threshold = now - (eff_active_ttl * 86400)

        mapping_file = target_dir / "latest_backup_map.json"
        deleted_count = 0
        freed_bytes = 0

        with BACKUP_MAP_LOCK:
            mapping: dict[str, str] = {}
            if mapping_file.is_file():
                try:
                    loaded = json.loads(mapping_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        mapping = {str(k): str(v) for k, v in loaded.items()}
                except Exception as e:
                    log.warning("讀取 latest_backup_map.json 失敗，將保守跳過備份清理: %s", e)
                    return (0, 0)

            active_paths: set[Path] = set()
            for v in mapping.values():
                try:
                    active_paths.add(Path(v).resolve())
                except OSError:
                    continue

            surviving_orphans: list[tuple[Path, float, int]] = []
            surviving_actives: list[tuple[Path, float, int]] = []
            removed_resolved: set[Path] = set()

            for p in target_dir.iterdir():
                if not p.is_file():
                    continue
                if p.name == "latest_backup_map.json" or p.name.startswith(".latest_backup_map_"):
                    continue
                try:
                    resolved_p = p.resolve()
                    st = p.stat()
                except OSError:
                    continue

                is_active = resolved_p in active_paths
                threshold = active_threshold if is_active else orphan_threshold
                if st.st_mtime < threshold:
                    try:
                        p.unlink()
                        deleted_count += 1
                        freed_bytes += st.st_size
                        if is_active:
                            removed_resolved.add(resolved_p)
                    except OSError as e:
                        log.warning("刪除過期時光機備份失敗: %s: %s", p, e)
                else:
                    entry = (p, st.st_mtime, st.st_size)
                    if is_active:
                        surviving_actives.append(entry)
                    else:
                        surviving_orphans.append(entry)

            # 容量配額防護：超出上限時清理至 80% 安全水位，優先淘汰孤兒備份
            total_size = sum(sz for _, _, sz in surviving_orphans) + sum(sz for _, _, sz in surviving_actives)
            if total_size > eff_max_bytes:
                target_size = int(eff_max_bytes * 0.8)
                surviving_orphans.sort(key=lambda x: x[1])
                surviving_actives.sort(key=lambda x: x[1])
                evict_queue = [(False, *item) for item in surviving_orphans] + [
                    (True, *item) for item in surviving_actives
                ]
                for is_active, p, _, size in evict_queue:
                    if total_size <= target_size:
                        break
                    try:
                        resolved_p = p.resolve()
                        p.unlink()
                        deleted_count += 1
                        freed_bytes += size
                        total_size -= size
                        if is_active:
                            removed_resolved.add(resolved_p)
                    except OSError as e:
                        log.warning("超出備份容量配額刪除失敗: %s: %s", p, e)

            # 同步清理已不存在或被淘汰的活躍映射
            if mapping:
                updated_mapping: dict[str, str] = {}
                changed = False
                for orig_k, bkup_v in mapping.items():
                    try:
                        resolved_v = Path(bkup_v).resolve()
                    except OSError:
                        changed = True
                        continue
                    if resolved_v in removed_resolved or not Path(bkup_v).exists():
                        changed = True
                        continue
                    updated_mapping[orig_k] = bkup_v
                if changed:
                    try:
                        write_backup_map_atomic(mapping_file, updated_mapping)
                    except OSError as e:
                        log.warning("更新 latest_backup_map.json 失敗: %s", e)

        return (deleted_count, freed_bytes)

    def clean_search_index(
        self,
        ttl_days: int | None = None,
        max_size_mb: int | None = None,
        db_path: Path | None = None,
    ) -> tuple[int, int]:
        """清理工作區 FTS5 Trigram 檢索索引中的孤兒紀錄、過期列、超額資料庫及舊版 codebase_index.db。"""
        from pocket_agent.tools.search_index import (
            WorkspaceSearchIndex,
            _unlink_db_with_sidecars,
            default_search_index,
        )

        eff_ttl = ttl_days if ttl_days is not None else self.ttl_days
        eff_max_mb = max_size_mb if max_size_mb is not None else SEARCH_FTS_MAX_DB_SIZE_MB
        target_index = WorkspaceSearchIndex(db_path=db_path) if db_path is not None else default_search_index
        cleaned, freed = target_index.prune_stale_entries(ttl_days=eff_ttl, max_size_mb=eff_max_mb)
        if db_path is None:
            legacy_db = user_dir() / "db" / "codebase_index.db"
            legacy_freed = _unlink_db_with_sidecars(legacy_db)
            if legacy_freed > 0:
                cleaned += 1
                freed += legacy_freed
        return (cleaned, freed)

    def _clean_scratch_bundle(
        self,
        target_scratch: Path,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理單一暫存目錄下的 outputs、clipboard、checkpoints 與 notes。"""
        sub_hk = Housekeeper(
            target_log_dir=self.log_dir,
            target_scratch_dir=target_scratch,
            cwd=self.cwd,
        )
        total_cleaned = 0
        total_freed = 0
        for spec in _SCRATCH_TARGET_SPECS:
            cleaned, freed = sub_hk._clean_scratch_target(spec, ttl_days, max_files, max_size_mb)
            total_cleaned += cleaned
            total_freed += freed
        c_tmp, b_tmp = sub_hk.clean_sandbox_tmp()
        total_cleaned += c_tmp
        total_freed += b_tmp
        return (total_cleaned, total_freed)

    def _clean_sandbox_tmp_root(self, sandbox_root: Path, eff_max_age: int) -> tuple[int, int]:
        """清理單一 sandbox_tmp 根目錄下逾時殘留項目；保護尚未逾時的執行中目錄。"""
        if sandbox_root.is_symlink() or not sandbox_root.is_dir():
            return (0, 0)

        now = time.time()
        deleted_files = 0
        freed_bytes = 0

        for entry in list(sandbox_root.iterdir()):
            if entry.is_symlink():
                continue
            try:
                entry_stat = entry.stat()
            except OSError:
                continue

            if entry.is_dir():
                file_count = 0
                byte_size = 0
                newest_mtime = entry_stat.st_mtime
                for child in entry.rglob("*"):
                    if child.is_symlink():
                        continue
                    try:
                        st = child.stat()
                    except OSError:
                        continue
                    if st.st_mtime > newest_mtime:
                        newest_mtime = st.st_mtime
                    if child.is_file():
                        file_count += 1
                        byte_size += st.st_size
                if now - newest_mtime < eff_max_age:
                    continue
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    deleted_files += file_count
                    freed_bytes += byte_size
            elif entry.is_file():
                if now - entry_stat.st_mtime < eff_max_age:
                    continue
                try:
                    entry.unlink()
                    deleted_files += 1
                    freed_bytes += entry_stat.st_size
                except OSError as e:
                    log.warning("清理殘留 sandbox_tmp 檔案失敗: %s: %s", entry, e)

        try:
            if not any(sandbox_root.iterdir()):
                sandbox_root.rmdir()
        except OSError:
            pass

        return (deleted_files, freed_bytes)

    def clean_sandbox_tmp(self, max_age_sec: int | None = None) -> tuple[int, int]:
        """清理異常中止殘留的 win-low-il 暫存目錄；保護尚未逾時的執行中目錄。"""
        eff_max_age = DEFAULT_SANDBOX_TMP_STALE_SECONDS if max_age_sec is None else max(0, int(max_age_sec))
        deleted_files, freed_bytes = self._clean_sandbox_tmp_root(self.scratch_dir / "sandbox_tmp", eff_max_age)
        if not self._is_custom_scratch:
            sys_deleted, sys_freed = self._clean_sandbox_tmp_root(get_low_il_sandbox_tmp_root(), eff_max_age)
            deleted_files += sys_deleted
            freed_bytes += sys_freed
        return (deleted_files, freed_bytes)

    def clean_all_session_scratches(
        self,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理全域 ~/.pocket-agent/scratch/ 底下所有其他會話之過期暫存檔案。"""
        scratch_root_dir = user_dir() / "scratch"
        if not scratch_root_dir.is_dir():
            return (0, 0)

        total_cleaned = 0
        total_freed = 0
        try:
            current_scratch = self.scratch_dir.resolve(strict=False)
        except OSError:
            current_scratch = None

        try:
            root_resolved = scratch_root_dir.resolve(strict=False)
        except OSError:
            root_resolved = scratch_root_dir

        if current_scratch != root_resolved:
            c_fb, b_fb = self._clean_scratch_bundle(scratch_root_dir, ttl_days, max_files, max_size_mb)
            total_cleaned += c_fb
            total_freed += b_fb

        for entry in scratch_root_dir.iterdir():
            if entry.is_symlink() or not entry.is_dir() or entry.name in _RESERVED_SCRATCH_SUBDIRS:
                continue
            try:
                if current_scratch is not None and entry.resolve(strict=False) == current_scratch:
                    continue
            except OSError:
                continue

            c_sess, b_sess = self._clean_scratch_bundle(entry, ttl_days, max_files, max_size_mb)
            total_cleaned += c_sess
            total_freed += b_sess

            try:
                if not any(p.is_file() for p in entry.rglob("*")):
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass

        return (total_cleaned, total_freed)

    def clean_all_workspaces(
        self,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理舊版 ~/.pocket-agent/workspaces/ 底下殘留工作區的過期暫存與日誌（向下相容）。"""
        workspaces_root = user_dir() / "workspaces"
        if not workspaces_root.exists():
            return (0, 0)

        total_cleaned = 0
        total_freed = 0
        current_ws = None
        try:
            current_ws = self.scratch_dir.parent.resolve()
        except Exception:
            pass

        for ws in workspaces_root.iterdir():
            if not ws.is_dir():
                continue
            if current_ws and ws.resolve() == current_ws:
                continue

            ws_scratch = ws / "scratch"
            ws_log = ws / "logs"

            c_sc, b_sc = self._clean_scratch_bundle(ws_scratch, ttl_days, max_files, max_size_mb)
            sub_hk = Housekeeper(
                target_log_dir=ws_log,
                target_scratch_dir=ws_scratch,
                cwd=self.cwd,
            )
            c_log, b_log = sub_hk.clean_logs(ttl_days)
            total_cleaned += c_sc + c_log
            total_freed += b_sc + b_log

            # 若該非當前工作區清理後已完全不含任何檔案，移除空工作區骨架
            try:
                if not any(p.is_file() for p in ws.rglob("*")):
                    shutil.rmtree(ws, ignore_errors=True)
            except OSError:
                pass

        return (total_cleaned, total_freed)

    def _clean_fallback_dirs(
        self,
        ttl_days: int | None = None,
        max_files: int | None = None,
        max_size_mb: int | None = None,
    ) -> tuple[int, int]:
        """清理全域 fallback 日誌目錄（若與目前 log_dir 不同時）。"""
        _ = (max_files, max_size_mb)
        fallback_log = user_dir() / "logs"
        if not fallback_log.exists():
            return (0, 0)

        try:
            if fallback_log.resolve(strict=False) == self.log_dir.resolve(strict=False):
                return (0, 0)
        except OSError:
            pass

        sub_hk = Housekeeper(
            target_log_dir=fallback_log,
            target_scratch_dir=self.scratch_dir,
            cwd=self.cwd,
        )
        return sub_hk.clean_logs(ttl_days)

    def _collect_managed_stats(self) -> tuple[int, int]:
        """統計目前受管目錄（日誌、會話暫存與全域備份）中現存的檔案數與總位元組數。"""
        file_count = 0
        total_bytes = 0
        seen_dirs: set[Path] = set()

        def _scan_dir(directory: Path, pattern: str | None) -> None:
            nonlocal file_count, total_bytes
            if not directory.is_dir():
                return
            try:
                resolved_dir = directory.resolve(strict=False)
            except OSError:
                resolved_dir = directory
            if resolved_dir in seen_dirs:
                return
            seen_dirs.add(resolved_dir)

            entries = directory.glob(pattern) if pattern else directory.iterdir()
            for p in entries:
                if not p.is_file():
                    continue
                try:
                    total_bytes += p.stat().st_size
                    file_count += 1
                except OSError:
                    continue

        def _scan_scratch_tree(base_scratch: Path) -> None:
            nonlocal file_count, total_bytes
            for spec in _SCRATCH_TARGET_SPECS:
                _scan_dir(spec.resolve_dir(base_scratch), spec.pattern)
            sandbox_root = base_scratch / "sandbox_tmp"
            if sandbox_root.is_symlink() or not sandbox_root.is_dir():
                return
            try:
                resolved_sb = sandbox_root.resolve(strict=False)
            except OSError:
                resolved_sb = sandbox_root
            if resolved_sb in seen_dirs:
                return
            seen_dirs.add(resolved_sb)
            for p in sandbox_root.rglob("*"):
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    total_bytes += p.stat().st_size
                    file_count += 1
                except OSError:
                    continue

        _scan_scratch_tree(self.scratch_dir)
        _scan_dir(self.log_dir, None)

        if not self._is_custom_scratch:
            scratch_root_dir = user_dir() / "scratch"
            if scratch_root_dir.is_dir():
                _scan_scratch_tree(scratch_root_dir)
                for entry in scratch_root_dir.iterdir():
                    if entry.is_symlink() or not entry.is_dir() or entry.name in _RESERVED_SCRATCH_SUBDIRS:
                        continue
                    _scan_scratch_tree(entry)

        backups_dir = user_dir() / "backups"
        if backups_dir.is_dir():
            for p in backups_dir.iterdir():
                if not p.is_file():
                    continue
                if p.name == "latest_backup_map.json" or p.name.startswith(".latest_backup_map_"):
                    continue
                try:
                    total_bytes += p.stat().st_size
                    file_count += 1
                except OSError:
                    continue

        if not self._is_custom_scratch or self._custom_sessions_dir is not None:
            sess_dir = self.sessions_dir
            if sess_dir.is_dir() and not sess_dir.is_symlink():
                try:
                    resolved_sess = sess_dir.resolve(strict=False)
                except OSError:
                    resolved_sess = sess_dir
                if resolved_sess not in seen_dirs:
                    seen_dirs.add(resolved_sess)
                    for p in sess_dir.iterdir():
                        if p.is_symlink() or not p.is_file() or p.suffix not in (".json", ".tmp"):
                            continue
                        try:
                            total_bytes += p.stat().st_size
                            file_count += 1
                        except OSError:
                            continue

        if not self._is_custom_scratch:
            db_dir = user_dir() / "db"
            if db_dir.is_dir():
                for db_name in ("workspace_search_index.db", "codebase_index.db"):
                    for suffix in ("", "-wal", "-shm"):
                        idx_file = db_dir / f"{db_name}{suffix}"
                        if idx_file.is_file():
                            try:
                                total_bytes += idx_file.stat().st_size
                                file_count += 1
                            except OSError:
                                continue

        return (file_count, total_bytes)

    def _build_cleanup_pipeline(self) -> tuple[_CleanupStep, ...]:
        """建立宣告式 Housekeeping 清理管線。"""
        scratch_steps = tuple(
            _CleanupStep(
                name=f"scratch_{spec.key}",
                runner=partial(self._clean_scratch_target, spec),
            )
            for spec in _SCRATCH_TARGET_SPECS
        )
        return (
            _CleanupStep("legacy_root_logs", self._clean_legacy_root_logs_with_bytes),
            *scratch_steps,
            _CleanupStep("scratch_sandbox_tmp", self.clean_sandbox_tmp),
            _CleanupStep("logs", self.clean_logs),
            _CleanupStep("backups", self.clean_backups),
            _CleanupStep(
                "sessions",
                self.clean_sessions,
                enabled=(not self._is_custom_scratch or self._custom_sessions_dir is not None),
            ),
            _CleanupStep("all_session_scratches", self.clean_all_session_scratches),
            _CleanupStep("all_workspaces", self.clean_all_workspaces),
            _CleanupStep("fallback_dirs", self._clean_fallback_dirs),
            _CleanupStep("search_index", self.clean_search_index, enabled=not self._is_custom_scratch),
        )

    def run_cleanup(self, force: bool = False) -> dict[str, Any]:
        """執行完整 Housekeeping 維護。

        若 force 為 False 且在冷卻期內，則略過。
        """
        if not force and not self.is_enabled:
            return {"status": "disabled", "cleaned_files": 0, "freed_bytes": 0}

        with self._lock:
            if not force and self.is_in_cooldown():
                return {"status": "cooldown", "cleaned_files": 0, "freed_bytes": 0}

            total_files = 0
            total_bytes = 0
            for step in self._build_cleanup_pipeline():
                if not step.enabled:
                    continue
                cleaned, freed = step.runner()
                total_files += cleaned
                total_bytes += freed

            self.mark_executed()
            remaining_files, remaining_bytes = self._collect_managed_stats()
            eff_ttl = self.ttl_days
            eff_session_ttl = self.session_ttl_days

        res = {
            "status": "success",
            "cleaned_files": total_files,
            "freed_bytes": total_bytes,
            "freed_mb": round(total_bytes / (1024 * 1024), 2),
            "remaining_files": remaining_files,
            "remaining_bytes": remaining_bytes,
            "remaining_mb": round(remaining_bytes / (1024 * 1024), 2),
            "ttl_days": eff_ttl,
            "log_ttl_days": eff_ttl * DEFAULT_HOUSEKEEPING_LOG_TTL_MULTIPLIER,
            "session_ttl_days": eff_session_ttl,
        }
        if total_files > 0:
            log.info("Housekeeping 完成：清理 %d 個檔案，釋放 %.2f MB", total_files, res["freed_mb"])
        return res


# 全域單例
default_housekeeper = Housekeeper()
