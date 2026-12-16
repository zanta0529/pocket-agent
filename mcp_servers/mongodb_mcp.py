"""MongoDB 唯讀查詢與健康體檢 MCP 伺服器薄入口。"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_servers._shared import CONSTANTS  # noqa: E402
from mcp_servers.mongodb import (  # noqa: E402
    mcp,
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

MAX_OUTPUT_CHARS = CONSTANTS.max_output_chars

__all__ = [
    "MAX_OUTPUT_CHARS",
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

if __name__ == "__main__":
    mcp.run()
