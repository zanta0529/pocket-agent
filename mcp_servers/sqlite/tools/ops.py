"""SQLite 資料庫中繼狀態資訊與空間統計工具群組。"""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp_servers._shared import CONSTANTS, format_bytes, t, validate_positive_int
from mcp_servers.sqlite.adapter import SQLITE_ADAPTER
from mcp_servers.sqlite.tools._common import (
    is_virtual_table_sql,
    run_readonly_tool,
    truncate_text,
    validate_sqlite_object_name,
)
from mcp_servers.sqlite.tools._storage_stats import (
    DbstatAggregateStrategy,
    DbstatDetailStrategy,
    Stat1FallbackStrategy,
    StorageObjectStat,
    StorageStatsResult,
    StorageStatsStrategy,
    StorageStatsThresholds,
    collect_storage_stats,
)

SQLITE_DBSTAT_MAX_BYTES = CONSTANTS.sqlite_dbstat_max_bytes
SQLITE_DBSTAT_MIN_WARN_BYTES = CONSTANTS.sqlite_dbstat_min_warn_bytes
SQLITE_OVERFLOW_WARN_RATIO = CONSTANTS.sqlite_overflow_warn_ratio
SQLITE_INTRA_PAGE_UNUSED_WARN_RATIO = CONSTANTS.sqlite_intra_page_unused_warn_ratio

_CAPABILITY_PREFIXES = (
    "ENABLE_FTS5",
    "ENABLE_FTS4",
    "ENABLE_JSON1",
    "ENABLE_RTREE",
    "ENABLE_DBSTAT_VTAB",
    "ENABLE_GEOPOLY",
    "THREADSAFE=",
    "MAX_VARIABLE_NUMBER=",
)


def _stat_info(path: Path) -> tuple[int, str]:
    try:
        if not path.is_file():
            return 0, "N/A"
        st = path.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        return st.st_size, mtime
    except OSError:
        return 0, "N/A"


def _scalar_pragma(cursor: sqlite3.Cursor, name: str, default: Any = "") -> Any:
    try:
        row = cursor.execute(f"PRAGMA {name};").fetchone()
        return row[0] if row and row[0] is not None else default
    except Exception:
        return default


def sqlite_database_info(db_path: str = "") -> str:
    """查詢 SQLite 引擎版本、編譯能力、主檔與 WAL 容量、PRAGMA 設定與物件數量統計。"""
    sql_hint = "SQLITE_DATABASE_INFO"

    def _run(conn: sqlite3.Connection, target: str) -> str:
        cursor = conn.cursor()
        ver_row = cursor.execute("SELECT sqlite_version();").fetchone()
        version = str(ver_row[0]) if ver_row else sqlite3.sqlite_version

        main_size, mtime = _stat_info(Path(target))
        wal_size, _ = _stat_info(Path(f"{target}-wal"))
        shm_size, _ = _stat_info(Path(f"{target}-shm"))

        journal = str(_scalar_pragma(cursor, "journal_mode", "unknown")).upper()
        auto_vac_code = int(_scalar_pragma(cursor, "auto_vacuum", 0) or 0)
        auto_vacuum = {0: "NONE", 1: "FULL", 2: "INCREMENTAL"}.get(auto_vac_code, str(auto_vac_code))
        encoding = str(_scalar_pragma(cursor, "encoding", "UTF-8"))
        fk_enabled = "ON" if int(_scalar_pragma(cursor, "foreign_keys", 0) or 0) else "OFF"
        page_size = int(_scalar_pragma(cursor, "page_size", 4096) or 4096)
        page_count = int(_scalar_pragma(cursor, "page_count", 0) or 0)
        freelist = int(_scalar_pragma(cursor, "freelist_count", 0) or 0)
        user_ver = int(_scalar_pragma(cursor, "user_version", 0) or 0)
        app_id = int(_scalar_pragma(cursor, "application_id", 0) or 0)
        schema_ver = int(_scalar_pragma(cursor, "schema_version", 0) or 0)

        cursor.execute("SELECT name, type, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%';")
        counts = {"table": 0, "vtab": 0, "view": 0, "index": 0, "trigger": 0}
        for _name, obj_type, obj_sql in cursor.fetchall():
            otype = str(obj_type or "").lower()
            if otype == "table":
                if is_virtual_table_sql(obj_sql):
                    counts["vtab"] += 1
                else:
                    counts["table"] += 1
            elif otype in counts:
                counts[otype] += 1

        caps: list[str] = []
        try:
            cursor.execute("PRAGMA compile_options;")
            for (opt,) in cursor.fetchall():
                opt_str = str(opt)
                if any(opt_str.startswith(prefix) for prefix in _CAPABILITY_PREFIXES):
                    caps.append(opt_str)
        except Exception:
            pass

        SQLITE_ADAPTER.audit.log(
            "sqlite_database_info",
            sql_hint,
            target=target,
            status="OK",
            detail=f"version={version} tables={counts['table']}",
        )
        lines = [
            t("sqlite_mcp.info_header"),
            t("sqlite_mcp.info_version", version=version),
            t("sqlite_mcp.info_path", path=target),
            t(
                "sqlite_mcp.info_file_stats",
                main_size=format_bytes(main_size),
                wal_size=format_bytes(wal_size),
                shm_size=format_bytes(shm_size),
                mtime=mtime,
            ),
            t(
                "sqlite_mcp.info_pragmas",
                journal=journal,
                auto_vacuum=auto_vacuum,
                encoding=encoding,
                fk=fk_enabled,
                page_size=page_size,
                pages=page_count,
                freelist=freelist,
            ),
            t(
                "sqlite_mcp.info_versions",
                user_ver=user_ver,
                app_id=f"0x{app_id:08x}",
                schema_ver=schema_ver,
            ),
            t(
                "sqlite_mcp.info_objects",
                tables=counts["table"],
                vtabs=counts["vtab"],
                views=counts["view"],
                indexes=counts["index"],
                triggers=counts["trigger"],
            ),
            t("sqlite_mcp.info_capabilities", caps=", ".join(caps) if caps else "N/A"),
        ]
        return truncate_text("\n".join(lines))

    return run_readonly_tool(
        "sqlite_database_info",
        _run,
        sql_hint=sql_hint,
        db_path=db_path,
        allow_diagnostic_pragmas=True,
        error_key="sqlite_mcp.info_failed",
    )


def _format_storage_item_line(
    item: StorageObjectStat,
    *,
    db_total_bytes: int,
    meta: dict[str, tuple[str, str]],
    detailed: bool,
) -> str:
    pct = (item.total_bytes / max(1, db_total_bytes)) * 100.0
    otype, tbl = meta.get(item.name, (item.obj_type, item.tbl_name))
    kind_str = f"{otype} on {tbl}" if otype == "INDEX" else otype
    fill_str = ""
    if item.payload_bytes is not None and item.total_bytes > 0:
        fill_pct = (item.payload_bytes / item.total_bytes) * 100.0
        fill_str = f", Fill={fill_pct:.1f}%"

    if not detailed:
        return (
            f"- {item.name} [{kind_str}]: {format_bytes(item.total_bytes)} ({pct:.1f}%), "
            f"Pages={item.pages}, Unused={format_bytes(item.unused_bytes)}{fill_str}"
        )

    page_detail = ""
    if item.leaf_pages is not None and item.internal_pages is not None and item.overflow_pages is not None:
        page_detail = f" (Leaf={item.leaf_pages}, Internal={item.internal_pages}, Overflow={item.overflow_pages})"
    payload_str = format_bytes(item.payload_bytes) if item.payload_bytes is not None else "N/A"
    fill_part = (
        f" ({(item.payload_bytes / item.total_bytes) * 100.0:.1f}%)"
        if (item.payload_bytes is not None and item.total_bytes > 0)
        else ""
    )
    extra_parts = [
        f"Pages={item.pages}{page_detail}",
        f"Payload={payload_str}{fill_part}",
        f"Unused={format_bytes(item.unused_bytes)}",
    ]
    if item.ncell is not None:
        extra_parts.append(f"Cells={item.ncell}")
    if item.max_payload is not None:
        extra_parts.append(f"MaxPayload={format_bytes(item.max_payload)}")
    return f"- {item.name} [{kind_str}]: {format_bytes(item.total_bytes)} ({pct:.1f}%), " + ", ".join(extra_parts)


def _format_storage_stats_output(
    result: StorageStatsResult,
    *,
    clean_table: str,
    meta: dict[str, tuple[str, str]],
    detailed: bool,
) -> str:
    if result.fallback_rows is not None:
        if not result.fallback_rows:
            return t("sqlite_mcp.stats_empty")
        header = (
            t(
                "sqlite_mcp.stats_header_table",
                table=clean_table,
                count=len(result.fallback_rows),
                source=result.source_label,
            )
            if clean_table
            else t(
                "sqlite_mcp.stats_header",
                count=len(result.fallback_rows),
                source=result.source_label,
            )
        )
        lines = [header]
        for row in result.fallback_rows:
            lines.append(
                f"- {row.name}: ApproxRows={row.approx_rows}, Columns={row.col_count}, Indexes={row.idx_count}"
            )
        return truncate_text("\n".join(lines))

    if not result.items:
        return t("sqlite_mcp.stats_empty")

    header = (
        t(
            "sqlite_mcp.stats_header_table",
            table=clean_table,
            count=len(result.items),
            source=result.source_label,
        )
        if clean_table
        else t(
            "sqlite_mcp.stats_header",
            count=len(result.items),
            source=result.source_label,
        )
    )
    lines = [header]
    if result.table_index_summary is not None:
        _tbl, tbl_bytes, idx_bytes = result.table_index_summary
        ratio_pct = (idx_bytes / tbl_bytes * 100.0) if tbl_bytes > 0 else 0.0
        lines.append(
            t(
                "sqlite_mcp.stats_table_index_summary",
                table_size=format_bytes(tbl_bytes),
                index_size=format_bytes(idx_bytes),
                ratio=ratio_pct,
            )
        )

    for item in result.items:
        lines.append(
            _format_storage_item_line(
                item,
                db_total_bytes=result.db_total_bytes,
                meta=meta,
                detailed=detailed,
            )
        )

    if result.warnings:
        lines.extend(["", t("sqlite_mcp.stats_warnings_header")])
        lines.extend(f"⚠️ {w}" for w in result.warnings)

    return truncate_text("\n".join(lines))


def sqlite_table_stats(
    top_n: int = CONSTANTS.sqlite_table_stats_default_top,
    table_name: str = "",
    include_btree_detail: bool = False,
    db_path: str = "",
) -> str:
    """統計 SQLite 資料表與索引之實體頁數與空間佔比（具 500 MB 熔斷與 sqlite_stat1 降級）。

    top_n 範圍為 1～50（預設 20）；指定 table_name 可下鑽單表，include_btree_detail=True 顯示 B-Tree 頁明細。
    """
    try:
        valid_top = validate_positive_int(top_n, "top_n", max_val=CONSTANTS.sqlite_table_stats_max_top)
        clean_table = validate_sqlite_object_name(table_name, "table_name")
    except ValueError as exc:
        SQLITE_ADAPTER.audit.log(
            "sqlite_table_stats",
            f"TABLE_STATS [top_n={top_n!r} table={table_name!r}]",
            target=SQLITE_ADAPTER.current_target(db_path),
            status="BLOCKED",
            detail=str(exc),
        )
        return f"[ERROR] {exc}"

    sql_hint = f"SQLITE_TABLE_STATS [top_n={valid_top} table={clean_table!r} detail={include_btree_detail}]"

    def _run(conn: sqlite3.Connection, target: str) -> str:
        cursor = conn.cursor()
        page_size = int(_scalar_pragma(cursor, "page_size", 4096) or 4096)
        page_count = int(_scalar_pragma(cursor, "page_count", 0) or 0)
        freelist_count = int(_scalar_pragma(cursor, "freelist_count", 0) or 0)
        allocated_bytes = max(0, (page_count - freelist_count) * page_size)

        main_size, _ = _stat_info(Path(target))
        wal_size, _ = _stat_info(Path(f"{target}-wal"))
        effective_bytes = (main_size or (page_size * page_count)) + wal_size

        cursor.execute(
            "SELECT name, type, tbl_name FROM sqlite_master "
            "WHERE type IN ('table', 'index') "
            "AND (name NOT LIKE 'sqlite_%' OR name LIKE 'sqlite_autoindex_%');"
        )
        meta = {str(r[0]): (str(r[1]).upper(), str(r[2])) for r in cursor.fetchall()}

        target_names: list[str] | None = None
        real_table = ""
        if clean_table:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ? AND name NOT LIKE 'sqlite_%';",
                (clean_table,),
            )
            tbl_row = cursor.fetchone()
            if not tbl_row:
                SQLITE_ADAPTER.audit.log(
                    "sqlite_table_stats",
                    sql_hint,
                    target=target,
                    status="NOT_FOUND",
                    detail=f"not_found={clean_table}",
                )
                return t("sqlite_mcp.table_not_found", name=clean_table)
            real_table = str(tbl_row[0])
            related_indexes = sorted(
                obj_name for obj_name, (otype, tbl) in meta.items() if otype == "INDEX" and tbl == real_table
            )
            target_names = [real_table, *related_indexes]

        size_guarded = (not real_table) and (effective_bytes > SQLITE_DBSTAT_MAX_BYTES)
        strategies: list[StorageStatsStrategy]
        if size_guarded:
            strategies = [
                Stat1FallbackStrategy(
                    size_guarded=True,
                    effective_bytes=effective_bytes,
                    max_bytes=SQLITE_DBSTAT_MAX_BYTES,
                )
            ]
        elif include_btree_detail or real_table:
            strategies = [DbstatDetailStrategy(), Stat1FallbackStrategy()]
        else:
            strategies = [DbstatAggregateStrategy(), DbstatDetailStrategy(), Stat1FallbackStrategy()]

        thresholds = StorageStatsThresholds(
            min_warn_bytes=SQLITE_DBSTAT_MIN_WARN_BYTES,
            overflow_warn_ratio=SQLITE_OVERFLOW_WARN_RATIO,
            intra_page_unused_warn_ratio=SQLITE_INTRA_PAGE_UNUSED_WARN_RATIO,
        )
        result = collect_storage_stats(
            cursor,
            strategies,
            top_n=valid_top,
            target_names=target_names,
            target_table=real_table,
            meta=meta,
            db_total_bytes=allocated_bytes,
            thresholds=thresholds,
        )

        row_count = len(result.fallback_rows) if result.fallback_rows is not None else len(result.items)
        SQLITE_ADAPTER.audit.log(
            "sqlite_table_stats",
            sql_hint,
            target=target,
            status="OK",
            detail=f"source={result.audit_source} rows={row_count}",
        )
        return _format_storage_stats_output(
            result,
            clean_table=real_table,
            meta=meta,
            detailed=bool(include_btree_detail or real_table),
        )

    return run_readonly_tool(
        "sqlite_table_stats",
        _run,
        sql_hint=sql_hint,
        db_path=db_path,
        allow_diagnostic_pragmas=True,
        error_key="sqlite_mcp.stats_failed",
    )


def register(mcp: Any) -> None:
    """註冊 SQLite 中繼狀態與空間統計工具至 MCPServer。"""
    for fn in (
        sqlite_database_info,
        sqlite_table_stats,
    ):
        mcp.tool()(fn)
