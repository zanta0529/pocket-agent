"""長期記憶 MCP 伺服器薄入口。"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_servers.memory import (  # noqa: E402
    mcp,
    memory_delete_fact,
    memory_retrieve_context,
    memory_search,
    memory_store_fact,
)

__all__ = [
    "mcp",
    "memory_delete_fact",
    "memory_retrieve_context",
    "memory_search",
    "memory_store_fact",
]

if __name__ == "__main__":
    mcp.run()
