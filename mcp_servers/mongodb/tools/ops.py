"""MongoDB 伺服器狀態、活動操作 ($currentOp)、複寫／分片與慢查詢唯讀診斷工具群組。"""

from typing import Any

from mcp_servers._shared import CONSTANTS, DEFAULT_REDACTION_POLICY, format_bytes, t, validate_positive_int
from mcp_servers.mongodb.adapter import MONGODB_ADAPTER
from mcp_servers.mongodb.query_guard import MONGO_QUERY_GUARD
from mcp_servers.mongodb.serializer import MONGO_SERIALIZER
from mcp_servers.mongodb.tools._common import (
    format_mongo_error,
    is_mongo_permission_error,
    run_readonly_tool,
    truncate_text,
)


def _format_uptime(seconds_raw: Any) -> str:
    try:
        secs = max(0, int(seconds_raw or 0))
    except (TypeError, ValueError) as _:
        return "-"
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, sec = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m {sec}s"
    return f"{hours}h {mins}m {sec}s"


def _get_hello_doc(client: Any) -> dict[str, Any]:
    try:
        res = client.admin.command("hello")
        return res if isinstance(res, dict) else {}
    except Exception:
        try:
            res = client.admin.command("isMaster")
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}


def mongodb_server_status(
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """唯讀查詢 MongoDB 版本、拓撲、Uptime、連線水位、WiredTiger 快取壓力與 Cursor 洩漏指標。"""

    def _run(client: Any, _target_db: str, target: str) -> str:
        build_info: dict[str, Any] = {}
        try:
            bi = client.admin.command("buildInfo")
            if isinstance(bi, dict):
                build_info = bi
        except Exception:
            pass

        hello_doc = _get_hello_doc(client)
        status_doc: dict[str, Any] = {}
        degraded = False
        try:
            ss = client.admin.command("serverStatus")
            if isinstance(ss, dict):
                status_doc = ss
        except Exception as exc:
            if not is_mongo_permission_error(exc):
                raise
            degraded = True

        version = str(status_doc.get("version") or build_info.get("version") or "-")
        process_type = str(status_doc.get("process") or ("mongos" if hello_doc.get("msg") == "isdbgrid" else "mongod"))
        if hello_doc.get("msg") == "isdbgrid":
            topology = "Sharded Cluster (mongos)"
        elif hello_doc.get("setName"):
            role = "PRIMARY" if hello_doc.get("isWritablePrimary") or hello_doc.get("ismaster") else "SECONDARY"
            topology = f"ReplicaSet ({hello_doc['setName']}, {role})"
        else:
            topology = "Standalone"

        MONGODB_ADAPTER.audit.log(
            "mongodb_server_status",
            "buildInfo / hello / serverStatus",
            target=target,
            status="OK",
            detail=f"degraded={degraded} process={process_type}",
        )

        lines = [
            "[MongoDB Server Status]",
            f"Version / Process: {version} / {process_type}",
            f"Topology: {topology}",
        ]
        if degraded:
            lines.append(t("mongodb_mcp.status_degraded"))
            return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

        storage_engine = ((status_doc.get("storageEngine") or {}).get("name")) or "-"
        uptime_str = _format_uptime(status_doc.get("uptime"))
        conns = status_doc.get("connections") or {}
        conn_cur = int(conns.get("current") or 0)
        conn_avail = int(conns.get("available") or 0)
        conn_total = conn_cur + conn_avail
        conn_pct = f" ({conn_cur / conn_total * 100:.1f}%)" if conn_total > 0 else ""

        lines.extend(
            [
                f"Storage Engine: {storage_engine}",
                f"Uptime: {uptime_str}",
                f"Connections: {conn_cur} / {conn_total}{conn_pct} (Available: {conn_avail})",
            ]
        )

        mem = status_doc.get("mem") or {}
        if mem:
            lines.append(f"Memory (MB): resident={mem.get('resident', '-')}, virtual={mem.get('virtual', '-')}")

        wt_cache = (status_doc.get("wiredTiger") or {}).get("cache") or {}
        if wt_cache:
            max_b = int(wt_cache.get("maximum bytes configured") or 0)
            cur_b = int(wt_cache.get("bytes currently in the cache") or 0)
            dirty_b = int(wt_cache.get("tracked dirty bytes in the cache") or 0)
            use_ratio = (cur_b / max_b) if max_b > 0 else 0.0
            dirty_ratio = (dirty_b / max_b) if max_b > 0 else 0.0
            lines.append(
                f"WiredTiger Cache: {format_bytes(cur_b)} / {format_bytes(max_b)} "
                f"({use_ratio * 100:.1f}%), Dirty={format_bytes(dirty_b)} ({dirty_ratio * 100:.2f}%)"
            )
            if use_ratio >= CONSTANTS.mongodb_wt_cache_warn_ratio:
                lines.append(f"⚠️ {t('mongodb_mcp.status_warn_wt_cache', ratio=use_ratio * 100)}")
            if dirty_ratio >= CONSTANTS.mongodb_wt_dirty_warn_ratio:
                lines.append(f"⚠️ {t('mongodb_mcp.status_warn_wt_dirty', ratio=dirty_ratio * 100)}")

        opcounters = status_doc.get("opcounters") or {}
        if opcounters:
            ops_str = ", ".join(
                f"{k}={opcounters.get(k, 0)}" for k in ("insert", "query", "update", "delete", "getmore", "command")
            )
            lines.append(f"Opcounters: {ops_str}")

        gl_queue = (status_doc.get("globalLock") or {}).get("currentQueue") or {}
        if gl_queue:
            lines.append(
                f"GlobalLock Queue: total={gl_queue.get('total', 0)}, "
                f"readers={gl_queue.get('readers', 0)}, writers={gl_queue.get('writers', 0)}"
            )

        open_cursors = ((status_doc.get("metrics") or {}).get("cursor") or {}).get("open") or {}
        if open_cursors:
            no_timeout = int(open_cursors.get("noTimeout") or 0)
            lines.append(f"Open Cursors: total={open_cursors.get('total', 0)}, noTimeout={no_timeout}")
            if no_timeout > 0:
                lines.append(f"⚠️ {t('mongodb_mcp.status_warn_no_timeout_cursor', count=no_timeout)}")

        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_server_status",
        _run,
        op_hint="serverStatus",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        error_key="mongodb_mcp.status_failed",
    )


def mongodb_inspect_current_ops(
    min_secs: int = 0,
    waiting_for_lock_only: bool = False,
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """唯讀查詢活動中 MongoDB 操作 ($currentOp) 與等鎖情況（指令經遮罩且限長 200 字元）。

    min_secs（秒，預設 0）過濾執行時間；waiting_for_lock_only=True 僅顯示等鎖操作。
    """
    if isinstance(min_secs, bool) or not isinstance(min_secs, int) or min_secs < 0:
        return format_mongo_error(
            "mongodb_inspect_current_ops",
            ValueError(t("mongodb_mcp.current_ops_invalid_min_secs", value=repr(min_secs))),
            op=f"min_secs={min_secs!r}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, _target_db: str, target: str) -> str:
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        match_stage: dict[str, Any] = {"active": True, "secs_running": {"$gte": min_secs}}
        if waiting_for_lock_only:
            match_stage["waitingForLock"] = True

        ops: list[dict[str, Any]] = []
        try:
            pipeline = [
                {"$currentOp": {"allUsers": True, "idleConnections": False}},
                {"$match": match_stage},
                {"$sort": {"secs_running": -1}},
                {"$limit": int(CONSTANTS.mongodb_current_op_max_rows) + 5},
            ]
            ops = list(client.admin.aggregate(pipeline, maxTimeMS=timeout_ms))
        except Exception as exc:
            if is_mongo_permission_error(exc):
                MONGODB_ADAPTER.audit.log(
                    "mongodb_inspect_current_ops",
                    "$currentOp",
                    target=target,
                    status="BLOCKED",
                    detail="permission denied",
                )
                return f"[ERROR] {t('mongodb_mcp.current_ops_permission_denied')}"
            try:
                res = client.admin.command({"currentOp": 1, "active": True, "secs_running": {"$gte": min_secs}})
                raw_inprog = res.get("inprog") or []
                ops = [
                    op
                    for op in raw_inprog
                    if isinstance(op, dict) and (not waiting_for_lock_only or op.get("waitingForLock"))
                ]
                ops.sort(key=lambda item: float(item.get("secs_running") or 0), reverse=True)
            except Exception as fallback_exc:
                if is_mongo_permission_error(fallback_exc):
                    return f"[ERROR] {t('mongodb_mcp.current_ops_permission_denied')}"
                raise

        # 排除自身 $currentOp 檢視操作並套用筆數上限
        filtered: list[dict[str, Any]] = []
        for op in ops:
            cmd = op.get("command") or {}
            if isinstance(cmd, dict) and ("$currentOp" in cmd or "currentOp" in cmd):
                continue
            filtered.append(op)
            if len(filtered) >= CONSTANTS.mongodb_current_op_max_rows:
                break

        MONGODB_ADAPTER.audit.log(
            "mongodb_inspect_current_ops",
            "$currentOp",
            target=target,
            status="OK",
            detail=f"ops={len(filtered)}",
        )
        if not filtered:
            return t("mongodb_mcp.current_ops_empty")

        lines = [t("mongodb_mcp.current_ops_header", count=len(filtered))]
        for op in filtered:
            opid = op.get("opid", "-")
            op_type = op.get("op", "-")
            ns = op.get("ns", "-")
            secs = op.get("secs_running", 0)
            wait_lock = " WAITING_LOCK" if op.get("waitingForLock") else ""
            client_addr = DEFAULT_REDACTION_POLICY.redact(str(op.get("client") or "-"))
            cmd_snip = MONGO_SERIALIZER.summarize_command(op.get("command"))
            lines.append(
                f"- opid={opid} op={op_type} ns={ns} secs={secs}s{wait_lock} client={client_addr}"
                + (f" cmd={cmd_snip}" if cmd_snip else "")
            )
        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_inspect_current_ops",
        _run,
        op_hint="$currentOp",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        error_key="mongodb_mcp.current_ops_failed",
    )


def _inspect_replica_set(client: Any, timeout_ms: int) -> list[str]:
    rs_status = client.admin.command("replSetGetStatus")
    set_name = str(rs_status.get("set") or "-")
    members = rs_status.get("members") or []
    primary_optime = None
    for m in members:
        if str(m.get("stateStr", "")).upper() == "PRIMARY":
            primary_optime = m.get("optimeDate")
            break

    lines = [
        "[MongoDB Replication Status]",
        f"ReplicaSet: {set_name}",
        "Members:",
    ]
    for m in members:
        name = DEFAULT_REDACTION_POLICY.redact(str(m.get("name") or "-"))
        state_str = str(m.get("stateStr") or "-")
        health = "UP" if m.get("health") == 1 else "DOWN"
        lag_str = ""
        m_optime = m.get("optimeDate")
        if primary_optime is not None and m_optime is not None and state_str.upper() != "PRIMARY":
            try:
                lag_sec = max(0.0, (primary_optime - m_optime).total_seconds())
                lag_str = f", lag={lag_sec:.1f}s"
            except Exception:
                pass
        sync_src = str(m.get("syncSourceHost") or "")
        sync_part = f", syncSource={DEFAULT_REDACTION_POLICY.redact(sync_src)}" if sync_src else ""
        hb_msg = str(m.get("lastHeartbeatMessage") or "").strip()
        hb_part = f", msg={DEFAULT_REDACTION_POLICY.redact(hb_msg)}" if hb_msg else ""
        lines.append(f"- {name}: state={state_str}, health={health}{lag_str}{sync_part}{hb_part}")

    # 檢視 local.oplog.rs 保留視窗
    try:
        oplog = client["local"]["oplog.rs"]
        first_cur = oplog.find({}, {"ts": 1}).sort("$natural", 1).limit(1).max_time_ms(timeout_ms)
        try:
            first_doc = next(iter(first_cur), None)
        finally:
            if hasattr(first_cur, "close"):
                first_cur.close()
        last_cur = oplog.find({}, {"ts": 1}).sort("$natural", -1).limit(1).max_time_ms(timeout_ms)
        try:
            last_doc = next(iter(last_cur), None)
        finally:
            if hasattr(last_cur, "close"):
                last_cur.close()
        if first_doc and last_doc and first_doc.get("ts") and last_doc.get("ts"):
            first_t = getattr(first_doc["ts"], "time", None)
            last_t = getattr(last_doc["ts"], "time", None)
            if isinstance(first_t, (int, float)) and isinstance(last_t, (int, float)):
                window_hours = max(0.0, (last_t - first_t) / 3600.0)
                lines.append(f"Oplog Window: {window_hours:.2f} hours")
                if window_hours < CONSTANTS.mongodb_oplog_warn_hours:
                    warn_msg = t(
                        "mongodb_mcp.repl_warn_oplog_short",
                        hours=window_hours,
                        min_hours=CONSTANTS.mongodb_oplog_warn_hours,
                    )
                    lines.append(f"⚠️ {warn_msg}")
    except Exception:
        pass
    return lines


def _inspect_sharded_cluster(client: Any, timeout_ms: int) -> list[str]:
    lines = ["[MongoDB Sharding Status]"]
    shards_res = client.admin.command("listShards")
    shards = shards_res.get("shards") or []
    lines.append(f"Shards ({len(shards)}):")
    for sh in shards:
        sid = str(sh.get("_id") or "-")
        host_s = DEFAULT_REDACTION_POLICY.redact(str(sh.get("host") or "-"))
        state_s = "active" if sh.get("state") == 1 else f"state={sh.get('state')}"
        lines.append(f"- {sid}: {host_s} ({state_s})")

    try:
        bal = client.admin.command("balancerStatus")
        lines.append(f"Balancer: mode={bal.get('mode', '-')}, inBalancerRound={bal.get('inBalancerRound', '-')}")
    except Exception:
        pass

    try:
        cfg = client["config"]
        sharded_colls = cfg["collections"].count_documents({"dropped": {"$ne": True}}, maxTimeMS=timeout_ms)
        jumbo_chunks = cfg["chunks"].count_documents({"jumbo": True}, maxTimeMS=timeout_ms)
        lines.append(f"Sharded Collections: {sharded_colls}, Jumbo Chunks: {jumbo_chunks}")
        if jumbo_chunks > 0:
            lines.append(f"⚠️ {t('mongodb_mcp.sharding_warn_jumbo', count=jumbo_chunks)}")
    except Exception:
        pass
    return lines


def mongodb_replication_and_sharding_status(
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """唯讀檢查 MongoDB Replica Set 成員狀態、延遲、Oplog 視窗或 Sharded Cluster 分片與 Jumbo Chunks。"""

    def _run(client: Any, _target_db: str, target: str) -> str:
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        hello_doc = _get_hello_doc(client)
        is_mongos = hello_doc.get("msg") == "isdbgrid"
        is_rs = bool(hello_doc.get("setName"))

        if not is_mongos and not is_rs:
            MONGODB_ADAPTER.audit.log(
                "mongodb_replication_and_sharding_status",
                "replSetGetStatus / listShards",
                target=target,
                status="OK",
                detail="standalone",
            )
            return t("mongodb_mcp.repl_not_configured")

        try:
            if is_mongos:
                lines = _inspect_sharded_cluster(client, timeout_ms)
            else:
                lines = _inspect_replica_set(client, timeout_ms)
        except Exception as exc:
            if is_mongo_permission_error(exc):
                MONGODB_ADAPTER.audit.log(
                    "mongodb_replication_and_sharding_status",
                    "replSetGetStatus / listShards",
                    target=target,
                    status="BLOCKED",
                    detail="permission denied",
                )
                return f"[ERROR] {t('mongodb_mcp.repl_permission_denied')}"
            raise

        MONGODB_ADAPTER.audit.log(
            "mongodb_replication_and_sharding_status",
            "listShards" if is_mongos else "replSetGetStatus",
            target=target,
            status="OK",
        )
        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_replication_and_sharding_status",
        _run,
        op_hint="replSetGetStatus / listShards",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        error_key="mongodb_mcp.repl_failed",
    )


def mongodb_inspect_slow_queries(
    database: str = "",
    min_millis: int = 100,
    top_n: int = CONSTANTS.mongodb_slow_query_default_top,
    mongodb_host: str = "",
    mongodb_port: str = "",
    mongodb_user: str = "",
    mongodb_password: str = "",
    mongodb_database: str = "",
    mongodb_uri: str = "",
) -> str:
    """唯讀查詢 Database Profiler 狀態與 system.profile 慢查詢紀錄（絕不啟用或修改 Profiler）。

    database 選填；min_millis（毫秒，預設 100）過濾門檻，top_n 範圍為 1～50（預設 20）。
    """
    if isinstance(min_millis, bool) or not isinstance(min_millis, int) or min_millis < 0:
        return format_mongo_error(
            "mongodb_inspect_slow_queries",
            ValueError(t("mongodb_mcp.slow_invalid_min_millis", value=repr(min_millis))),
            op=f"min_millis={min_millis!r}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )
    try:
        valid_top = validate_positive_int(top_n, "top_n", max_val=CONSTANTS.mongodb_slow_query_max_top)
        explicit_db = MONGO_QUERY_GUARD.validate_database_name(database, "database") if database.strip() else ""
    except ValueError as exc:
        return format_mongo_error(
            "mongodb_inspect_slow_queries",
            exc,
            op=f"top_n={top_n!r} database={database!r}",
            target=MONGODB_ADAPTER.format_audit_target(
                mongodb_host, mongodb_port, mongodb_user, database or mongodb_database, mongodb_uri
            ),
            status="BLOCKED",
        )

    def _run(client: Any, target_db: str, target: str) -> str:
        if not target_db:
            return f"[ERROR] {t('mongodb_mcp.database_required')}"
        timeout_ms = MONGODB_ADAPTER.get_query_timeout_ms()
        db = client[target_db]

        prof_level = None
        slow_ms = None
        try:
            prof_status = db.command({"profile": -1}, maxTimeMS=timeout_ms)
            if isinstance(prof_status, dict):
                prof_level = prof_status.get("was")
                slow_ms = prof_status.get("slowms")
        except Exception as exc:
            if is_mongo_permission_error(exc):
                return f"[ERROR] {t('mongodb_mcp.slow_permission_denied')}"

        cursor = (
            db["system.profile"]
            .find({"millis": {"$gte": min_millis}})
            .sort("millis", -1)
            .limit(valid_top)
            .max_time_ms(timeout_ms)
        )
        try:
            rows = list(cursor)
        except Exception as exc:
            if is_mongo_permission_error(exc):
                return f"[ERROR] {t('mongodb_mcp.slow_permission_denied')}"
            raise
        finally:
            cursor.close()

        MONGODB_ADAPTER.audit.log(
            "mongodb_inspect_slow_queries",
            f"system.profile db={target_db}",
            target=target,
            status="OK",
            detail=f"level={prof_level} rows={len(rows)}",
        )

        lines = [
            f"[MongoDB Slow Queries: {target_db}]",
            f"Profiler Level: {prof_level if prof_level is not None else '-'} "
            f"(slowms={slow_ms if slow_ms is not None else '-'})",
        ]
        if prof_level == 0 and not rows:
            lines.append(t("mongodb_mcp.slow_profiler_disabled"))
            return "\n".join(lines)
        if not rows:
            lines.append(t("mongodb_mcp.slow_empty", min_millis=min_millis))
            return "\n".join(lines)

        for row in rows:
            ts = row.get("ts", "-")
            op = row.get("op", "-")
            ns = row.get("ns", "-")
            millis = row.get("millis", 0)
            docs_ex = row.get("docsExamined", "-")
            keys_ex = row.get("keysExamined", "-")
            nret = row.get("nreturned", "-")
            plan = str(row.get("planSummary") or "-")
            collscan_flag = " [COLLSCAN]" if "COLLSCAN" in plan.upper() else ""
            cmd_snip = MONGO_SERIALIZER.summarize_command(row.get("command") or row.get("query"))
            lines.append(
                f"- ts={ts} op={op} ns={ns} millis={millis}ms "
                f"examined(docs={docs_ex}/keys={keys_ex}) returned={nret} plan={plan}{collscan_flag}"
                + (f" cmd={cmd_snip}" if cmd_snip else "")
            )
        return truncate_text("\n".join(lines), max_chars=CONSTANTS.max_output_chars)

    return run_readonly_tool(
        "mongodb_inspect_slow_queries",
        _run,
        op_hint=f"system.profile db={database}",
        mongodb_host=mongodb_host,
        mongodb_port=mongodb_port,
        mongodb_user=mongodb_user,
        mongodb_password=mongodb_password,
        mongodb_database=mongodb_database,
        mongodb_uri=mongodb_uri,
        explicit_db=explicit_db,
        error_key="mongodb_mcp.slow_failed",
    )


def register(mcp: Any) -> None:
    """註冊 MongoDB 伺服器狀態、活動操作、複寫／分片與慢查詢工具至 MCPServer。"""
    for fn in (
        mongodb_server_status,
        mongodb_inspect_current_ops,
        mongodb_replication_and_sharding_status,
        mongodb_inspect_slow_queries,
    ):
        mcp.tool()(fn)
