"""門檻自動啟用之工作區 SQLite FTS5 Trigram 增量全文索引（Stage 1 候選預篩）。"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pocket_agent.core.cancellation import check_cancelled
from pocket_agent.system.constants import (
    DEFAULT_HOUSEKEEPING_TTL_DAYS,
    SEARCH_FTS_LAST_SEEN_TOUCH_INTERVAL_SEC,
    SEARCH_FTS_MAX_DB_SIZE_MB,
    SEARCH_FTS_MAX_FILE_BYTES,
    SEARCH_FTS_MAX_INDEXED_FILES,
    SEARCH_FTS_SYNC_BUDGET_SEC,
)
from pocket_agent.system.paths import user_dir

log = logging.getLogger("pocket-agent")

_SEARCH_INDEX_SCHEMA_VERSION = 3

_META_UPSERT_SQL = (
    "INSERT OR REPLACE INTO file_meta "
    "(path, root, rel_path, name, mtime, size, is_text, encoding, "
    "indexed_complete, last_seen, fts_rowid) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


@dataclass(frozen=True)
class ScannedFile:
    """工作區掃描結果的單一檔案中繼資料。"""

    path: Path
    root: Path
    display_path: str
    mtime: float
    size: int
    mtime_ns: int | None = None


def _resolve_mtime_ns(sf: ScannedFile) -> int:
    """取得掃描項目的原始奈秒修改時間戳，絕不從浮點秒數回推。"""
    if sf.mtime_ns is not None:
        return int(sf.mtime_ns)
    try:
        return sf.path.stat().st_mtime_ns
    except OSError:
        return -1


class SearchCandidateIndex(Protocol):
    """全文檢索候選預篩抽象介面（Adapter），隔離儲存實作細節。"""

    def sync_and_query_candidates(
        self,
        scanned_files: list[ScannedFile],
        roots: list[Path],
        query: str,
        read_text_fn: Callable[[Path], tuple[str | None, str | None]],
        *,
        allow_prune: bool = True,
    ) -> list[ScannedFile] | None: ...

    def sync_and_query_terms(
        self,
        scanned_files: list[ScannedFile],
        roots: list[Path],
        terms: list[str],
        read_text_fn: Callable[[Path], tuple[str | None, str | None]],
        *,
        allow_prune: bool = True,
    ) -> list[ScannedFile] | None: ...


def _unlink_db_with_sidecars(db_path: Path) -> int:
    """刪除 SQLite 主檔與 -wal/-shm 側車檔，回傳釋放位元組數。"""
    freed = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}") if suffix else db_path
        if not candidate.is_file():
            continue
        try:
            freed += candidate.stat().st_size
            candidate.unlink()
        except OSError:
            continue
    return freed


class WorkspaceSearchIndex:
    """SQLite FTS5 Trigram 增量索引管理器，支援多工作區與超時／配額降級。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self._explicit_db_path: Path | None = db_path
        self._trigram_unavailable: bool = False
        self._lock = threading.RLock()

    @property
    def db_path(self) -> Path:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        return user_dir() / "db" / "workspace_search_index.db"

    @db_path.setter
    def db_path(self, value: Path | None) -> None:
        self._explicit_db_path = value
        self._trigram_unavailable = False

    def _connect(self, target_db: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(target_db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current_version != _SEARCH_INDEX_SCHEMA_VERSION:
            conn.execute("DROP TABLE IF EXISTS file_content_fts")
            conn.execute("DROP TABLE IF EXISTS file_meta")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_meta (
                path TEXT PRIMARY KEY,
                root TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                name TEXT NOT NULL,
                mtime INTEGER NOT NULL,
                size INTEGER NOT NULL,
                is_text INTEGER NOT NULL,
                encoding TEXT NOT NULL,
                indexed_complete INTEGER NOT NULL,
                last_seen REAL NOT NULL,
                fts_rowid INTEGER
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_file_meta_root ON file_meta(root)")
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS file_content_fts "
            "USING fts5(path UNINDEXED, content, tokenize='trigram')"
        )
        if current_version != _SEARCH_INDEX_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {_SEARCH_INDEX_SCHEMA_VERSION}")

    def _db_total_bytes(self, target_db: Path) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{target_db}{suffix}") if suffix else target_db
            if candidate.is_file():
                try:
                    total += candidate.stat().st_size
                except OSError:
                    continue
        return total

    @staticmethod
    def _delete_entries(conn: sqlite3.Connection, entries: list[tuple[str, int | None]]) -> None:
        if not entries:
            return
        rowids_to_del = [(int(rowid),) for _p, rowid in entries if rowid is not None]
        if rowids_to_del:
            conn.executemany("DELETE FROM file_content_fts WHERE rowid = ?", rowids_to_del)
        paths_to_del = [(p,) for p, _rowid in entries]
        conn.executemany("DELETE FROM file_meta WHERE path = ?", paths_to_del)

    @staticmethod
    def _row_to_meta(
        r: tuple[Any, ...],
    ) -> tuple[int, int, int, int, float, int | None]:
        return (int(r[1]), int(r[2]), int(r[3]), int(r[4]), float(r[5]), int(r[6]) if r[6] is not None else None)

    @classmethod
    def _load_scope_meta_rows(
        cls,
        conn: sqlite3.Connection,
        roots: list[Path],
        root_strs: list[str],
    ) -> dict[str, tuple[int, int, int, int, float, int | None]]:
        """載入屬於指定 root 標籤或其路徑前綴範圍內的既有 file_meta 列。"""
        placeholders = ",".join("?" for _ in root_strs)
        clauses: list[str] = [f"root IN ({placeholders})"]
        params: list[str] = list(root_strs)
        for rp in roots:
            if rp.is_dir():
                prefix = str(rp).rstrip("\\/") + os.sep
                upper = prefix[:-1] + chr(ord(os.sep) + 1)
                clauses.append("(path >= ? AND path < ?)")
                params.extend([prefix, upper])
            else:
                clauses.append("path = ?")
                params.append(str(rp))
        rows = conn.execute(
            "SELECT path, mtime, size, is_text, indexed_complete, last_seen, fts_rowid "
            f"FROM file_meta WHERE {' OR '.join(clauses)}",
            params,
        ).fetchall()
        return {r[0]: cls._row_to_meta(r) for r in rows}

    @classmethod
    def _load_meta_rows_by_paths(
        cls,
        conn: sqlite3.Connection,
        paths_list: list[str],
    ) -> dict[str, tuple[int, int, int, int, float, int | None]]:
        """依路徑清單分批查詢既有的 file_meta 列，供跨根目錄重疊檔案複用。"""
        found: dict[str, tuple[int, int, int, int, float, int | None]] = {}
        chunk_size = 500
        for idx in range(0, len(paths_list), chunk_size):
            chunk = paths_list[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT path, mtime, size, is_text, indexed_complete, last_seen, fts_rowid "
                f"FROM file_meta WHERE path IN ({placeholders})",
                chunk,
            ).fetchall()
            for r in rows:
                found[r[0]] = cls._row_to_meta(r)
        return found

    def _sync_files_in_conn(
        self,
        conn: sqlite3.Connection,
        scanned_files: list[ScannedFile],
        roots: list[Path],
        root_strs: list[str],
        read_text_fn: Callable[[Path], tuple[str | None, str | None]],
        *,
        max_file_bytes: int,
        max_indexed_files: int,
        sync_budget_sec: float,
        allow_prune: bool = True,
    ) -> None:
        """在既有 SQLite 連線交易內執行單次增量索引同步。"""
        existing_map = self._load_scope_meta_rows(conn, roots, root_strs)

        scanned_map: dict[str, ScannedFile] = {str(sf.path): sf for sf in scanned_files}
        stale_entries = (
            [(p, meta[5]) for p, meta in existing_map.items() if p not in scanned_map] if allow_prune else []
        )
        self._delete_entries(conn, stale_entries)

        total_meta_rows = conn.execute("SELECT COUNT(*) FROM file_meta").fetchone()[0]
        has_other_roots = total_meta_rows > (len(existing_map) - len(stale_entries))
        other_root_map: dict[str, tuple[int, int, int, int, float, int | None]] = {}
        if has_other_roots:
            unmatched_paths = [p for p in scanned_map if p not in existing_map]
            if unmatched_paths:
                other_root_map = self._load_meta_rows_by_paths(conn, unmatched_paths)

        total_indexed = conn.execute(
            "SELECT COUNT(*) FROM file_meta WHERE is_text = 1 AND indexed_complete = 1"
        ).fetchone()[0]
        now_ts = time.time()
        deadline = time.monotonic() + max(0.1, float(sync_budget_sec))
        seen_to_touch: list[tuple[float, str]] = []

        for str_path, sf in scanned_map.items():
            check_cancelled()
            sf_mtime_ns = _resolve_mtime_ns(sf)
            prev = existing_map.get(str_path) or other_root_map.get(str_path)
            if (
                prev is not None
                and sf_mtime_ns >= 0
                and prev[0] == sf_mtime_ns
                and prev[1] == sf.size
                and (prev[3] == 1 or sf.size > max_file_bytes)
            ):
                if (now_ts - prev[4]) >= SEARCH_FTS_LAST_SEEN_TOUCH_INTERVAL_SEC:
                    seen_to_touch.append((now_ts, str_path))
                continue

            was_counted = prev is not None and prev[2] == 1 and prev[3] == 1
            over_limit = (
                sf.size > max_file_bytes
                or time.monotonic() > deadline
                or (total_indexed >= max_indexed_files and not was_counted)
            )
            old_fts_rowid = prev[5] if prev is not None else None

            if old_fts_rowid is not None:
                conn.execute("DELETE FROM file_content_fts WHERE rowid = ?", (old_fts_rowid,))

            if over_limit:
                conn.execute(
                    _META_UPSERT_SQL,
                    (
                        str_path,
                        str(sf.root),
                        sf.display_path,
                        sf.path.name,
                        sf_mtime_ns,
                        sf.size,
                        1,
                        "",
                        0,
                        now_ts,
                        None,
                    ),
                )
                if was_counted:
                    total_indexed = max(0, total_indexed - 1)
                continue

            try:
                text, enc = read_text_fn(sf.path)
            except OSError:
                conn.execute(
                    _META_UPSERT_SQL,
                    (
                        str_path,
                        str(sf.root),
                        sf.display_path,
                        sf.path.name,
                        sf_mtime_ns,
                        sf.size,
                        1,
                        "",
                        0,
                        now_ts,
                        None,
                    ),
                )
                if was_counted:
                    total_indexed = max(0, total_indexed - 1)
                continue
            if text is None:
                conn.execute(
                    _META_UPSERT_SQL,
                    (
                        str_path,
                        str(sf.root),
                        sf.display_path,
                        sf.path.name,
                        sf_mtime_ns,
                        sf.size,
                        0,
                        "",
                        1,
                        now_ts,
                        None,
                    ),
                )
                if was_counted:
                    total_indexed = max(0, total_indexed - 1)
                continue

            cur = conn.execute("INSERT INTO file_content_fts (path, content) VALUES (?, ?)", (str_path, text))
            new_fts_rowid = cur.lastrowid
            conn.execute(
                _META_UPSERT_SQL,
                (
                    str_path,
                    str(sf.root),
                    sf.display_path,
                    sf.path.name,
                    sf_mtime_ns,
                    sf.size,
                    1,
                    enc or "utf-8",
                    1,
                    now_ts,
                    new_fts_rowid,
                ),
            )
            if not was_counted:
                total_indexed += 1

        if seen_to_touch:
            conn.executemany("UPDATE file_meta SET last_seen = ? WHERE path = ?", seen_to_touch)

    def _sync_and_match_fts(
        self,
        scanned_files: list[ScannedFile],
        roots: list[Path],
        fts_match_expr: str,
        read_text_fn: Callable[[Path], tuple[str | None, str | None]],
        *,
        max_file_bytes: int,
        max_indexed_files: int,
        max_db_size_mb: int,
        sync_budget_sec: float,
        allow_prune: bool = True,
    ) -> list[ScannedFile] | None:
        """同步索引並執行 FTS5 MATCH 預篩（含未完整索引之補掃聯集）。"""
        root_strs = [str(r) for r in roots]
        max_db_bytes = max(1, int(max_db_size_mb)) * 1024 * 1024
        with self._lock:
            target_db = self.db_path
            if target_db.is_file() and self._db_total_bytes(target_db) > max_db_bytes:
                self.prune_stale_entries(max_size_mb=max_db_size_mb, vacuum=True)
                if target_db.is_file() and self._db_total_bytes(target_db) > max_db_bytes:
                    return None

            try:
                target_db.parent.mkdir(parents=True, exist_ok=True)
                with self._connect(target_db) as conn:
                    self._ensure_schema(conn)
                    self._sync_files_in_conn(
                        conn,
                        scanned_files,
                        roots,
                        root_strs,
                        read_text_fn,
                        max_file_bytes=max_file_bytes,
                        max_indexed_files=max_indexed_files,
                        sync_budget_sec=sync_budget_sec,
                        allow_prune=allow_prune,
                    )
                    fts_rows = conn.execute(
                        "SELECT path FROM file_content_fts WHERE file_content_fts MATCH ?",
                        (fts_match_expr,),
                    ).fetchall()
                    incomplete_rows = conn.execute(
                        "SELECT path FROM file_meta WHERE is_text = 1 AND indexed_complete = 0"
                    ).fetchall()
                    conn.commit()

                candidate_set = {r[0] for r in fts_rows} | {r[0] for r in incomplete_rows}
                return [sf for sf in scanned_files if str(sf.path) in candidate_set]
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "trigram" in msg or "no such module" in msg:
                    self._trigram_unavailable = True
                    log.warning("SQLite 環境不支援 FTS5 trigram，降級為直接掃描: %s", exc)
                else:
                    log.warning("工作區 FTS5 索引查詢失敗，降級為直接掃描: %s", exc)
                return None
            except sqlite3.Error as exc:
                log.warning("工作區 FTS5 索引異常，降級為直接掃描: %s", exc)
                return None

    def sync_and_query_candidates(
        self,
        scanned_files: list[ScannedFile],
        roots: list[Path],
        query: str,
        read_text_fn: Callable[[Path], tuple[str | None, str | None]],
        *,
        max_file_bytes: int = SEARCH_FTS_MAX_FILE_BYTES,
        max_indexed_files: int = SEARCH_FTS_MAX_INDEXED_FILES,
        max_db_size_mb: int = SEARCH_FTS_MAX_DB_SIZE_MB,
        sync_budget_sec: float = SEARCH_FTS_SYNC_BUDGET_SEC,
        allow_prune: bool = True,
    ) -> list[ScannedFile] | None:
        """增量同步並以 Trigram 預篩候選檔案；不適用或異常時回傳 None 降級 Stage 2。"""
        stripped = query.strip()
        if len(stripped) < 3 or self._trigram_unavailable or not roots:
            return None
        fts_phrase = '"' + stripped.replace('"', '""') + '"'
        return self._sync_and_match_fts(
            scanned_files,
            roots,
            fts_phrase,
            read_text_fn,
            max_file_bytes=max_file_bytes,
            max_indexed_files=max_indexed_files,
            max_db_size_mb=max_db_size_mb,
            sync_budget_sec=sync_budget_sec,
            allow_prune=allow_prune,
        )

    def sync_and_query_terms(
        self,
        scanned_files: list[ScannedFile],
        roots: list[Path],
        terms: list[str],
        read_text_fn: Callable[[Path], tuple[str | None, str | None]],
        *,
        max_file_bytes: int = SEARCH_FTS_MAX_FILE_BYTES,
        max_indexed_files: int = SEARCH_FTS_MAX_INDEXED_FILES,
        max_db_size_mb: int = SEARCH_FTS_MAX_DB_SIZE_MB,
        sync_budget_sec: float = SEARCH_FTS_SYNC_BUDGET_SEC,
        allow_prune: bool = True,
    ) -> list[ScannedFile] | None:
        """增量同步並以多關鍵字 OR 預篩候選檔案；任一詞小於 3 字元或異常時回傳 None 降級。"""
        clean_terms = [term.strip() for term in terms if term and term.strip()]
        if not clean_terms or any(len(term) < 3 for term in clean_terms) or self._trigram_unavailable or not roots:
            return None
        fts_expr = " OR ".join('"' + term.replace('"', '""') + '"' for term in clean_terms)
        return self._sync_and_match_fts(
            scanned_files,
            roots,
            fts_expr,
            read_text_fn,
            max_file_bytes=max_file_bytes,
            max_indexed_files=max_indexed_files,
            max_db_size_mb=max_db_size_mb,
            sync_budget_sec=sync_budget_sec,
            allow_prune=allow_prune,
        )

    def sync_workspace(
        self,
        scanned_files: list[ScannedFile],
        roots: list[Path],
        read_text_fn: Callable[[Path], tuple[str | None, str | None]],
        *,
        max_file_bytes: int = SEARCH_FTS_MAX_FILE_BYTES,
        max_indexed_files: int = SEARCH_FTS_MAX_INDEXED_FILES,
        max_db_size_mb: int = SEARCH_FTS_MAX_DB_SIZE_MB,
        sync_budget_sec: float = SEARCH_FTS_SYNC_BUDGET_SEC,
        allow_prune: bool = True,
    ) -> int:
        """僅同步工作區檔案至統一索引庫（供顯式同步介面使用），回傳掃描檔案數。"""
        if not roots:
            return 0
        root_strs = [str(r) for r in roots]
        max_db_bytes = max(1, int(max_db_size_mb)) * 1024 * 1024
        with self._lock:
            target_db = self.db_path
            if target_db.is_file() and self._db_total_bytes(target_db) > max_db_bytes:
                self.prune_stale_entries(max_size_mb=max_db_size_mb, vacuum=True)
            try:
                target_db.parent.mkdir(parents=True, exist_ok=True)
                with self._connect(target_db) as conn:
                    self._ensure_schema(conn)
                    self._sync_files_in_conn(
                        conn,
                        scanned_files,
                        roots,
                        root_strs,
                        read_text_fn,
                        max_file_bytes=max_file_bytes,
                        max_indexed_files=max_indexed_files,
                        sync_budget_sec=sync_budget_sec,
                        allow_prune=allow_prune,
                    )
                    conn.commit()
                return len(scanned_files)
            except sqlite3.Error as exc:
                log.warning("同步工作區索引失敗: %s", exc)
                return 0

    def prune_stale_rows(self) -> int:
        """清除磁碟已不存在之孤兒路徑列，回傳刪除列數。"""
        with self._lock:
            target_db = self.db_path
            if not target_db.is_file():
                return 0
            try:
                with self._connect(target_db) as conn:
                    self._ensure_schema(conn)
                    rows = conn.execute("SELECT path, fts_rowid FROM file_meta").fetchall()
                    stale = [(r[0], int(r[1]) if r[1] is not None else None) for r in rows if not Path(r[0]).exists()]
                    self._delete_entries(conn, stale)
                    if stale:
                        conn.commit()
                    return len(stale)
            except sqlite3.Error as exc:
                log.warning("清理搜尋索引孤兒紀錄失敗: %s", exc)
                return 0

    def prune_stale_entries(
        self,
        *,
        ttl_days: int | None = None,
        max_size_mb: int | None = None,
        vacuum: bool = False,
    ) -> tuple[int, int]:
        """依孤兒路徑、TTL 與容量配額清理索引 DB，回傳 (清理檔案數, 釋放位元組數)。"""
        with self._lock:
            target_db = self.db_path
            if not target_db.is_file():
                return (0, 0)

            before_bytes = self._db_total_bytes(target_db)
            eff_ttl = max(1, int(ttl_days)) if ttl_days is not None else DEFAULT_HOUSEKEEPING_TTL_DAYS
            ttl_cutoff = time.time() - (eff_ttl * 86400)
            eff_max_mb = max(1, int(max_size_mb)) if max_size_mb is not None else SEARCH_FTS_MAX_DB_SIZE_MB
            eff_max_bytes = eff_max_mb * 1024 * 1024

            removed_rows = 0
            try:
                with self._connect(target_db) as conn:
                    self._ensure_schema(conn)
                    rows = conn.execute("SELECT path, last_seen, fts_rowid FROM file_meta").fetchall()
                    to_delete = [
                        (r[0], int(r[2]) if r[2] is not None else None)
                        for r in rows
                        if float(r[1]) < ttl_cutoff or not Path(r[0]).exists()
                    ]
                    self._delete_entries(conn, to_delete)
                    removed_rows = len(to_delete)
                    if removed_rows:
                        conn.commit()
                    if vacuum or removed_rows >= 100:
                        conn.execute("VACUUM")
                        conn.commit()
            except sqlite3.Error as exc:
                log.warning("清理搜尋索引失敗，將重建索引庫: %s", exc)
                freed = _unlink_db_with_sidecars(target_db)
                return (1 if freed > 0 else 0, freed)

            if self._db_total_bytes(target_db) > eff_max_bytes:
                freed = _unlink_db_with_sidecars(target_db)
                return (1 if freed > 0 else 0, freed)

            freed_bytes = max(0, before_bytes - self._db_total_bytes(target_db))
            return (1 if (removed_rows > 0 and freed_bytes > 0) else 0, freed_bytes)


default_search_index = WorkspaceSearchIndex()
