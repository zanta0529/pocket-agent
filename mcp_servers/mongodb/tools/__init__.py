"""MongoDB MCP 工具群組套件。"""

from mcp_servers.mongodb.tools import health, ops, query, schema
from mcp_servers.mongodb.tools.health import mongodb_inspect_health, mongodb_inspect_index_usage
from mcp_servers.mongodb.tools.ops import (
    mongodb_inspect_current_ops,
    mongodb_inspect_slow_queries,
    mongodb_replication_and_sharding_status,
    mongodb_server_status,
)
from mcp_servers.mongodb.tools.query import (
    mongodb_explain_query,
    mongodb_run_aggregate,
    mongodb_run_find_query,
)
from mcp_servers.mongodb.tools.schema import (
    mongodb_describe_collection,
    mongodb_list_collections,
    mongodb_list_databases,
)

REGISTRARS = (
    schema.register,
    query.register,
    health.register,
    ops.register,
)

__all__ = [
    "REGISTRARS",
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
