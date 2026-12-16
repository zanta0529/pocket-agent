"""MySQL MCP 伺服器組裝入口（Factory Pattern）。"""

from typing import Any

from mcp_servers._shared import create_mcp_server
from mcp_servers.mysql.tools import REGISTRARS

MYSQL_HIDDEN_PARAMS: tuple[str, ...] = (
    "mysql_host",
    "mysql_port",
    "mysql_user",
    "mysql_password",
    "mysql_database",
)
MYSQL_DEFAULT_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


def build_mysql_server(*, standalone: bool | None = None) -> Any:
    """建立 MySQL MCPServer 實例（獨立模式自動剝除連線參數並附帶 ToolAnnotations）。"""
    return create_mcp_server(
        "mysql",
        REGISTRARS,
        hidden_params=MYSQL_HIDDEN_PARAMS,
        default_annotations=MYSQL_DEFAULT_ANNOTATIONS,
        standalone=standalone,
    )


mcp = build_mysql_server()
