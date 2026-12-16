"""SQLite 儲存空間統計策略模組（Strategy Pattern：dbstat 聚合／B-Tree 明細／sqlite_stat1 降級）。"""

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass

from mcp_servers._shared import format_bytes, t


@dataclass(frozen=True)
class StorageObjectStat:
    """單一資料表或索引的儲存空間與 B-Tree 頁級統計。"""

    name: str
    obj_type: str
    tbl_name: str
    pages: int
    total_bytes: int
    unused_bytes: int
    payload_bytes: int | None = None
    ncell: int | None = None
    max_payload: int | None = None
    leaf_pages: int | None = None
    internal_pages: int | None = None
    overflow_pages: int | None = None


@dataclass(frozen=True)
class FallbackTableRow:
    """無 dbstat 可用時的資料表結構與列數估算摘要。"""

    name: str
    approx_rows: str
    col_count: int
    idx_count: int


@dataclass(frozen=True)
class StorageStatsThresholds:
    """儲存空間膨脹與過度索引預警門檻。"""

    min_warn_bytes: int
    overflow_warn_ratio: float
    intra_page_unused_warn_ratio: float


@dataclass(frozen=True)
class StorageStatsResult:
    """儲存空間統計策略之統一輸出結果。"""

    source_label: str
    audit_source: str
    items: list[StorageObjectStat]
    db_total_bytes: int
    warnings: list[str]
    table_index_summary: tuple[str, int, int] | None = None
    fallback_rows: list[FallbackTableRow] | None = None


def build_storage_warnings(
    items: Sequence[StorageObjectStat],
    thresholds: StorageStatsThresholds,
    *,
    table_index_summary: tuple[str, int, int] | None = None,
) -> list[str]:
    """依據物件空間統計產生頁內膨脹、Overflow 頁與過度索引預警。"""
    warnings: list[str] = []
    min_bytes = thresholds.min_warn_bytes
    for item in items:
        if item.total_bytes >= min_bytes and item.total_bytes > 0:
            unused_ratio = item.unused_bytes / item.total_bytes
            if unused_ratio >= thresholds.intra_page_unused_warn_ratio:
                warnings.append(
                    t(
                        "sqlite_mcp.stats_warn_intra_bloat",
                        name=item.name,
                        unused=format_bytes(item.unused_bytes),
                        ratio=unused_ratio * 100.0,
                    )
                )
        if (
            item.overflow_pages is not None
            and item.overflow_pages > 0
            and item.total_bytes >= min_bytes
            and item.pages > 0
        ):
            overflow_ratio = item.overflow_pages / item.pages
            if overflow_ratio >= thresholds.overflow_warn_ratio:
                warnings.append(
                    t(
                        "sqlite_mcp.stats_warn_overflow",
                        name=item.name,
                        overflow_pages=item.overflow_pages,
                        ratio=overflow_ratio * 100.0,
                    )
                )

    if table_index_summary is not None:
        tbl_name, table_bytes, indexes_bytes = table_index_summary
        if table_bytes >= min_bytes and indexes_bytes > table_bytes:
            warnings.append(
                t(
                    "sqlite_mcp.stats_warn_heavy_index",
                    table=tbl_name,
                    index_size=format_bytes(indexes_bytes),
                    table_size=format_bytes(table_bytes),
                )
            )
    return warnings


def _resolve_db_total_bytes(db_total_bytes: int, items: Sequence[StorageObjectStat]) -> int:
    if db_total_bytes > 0:
        return db_total_bytes
    return max(1, sum(item.total_bytes for item in items))


def _compute_table_index_summary(
    target_table: str,
    items: Sequence[StorageObjectStat],
) -> tuple[str, int, int] | None:
    if not target_table:
        return None
    table_bytes = sum(item.total_bytes for item in items if item.name == target_table)
    indexes_bytes = sum(
        item.total_bytes for item in items if item.obj_type == "INDEX" and item.tbl_name == target_table
    )
    return (target_table, table_bytes, indexes_bytes)


class StorageStatsStrategy(ABC):
    """SQLite 儲存空間統計策略介面。"""

    @abstractmethod
    def collect(
        self,
        cursor: sqlite3.Cursor,
        *,
        top_n: int,
        target_names: Sequence[str] | None,
        target_table: str,
        meta: dict[str, tuple[str, str]],
        db_total_bytes: int,
        thresholds: StorageStatsThresholds,
    ) -> StorageStatsResult | None:
        """執行統計查詢；若目前環境不支援此策略則回傳 None 交由下一策略接手。"""


class DbstatAggregateStrategy(StorageStatsStrategy):
    """使用 SQLite 3.28+ dbstat('main', 1) C 層彙總模式進行單次快速全庫統計。"""

    def collect(
        self,
        cursor: sqlite3.Cursor,
        *,
        top_n: int,
        target_names: Sequence[str] | None,
        target_table: str,
        meta: dict[str, tuple[str, str]],
        db_total_bytes: int,
        thresholds: StorageStatsThresholds,
    ) -> StorageStatsResult | None:
        if target_names is not None:
            return None
        try:
            cursor.execute(
                "SELECT name, pageno AS pages, pgsize AS total_bytes, unused AS unused_bytes, "
                "payload AS payload_bytes, ncell, mx_payload "
                "FROM dbstat('main', 1) "
                "ORDER BY total_bytes DESC, name ASC LIMIT ?;",
                (top_n,),
            )
            rows = cursor.fetchall()
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as _:
            return None

        items: list[StorageObjectStat] = []
        for name, pages, total_b, unused_b, payload_b, ncell, mx_payload in rows:
            obj_name = str(name)
            otype, tbl = meta.get(obj_name, ("SYSTEM", obj_name))
            items.append(
                StorageObjectStat(
                    name=obj_name,
                    obj_type=otype,
                    tbl_name=tbl,
                    pages=int(pages or 0),
                    total_bytes=int(total_b or 0),
                    unused_bytes=int(unused_b or 0),
                    payload_bytes=int(payload_b or 0),
                    ncell=int(ncell or 0),
                    max_payload=int(mx_payload or 0),
                )
            )
        effective_total = _resolve_db_total_bytes(db_total_bytes, items)
        warnings = build_storage_warnings(items, thresholds)
        return StorageStatsResult(
            source_label=t("sqlite_mcp.stats_source_dbstat_agg"),
            audit_source="dbstat_agg",
            items=items,
            db_total_bytes=effective_total,
            warnings=warnings,
        )


class DbstatDetailStrategy(StorageStatsStrategy):
    """使用單次掃描 dbstat 聚合查詢取得 B-Tree 頁型別、填充率與單表索引佔比明細。"""

    def collect(
        self,
        cursor: sqlite3.Cursor,
        *,
        top_n: int,
        target_names: Sequence[str] | None,
        target_table: str,
        meta: dict[str, tuple[str, str]],
        db_total_bytes: int,
        thresholds: StorageStatsThresholds,
    ) -> StorageStatsResult | None:
        select_prefix = (
            "SELECT name, COUNT(*) AS pages, SUM(pgsize) AS total_bytes, SUM(unused) AS unused_bytes, "
            "SUM(payload) AS payload_bytes, SUM(ncell) AS total_cells, MAX(mx_payload) AS max_payload, "
            "SUM(CASE WHEN pagetype = 'leaf' THEN 1 ELSE 0 END) AS leaf_pages, "
            "SUM(CASE WHEN pagetype = 'internal' THEN 1 ELSE 0 END) AS internal_pages, "
            "SUM(CASE WHEN pagetype = 'overflow' THEN 1 ELSE 0 END) AS overflow_pages "
            "FROM dbstat "
        )
        try:
            if target_names:
                placeholders = ", ".join("?" for _ in target_names)
                sql = (
                    f"{select_prefix}WHERE name IN ({placeholders}) GROUP BY name ORDER BY total_bytes DESC, name ASC;"
                )
                cursor.execute(sql, tuple(target_names))
            else:
                sql = f"{select_prefix}GROUP BY name ORDER BY total_bytes DESC, name ASC LIMIT ?;"
                cursor.execute(sql, (top_n,))
            rows = cursor.fetchall()
        except sqlite3.OperationalError:
            return None

        items: list[StorageObjectStat] = []
        for row in rows:
            name, pages, total_b, unused_b, payload_b, ncell, mx_payload, leaf_p, internal_p, overflow_p = row
            obj_name = str(name)
            otype, tbl = meta.get(obj_name, ("SYSTEM", obj_name))
            items.append(
                StorageObjectStat(
                    name=obj_name,
                    obj_type=otype,
                    tbl_name=tbl,
                    pages=int(pages or 0),
                    total_bytes=int(total_b or 0),
                    unused_bytes=int(unused_b or 0),
                    payload_bytes=int(payload_b or 0),
                    ncell=int(ncell or 0),
                    max_payload=int(mx_payload or 0),
                    leaf_pages=int(leaf_p or 0),
                    internal_pages=int(internal_p or 0),
                    overflow_pages=int(overflow_p or 0),
                )
            )
        effective_total = _resolve_db_total_bytes(db_total_bytes, items)
        tbl_idx_summary = _compute_table_index_summary(target_table, items)
        warnings = build_storage_warnings(items, thresholds, table_index_summary=tbl_idx_summary)
        return StorageStatsResult(
            source_label=t("sqlite_mcp.stats_source_dbstat"),
            audit_source="dbstat",
            items=items,
            db_total_bytes=effective_total,
            warnings=warnings,
            table_index_summary=tbl_idx_summary,
        )


class Stat1FallbackStrategy(StorageStatsStrategy):
    """無 dbstat 可用或觸發容量熔斷時，降級讀取 sqlite_stat1 與表結構摘要。"""

    def __init__(self, *, size_guarded: bool = False, effective_bytes: int = 0, max_bytes: int = 0) -> None:
        self.size_guarded = size_guarded
        self.effective_bytes = effective_bytes
        self.max_bytes = max_bytes

    def collect(
        self,
        cursor: sqlite3.Cursor,
        *,
        top_n: int,
        target_names: Sequence[str] | None,
        target_table: str,
        meta: dict[str, tuple[str, str]],
        db_total_bytes: int,
        thresholds: StorageStatsThresholds,
    ) -> StorageStatsResult | None:
        del target_names, meta, db_total_bytes, thresholds
        stat1_rows: dict[str, str] = {}
        try:
            cursor.execute("SELECT tbl, stat FROM sqlite_stat1;")
            for tbl_name, stat_str in cursor.fetchall():
                stat1_rows.setdefault(str(tbl_name), str(stat_str or "").split(" ", 1)[0])
        except sqlite3.OperationalError:
            pass

        if target_table:
            tbl_names = [target_table]
        else:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name LIMIT ?;",
                (top_n,),
            )
            tbl_names = [str(r[0]) for r in cursor.fetchall()]

        fallback_rows: list[FallbackTableRow] = []
        for t_name in tbl_names:
            col_cnt = len(cursor.execute("SELECT name FROM pragma_table_info(?);", (t_name,)).fetchall())
            idx_cnt = len(cursor.execute("SELECT name FROM pragma_index_list(?);", (t_name,)).fetchall())
            est_rows = stat1_rows.get(t_name, "N/A (no sqlite_stat1)")
            fallback_rows.append(
                FallbackTableRow(
                    name=t_name,
                    approx_rows=est_rows,
                    col_count=col_cnt,
                    idx_count=idx_cnt,
                )
            )

        if self.size_guarded:
            source_label = t(
                "sqlite_mcp.stats_source_size_guarded",
                size=format_bytes(self.effective_bytes),
                limit=format_bytes(self.max_bytes),
            )
            audit_source = "fallback_size_guard"
        else:
            source_label = t("sqlite_mcp.stats_source_fallback")
            audit_source = "fallback"

        return StorageStatsResult(
            source_label=source_label,
            audit_source=audit_source,
            items=[],
            db_total_bytes=1,
            warnings=[],
            fallback_rows=fallback_rows,
        )


def collect_storage_stats(
    cursor: sqlite3.Cursor,
    strategies: Sequence[StorageStatsStrategy],
    *,
    top_n: int,
    target_names: Sequence[str] | None,
    target_table: str,
    meta: dict[str, tuple[str, str]],
    db_total_bytes: int,
    thresholds: StorageStatsThresholds,
) -> StorageStatsResult:
    """依序執行儲存空間統計策略，回傳第一個成功產出的結果。"""
    for strategy in strategies:
        result = strategy.collect(
            cursor,
            top_n=top_n,
            target_names=target_names,
            target_table=target_table,
            meta=meta,
            db_total_bytes=db_total_bytes,
            thresholds=thresholds,
        )
        if result is not None:
            return result
    return StorageStatsResult(
        source_label=t("sqlite_mcp.stats_source_fallback"),
        audit_source="fallback",
        items=[],
        db_total_bytes=1,
        warnings=[],
        fallback_rows=[],
    )
