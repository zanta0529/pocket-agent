"""MongoDB 零鎖定集合體檢與索引使用率 ($indexStats) 工具群組（Command / Registrar Pattern）。"""

import json
from typing import Any

from mcp_servers._shared import (
    CONSTANTS,
    find_redundant_prefix_indexes,
    format_bytes,
    t,
    truncate_health_report,
    validate_positive_int,
)
from mcp_servers.mongodb.adapter import MONGODB_ADAPTER
from mcp_servers.mongodb.query_guard import MONGO_QUERY_GUARD
from mcp_servers.mongodb.tools._common import (
    format_mongo_error,
    is_mongo_permission_error,
    parse_mongo_target,
    run_readonly_tool,
    truncate_text,
)

DB_HEALTH_MAX_TABLES = CONSTANTS.db_health_max_tables
DB_FRAGMENTATION_WARN_RATIO = CONSTANTS.db_fragmentation_warn_ratio
DB_FRAGMENTATION_MIN_FREE_BYTES = CONSTANTS.db_fragmentation_min_free_bytes


def _freeze_index_sig(val: Any) -> str:
    if not val:
        return ""
    try:
        return json.dumps(val, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return str(val)


def find_mongo_redundant_indexes(indexes: list[dict[str, Any]]) -> list[str]:
    """依索引方向、partialFilterExpression、sparse、TTL 與 collation 分組偵測冗餘前綴索引。"""
    groups: dict[tuple[str, bool, str, str], dict[str, tuple[bool, list[str]]]] = {}
    for idx in indexes:
        if idx.get("hidden"):
            continue
        key_spec = idx.get("key")
        if not isinstance(key_spec, dict) or not key_spec:
            continue
        # 僅檢查所有欄位均為方向 1 或 -1 之一般 B-Tree 索引；略過 text / 2dsphere / hashed / wildcard
        encoded_cols: list[str] = []
        is_btree = True
        for field, direction in key_spec.items():
            if isinstance(direction, bool) or direction not in (1, -1):
                is_btree = False
                break
            encoded_cols.append(f"{field}:{int(direction)}")
        if not is_btree or not encoded_cols:
            continue

        group_key = (
            _freeze_index_sig(idx.get("partialFilterExpression")),
            bool(idx.get("sparse", False)),
            str(idx.get("expireAfterSeconds", "")),
            _freeze_index_sig(idx.get("collation")),
        )
        iname = str(idx.get("name", ""))
        is_uniq = bool(idx.get("unique", False)) or iname == "_id_"
        groups.setdefault(group_key, {})[iname] = (is_uniq, encoded_cols)

    findings: list[str] = []
    for index_map in groups.values():
        findings.extend(find_redundant_prefix_indexes(index_map))
    return findings


def _fetch_coll_stats(db: Any, coll_name: str, timeout_ms: int) -> dict[str, Any]:
    try:
        rows = list(db[coll_name].aggregate([{"$collStats": {"storageStats": {}}}], maxTimeMS=timeout_ms))
        if rows and isinstance(rows[0], dict):
            return rows[0].get("storageStats") or rows[0]
    except Exception as exc:
        if is_mongo_permission_error(exc):
            raise
    res = db.command({"collStats": coll_name}, maxTimeMS=timeout_ms)
    return res if isinstance(res, dict) else {}


def _resolve_target_collections(
    client: Any,
    target_db: str,
    target_coll: str,
    timeout_ms: int,
) -> list[tuple[str, str, str]]:
    """收集待檢視之 (db_name, coll_name, coll_type) 清單，上限 DB_HEALTH_MAX_TABLES。"""
    results: list[tuple[str, str, str]] = []
    if target_db:
        db_names = [target_db]
    else:
        try:
            db_docs = list(client.list_databases(maxTimeMS=timeout_ms))
        except TypeError:
            db_docs = list(client.list_databases())
        db_names = sorted(
            str(d.get("name", "")) for d in db_docs if str(d.get("name", "")) not in MONGO_QUERY_GUARD.SYSTEM_DATABASES
        )

    for db_name in db_names:
        if len(results) >= DB_HEALTH_MAX_TABLES:
            break
        try:
            flt = {"name": target_coll} if target_coll else None
            metas = list(client[db_name].list_collections(filter=flt))
        except Exception:
            continue
        for meta in sorted(metas, key=lambda item: str(item.get("name", ""))):
            cname = str(meta.get("name", ""))
            if cname.lower().startswith("system."):
                continue
            ctype = str(meta.get("type", "collection")).lower()
            results.append((db_name, cname, ctype))
            if len(results) >= DB_HEALTH_MAX_TABLES:
                break
    return results


def mongodb_inspect_health(
    database: str = "",
    collection: str = "",
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """零鎖定體檢 MongoDB 集合空間、WiredTiger 碎片、平均文件大小、缺索引與冗餘前綴索引。

    database 與 collection 皆選填（collection 支援 coll 或 db.coll）。
    """
    try:
        explicit_db, target_coll = parse_mongo_target(collection, database)
    except ValueError as exc:
        return format_mongo_error(
            "mongodb_inspect_health",
            exc,
            op=f"database={database!r} collection={collection!r}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, target_db: str, target: str) -> str:
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        targets = _resolve_target_collections(client, target_db, target_coll, timeout_ms)
        if not targets:
            MONGODB_ADAPTER.audit.log(
                "mongodb_inspect_health",
                "inspect_health",
                target=target,
                status="NOT_FOUND",
            )
            return t("mongodb_mcp.health_no_collections")

        total_data_bytes = 0
        total_storage_bytes = 0
        total_index_bytes = 0
        total_reusable_bytes = 0
        coll_count = 0
        view_count = 0
        stats_degraded = False
        overview_lines: list[str] = []
        warnings_list: list[str] = []

        for db_name, cname, ctype in targets:
            display = cname if target_db else f"{db_name}.{cname}"
            if ctype == "view":
                view_count += 1
                overview_lines.append(f"- {display}: VIEW")
                continue

            coll_count += 1
            db = client[db_name]
            stats: dict[str, Any] = {}
            try:
                stats = _fetch_coll_stats(db, cname, timeout_ms)
            except Exception as exc:
                if is_mongo_permission_error(exc):
                    stats_degraded = True
                else:
                    stats_degraded = True

            try:
                indexes = list(db[cname].list_indexes())
            except Exception:
                indexes = []

            doc_cnt = int(stats.get("count") or 0)
            data_bytes = int(stats.get("size") or 0)
            storage_bytes = int(stats.get("storageSize") or 0)
            idx_bytes = int(stats.get("totalIndexSize") or 0)
            avg_obj = int(stats.get("avgObjSize") or 0)
            nindexes = int(stats.get("nindexes") or len(indexes))
            wt_block = (stats.get("wiredTiger") or {}).get("block-manager") or {}
            reusable_bytes = int(wt_block.get("file bytes available for reuse") or 0)

            total_data_bytes += data_bytes
            total_storage_bytes += storage_bytes
            total_index_bytes += idx_bytes
            total_reusable_bytes += reusable_bytes

            if stats:
                overview_lines.append(
                    f"- {display}: Docs={doc_cnt}, Data={format_bytes(data_bytes)}, "
                    f"Storage={format_bytes(storage_bytes)}, Index={format_bytes(idx_bytes)}, "
                    f"Reusable={format_bytes(reusable_bytes)}, Indexes={nindexes}"
                )
            else:
                overview_lines.append(f"- {display}: Indexes={nindexes} (stats unavailable)")

            if reusable_bytes >= DB_FRAGMENTATION_MIN_FREE_BYTES and storage_bytes > 0:
                frag_ratio = reusable_bytes / storage_bytes
                if frag_ratio >= DB_FRAGMENTATION_WARN_RATIO:
                    warnings_list.append(
                        t(
                            "mongodb_mcp.health_warn_fragmentation",
                            collection=display,
                            reusable=format_bytes(reusable_bytes),
                            ratio=frag_ratio * 100,
                        )
                    )

            if avg_obj >= CONSTANTS.mongodb_avg_doc_size_warn_bytes:
                warnings_list.append(
                    t(
                        "mongodb_mcp.health_warn_avg_doc_size",
                        collection=display,
                        size=format_bytes(avg_obj),
                    )
                )

            if (
                stats
                and nindexes <= 1
                and (doc_cnt >= CONSTANTS.mongodb_large_coll_min_docs or data_bytes >= DB_FRAGMENTATION_MIN_FREE_BYTES)
            ):
                warnings_list.append(t("mongodb_mcp.health_warn_no_secondary_idx", collection=display, docs=doc_cnt))

            if idx_bytes > data_bytes and idx_bytes >= DB_FRAGMENTATION_MIN_FREE_BYTES:
                warnings_list.append(
                    t(
                        "mongodb_mcp.health_warn_index_larger_than_data",
                        collection=display,
                        idx_size=format_bytes(idx_bytes),
                        data_size=format_bytes(data_bytes),
                    )
                )

            if nindexes > CONSTANTS.mongodb_max_indexes_warn:
                warnings_list.append(t("mongodb_mcp.health_warn_too_many_indexes", collection=display, count=nindexes))

            for idx in indexes:
                if idx.get("hidden"):
                    warnings_list.append(
                        t("mongodb_mcp.health_warn_hidden_idx", collection=display, index=str(idx.get("name", "")))
                    )

            for red_msg in find_mongo_redundant_indexes(indexes):
                warnings_list.append(t("mongodb_mcp.health_warn_redundant_idx", collection=display, detail=red_msg))

        MONGODB_ADAPTER.audit.log(
            "mongodb_inspect_health",
            "inspect_health",
            target=target,
            status="OK",
            detail=f"collections={coll_count} views={view_count} degraded={stats_degraded}",
        )

        scope_label = target_db or t("mongodb_mcp.health_scope_all")
        coll_suffix = t("mongodb_mcp.health_coll_suffix", collection=target_coll) if target_coll else ""
        report = [
            "[MongoDB Health Summary]",
            t("mongodb_mcp.health_summary_scope", scope=scope_label, coll_suffix=coll_suffix),
            t("mongodb_mcp.health_summary_counts", coll_count=coll_count, view_count=view_count),
            t("mongodb_mcp.health_summary_data", size=format_bytes(total_data_bytes)),
            t("mongodb_mcp.health_summary_storage", size=format_bytes(total_storage_bytes)),
            t("mongodb_mcp.health_summary_index", size=format_bytes(total_index_bytes)),
            t("mongodb_mcp.health_summary_reusable", size=format_bytes(total_reusable_bytes)),
        ]
        if stats_degraded:
            report.append(t("mongodb_mcp.health_stats_degraded"))
        report.extend(["", "[Health Warnings]"])
        if warnings_list:
            report.extend(f"⚠️ {w}" for w in warnings_list)
        else:
            report.append(t("mongodb_mcp.health_no_warnings"))
        report.extend(["", "[Collection Overview]", *overview_lines])
        return truncate_health_report(report, max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_inspect_health",
        _run,
        op_hint="inspect_health",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.health_failed",
    )


def mongodb_inspect_index_usage(
    database: str = "",
    collection: str = "",
    top_n: int = CONSTANTS.mongodb_index_usage_default_top,
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """透過 $indexStats 盤點索引使用次數與空間占用，標記零使用（Unused）次級索引。

    database 與 collection 皆選填（支援 db.coll）；top_n 範圍為 1～50（預設 20）。
    """
    try:
        valid_top = validate_positive_int(top_n, "top_n", max_val=CONSTANTS.mongodb_index_usage_max_top)
        explicit_db, target_coll = parse_mongo_target(collection, database)
    except ValueError as exc:
        return format_mongo_error(
            "mongodb_inspect_index_usage",
            exc,
            op=f"top_n={top_n!r} database={database!r}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, target_db: str, target: str) -> str:
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        targets = _resolve_target_collections(client, target_db, target_coll, timeout_ms)
        if not targets:
            return t("mongodb_mcp.health_no_collections")

        uptime_sec: int | None = None
        try:
            ss = client.admin.command("serverStatus")
            if isinstance(ss, dict) and ss.get("uptime") is not None:
                uptime_sec = int(ss["uptime"])
        except Exception:
            uptime_sec = None

        unused_entries: list[tuple[int, str, str, str]] = []
        used_entries: list[tuple[int, int, str, str]] = []
        perm_denied = False

        for db_name, cname, ctype in targets:
            if ctype == "view":
                continue
            db = client[db_name]
            display = cname if target_db else f"{db_name}.{cname}"
            idx_sizes: dict[str, int] = {}
            try:
                stats = _fetch_coll_stats(db, cname, timeout_ms)
                raw_sizes = stats.get("indexSizes") or {}
                if isinstance(raw_sizes, dict):
                    idx_sizes = {str(k): int(v or 0) for k, v in raw_sizes.items()}
            except Exception:
                pass

            try:
                stat_rows = list(db[cname].aggregate([{"$indexStats": {}}], maxTimeMS=timeout_ms))
            except Exception as exc:
                if is_mongo_permission_error(exc):
                    perm_denied = True
                    break
                continue

            for row in stat_rows:
                iname = str(row.get("name", ""))
                ops = int(((row.get("accesses") or {}).get("ops")) or 0)
                since = str(((row.get("accesses") or {}).get("since")) or "-")
                size_b = idx_sizes.get(iname, 0)
                if ops == 0 and iname != "_id_":
                    unused_entries.append((size_b, display, iname, since))
                else:
                    used_entries.append((ops, size_b, display, iname))

        if perm_denied and not unused_entries and not used_entries:
            MONGODB_ADAPTER.audit.log(
                "mongodb_inspect_index_usage",
                "$indexStats",
                target=target,
                status="BLOCKED",
                detail="permission denied",
            )
            return f"[ERROR] {t('mongodb_mcp.index_usage_permission_denied')}"

        MONGODB_ADAPTER.audit.log(
            "mongodb_inspect_index_usage",
            "$indexStats",
            target=target,
            status="OK",
            detail=f"unused={len(unused_entries)} used={len(used_entries)}",
        )

        unused_entries.sort(key=lambda item: (-item[0], item[1], item[2]))
        used_entries.sort(key=lambda item: (-item[0], -item[1]))

        lines = [
            "[MongoDB Index Usage ($indexStats)]",
            t("mongodb_mcp.index_usage_summary", unused=len(unused_entries), used=len(used_entries)),
        ]
        if uptime_sec is not None and uptime_sec < 86400:
            lines.append(f"⚠️ {t('mongodb_mcp.index_usage_low_uptime', hours=uptime_sec / 3600)}")

        lines.extend(["", f"[Unused Indexes (Top {valid_top})]"])
        if unused_entries:
            for size_b, disp, iname, since in unused_entries[:valid_top]:
                lines.append(f"- {disp}.{iname}: ops=0, size={format_bytes(size_b)}, since={since}")
        else:
            lines.append(t("mongodb_mcp.index_usage_no_unused"))

        lines.extend(["", f"[Most Active Indexes (Top {min(10, valid_top)})]"])
        if used_entries:
            for ops, size_b, disp, iname in used_entries[: min(10, valid_top)]:
                lines.append(f"- {disp}.{iname}: ops={ops}, size={format_bytes(size_b)}")
        else:
            lines.append("-")

        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_inspect_index_usage",
        _run,
        op_hint="$indexStats",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.index_usage_failed",
    )


def register(mcp: Any) -> None:
    """註冊 MongoDB 集合健康體檢與索引使用率工具至 MCPServer。"""
    for fn in (mongodb_inspect_health, mongodb_inspect_index_usage):
        mcp.tool()(fn)
