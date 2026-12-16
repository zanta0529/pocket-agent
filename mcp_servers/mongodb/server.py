"""MongoDB MCP 伺服器組裝入口（Factory Pattern）。"""

from typing import Any

from mcp_servers._shared import create_mcp_server
from mcp_servers.mongodb.tools import REGISTRARS

MONGODB_HIDDEN_PARAMS: tuple[str, ...] = (
    "mongodb_host",
    "mongodb_port",
    "mongodb_user",
    "mongodb_password",
    "mongodb_database",
    "mongodb_uri",
)
MONGODB_DEFAULT_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


def build_mongodb_server(*, standalone: bool | None = None) -> Any:
    """建立 MongoDB MCPServer 實例（獨立模式自動剝除連線參數並附帶 ToolAnnotations）。"""
    return create_mcp_server(
        "mongodb",
        REGISTRARS,
        hidden_params=MONGODB_HIDDEN_PARAMS,
        default_annotations=MONGODB_DEFAULT_ANNOTATIONS,
        standalone=standalone,
    )


mcp = build_mongodb_server()
