"""MongoDB 唯讀查詢、結構探查與健康體檢 MCP 子套件。"""

from mcp_servers.mongodb.adapter import MONGODB_ADAPTER, MongoReadOnlyAdapter
from mcp_servers.mongodb.query_guard import MONGO_QUERY_GUARD, MongoQueryGuard
from mcp_servers.mongodb.serializer import MONGO_SERIALIZER, MongoDocumentSerializer
from mcp_servers.mongodb.server import mcp
from mcp_servers.mongodb.tools import (
    mongodb_describe_collection,
    mongodb_explain_query,
    mongodb_inspect_current_ops,
    mongodb_inspect_health,
    mongodb_inspect_index_usage,
    mongodb_inspect_slow_queries,
    mongodb_list_collections,
    mongodb_list_databases,
    mongodb_replication_and_sharding_status,
    mongodb_run_aggregate,
    mongodb_run_find_query,
    mongodb_server_status,
)

__all__ = [
    "MONGODB_ADAPTER",
    "MONGO_QUERY_GUARD",
    "MONGO_SERIALIZER",
    "MongoDocumentSerializer",
    "MongoQueryGuard",
    "MongoReadOnlyAdapter",
    "mcp",
    "mongodb_describe_collection",
    "mongodb_explain_query",
    "mongodb_inspect_current_ops",
    "mongodb_inspect_health",
    "mongodb_inspect_index_usage",
    "mongodb_inspect_slow_queries",
    "mongodb_list_collections",
    "mongodb_list_databases",
    "mongodb_replication_and_sharding_status",
    "mongodb_run_aggregate",
    "mongodb_run_find_query",
    "mongodb_server_status",
]
