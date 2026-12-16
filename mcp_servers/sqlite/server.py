"""SQLite MCP 伺服器組裝入口（Factory Pattern）。"""

from typing import Any

from mcp_servers._shared import create_mcp_server
from mcp_servers.sqlite.tools import REGISTRARS

SQLITE_HIDDEN_PARAMS: tuple[str, ...] = ("db_path",)
SQLITE_DEFAULT_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
SQLITE_TOOL_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "sqlite_switch_database": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def build_sqlite_server(*, standalone: bool | None = None) -> Any:
    """建立 SQLite MCPServer 實例（獨立模式自動剝除 db_path 並附帶 ToolAnnotations）。"""
    return create_mcp_server(
        "sqlite",
        REGISTRARS,
        hidden_params=SQLITE_HIDDEN_PARAMS,
        default_annotations=SQLITE_DEFAULT_ANNOTATIONS,
        tool_annotations=SQLITE_TOOL_ANNOTATIONS,
        standalone=standalone,
    )


mcp = build_sqlite_server()
