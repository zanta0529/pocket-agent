"""MongoDB 唯讀查詢（find / aggregate）與純計畫分析（queryPlanner）工具群組（Command / Registrar Pattern）。"""

import json
from typing import Any

from mcp_servers._shared import CONSTANTS, t, validate_output_format
from mcp_servers.mongodb.adapter import MONGODB_ADAPTER
from mcp_servers.mongodb.query_guard import MONGO_QUERY_GUARD
from mcp_servers.mongodb.serializer import MONGO_SERIALIZER, VALID_MONGO_OUTPUT_FORMATS
from mcp_servers.mongodb.tools._common import (
    format_mongo_error,
    parse_mongo_target,
    run_readonly_tool,
    truncate_text,
)

_VALID_EXPLAIN_TYPES = frozenset({"find", "aggregate"})


def _analyze_winning_plan(plan: Any, warnings: list[str], stages_seen: list[str], idx_names: list[str]) -> None:
    if not isinstance(plan, dict):
        return
    stage = str(plan.get("stage", "")).upper()
    if stage:
        stages_seen.append(stage)
        if stage == "COLLSCAN":
            warnings.append(f"⚠️ {t('mongodb_mcp.explain_warn_collscan')}")
        elif stage == "SORT":
            warnings.append(f"⚠️ {t('mongodb_mcp.explain_warn_sort')}")
        elif stage == "SHARD_MERGE":
            warnings.append(f"⚠️ {t('mongodb_mcp.explain_warn_shard_merge')}")
    idx_name = plan.get("indexName")
    if isinstance(idx_name, str) and idx_name and idx_name not in idx_names:
        idx_names.append(idx_name)

    for key in ("inputStage", "outerStage", "innerStage"):
        if key in plan:
            _analyze_winning_plan(plan[key], warnings, stages_seen, idx_names)
    for key in ("inputStages", "shards"):
        sub = plan.get(key)
        if isinstance(sub, list):
            for item in sub:
                _analyze_winning_plan(item, warnings, stages_seen, idx_names)
        elif isinstance(sub, dict):
            for item in sub.values():
                _analyze_winning_plan(item, warnings, stages_seen, idx_names)


def mongodb_run_find_query(
    collection: str,
    filter: str = "{}",
    projection: str = "",
    sort: str = "",
    limit: int = CONSTANTS.mongodb_find_default_limit,
    skip: int = 0,
    database: str = "",
    output_format: str = "jsonl",
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """於遠端 MongoDB 執行唯讀 find 查詢（強制 JSON 驗證、maxTimeMS 逾時與遞迴機密遮罩）。

    不確定欄位時請先呼叫 mongodb_describe_collection；filter／projection／sort 須為 JSON 字串（支援 Extended JSON）。
    output_format 支援 jsonl（預設，每行一筆）或 json（單一 JSON 封包）。
    """
    try:
        fmt = validate_output_format(output_format, allowed=VALID_MONGO_OUTPUT_FORMATS, default="jsonl")
        explicit_db, target_coll = parse_mongo_target(collection, database)
        if not target_coll:
            raise ValueError(t("mongodb_mcp.missing_collection_name"))
        safe_filter, safe_proj, sort_pairs, valid_limit, valid_skip = MONGO_QUERY_GUARD.validate_find(
            filter, projection, sort, limit, skip
        )
    except ValueError as exc:
        return format_mongo_error(
            "mongodb_run_find_query",
            exc,
            op=f"find {collection}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, target_db: str, target: str) -> str:
        if not target_db:
            return f"[ERROR] {t('mongodb_mcp.database_required')}"
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        coll = client[target_db][target_coll]
        find_kwargs: dict[str, Any] = {
            "limit": valid_limit,
            "skip": valid_skip,
            "max_time_ms": timeout_ms,
            "batch_size": 50,
        }
        if safe_proj is not None:
            find_kwargs["projection"] = safe_proj
        if sort_pairs is not None:
            find_kwargs["sort"] = sort_pairs

        cursor = coll.find(safe_filter, **find_kwargs)
        try:
            output, shown, truncated = MONGO_SERIALIZER.stream_documents(
                cursor, max_chars=CONSTANTS.max_output_chars, output_format=fmt
            )
        finally:
            if hasattr(cursor, "close"):
                cursor.close()

        MONGODB_ADAPTER.audit.log(
            "mongodb_run_find_query",
            f"find {target_db}.{target_coll} limit={valid_limit} skip={valid_skip}",
            target=target,
            status="TRUNCATED" if truncated else "OK",
            detail=f"docs={shown}",
        )
        return output

    return run_readonly_tool(
        "mongodb_run_find_query",
        _run,
        op_hint=f"find {collection}",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.query_failed",
    )


def mongodb_run_aggregate(
    collection: str,
    pipeline: str,
    limit: int = CONSTANTS.mongodb_find_default_limit,
    database: str = "",
    output_format: str = "jsonl",
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """執行階段白名單驗證的唯讀 MongoDB Aggregation Pipeline（強制 allowDiskUse=False 與自動上限）。

    pipeline 須為 JSON 陣列且僅允許唯讀階段（如 $match、$group、$project）；output_format 支援 jsonl（預設）或 json。
    """
    try:
        fmt = validate_output_format(output_format, allowed=VALID_MONGO_OUTPUT_FORMATS, default="jsonl")
        explicit_db, target_coll = parse_mongo_target(collection, database)
        if not target_coll:
            raise ValueError(t("mongodb_mcp.missing_collection_name"))
        stages = MONGO_QUERY_GUARD.validate_pipeline(pipeline)
        _, _, _, valid_limit, _ = MONGO_QUERY_GUARD.validate_find("{}", limit=limit)
        bounded_stages = MONGO_QUERY_GUARD.ensure_bounded_pipeline(stages, valid_limit)
    except ValueError as exc:
        return format_mongo_error(
            "mongodb_run_aggregate",
            exc,
            op=f"aggregate {collection}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, target_db: str, target: str) -> str:
        if not target_db:
            return f"[ERROR] {t('mongodb_mcp.database_required')}"
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        coll = client[target_db][target_coll]
        cursor = coll.aggregate(
            bounded_stages,
            allowDiskUse=False,
            maxTimeMS=timeout_ms,
            batchSize=50,
        )
        try:
            output, shown, truncated = MONGO_SERIALIZER.stream_documents(
                cursor, max_chars=CONSTANTS.max_output_chars, output_format=fmt
            )
        finally:
            if hasattr(cursor, "close"):
                cursor.close()

        MONGODB_ADAPTER.audit.log(
            "mongodb_run_aggregate",
            f"aggregate {target_db}.{target_coll} stages={len(bounded_stages)}",
            target=target,
            status="TRUNCATED" if truncated else "OK",
            detail=f"docs={shown}",
        )
        return output

    return run_readonly_tool(
        "mongodb_run_aggregate",
        _run,
        op_hint=f"aggregate {collection}",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.query_failed",
    )


def mongodb_explain_query(
    collection: str,
    query_type: str = "find",
    filter: str = "{}",
    pipeline: str = "",
    sort: str = "",
    database: str = "",
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """分析 find 或 aggregate 查詢的純查詢計畫（鎖定 queryPlanner，絕不實際掃描資料）。

    query_type 限 find（搭配 filter／sort）或 aggregate（搭配 pipeline）。
    """
    qtype_lower = (query_type or "find").strip().lower()
    if qtype_lower not in _VALID_EXPLAIN_TYPES:
        return format_mongo_error(
            "mongodb_explain_query",
            ValueError(t("mongodb_mcp.explain_invalid_type", qtype=query_type)),
            op=f"explain {collection}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    try:
        explicit_db, target_coll = parse_mongo_target(collection, database)
        if not target_coll:
            raise ValueError(t("mongodb_mcp.missing_collection_name"))
        if qtype_lower == "find":
            safe_filter, _, sort_pairs, _, _ = MONGO_QUERY_GUARD.validate_find(filter, "", sort)
            cmd_doc: dict[str, Any] = {"find": target_coll, "filter": safe_filter}
            if sort_pairs:
                cmd_doc["sort"] = dict(sort_pairs)
        else:
            stages = MONGO_QUERY_GUARD.validate_pipeline(pipeline)
            cmd_doc = {"aggregate": target_coll, "pipeline": stages, "cursor": {}}
    except ValueError as exc:
        return format_mongo_error(
            "mongodb_explain_query",
            exc,
            op=f"explain {collection}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, target_db: str, target: str) -> str:
        if not target_db:
            return f"[ERROR] {t('mongodb_mcp.database_required')}"
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        res = client[target_db].command(
            {"explain": cmd_doc, "verbosity": "queryPlanner"},
            maxTimeMS=timeout_ms,
        )

        warnings: list[str] = []
        stages_seen: list[str] = []
        idx_names: list[str] = []
        planner = res.get("queryPlanner") or {}
        if not planner and isinstance(res.get("stages"), list) and res["stages"]:
            first_stage = res["stages"][0]
            if isinstance(first_stage, dict):
                planner = (first_stage.get("$cursor") or {}).get("queryPlanner") or {}

        winning = planner.get("winningPlan") or {}
        _analyze_winning_plan(winning, warnings, stages_seen, idx_names)

        # Sharded 查詢可能在 winningPlan.shards 中包含多個子計畫
        if not winning and isinstance(planner, dict) and isinstance(planner.get("shards"), list):
            for shard_entry in planner["shards"]:
                if isinstance(shard_entry, dict):
                    _analyze_winning_plan(shard_entry.get("winningPlan"), warnings, stages_seen, idx_names)

        rejected = planner.get("rejectedPlans") or []
        if isinstance(rejected, list) and len(rejected) >= 3:
            warnings.append(f"⚠️ {t('mongodb_mcp.explain_warn_rejected', count=len(rejected))}")

        # 去重保持順序
        dedup_warnings = list(dict.fromkeys(warnings))
        MONGODB_ADAPTER.audit.log(
            "mongodb_explain_query",
            f"explain({qtype_lower}) {target_db}.{target_coll}",
            target=target,
            status="OK",
            detail=f"stages={'->'.join(stages_seen[:6])}",
        )

        safe_plan = MONGO_SERIALIZER.redact_value(planner or res)
        lines = [
            f"[MongoDB Explain (queryPlanner): {target_db}.{target_coll} ({qtype_lower})]",
            f"Plan Stages: {' -> '.join(stages_seen) if stages_seen else '-'}",
            f"Indexes Used: {', '.join(idx_names) if idx_names else '-'}",
            "",
            "[Plan Detail]",
            json.dumps(safe_plan, ensure_ascii=False, indent=2, default=str),
            "",
            t("mongodb_mcp.explain_warnings_header"),
        ]
        if dedup_warnings:
            lines.extend(dedup_warnings)
        else:
            lines.append(t("mongodb_mcp.explain_no_warnings"))
        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_explain_query",
        _run,
        op_hint=f"explain({qtype_lower}) {collection}",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.explain_failed",
    )


def register(mcp: Any) -> None:
    """註冊 MongoDB 唯讀查詢與執行計畫分析工具至 MCPServer。"""
    for fn in (mongodb_run_find_query, mongodb_run_aggregate, mongodb_explain_query):
        mcp.tool()(fn)
