"""SQLite 資料庫空間、索引、外鍵與實體頁健康檢查工具群組。"""

import sqlite3
from pathlib import Path
from typing import Any

from mcp_servers._shared import (
    CONSTANTS,
    clean_param,
    find_redundant_prefix_indexes,
    format_bytes,
    t,
    truncate_health_report,
)
from mcp_servers.sqlite.adapter import SQLITE_ADAPTER
from mcp_servers.sqlite.tools._common import (
    collect_virtual_shadow_tables,
    is_virtual_table_sql,
    quote_sqlite_ident,
    run_readonly_tool,
    validate_sqlite_object_name,
)

SQLITE_QUICK_CHECK_MAX_BYTES = CONSTANTS.sqlite_quick_check_max_bytes
DB_HEALTH_MAX_TABLES = CONSTANTS.db_health_max_tables
DB_FRAGMENTATION_WARN_RATIO = CONSTANTS.db_fragmentation_warn_ratio
DB_FRAGMENTATION_MIN_FREE_BYTES = CONSTANTS.db_fragmentation_min_free_bytes
SQLITE_LOW_CARDINALITY_MIN_ROWS = CONSTANTS.sqlite_low_cardinality_min_rows
SQLITE_LOW_CARDINALITY_DUP_RATIO = CONSTANTS.sqlite_low_cardinality_dup_ratio


def _stat_file_bytes(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _sidecar_bytes(target: str) -> tuple[int, int, int]:
    main_path = Path(target)
    main_bytes = _stat_file_bytes(main_path)
    wal_bytes = _stat_file_bytes(Path(f"{target}-wal"))
    shm_bytes = _stat_file_bytes(Path(f"{target}-shm"))
    return main_bytes, wal_bytes, shm_bytes


def _scalar_pragma(cursor: sqlite3.Cursor, pragma_name: str, default: Any = 0) -> Any:
    try:
        row = cursor.execute(f"PRAGMA {pragma_name};").fetchone()
        return row[0] if row and row[0] is not None else default
    except Exception:
        return default


def _find_unindexed_fks(
    cursor: sqlite3.Cursor,
    table_name: str,
    pk_cols: list[str],
    covering_prefixes: list[list[str]],
) -> list[tuple[str, list[str]]]:
    """找出子表中缺少前導索引（或主鍵）涵蓋之外鍵欄位組合。"""
    effective_prefixes: list[list[str]] = [[c.lower() for c in cols] for cols in covering_prefixes if cols]
    if pk_cols:
        effective_prefixes.append([c.lower() for c in pk_cols])

    try:
        cursor.execute(
            "SELECT id, seq, [table], [from] FROM pragma_foreign_key_list(?) ORDER BY id, seq;",
            (table_name,),
        )
        fk_rows = cursor.fetchall()
    except Exception:
        return []

    grouped: dict[int, tuple[str, list[str]]] = {}
    for fk_id, _seq, parent_tbl, from_col in fk_rows:
        if from_col is None:
            continue
        fid = int(fk_id or 0)
        if fid not in grouped:
            grouped[fid] = (str(parent_tbl or ""), [])
        grouped[fid][1].append(str(from_col))

    uncovered: list[tuple[str, list[str]]] = []
    for parent_tbl, fk_cols in grouped.values():
        if not fk_cols:
            continue
        fk_sorted = sorted(c.lower() for c in fk_cols)
        k_len = len(fk_sorted)
        covered = any(len(pref) >= k_len and sorted(pref[:k_len]) == fk_sorted for pref in effective_prefixes)
        if not covered:
            uncovered.append((parent_tbl, fk_cols))
    return uncovered


def _inspect_stat1_summary(
    cursor: sqlite3.Cursor,
    regular_tables: set[str],
    non_partial_indexes: set[str],
    clean_table: str,
    effective_bytes: int,
) -> tuple[str, list[str], list[str]]:
    """分析 sqlite_stat1 統計覆蓋率與索引選擇性（純中繼資料讀取，零全表掃描）。"""
    warnings_list: list[str] = []
    selectivity_lines: list[str] = []

    has_stat1 = bool(
        cursor.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1';").fetchone()
    )
    if not has_stat1:
        if effective_bytes >= DB_FRAGMENTATION_MIN_FREE_BYTES and non_partial_indexes:
            warnings_list.append(t("sqlite_mcp.health_warn_stat1_missing"))
        return t("sqlite_mcp.health_stat1_missing"), warnings_list, selectivity_lines

    try:
        if clean_table:
            cursor.execute("SELECT tbl, idx, stat FROM sqlite_stat1 WHERE tbl = ?;", (clean_table,))
        else:
            cursor.execute("SELECT tbl, idx, stat FROM sqlite_stat1;")
        stat_rows = cursor.fetchall()
    except sqlite3.OperationalError:
        return t("sqlite_mcp.health_stat1_missing"), warnings_list, selectivity_lines

    analyzed_tables: set[str] = set()
    analyzed_indexes: set[str] = set()
    for tbl_raw, idx_raw, stat_raw in stat_rows:
        tbl_name = str(tbl_raw or "")
        if tbl_name in regular_tables:
            analyzed_tables.add(tbl_name)
        if idx_raw is None:
            continue
        idx_name = str(idx_raw)
        if idx_name not in non_partial_indexes:
            continue
        analyzed_indexes.add(idx_name)
        tokens = str(stat_raw or "").split()
        nums: list[int] = []
        for tok in tokens:
            try:
                nums.append(int(tok))
            except ValueError:
                break
        if len(nums) >= 2:
            rows_est = nums[0]
            lead_dup = max(1, nums[1])
            est_distinct = max(1, rows_est // lead_dup)
            selectivity_lines.append(
                f"- {idx_name} (on {tbl_name}): EstRows={rows_est}, LeadColAvgDup={lead_dup} (~{est_distinct} distinct)"
            )
            if rows_est >= SQLITE_LOW_CARDINALITY_MIN_ROWS and lead_dup >= rows_est * SQLITE_LOW_CARDINALITY_DUP_RATIO:
                warnings_list.append(
                    t(
                        "sqlite_mcp.health_warn_low_cardinality",
                        table=tbl_name,
                        index=idx_name,
                        rows=rows_est,
                        avg_dup=lead_dup,
                    )
                )

    missing_tables = regular_tables - analyzed_tables
    missing_indexes = non_partial_indexes - analyzed_indexes
    if missing_tables or missing_indexes:
        warnings_list.append(
            t(
                "sqlite_mcp.health_warn_stat1_stale",
                tables=len(missing_tables),
                indexes=len(missing_indexes),
            )
        )
        summary = t(
            "sqlite_mcp.health_stat1_present_partial",
            tables=len(analyzed_tables),
            indexes=len(analyzed_indexes),
            missing_tables=len(missing_tables),
            missing_indexes=len(missing_indexes),
        )
    else:
        summary = t(
            "sqlite_mcp.health_stat1_present_ok",
            tables=len(analyzed_tables),
            indexes=len(analyzed_indexes),
        )
    return summary, warnings_list, selectivity_lines


def sqlite_inspect_health(
    table_name: str = "",
    include_quick_check: bool = True,
    db_path: str = "",
) -> str:
    """巡檢 SQLite 資料庫或指定資料表的頁面空間、WAL、碎片率、主鍵／索引、外鍵與統計資訊。

    table_name 留空時巡檢全庫；資料庫與 WAL 合計超過 500 MB 時自動略過實體頁掃描。
    """
    try:
        clean_table = validate_sqlite_object_name(table_name, "table_name")
    except ValueError as exc:
        SQLITE_ADAPTER.audit.log(
            "sqlite_inspect_health",
            f"HEALTH_CHECK [table={table_name!r}]",
            target=SQLITE_ADAPTER.current_target(db_path),
            status="BLOCKED",
            detail=str(exc),
        )
        return f"[ERROR] {exc}"

    sql_context = f"HEALTH_CHECK [table={clean_table!r}]"

    def _run(conn: sqlite3.Connection, target: str) -> str:
        cursor = conn.cursor()
        page_size = int(_scalar_pragma(cursor, "page_size", 4096) or 4096)
        page_count = int(_scalar_pragma(cursor, "page_count", 0) or 0)
        freelist_count = int(_scalar_pragma(cursor, "freelist_count", 0) or 0)
        journal_mode = str(_scalar_pragma(cursor, "journal_mode", "unknown")).upper()
        auto_vacuum_code = int(_scalar_pragma(cursor, "auto_vacuum", 0) or 0)
        encoding = str(_scalar_pragma(cursor, "encoding", "UTF-8"))
        auto_vacuum_str = {0: "NONE", 1: "FULL", 2: "INCREMENTAL"}.get(auto_vacuum_code, str(auto_vacuum_code))

        total_bytes = page_size * page_count
        free_bytes = page_size * freelist_count
        used_bytes = max(0, total_bytes - free_bytes)
        file_bytes, wal_bytes, shm_bytes = _sidecar_bytes(target)
        effective_bytes = (file_bytes or total_bytes) + wal_bytes

        if clean_table:
            cursor.execute(
                "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?;",
                (clean_table,),
            )
        else:
            cursor.execute(
                "SELECT name, type, sql FROM sqlite_master "
                "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
                "ORDER BY type, name LIMIT ?;",
                (int(DB_HEALTH_MAX_TABLES),),
            )
        objects = cursor.fetchall()
        if not objects:
            if clean_table:
                SQLITE_ADAPTER.audit.log(
                    "sqlite_inspect_health",
                    sql_context,
                    target=target,
                    status="NOT_FOUND",
                    detail=f"not_found={clean_table}",
                )
                return t("sqlite_mcp.table_not_found", name=clean_table)
            SQLITE_ADAPTER.audit.log(
                "sqlite_inspect_health", sql_context, target=target, status="OK", detail="tables=0"
            )
            return t("sqlite_mcp.tables_empty")

        virtual_tables, shadow_tables = collect_virtual_shadow_tables(objects)
        table_count = 0
        vtab_count = 0
        view_count = 0
        overview_lines: list[str] = []
        warnings_list: list[str] = []
        regular_tables: set[str] = set()
        non_partial_indexes: set[str] = set()

        if free_bytes >= DB_FRAGMENTATION_MIN_FREE_BYTES and total_bytes > 0:
            frag_ratio = free_bytes / total_bytes
            if frag_ratio >= DB_FRAGMENTATION_WARN_RATIO:
                warnings_list.append(
                    t("sqlite_mcp.health_warn_frag", free=format_bytes(free_bytes), ratio=frag_ratio * 100)
                )
        if wal_bytes >= DB_FRAGMENTATION_MIN_FREE_BYTES:
            warnings_list.append(t("sqlite_mcp.health_warn_wal_large", wal_size=format_bytes(wal_bytes)))

        for obj_name, obj_type, _obj_sql in objects:
            t_name = str(obj_name)
            t_type = str(obj_type or "table").lower()
            if t_type == "view":
                view_count += 1
                overview_lines.append(f"- {t_name}: VIEW")
                continue
            if t_name in virtual_tables:
                vtab_count += 1
                overview_lines.append(f"- {t_name}: VIRTUAL TABLE")
                continue
            if t_name in shadow_tables:
                overview_lines.append(f"- {t_name}: VIRTUAL SHADOW")
                continue

            table_count += 1
            regular_tables.add(t_name)
            cursor.execute("SELECT name, type, [notnull], dflt_value, pk FROM pragma_table_info(?);", (t_name,))
            cols = cursor.fetchall()
            pk_pairs = sorted(
                ((int(c[4] or 0), str(c[0])) for c in cols if int(c[4] or 0) > 0),
                key=lambda item: item[0],
            )
            pk_cols = [name for _ord, name in pk_pairs]
            has_pk = bool(pk_cols)

            idx_map: dict[str, tuple[bool, list[str]]] = {}
            covering_prefixes: list[list[str]] = []
            idx_total = 0
            try:
                cursor.execute("SELECT name, [unique], origin, partial FROM pragma_index_list(?);", (t_name,))
                idx_rows = cursor.fetchall()
                idx_total = len(idx_rows)
                for idx_row in idx_rows:
                    iname = str(idx_row[0])
                    is_uniq = bool(idx_row[1])
                    is_partial = bool(idx_row[3]) if len(idx_row) > 3 else False
                    if is_partial:
                        continue
                    non_partial_indexes.add(iname)
                    cursor.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno;", (iname,))
                    raw_cols = [r[0] for r in cursor.fetchall()]
                    if raw_cols and all(c is not None for c in raw_cols):
                        col_names = [str(c) for c in raw_cols]
                        idx_map[iname] = (is_uniq, col_names)
                        covering_prefixes.append(col_names)
            except Exception:
                pass

            pk_str = "PK=Yes" if has_pk else "PK=No"
            overview_lines.append(f"- {t_name}: Columns={len(cols)}, {pk_str}, Indexes={idx_total}")
            if not has_pk:
                warnings_list.append(t("sqlite_mcp.health_warn_missing_pk", table=t_name))
            for red_msg in find_redundant_prefix_indexes(idx_map):
                warnings_list.append(t("sqlite_mcp.health_warn_redundant_idx", table=t_name, msg=red_msg))
            for parent_tbl, fk_cols in _find_unindexed_fks(cursor, t_name, pk_cols, covering_prefixes):
                warnings_list.append(
                    t(
                        "sqlite_mcp.health_warn_unindexed_fk",
                        table=t_name,
                        cols=", ".join(fk_cols),
                        parent=parent_tbl,
                    )
                )

        stat1_summary, stat1_warnings, selectivity_lines = _inspect_stat1_summary(
            cursor,
            regular_tables,
            non_partial_indexes,
            clean_table,
            effective_bytes,
        )
        warnings_list.extend(stat1_warnings)

        scan_skipped = effective_bytes > SQLITE_QUICK_CHECK_MAX_BYTES
        limit_str = format_bytes(SQLITE_QUICK_CHECK_MAX_BYTES)
        size_str = format_bytes(effective_bytes)
        fk_summary = t("sqlite_mcp.health_fk_check_ok")
        quick_check_summary = t("sqlite_mcp.health_quick_check_disabled")

        if scan_skipped:
            fk_summary = t("sqlite_mcp.health_fk_check_skipped_size", size=size_str, limit=limit_str)
            quick_check_summary = t("sqlite_mcp.health_quick_check_skipped_size", size=size_str, limit=limit_str)
        else:
            try:
                fk_violations = 0
                if clean_table:
                    real_name = str(objects[0][0])
                    real_type = str(objects[0][1] or "table").lower()
                    if real_type == "table" and real_name not in virtual_tables and real_name not in shadow_tables:
                        cursor.execute(f"PRAGMA foreign_key_check({quote_sqlite_ident(real_name)});")
                        rows = cursor.fetchmany(int(CONSTANTS.sqlite_fk_check_max_violations))
                    else:
                        rows = []
                else:
                    cursor.execute("PRAGMA foreign_key_check;")
                    rows = cursor.fetchmany(int(CONSTANTS.sqlite_fk_check_max_violations))

                for violation in rows:
                    if len(violation) >= 4:
                        fk_violations += 1
                        warnings_list.append(
                            t(
                                "sqlite_mcp.health_warn_fk",
                                table=violation[0],
                                rowid=violation[1],
                                parent=violation[2],
                                fkid=violation[3],
                            )
                        )
                if fk_violations:
                    fk_summary = t("sqlite_mcp.health_fk_check_found", count=fk_violations)
            except Exception as fk_err:
                fk_summary = t("sqlite_mcp.health_fk_check_failed", error=fk_err)

            if include_quick_check:
                try:
                    max_errs = int(CONSTANTS.sqlite_quick_check_max_errors)
                    cursor.execute(f"PRAGMA quick_check({max_errs});")
                    qc_msgs = [str(r[0]) for r in cursor.fetchall() if r and r[0] is not None]
                    if qc_msgs == ["ok"] or (len(qc_msgs) == 1 and qc_msgs[0].lower() == "ok"):
                        quick_check_summary = t("sqlite_mcp.health_quick_check_ok")
                    else:
                        quick_check_summary = t("sqlite_mcp.health_quick_check_issues", count=len(qc_msgs))
                        for msg in qc_msgs[:max_errs]:
                            warnings_list.append(t("sqlite_mcp.health_warn_integrity", mode="quick_check", msg=msg))
                except Exception as qc_err:
                    quick_check_summary = t("sqlite_mcp.health_quick_check_failed", error=qc_err)

        SQLITE_ADAPTER.audit.log(
            "sqlite_inspect_health",
            sql_context,
            target=target,
            status="OK",
            detail=f"tables={table_count} vtabs={vtab_count} views={view_count}",
        )

        path_line = f"{t('sqlite_mcp.health_path_label')}: {target}"
        if clean_table:
            path_line += f" / {t('sqlite_mcp.health_table_label')}: {clean_table}"

        report: list[str] = [
            t("sqlite_mcp.health_header"),
            path_line,
            t("sqlite_mcp.health_counts", tables=table_count, vtabs=vtab_count, views=view_count),
            t(
                "sqlite_mcp.health_capacity",
                total=format_bytes(total_bytes),
                used=format_bytes(used_bytes),
                free=format_bytes(free_bytes),
                page_size=page_size,
                pages=page_count,
            ),
        ]
        if wal_bytes or shm_bytes:
            report.append(
                t("sqlite_mcp.health_sidecar_sizes", wal=format_bytes(wal_bytes), shm=format_bytes(shm_bytes))
            )
        report.extend(
            [
                t(
                    "sqlite_mcp.health_engine",
                    journal=journal_mode,
                    auto_vacuum=auto_vacuum_str,
                    encoding=encoding,
                ),
                f"{t('sqlite_mcp.health_label_fk_check')}: {fk_summary}",
                f"{t('sqlite_mcp.health_label_quick_check')}: {quick_check_summary}",
                f"{t('sqlite_mcp.health_label_stat1')}: {stat1_summary}",
                "",
                t("sqlite_mcp.health_warnings_header"),
            ]
        )
        if warnings_list:
            report.extend(f"⚠️ {w}" for w in warnings_list)
        elif scan_skipped:
            report.append(t("sqlite_mcp.health_no_warnings_scan_skipped"))
        else:
            report.append(t("sqlite_mcp.health_no_warnings"))

        report.extend(["", t("sqlite_mcp.health_overview_header")])
        report.extend(overview_lines)
        if selectivity_lines:
            report.extend(["", t("sqlite_mcp.health_stat1_section_header")])
            report.extend(selectivity_lines)
        return truncate_health_report(report, max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "sqlite_inspect_health",
        _run,
        sql_hint=sql_context,
        db_path=db_path,
        allow_diagnostic_pragmas=True,
        error_key="sqlite_mcp.health_failed",
    )


def sqlite_check_integrity(
    table_name: str = "",
    check_mode: str = "quick",
    include_fk_check: bool = True,
    db_path: str = "",
) -> str:
    """執行 SQLite 資料庫或單一資料表之實體與索引完整性檢查（受 500 MB 容量上限保護）。

    check_mode 支援 quick（預設）或 full；涉及較重磁碟 I/O，日常健檢建議優先使用 sqlite_inspect_health。
    """
    clean_mode = clean_param(check_mode).lower() or "quick"
    if clean_mode not in ("quick", "full"):
        err = t("sqlite_mcp.integrity_invalid_mode", mode=check_mode)
        SQLITE_ADAPTER.audit.log(
            "sqlite_check_integrity",
            f"INTEGRITY_CHECK [mode={check_mode!r}]",
            target=SQLITE_ADAPTER.current_target(db_path),
            status="BLOCKED",
            detail=err,
        )
        return f"[ERROR] {err}"

    try:
        clean_table = validate_sqlite_object_name(table_name, "table_name")
    except ValueError as exc:
        SQLITE_ADAPTER.audit.log(
            "sqlite_check_integrity",
            f"INTEGRITY_CHECK [table={table_name!r}]",
            target=SQLITE_ADAPTER.current_target(db_path),
            status="BLOCKED",
            detail=str(exc),
        )
        return f"[ERROR] {exc}"

    pragma_base = "quick_check" if clean_mode == "quick" else "integrity_check"
    sql_context = f"PRAGMA {pragma_base} [table={clean_table!r}]"

    def _run(conn: sqlite3.Connection, target: str) -> str:
        cursor = conn.cursor()
        file_bytes, wal_bytes, _ = _sidecar_bytes(target)
        effective_bytes = file_bytes + wal_bytes
        if effective_bytes > SQLITE_QUICK_CHECK_MAX_BYTES:
            SQLITE_ADAPTER.audit.log(
                "sqlite_check_integrity",
                sql_context,
                target=target,
                status="SKIPPED",
                detail=f"size={effective_bytes}",
            )
            return "\n".join(
                [
                    t("sqlite_mcp.integrity_header"),
                    f"{t('sqlite_mcp.health_path_label')}: {target}",
                    t(
                        "sqlite_mcp.integrity_skipped_size",
                        size=format_bytes(effective_bytes),
                        limit=format_bytes(SQLITE_QUICK_CHECK_MAX_BYTES),
                    ),
                ]
            )

        real_table = ""
        if clean_table:
            cursor.execute(
                "SELECT name, type, sql FROM sqlite_master WHERE type = 'table' AND name = ?;",
                (clean_table,),
            )
            row = cursor.fetchone()
            if not row or is_virtual_table_sql(row[2]):
                SQLITE_ADAPTER.audit.log(
                    "sqlite_check_integrity",
                    sql_context,
                    target=target,
                    status="NOT_FOUND",
                    detail=f"not_found={clean_table}",
                )
                return t("sqlite_mcp.table_not_found", name=clean_table)
            real_table = str(row[0])

        max_errs = int(CONSTANTS.sqlite_quick_check_max_errors)
        if real_table:
            try:
                cursor.execute(f"PRAGMA {pragma_base}({quote_sqlite_ident(real_table)});")
            except sqlite3.OperationalError:
                return f"[ERROR] {t('sqlite_mcp.integrity_single_table_unsupported', pragma=pragma_base)}"
        else:
            cursor.execute(f"PRAGMA {pragma_base}({max_errs});")

        msgs = [str(r[0]) for r in cursor.fetchall() if r and r[0] is not None]
        is_ok = msgs == ["ok"] or (len(msgs) == 1 and msgs[0].lower() == "ok")

        lines: list[str] = [
            t("sqlite_mcp.integrity_header"),
            f"{t('sqlite_mcp.health_path_label')}: {target}",
            f"{t('sqlite_mcp.integrity_mode_label')}: {clean_mode.upper()} (PRAGMA {pragma_base})",
            t("sqlite_mcp.integrity_scope_table", table=real_table)
            if real_table
            else t("sqlite_mcp.integrity_scope_all"),
        ]
        if is_ok:
            lines.append(t("sqlite_mcp.integrity_ok", pragma=pragma_base))
        else:
            lines.append(t("sqlite_mcp.integrity_issues", pragma=pragma_base, count=len(msgs)))
            lines.extend(f"- {m}" for m in msgs[:max_errs])

        if include_fk_check:
            if real_table:
                cursor.execute(f"PRAGMA foreign_key_check({quote_sqlite_ident(real_table)});")
            else:
                cursor.execute("PRAGMA foreign_key_check;")
            fk_rows = cursor.fetchmany(int(CONSTANTS.sqlite_fk_check_max_violations))
            if fk_rows:
                fk_found = t("sqlite_mcp.health_fk_check_found", count=len(fk_rows))
                lines.append(f"{t('sqlite_mcp.health_label_fk_check')}: {fk_found}")
                for violation in fk_rows:
                    if len(violation) >= 4:
                        warn_msg = t(
                            "sqlite_mcp.health_warn_fk",
                            table=violation[0],
                            rowid=violation[1],
                            parent=violation[2],
                            fkid=violation[3],
                        )
                        lines.append(f"⚠️ {warn_msg}")
            else:
                lines.append(f"{t('sqlite_mcp.health_label_fk_check')}: {t('sqlite_mcp.health_fk_check_ok')}")

        SQLITE_ADAPTER.audit.log(
            "sqlite_check_integrity",
            sql_context,
            target=target,
            status="OK" if is_ok else "ISSUES",
            detail=f"mode={clean_mode} ok={is_ok}",
        )
        return truncate_health_report(lines, max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "sqlite_check_integrity",
        _run,
        sql_hint=sql_context,
        db_path=db_path,
        allow_diagnostic_pragmas=True,
        error_key="sqlite_mcp.integrity_failed",
    )


def register(mcp: Any) -> None:
    """註冊 SQLite 健康與完整性檢查工具至 MCPServer。"""
    for fn in (
        sqlite_inspect_health,
        sqlite_check_integrity,
    ):
        mcp.tool()(fn)
