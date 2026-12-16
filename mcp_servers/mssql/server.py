"""MSSQL MCP 伺服器組裝入口（Factory Pattern）。"""

from typing import Any

from mcp_servers._shared import create_mcp_server
from mcp_servers.mssql.tools import REGISTRARS

MSSQL_HIDDEN_PARAMS: tuple[str, ...] = (
    "mssql_host",
    "mssql_port",
    "mssql_user",
    "mssql_password",
    "mssql_database",
)
MSSQL_DEFAULT_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


def build_mssql_server(*, standalone: bool | None = None) -> Any:
    """建立 MSSQL MCPServer 實例（獨立模式自動剝除連線參數並附帶 ToolAnnotations）。"""
    return create_mcp_server(
        "mssql",
        REGISTRARS,
        hidden_params=MSSQL_HIDDEN_PARAMS,
        default_annotations=MSSQL_DEFAULT_ANNOTATIONS,
        standalone=standalone,
    )


mcp = build_mssql_server()
