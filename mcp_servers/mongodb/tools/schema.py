"""MongoDB 結構探查、索引定義與抽樣 Schema 推斷工具群組（Command / Registrar Pattern）。"""

import json
from typing import Any

from mcp_servers._shared import (
    CONSTANTS,
    DEFAULT_REDACTION_POLICY,
    SENSITIVE_COL_RE,
    clean_param,
    format_bytes,
    t,
)
from mcp_servers.mongodb.adapter import MONGODB_ADAPTER
from mcp_servers.mongodb.query_guard import MONGO_QUERY_GUARD
from mcp_servers.mongodb.serializer import MONGO_SERIALIZER
from mcp_servers.mongodb.tools._common import (
    format_mongo_error,
    is_mongo_permission_error,
    parse_mongo_target,
    run_readonly_tool,
    truncate_text,
)


def _list_database_docs(client: Any, timeout_ms: int) -> list[dict[str, Any]]:
    try:
        return list(client.list_databases(maxTimeMS=timeout_ms))
    except TypeError:
        return list(client.list_databases())


def _infer_bson_type(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "double"
    if isinstance(val, str):
        return "string"
    if isinstance(val, dict):
        return "object"
    if isinstance(val, list):
        return "array"
    if isinstance(val, (bytes, bytearray, memoryview)) or hasattr(val, "subtype"):
        return "binData"
    return type(val).__name__


def _collect_field_stats(
    obj: Any,
    stats: dict[str, set[str]],
    counts: dict[str, int],
    *,
    prefix: str = "",
    depth: int = 0,
    seen_in_doc: set[str] | None = None,
) -> None:
    if depth > CONSTANTS.mongodb_max_query_depth or not isinstance(obj, dict):
        return
    doc_seen = seen_in_doc if seen_in_doc is not None else set()
    for key, val in obj.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        stats.setdefault(path, set()).add(_infer_bson_type(val))
        if path not in doc_seen:
            counts[path] = counts.get(path, 0) + 1
            doc_seen.add(path)
        if isinstance(val, dict):
            _collect_field_stats(val, stats, counts, prefix=path, depth=depth + 1, seen_in_doc=doc_seen)
        elif isinstance(val, list) and val:
            elem_path = f"{path}[]"
            elem_types: set[str] = set()
            for item in val[:5]:
                elem_types.add(_infer_bson_type(item))
                if isinstance(item, dict):
                    _collect_field_stats(item, stats, counts, prefix=elem_path, depth=depth + 1, seen_in_doc=doc_seen)
            stats.setdefault(elem_path, set()).update(elem_types)


def _format_collection_entry(meta: dict[str, Any]) -> str:
    name = str(meta.get("name", ""))
    ctype = str(meta.get("type", "collection")).lower()
    opts = meta.get("options") or {}
    tags: list[str] = []
    if ctype == "view":
        tags.append("VIEW")
    elif ctype == "timeseries" or "timeseries" in opts:
        tags.append("TIMESERIES")
    if opts.get("capped"):
        tags.append("CAPPED")
    suffix = f" ({', '.join(tags)})" if tags else ""
    return f"{name}{suffix}"


def mongodb_list_databases(
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """列出遠端 MongoDB 伺服器上目前帳號可見的資料庫清單與磁碟占用容量。

    若帳號缺少 listDatabases 權限，可直接於其他工具明確指定 database 參數。
    """

    def _run(client: Any, _target_db: str, target: str) -> str:
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        try:
            dbs = _list_database_docs(client, timeout_ms)
        except Exception as exc:
            if is_mongo_permission_error(exc):
                MONGODB_ADAPTER.audit.log(
                    "mongodb_list_databases",
                    "listDatabases",
                    target=target,
                    status="BLOCKED",
                    detail="permission denied",
                )
                return f"[ERROR] {t('mongodb_mcp.permission_denied_list_dbs')}"
            raise

        MONGODB_ADAPTER.audit.log(
            "mongodb_list_databases",
            "listDatabases",
            target=target,
            status="OK",
            detail=f"databases={len(dbs)}",
        )
        if not dbs:
            return t("mongodb_mcp.no_databases")

        lines: list[str] = []
        for db_info in sorted(dbs, key=lambda d: str(d.get("name", ""))):
            name = str(db_info.get("name", ""))
            size_str = format_bytes(db_info.get("sizeOnDisk"))
            sys_tag = " [system]" if name in MONGO_QUERY_GUARD.SYSTEM_DATABASES else ""
            lines.append(f"- {name} ({size_str}){sys_tag}")
        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_list_databases",
        _run,
        op_hint="listDatabases",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        error_key="mongodb_mcp.list_dbs_failed",
    )


def mongodb_list_collections(
    database: str = "",
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """列出 MongoDB 資料庫中的集合清單（含 VIEW／TIMESERIES／CAPPED 標記）。

    database 留空時嘗試列出所有非系統資料庫之集合。
    """
    explicit_db = clean_param(database)
    if explicit_db:
        try:
            explicit_db = MONGO_QUERY_GUARD.validate_database_name(explicit_db, "database")
        except ValueError as exc:
            return format_mongo_error(
                "mongodb_list_collections",
                exc,
                op=f"database={database!r}",
                target=MONGODB_ADAPTER.format_audit_target(
                    mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
                ),
                status="BLOCKED",
            )

    def _run(client: Any, target_db: str, target: str) -> str:
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        if target_db:
            db = client[target_db]
            colls = [c for c in db.list_collections() if not str(c.get("name", "")).lower().startswith("system.")]
            MONGODB_ADAPTER.audit.log(
                "mongodb_list_collections",
                f"listCollections db={target_db}",
                target=target,
                status="OK",
                detail=f"collections={len(colls)}",
            )
            if not colls:
                return t("mongodb_mcp.no_collections")
            lines = [_format_collection_entry(c) for c in sorted(colls, key=lambda item: str(item.get("name", "")))]
            return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

        try:
            db_docs = _list_database_docs(client, timeout_ms)
        except Exception as exc:
            if is_mongo_permission_error(exc):
                return f"[ERROR] {t('mongodb_mcp.database_required')}"
            raise

        db_names = sorted(
            str(d.get("name", "")) for d in db_docs if str(d.get("name", "")) not in MONGO_QUERY_GUARD.SYSTEM_DATABASES
        )
        lines = []
        max_items = CONSTANTS.db_health_max_tables
        for db_name in db_names:
            if len(lines) >= max_items:
                break
            try:
                colls = list(client[db_name].list_collections())
            except Exception:
                continue
            for meta in sorted(colls, key=lambda item: str(item.get("name", ""))):
                cname = str(meta.get("name", ""))
                if cname.lower().startswith("system."):
                    continue
                lines.append(f"{db_name}.{_format_collection_entry(meta)}")
                if len(lines) >= max_items:
                    break

        MONGODB_ADAPTER.audit.log(
            "mongodb_list_collections",
            "listCollections all",
            target=target,
            status="OK",
            detail=f"collections={len(lines)}",
        )
        if not lines:
            return t("mongodb_mcp.no_collections")
        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_list_collections",
        _run,
        op_hint="listCollections",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.list_colls_failed",
    )


def mongodb_describe_collection(
    collection: str,
    database: str = "",
    sample_size: int = CONSTANTS.mongodb_schema_sample_default,
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """顯示 MongoDB 集合選項、索引定義與有界抽樣型別分布（絕不回傳原始文件值）。

    collection 支援 coll 或 db.coll；sample_size（0～500）控制抽樣推斷筆數，設為 0 僅檢視索引。
    """
    if (
        isinstance(sample_size, bool)
        or not isinstance(sample_size, int)
        or sample_size < 0
        or sample_size > CONSTANTS.mongodb_schema_sample_max
    ):
        return format_mongo_error(
            "mongodb_describe_collection",
            ValueError(
                t(
                    "mongodb_mcp.invalid_sample_size",
                    value=repr(sample_size),
                    max_val=CONSTANTS.mongodb_schema_sample_max,
                )
            ),
            op=f"sample_size={sample_size!r}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    try:
        explicit_db, target_coll = parse_mongo_target(collection, database)
        if not target_coll:
            raise ValueError(t("mongodb_mcp.missing_collection_name"))
    except ValueError as exc:
        return format_mongo_error(
            "mongodb_describe_collection",
            exc,
            op=f"collection={collection!r} database={database!r}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, target_db: str, target: str) -> str:
        if not target_db:
            return f"[ERROR] {t('mongodb_mcp.database_required')}"

        db = client[target_db]
        meta_list = list(db.list_collections(filter={"name": target_coll}))
        if not meta_list:
            MONGODB_ADAPTER.audit.log(
                "mongodb_describe_collection",
                f"{target_db}.{target_coll}",
                target=target,
                status="NOT_FOUND",
            )
            return t("mongodb_mcp.collection_not_found", collection=f"{target_db}.{target_coll}")

        meta = meta_list[0]
        ctype = str(meta.get("type", "collection")).lower()
        opts = meta.get("options") or {}
        coll = db[target_coll]

        indexes: list[dict[str, Any]] = []
        if ctype != "view":
            try:
                indexes = list(coll.list_indexes())
            except Exception:
                indexes = []

        sampled_count = 0
        field_types: dict[str, set[str]] = {}
        field_counts: dict[str, int] = {}
        if sample_size > 0:
            timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
            cursor = coll.find({}, limit=sample_size, max_time_ms=timeout_ms)
            try:
                for doc in cursor:
                    sampled_count += 1
                    _collect_field_stats(doc, field_types, field_counts)
            finally:
                cursor.close()

        MONGODB_ADAPTER.audit.log(
            "mongodb_describe_collection",
            f"describe {target_db}.{target_coll}",
            target=target,
            status="OK",
            detail=f"indexes={len(indexes)} sampled={sampled_count}",
        )

        lines = [
            f"[MongoDB Collection: {target_db}.{target_coll}]",
            f"Type: {ctype}",
        ]
        if opts.get("viewOn"):
            lines.append(f"viewOn: {opts.get('viewOn')}")
        if opts.get("capped"):
            lines.append(f"Capped: True (size={format_bytes(opts.get('size'))}, max={opts.get('max', '-')})")
        if opts.get("timeseries"):
            ts_info = MONGO_SERIALIZER.redact_value(opts["timeseries"])
            lines.append(f"Timeseries: {json.dumps(ts_info, ensure_ascii=False)}")
        if opts.get("validator"):
            val_safe = MONGO_SERIALIZER.redact_value(opts["validator"])
            lines.append(
                f"Validator ({opts.get('validationLevel', '-')}/{opts.get('validationAction', '-')}): "
                f"{json.dumps(val_safe, ensure_ascii=False)}"
            )

        lines.extend(["", f"[Indexes ({len(indexes)})]"])
        if indexes:
            for idx in indexes:
                iname = str(idx.get("name", ""))
                key_spec = idx.get("key") or {}
                key_str = ", ".join(f"{k}: {v}" for k, v in key_spec.items())
                flags: list[str] = []
                if idx.get("unique"):
                    flags.append("unique")
                if idx.get("sparse"):
                    flags.append("sparse")
                if idx.get("hidden"):
                    flags.append("hidden")
                if "expireAfterSeconds" in idx:
                    flags.append(f"TTL={idx['expireAfterSeconds']}s")
                if idx.get("partialFilterExpression"):
                    pf_safe = DEFAULT_REDACTION_POLICY.redact(
                        json.dumps(MONGO_SERIALIZER.redact_value(idx["partialFilterExpression"]), ensure_ascii=False)
                    )
                    flags.append(f"partial={pf_safe}")
                flag_txt = f" [{', '.join(flags)}]" if flags else ""
                lines.append(f"- {iname}: {{{key_str}}}{flag_txt}")
        else:
            lines.append(t("mongodb_mcp.describe_no_indexes"))

        lines.extend(["", f"[Inferred Schema (sampled={sampled_count})]"])
        if sampled_count == 0:
            lines.append(t("mongodb_mcp.describe_no_sample"))
        else:
            for fpath in sorted(field_types):
                types_str = " | ".join(sorted(field_types[fpath]))
                cnt = field_counts.get(fpath)
                pct_str = f" ({cnt / sampled_count * 100:.1f}%)" if cnt is not None else ""
                leaf = fpath.rsplit(".", 1)[-1].removesuffix("[]")
                sens_tag = " [SENSITIVE_FIELD]" if SENSITIVE_COL_RE.search(leaf) else ""
                lines.append(f"- {fpath} -> {types_str}{pct_str}{sens_tag}")

        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_describe_collection",
        _run,
        op_hint=f"describe {collection}",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.describe_failed",
    )


def register(mcp: Any) -> None:
    """註冊 MongoDB 結構探查工具至 MCPServer。"""
    for fn in (mongodb_list_databases, mongodb_list_collections, mongodb_describe_collection):
        mcp.tool()(fn)
