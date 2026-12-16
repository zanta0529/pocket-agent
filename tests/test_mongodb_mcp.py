from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from mcp_servers import mongodb_mcp
from mcp_servers._shared import ConnAuthError
from mcp_servers.mongodb import adapter as mongo_adapter
from mcp_servers.mongodb import query_guard as mongo_guard
from mcp_servers.mongodb import serializer as mongo_serializer
from mcp_servers.mongodb.tools import health as mongo_health_tools


@pytest.fixture(autouse=True)
def _clean_mongo_env_and_cache(monkeypatch, tmp_path):
    mongo_adapter.MONGODB_ADAPTER.clear_cache()
    monkeypatch.setenv("POCKET_AGENT_LOG_FILE", str(tmp_path / "agent.log"))
    for key in (
        "MONGODB_HOST",
        "MONGODB_PORT",
        "MONGODB_USER",
        "MONGODB_PASSWORD",
        "MONGODB_DATABASE",
        "MONGODB_URI",
        "MONGODB_AUTH_SOURCE",
        "MONGODB_AUTH_MECHANISM",
        "MONGODB_REPLICA_SET",
        "MONGODB_READ_PREFERENCE",
        "MONGODB_DIRECT_CONNECTION",
        "MONGODB_ALLOW_NO_AUTH",
        "MONGODB_CONNECT_TIMEOUT",
        "MONGODB_QUERY_TIMEOUT_MS",
        "MONGODB_TLS",
        "MONGODB_TLS_CA",
        "MONGODB_TLS_ALLOW_INVALID_CERTS",
    ):
        monkeypatch.delenv(key, raising=False)


def _set_full_mongo_env(monkeypatch):
    monkeypatch.setenv("MONGODB_HOST", "10.10.20.40")
    monkeypatch.setenv("MONGODB_PORT", "27017")
    monkeypatch.setenv("MONGODB_USER", "readonly_user")
    monkeypatch.setenv("MONGODB_PASSWORD", "MongoSecret!2026")
    monkeypatch.setenv("MONGODB_DATABASE", "app_db")


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self.closed = False

    def sort(self, *_args, **_kwargs):
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def max_time_ms(self, _ms):
        return self

    def __iter__(self):
        return iter(self._docs)

    def close(self):
        self.closed = True


def _make_fake_client(*, databases=None, collections=None, indexes=None, docs=None):
    client = MagicMock()
    db_map = {}

    def _get_db(name):
        if name not in db_map:
            db = MagicMock()
            coll_map = {}

            def _get_coll(cname):
                if cname not in coll_map:
                    coll = MagicMock()
                    coll.list_indexes.return_value = list(indexes or [])
                    coll.find.side_effect = lambda *_a, **_kw: _FakeCursor(docs or [])
                    coll.aggregate.return_value = []
                    coll_map[cname] = coll
                return coll_map[cname]

            db.__getitem__.side_effect = _get_coll
            db.list_collections.return_value = list(collections or [])
            db_map[name] = db
        return db_map[name]

    client.__getitem__.side_effect = _get_db
    client.admin = _get_db("admin")
    client.admin.command.return_value = {"ok": 1}
    client.list_databases.return_value = list(databases or [])
    return client


def test_query_guard_allows_safe_find_and_pipeline():
    flt, proj, sort_pairs, limit, skip = mongo_guard.MONGO_QUERY_GUARD.validate_find(
        '{"status": "active", "created_at": {"$gte": {"$date": "2026-01-01T00:00:00Z"}}}',
        '{"name": 1, "email": 1}',
        '{"created_at": -1}',
        limit=25,
        skip=10,
    )
    assert flt["status"] == "active"
    assert isinstance(flt["created_at"]["$gte"], datetime)
    assert proj == {"name": 1, "email": 1}
    assert sort_pairs == [("created_at", -1)]
    assert limit == 25
    assert skip == 10

    stages = mongo_guard.MONGO_QUERY_GUARD.validate_pipeline(
        '[{"$match": {"status": "paid"}}, {"$group": {"_id": "$currency", "total": {"$sum": "$amount"}}}]'
    )
    bounded = mongo_guard.MONGO_QUERY_GUARD.ensure_bounded_pipeline(stages, 50)
    assert bounded[-1] == {"$limit": 50}


@pytest.mark.parametrize(
    "bad_pipeline",
    [
        "[]",
        "{}",
        '[{"$out": "stolen"}]',
        '[{"$merge": {"into": "stolen"}}]',
        '[{"$changeStream": {}}]',
        '[{"$currentOp": {}}]',
        '[{"$match": {"$where": "this.a > 1"}}]',
        '[{"$project": {"x": {"$function": {"body": "function(){}", "args": [], "lang": "js"}}}}]',
        '[{"$group": {"_id": "$k", "x": {"$accumulator": {"init": "function(){}"}}}}]',
        '[{"$lookup": {"from": "orders", "pipeline": [{"$out": "evil"}], "as": "o"}}]',
        '[{"$unionWith": {"coll": "orders", "pipeline": [{"$merge": "evil"}]}}]',
        '[{"$facet": {"branch1": [{"$match": {"$where": "1==1"}}]}}]',
        '[{"$lookup": {"from": "system.users", "localField": "u", "foreignField": "_id", "as": "u"}}]',
        '[{"$sample": {"size": 9999}}]',
    ],
)
def test_query_guard_blocks_unsafe_pipelines(bad_pipeline):
    with pytest.raises(ValueError):
        mongo_guard.MONGO_QUERY_GUARD.validate_pipeline(bad_pipeline)


def test_query_guard_blocks_depth_regex_and_skip():
    deep: dict = {"a": 1}
    for _ in range(15):
        deep = {"nested": deep}
    import json

    with pytest.raises(ValueError):
        mongo_guard.MONGO_QUERY_GUARD.validate_find(json.dumps(deep))

    long_rx = json.dumps({"name": {"$regex": "a" * 501}})
    with pytest.raises(ValueError):
        mongo_guard.MONGO_QUERY_GUARD.validate_find(long_rx)

    with pytest.raises(ValueError):
        mongo_guard.MONGO_QUERY_GUARD.validate_find("{}", skip=200_000)


def test_serializer_redacts_nested_secrets_binary_and_truncates():
    doc = {
        "_id": "abc",
        "profile": {
            "username": "alice",
            "password": {"hash": "123", "salt": "xyz"},
            "api_key": "sk-secret",
        },
        "notes": "connect to mongodb://admin:SuperSecret@10.0.0.1:27017/db",
        "payload": b"\x00\x01\x02\x03",
    }
    formatted = mongo_serializer.MONGO_SERIALIZER.format_document(doc)
    assert '"password": "[REDACTED]"' in formatted
    assert '"api_key": "[REDACTED]"' in formatted
    assert "SuperSecret" not in formatted
    assert "mongodb://[REDACTED]@10.0.0.1:27017/db" in formatted
    assert "<Binary len=4>" in formatted

    cursor = _FakeCursor([{"idx": i, "val": "x" * 200} for i in range(50)])
    out, shown, truncated = mongo_serializer.MONGO_SERIALIZER.stream_documents(cursor, max_chars=700)
    assert truncated is True
    assert shown < 50
    assert len(out) <= 700


def test_adapter_auth_failure_clears_cache_and_uri_tls_validation(monkeypatch, tmp_path):
    _set_full_mongo_env(monkeypatch)
    fake_pymongo = MagicMock()
    fake_client = MagicMock()
    fake_client.admin.command.side_effect = RuntimeError("Authentication failed")
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        with pytest.raises(ConnAuthError):
            mongo_adapter.MONGODB_ADAPTER.connect()
    assert mongo_adapter.MONGODB_ADAPTER.cache.get("MONGODB_HOST") == ""

    monkeypatch.setenv("MONGODB_TLS_CA", str(tmp_path / "missing_ca.pem"))
    with pytest.raises(ConnAuthError):
        mongo_adapter.MONGODB_ADAPTER.connect()


def test_adapter_supports_uri_and_no_auth(monkeypatch):
    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://cluster0.example.net/analytics")
    monkeypatch.setenv("MONGODB_USER", "reader")
    monkeypatch.setenv("MONGODB_PASSWORD", "Secret!123")
    fake_pymongo = MagicMock()
    fake_client = _make_fake_client()
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        client, default_db = mongo_adapter.MONGODB_ADAPTER.connect()
    assert client is fake_client
    assert default_db == "analytics"
    assert "Secret!123" not in mongo_adapter.MONGODB_ADAPTER.format_audit_target()


def test_schema_tools_list_and_describe_no_raw_values(monkeypatch):
    _set_full_mongo_env(monkeypatch)
    fake_client = _make_fake_client(
        databases=[
            {"name": "admin", "sizeOnDisk": 40960},
            {"name": "app_db", "sizeOnDisk": 1048576},
        ],
        collections=[
            {"name": "orders", "type": "collection", "options": {}},
            {"name": "v_orders", "type": "view", "options": {"viewOn": "orders"}},
            {"name": "metrics", "type": "timeseries", "options": {"timeseries": {"timeField": "ts"}}},
        ],
        indexes=[
            {"name": "_id_", "key": {"_id": 1}},
            {"name": "idx_email", "key": {"email": 1}, "unique": True},
        ],
        docs=[
            {"_id": "1", "email": "secret_user@example.com", "password": "MyRawPassword!"},
            {"_id": "2", "email": "other@example.com", "age": 30},
        ],
    )
    fake_pymongo = MagicMock()
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        dbs_out = mongodb_mcp.mongodb_list_databases()
        colls_out = mongodb_mcp.mongodb_list_collections("app_db")
        desc_out = mongodb_mcp.mongodb_describe_collection("orders", sample_size=10)
        desc_zero = mongodb_mcp.mongodb_describe_collection("orders", sample_size=0)

    assert "app_db" in dbs_out
    assert "admin (40.00 KB) [system]" in dbs_out
    assert "orders" in colls_out
    assert "v_orders (VIEW)" in colls_out
    assert "metrics (TIMESERIES)" in colls_out
    assert "idx_email: {email: 1} [unique]" in desc_out
    assert "password -> string (50.0%) [SENSITIVE_FIELD]" in desc_out
    assert "secret_user@example.com" not in desc_out
    assert "MyRawPassword!" not in desc_out
    assert "sampled=0" in desc_zero


def test_query_and_explain_tools(monkeypatch):
    _set_full_mongo_env(monkeypatch)
    fake_client = _make_fake_client(
        docs=[{"_id": 1, "name": "item", "api_token": "tok-123"}],
    )
    fake_client["app_db"]["orders"].aggregate.return_value = _FakeCursor([{"_id": "USD", "total": 100}])
    fake_client["app_db"].command.return_value = {
        "queryPlanner": {
            "winningPlan": {
                "stage": "SORT",
                "inputStage": {"stage": "COLLSCAN"},
            },
            "rejectedPlans": [{}, {}, {}],
        }
    }
    fake_pymongo = MagicMock()
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        find_out = mongodb_mcp.mongodb_run_find_query("orders", '{"status": "ok"}')
        agg_out = mongodb_mcp.mongodb_run_aggregate("orders", '[{"$match": {"status": "ok"}}]')
        exp_out = mongodb_mcp.mongodb_explain_query("orders", query_type="find", filter='{"status": "ok"}')

    assert '"api_token": "[REDACTED]"' in find_out
    assert '"total": 100' in agg_out
    fake_client["app_db"]["orders"].aggregate.assert_called_once()
    assert fake_client["app_db"]["orders"].aggregate.call_args.kwargs["allowDiskUse"] is False
    cmd_arg = fake_client["app_db"].command.call_args[0][0]
    assert cmd_arg["verbosity"] == "queryPlanner"
    assert "COLLSCAN" in exp_out
    assert "SORT" in exp_out
    assert "rejectedPlans" in exp_out


def test_find_mongo_redundant_indexes_respects_direction_and_partial():
    indexes = [
        {"name": "_id_", "key": {"_id": 1}},
        {"name": "idx_a_1", "key": {"a": 1}},
        {"name": "idx_a_1_b_1", "key": {"a": 1, "b": 1}},
        {"name": "idx_a_desc", "key": {"a": -1}},
        {"name": "idx_a_partial", "key": {"a": 1}, "partialFilterExpression": {"active": True}},
        {"name": "idx_a_hidden", "key": {"a": 1}, "hidden": True},
        {"name": "idx_text", "key": {"title": "text"}},
    ]
    findings = mongo_health_tools.find_mongo_redundant_indexes(indexes)
    assert len(findings) == 1
    assert "idx_a_1" in findings[0]
    assert "idx_a_desc" not in findings[0]
    assert "idx_a_partial" not in findings[0]


def test_health_and_index_usage_tools(monkeypatch):
    _set_full_mongo_env(monkeypatch)
    fake_client = _make_fake_client(
        collections=[{"name": "events", "type": "collection", "options": {}}],
        indexes=[
            {"name": "_id_", "key": {"_id": 1}},
            {"name": "idx_unused", "key": {"user_id": 1}, "hidden": True},
        ],
    )
    events_coll = fake_client["app_db"]["events"]
    events_coll.aggregate.side_effect = [
        [
            {
                "storageStats": {
                    "count": 20000,
                    "size": 50 * 1024 * 1024,
                    "storageSize": 100 * 1024 * 1024,
                    "totalIndexSize": 60 * 1024 * 1024,
                    "avgObjSize": 3 * 1024 * 1024,
                    "nindexes": 1,
                    "wiredTiger": {"block-manager": {"file bytes available for reuse": 30 * 1024 * 1024}},
                    "indexSizes": {"_id_": 1024, "idx_unused": 40 * 1024 * 1024},
                }
            }
        ],
        [
            {
                "storageStats": {
                    "indexSizes": {"_id_": 1024, "idx_unused": 40 * 1024 * 1024},
                }
            }
        ],
        [
            {"name": "_id_", "accesses": {"ops": 500, "since": "2026-12-01"}},
            {"name": "idx_unused", "accesses": {"ops": 0, "since": "2026-12-01"}},
        ],
    ]
    fake_client.admin.command.side_effect = [{"ok": 1}, {"ok": 1}, {"uptime": 3600}]
    fake_pymongo = MagicMock()
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        health_out = mongodb_mcp.mongodb_inspect_health("app_db")
        usage_out = mongodb_mcp.mongodb_inspect_index_usage("app_db")

    assert "[MongoDB Health Summary]" in health_out
    assert "30.00 MB" in health_out
    assert "[Large Doc]" in health_out
    assert "[Missing Index]" in health_out
    assert "[Index Bloat]" in health_out
    assert "[Hidden Index]" in health_out
    assert "idx_unused" in usage_out
    assert "1.0 小時" in usage_out or "1.0 hours" in usage_out


def test_ops_tools_status_current_ops_repl_and_slow(monkeypatch):
    _set_full_mongo_env(monkeypatch)
    now = datetime.now(UTC)
    fake_client = _make_fake_client()

    def admin_cmd(cmd, **_kwargs):
        if cmd == "ping":
            return {"ok": 1}
        if cmd == "buildInfo":
            return {"version": "7.0.14"}
        if cmd == "hello":
            return {"setName": "rs0", "isWritablePrimary": True}
        if cmd == "serverStatus":
            return {
                "version": "7.0.14",
                "process": "mongod",
                "uptime": 7200,
                "storageEngine": {"name": "wiredTiger"},
                "connections": {"current": 50, "available": 150},
                "mem": {"resident": 1024, "virtual": 2048},
                "wiredTiger": {
                    "cache": {
                        "maximum bytes configured": 1000,
                        "bytes currently in the cache": 850,
                        "tracked dirty bytes in the cache": 80,
                    }
                },
                "opcounters": {"query": 120},
                "globalLock": {"currentQueue": {"total": 1, "readers": 1, "writers": 0}},
                "metrics": {"cursor": {"open": {"total": 10, "noTimeout": 2}}},
            }
        if cmd == "replSetGetStatus":
            return {
                "set": "rs0",
                "members": [
                    {"name": "db1:27017", "stateStr": "PRIMARY", "health": 1, "optimeDate": now},
                    {
                        "name": "db2:27017",
                        "stateStr": "SECONDARY",
                        "health": 1,
                        "optimeDate": now - timedelta(seconds=12),
                    },
                ],
            }
        return {"ok": 1}

    fake_client.admin.command.side_effect = admin_cmd
    fake_client.admin.aggregate.return_value = [
        {
            "opid": 101,
            "op": "query",
            "ns": "app_db.orders",
            "secs_running": 15,
            "waitingForLock": True,
            "client": "10.0.0.5:50000",
            "command": {"find": "orders", "filter": {"token": "abc"}},
        },
        {
            "opid": 102,
            "op": "command",
            "ns": "admin.$cmd",
            "secs_running": 0,
            "command": {"$currentOp": {"allUsers": True}},
        },
    ]
    fake_client["local"]["oplog.rs"].find.side_effect = [
        _FakeCursor([{"ts": SimpleNamespace(time=1000)}]),
        _FakeCursor([{"ts": SimpleNamespace(time=1000 + 36000)}]),
    ]
    fake_client["app_db"].command.return_value = {"was": 1, "slowms": 100}
    fake_client["app_db"]["system.profile"].find.side_effect = None
    fake_client["app_db"]["system.profile"].find.return_value = _FakeCursor(
        [
            {
                "ts": "2026-12-16T01:00:00Z",
                "op": "query",
                "ns": "app_db.orders",
                "millis": 450,
                "docsExamined": 50000,
                "keysExamined": 0,
                "nreturned": 5,
                "planSummary": "COLLSCAN",
                "command": {"find": "orders", "filter": {"password": "123"}},
            }
        ]
    )
    fake_pymongo = MagicMock()
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        status_out = mongodb_mcp.mongodb_server_status()
        ops_out = mongodb_mcp.mongodb_inspect_current_ops(min_secs=5)
        repl_out = mongodb_mcp.mongodb_replication_and_sharding_status()
        slow_out = mongodb_mcp.mongodb_inspect_slow_queries("app_db")

    assert "WiredTiger Cache" in status_out
    assert "85.0%" in status_out
    assert "noTimeout=2" in status_out
    assert "WAITING_LOCK" in ops_out
    assert '"token": [REDACTED]' in ops_out
    assert '"abc"' not in ops_out
    assert "opid=102" not in ops_out
    assert "lag=12.0s" in repl_out
    assert "10.00 hours" in repl_out
    assert "[COLLSCAN]" in slow_out
    assert '"password": [REDACTED]' in slow_out
    assert '"123"' not in slow_out
    assert fake_client["app_db"].command.call_args[0][0] == {"profile": -1}


def test_ops_permission_denied_does_not_clear_cache(monkeypatch):
    _set_full_mongo_env(monkeypatch)
    fake_client = _make_fake_client()

    class _PermDeniedErr(Exception):
        code = 13

    def admin_cmd(cmd, **_kwargs):
        if cmd == "ping":
            return {"ok": 1}
        if cmd == "buildInfo":
            return {"version": "7.0.14"}
        if cmd == "hello":
            return {"setName": "rs0", "isWritablePrimary": True}
        raise _PermDeniedErr("not authorized on admin to execute command")

    fake_client.admin.command.side_effect = admin_cmd
    fake_pymongo = MagicMock()
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        out = mongodb_mcp.mongodb_server_status()

    assert "ReplicaSet (rs0, PRIMARY)" in out
    assert mongo_adapter.MONGODB_ADAPTER.cache.get("MONGODB_HOST") == "10.10.20.40"


def test_mongodb_output_format_and_friendly_conn_errors(monkeypatch):
    import json

    _set_full_mongo_env(monkeypatch)
    fake_client = _make_fake_client(docs=[{"_id": "1", "name": "alice", "api_key": "sk-secret"}])
    fake_client["app_db"]["users"].aggregate.return_value = [{"_id": "1", "total": 10}]
    fake_pymongo = MagicMock()
    fake_pymongo.MongoClient.return_value = fake_client

    with patch.object(mongo_adapter, "load_pymongo_driver", return_value=fake_pymongo):
        out_find = mongodb_mcp.mongodb_run_find_query("users", output_format="json")
        out_agg = mongodb_mcp.mongodb_run_aggregate("users", '[{"$match":{}}]', output_format="json")

    parsed_find = json.loads(out_find)
    assert parsed_find["shown_docs"] == 1
    assert parsed_find["documents"][0]["api_key"] == "[REDACTED]"
    assert json.loads(out_agg)["documents"] == [{"_id": "1", "total": 10}]

    bad_fmt = mongodb_mcp.mongodb_run_find_query("users", output_format="text")
    assert bad_fmt.startswith("[ERROR]")

    cases = [
        ("Authentication failed.", "MONGODB_AUTH_SOURCE"),
        ("ServerSelectionTimeoutError: timed out", "MONGODB_REPLICA_SET"),
        ("SSL handshake failed: certificate verify failed", "MONGODB_TLS_CA"),
    ]
    for raw_err, expected_hint in cases:
        bad_client = MagicMock()
        bad_client.admin.command.side_effect = RuntimeError(raw_err)
        bad_pymongo = MagicMock()
        bad_pymongo.MongoClient.return_value = bad_client
        with patch.object(mongo_adapter, "load_pymongo_driver", return_value=bad_pymongo):
            with pytest.raises(ConnAuthError) as exc_info:
                mongo_adapter.MONGODB_ADAPTER.connect()
        msg = str(exc_info.value)
        assert msg.startswith("[CONN_AUTH]")
        assert expected_hint in msg


def test_mongodb_standalone_strips_conn_params_and_sets_annotations():
    import asyncio

    from mcp_servers.mongodb.server import MONGODB_HIDDEN_PARAMS, build_mongodb_server

    server = build_mongodb_server(standalone=True)
    tools = asyncio.run(server.list_tools())
    by_name = {tool.name: tool for tool in tools}

    def _tool_props(tool: object) -> dict:
        schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}
        return schema.get("properties") or {}

    def _hint(ann: object, snake: str, camel: str) -> object:
        val = getattr(ann, snake, None)
        return val if val is not None else getattr(ann, camel, None)

    assert len(by_name) == 12
    for tool in tools:
        props = _tool_props(tool)
        for hidden in MONGODB_HIDDEN_PARAMS:
            assert hidden not in props
        assert _hint(tool.annotations, "read_only_hint", "readOnlyHint") is True
        assert _hint(tool.annotations, "destructive_hint", "destructiveHint") is False
        assert _hint(tool.annotations, "open_world_hint", "openWorldHint") is True
    find_props = _tool_props(by_name["mongodb_run_find_query"])
    assert {"collection", "filter", "output_format"} <= set(find_props)
