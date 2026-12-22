"""工具目錄組裝、MCP 確認閘門與唯讀子代理工具篩選模組。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from pocket_agent.core import subagents as subagents_mod
from pocket_agent.core.routing import is_planner_readonly_phase
from pocket_agent.core.scheduler import SCHEDULE_TOOL_NAMES, schedule_tools
from pocket_agent.core.subagents import (
    BUILTIN_READONLY_SUBAGENT_TOOLS,
    STATEFUL_MCP_SERVER_NAMES,
    STATEFUL_MCP_TOOL_PREFIXES,
    background_subagent_tools,
    resolve_get_subagent,
    subagent_tools,
)
from pocket_agent.extensions.mcp import parse_mcp_tool_name
from pocket_agent.extensions.skills import skill_tools
from pocket_agent.system.constants import (
    ALWAYS_CONFIRM_MCP_TOOLS,
    AUTO_ROUTE_HANDOFF_TOOL,
    AUTO_ROUTE_REPORT_TOOL,
    AUTO_ROUTE_STEPS_TOOL,
    MCP_ACTIVATE_TOOL,
    PLANNER_EXECUTOR_MCP_PREVIEW_LIMIT,
)
from pocket_agent.system.permissions import PermissionDecision, evaluate_mcp_permission
from pocket_agent.tools.doc import DOC_TOOLS
from pocket_agent.tools.document import DOCUMENT_TOOLS
from pocket_agent.tools.fs import FS_TOOLS, SCRATCH_TOOLS, _validate_safe_path
from pocket_agent.tools.image import image_tool
from pocket_agent.tools.rag import INDEXED_SEARCH_TOOL
from pocket_agent.tools.shell import SHELL_TOOLS
from pocket_agent.tools.web import WEB_TOOLS

if TYPE_CHECKING:
    from pocket_agent.engines.base import BaseEngine

# 列入 safe_read_tools 時仍需依路徑動態授權的 MCP 工具（工具名稱 → 路徑參數名稱）
PATH_GATED_SAFE_TOOLS: dict[str, str] = {
    "sqlite_switch_database": "target_db_path",
    "db_switch_database": "target_db_path",
}
RUNTIME_CONFIRM_GATE_NOTE = (
    "[Runtime Confirmation Gate: Calling this tool pauses execution in PocketAgent "
    "to show a full interactive preview (including title/body for PR actions) and "
    "requires explicit user approval before sending any external request; it never "
    "executes or merges automatically.]"
)
RUNTIME_CONN_PROMPT_NOTE = (
    "[Runtime Connection Prompt: Connection parameters (host/port/username/password/token/DB path "
    "or injected secrets) are managed by PocketAgent at runtime from config, memory cache, or a "
    "secure interactive terminal prompt when missing. Call this tool directly without asking the "
    "user for hosts, usernames, passwords, tokens, or SSH keys in chat.]"
)

FS_WRITE_TOOLS: frozenset[str] = frozenset({"write_to_file", "append_to_file", "replace_file_content"})
DOC_WRITE_TOOLS: frozenset[str] = frozenset({"create_docx", "create_pdf", "create_pptx"})
CONTROL_AND_META_TOOLS: frozenset[str] = (
    frozenset(
        {
            AUTO_ROUTE_HANDOFF_TOOL,
            AUTO_ROUTE_REPORT_TOOL,
            AUTO_ROUTE_STEPS_TOOL,
            MCP_ACTIVATE_TOOL,
            "ask_question",
            "use_skill",
            "search_skills",
            "run_subagent",
            "run_subagents_parallel",
            "start_background_subagent",
            "check_background_subagent",
            "cancel_background_subagent",
        }
    )
    | SCHEDULE_TOOL_NAMES
)


def resolve_mcp_tool_name(agent: Any, name: str) -> str:
    """透過 Agent 的 MCPManager 安全解析唯一對應的標準 MCP 工具全名（相容 MagicMock 與精簡替身）。"""
    if not isinstance(name, str) or not name:
        return ""
    mcp_mgr = getattr(agent, "mcp", None) if agent is not None else None
    resolver = getattr(mcp_mgr, "resolve_canonical_tool_name", None) if mcp_mgr is not None else None
    if callable(resolver):
        resolved = resolver(name)
        if isinstance(resolved, str) and resolved:
            return resolved
    return name


def needs_mcp_confirm(agent: Any, name: str, args: dict[str, Any]) -> bool:
    """判斷 MCP 工具是否需要人工確認；強制確認工具不可豁免，路徑型工具僅工作區內免確認。

    通過工作區檢查時，會就地將路徑參數正規化為絕對路徑，避免 MCP 子行程以不同 CWD 解析。
    """
    canonical_name = resolve_mcp_tool_name(agent, name)
    server_name, raw_name = parse_mcp_tool_name(canonical_name)
    if canonical_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
        return True
    perm_decision = evaluate_mcp_permission(server_name, raw_name)
    if perm_decision in (PermissionDecision.DENY, PermissionDecision.ASK):
        return True
    if canonical_name not in getattr(agent, "_safe_read_tools", set()):
        return True
    arg_key = PATH_GATED_SAFE_TOOLS.get(canonical_name) or PATH_GATED_SAFE_TOOLS.get(raw_name)
    if arg_key is None:
        return False
    raw = str(args.get(arg_key) or "").strip().strip("'\"")
    # UNC／混合斜線網路路徑須在任何檔案系統操作前攔下，避免 resolve() 觸發 SMB 認證外洩
    if not raw or raw.startswith(("\\\\", "//", "/\\", "\\/")):
        return True
    try:
        args[arg_key] = str(_validate_safe_path(raw, getattr(agent, "workspace_dirs", None)))
    except ValueError:
        return True
    return False


def readonly_safe_tool_set(agent: Any) -> set[str]:
    """回傳背景／平行唯讀子代理允許使用的免確認唯讀工具集合。"""
    allowed = set(BUILTIN_READONLY_SUBAGENT_TOOLS)
    mcp_mgr = getattr(agent, "mcp", None)
    mcp_tools = mcp_mgr.openai_tools() if mcp_mgr is not None and hasattr(mcp_mgr, "openai_tools") else []
    for tool in mcp_tools or []:
        if not isinstance(tool, dict) or not tool.get("_is_safe_read"):
            continue
        t_name = str(tool.get("name") or "")
        if not t_name:
            continue
        server_name, raw_name = parse_mcp_tool_name(t_name)
        if t_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
            continue
        if t_name in PATH_GATED_SAFE_TOOLS or raw_name in PATH_GATED_SAFE_TOOLS:
            continue
        if (server_name and server_name.lower() in STATEFUL_MCP_SERVER_NAMES) or raw_name.startswith(
            STATEFUL_MCP_TOOL_PREFIXES
        ):
            continue
        allowed.add(t_name)
    return allowed


def resolve_readonly_subagent_tools(agent: Any, configured_tools: list[str] | None) -> list[str]:
    """過濾子代理設定之工具清單，僅保留唯讀免確認工具。"""
    readonly_set = agent._readonly_safe_tool_set()
    if configured_tools is None:
        return sorted(readonly_set)
    return [t for t in configured_tools if t in readonly_set]


def resolve_planner_subagent_tools(agent: Any, configured_tools: list[str] | None) -> list[str]:
    """檢查並回傳 Planner 階段可安全使用的唯讀子代理工具清單。

    若子代理明確宣告任何寫檔、文件產出、Shell、強制確認或有狀態 MCP 工具，
    一律判定為非唯讀／高風險子代理並回傳空清單（禁止於 Planner 階段使用）。
    """
    if isinstance(configured_tools, list):
        disallowed_builtin = FS_WRITE_TOOLS | DOC_WRITE_TOOLS | {"run_command"}
        for raw_tool in configured_tools:
            t_name = str(raw_tool or "").strip()
            if not t_name:
                continue
            server_name, raw_name = parse_mcp_tool_name(t_name)
            if t_name in disallowed_builtin or raw_name in disallowed_builtin:
                return []
            if t_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
                return []
            if (server_name and server_name.lower() in STATEFUL_MCP_SERVER_NAMES) or raw_name.startswith(
                STATEFUL_MCP_TOOL_PREFIXES
            ):
                return []
    return agent.resolve_readonly_subagent_tools(configured_tools)


def is_readonly_subagent(agent: Any, name: str) -> bool:
    """判斷指定子代理是否明確宣告為純唯讀免確認工具集。"""
    sub_cfg = resolve_get_subagent()(name)
    if not sub_cfg:
        return False
    configured = sub_cfg.get("allowed_tools")
    if not isinstance(configured, list) or not configured:
        return False
    readonly_set = agent._readonly_safe_tool_set()
    return all(t in readonly_set for t in configured)


def is_mutating_tool(agent: Any, name: str) -> bool:
    """判斷工具呼叫是否屬於具副作用之實作動作（用於落地稽核與異常回滾判斷）。"""
    if name in FS_WRITE_TOOLS or name in DOC_WRITE_TOOLS or name == "run_command":
        return True
    if name in CONTROL_AND_META_TOOLS or name == "write_scratch_note":
        return False
    canonical_name = resolve_mcp_tool_name(agent, name)
    return canonical_name not in getattr(agent, "_safe_read_tools", set())


def format_mcp_tool_preview(
    tool_names: Sequence[str],
    *,
    limit: int = PLANNER_EXECUTOR_MCP_PREVIEW_LIMIT,
) -> str:
    """格式化 MCP 工具名稱預覽字串，超過上限時附註總數。"""
    preview = ", ".join(tool_names[:limit])
    if len(tool_names) > limit:
        preview += f", ... (共 {len(tool_names)} 個)"
    return preview


def collect_executor_only_mcp_tools(
    mcp: Any,
    allowed_tools: Sequence[str] | set[str] | None,
    *,
    limit: int = PLANNER_EXECUTOR_MCP_PREVIEW_LIMIT,
) -> dict[str, list[str]] | None:
    """收集已連線 MCP 中未列於 Planner 白名單的 Executor 專屬工具名稱（依伺服器分組）。"""
    if allowed_tools is None or mcp is None:
        return None
    get_grouped = getattr(mcp, "get_grouped_tools", None)
    grouped = get_grouped() if callable(get_grouped) else None
    if not isinstance(grouped, dict):
        return None
    allowed_set = set(allowed_tools)
    collected: dict[str, list[str]] = {}
    for srv_name, entries in grouped.items():
        if not isinstance(entries, list):
            continue
        names = [str(item.get("name") or "") for item in entries if isinstance(item, dict) and item.get("name")]
        blocked = [n for n in names if n not in allowed_set]
        if blocked:
            shown = blocked[:limit]
            if len(blocked) > limit:
                shown.append(f"... (共 {len(blocked)} 個，其餘將於 Executor 階段完整載入)")
            collected[str(srv_name)] = shown
    return collected or None


def _build_ask_question_schema() -> dict[str, Any]:
    return {
        "type": "function",
        "name": "ask_question",
        "description": (
            "Use this tool to ask the user one or more questions to clarify requirements, "
            "solicit design feedback, or explicitly confirm critical decisions (e.g., asking for permission "
            "to overwrite a file or proceed with a destructive action). "
            "You can provide multiple-choice options, but the user is also allowed to provide a "
            "free-text custom response. "
            "Execution will pause until the user answers."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string"},
                            "options": {"type": "array", "items": {"type": "string"}},
                            "is_multi_select": {"type": "boolean"},
                        },
                        "required": ["question", "options"],
                    },
                }
            },
            "required": ["questions"],
        },
    }


def _build_parallel_subagents_schema(available_subagents: list[str]) -> dict[str, Any]:
    available_str = "、".join(available_subagents) or "（無可用子代理）"
    name_prop: dict[str, Any] = {"type": "string", "description": "子代理名稱"}
    if available_subagents:
        name_prop["enum"] = available_subagents
    return {
        "type": "function",
        "name": "run_subagents_parallel",
        "description": (
            "平行派發任務給多個子代理，並等待所有子代理完成後匯總結果。"
            f"適用於需要多角色同時進行檢索或規劃的大型任務。目前可用：{available_str}"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": name_prop,
                            "task": {"type": "string", "description": "交辦任務"},
                        },
                        "required": ["name", "task"],
                    },
                }
            },
            "required": ["tasks"],
        },
    }


def _build_activate_mcp_schema(lazy_servers: list[Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "name": MCP_ACTIVATE_TOOL,
        "description": (
            "Activate an on-demand (lazy) MCP server for the current session when its domain tools "
            "are needed. Once activated, its tools become available in the very next round."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "server_name": {
                    "type": "string",
                    "enum": [s.name for s in lazy_servers],
                    "description": "Name of the lazy MCP server to activate.",
                }
            },
            "required": ["server_name"],
        },
    }


def build_agent_tools(
    agent: Any,
    *,
    allowed_tools_override: list[str] | None = None,
    extra_tools: list[dict] | None = None,
    engine_override: BaseEngine | None = None,
    excluded_tools: frozenset[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """組裝並過濾送往 LLM 的工具 Schema 清單，同時更新 _safe_read_tools 與執行期註記。"""
    mcp_mgr = getattr(agent, "mcp", None)
    mcp_tools = list(mcp_mgr.openai_tools() or []) if mcp_mgr is not None and hasattr(mcp_mgr, "openai_tools") else []
    workspace_dirs = getattr(agent, "workspace_dirs", None)

    tools: list[dict[str, Any]] = (
        mcp_tools
        + DOC_TOOLS
        + DOCUMENT_TOOLS
        + SHELL_TOOLS
        + SCRATCH_TOOLS
        + FS_TOOLS
        + WEB_TOOLS
        + [INDEXED_SEARCH_TOOL]
        + skill_tools(workspace_dirs)
    )

    target_engine = engine_override or agent.engine
    if target_engine.supports_image_generation:
        tools.insert(0, image_tool())

    tools.append(_build_ask_question_schema())

    is_planner_phase = is_planner_readonly_phase(getattr(agent, "_active_phase", None))
    all_subagent_defs = subagents_mod.list_subagents()
    exposed_subagent_defs = (
        [a for a in all_subagent_defs if agent.resolve_planner_subagent_tools(a.get("allowed_tools"))]
        if is_planner_phase
        else all_subagent_defs
    )
    available_subagents = [a["name"] for a in exposed_subagent_defs]

    # 子代理不能再開子代理，避免無限遞迴
    if not getattr(agent, "_is_subagent", False):
        if not is_planner_phase or exposed_subagent_defs:
            tools.append(_build_parallel_subagents_schema(available_subagents))
            tools += subagent_tools(agents=exposed_subagent_defs)
            tools += background_subagent_tools(agents=exposed_subagent_defs)
        readonly_subs = [
            a["name"] for a in exposed_subagent_defs if agent.resolve_readonly_subagent_tools(a.get("allowed_tools"))
        ]
        tools += schedule_tools(readonly_subagents=readonly_subs)

    if extra_tools:
        tools.extend(extra_tools)

    lazy_servers = agent._lazy_mcp_servers()
    if lazy_servers:
        tools.append(_build_activate_mcp_schema(lazy_servers))

    effective_allowed = (
        allowed_tools_override if allowed_tools_override is not None else getattr(agent, "allowed_tools", None)
    )
    if effective_allowed is not None:
        tools = [t for t in tools if t.get("name") in effective_allowed]
    elif not getattr(agent, "_is_subagent", False):
        profile = agent.effective_tool_profile(engine_override=target_engine)
        if profile.allowed_tools is not None:
            extra_names = {t.get("name") for t in (extra_tools or []) if t.get("name")}
            tools = [
                t
                for t in tools
                if (
                    t.get("name") in profile.allowed_tools
                    or t.get("name") in extra_names
                    or (profile.allow_connected_mcp and str(t.get("name") or "").startswith("mcp__"))
                )
            ]

    if excluded_tools:
        tools = [t for t in tools if t.get("name") not in excluded_tools]

    agent._safe_read_tools = set()
    has_conn_fn = getattr(mcp_mgr, "has_runtime_conn_params", None) if mcp_mgr is not None else None
    cleaned_tools: list[dict[str, Any]] = []
    for t_item in tools:
        tc = dict(t_item)
        if tc.pop("_is_safe_read", False):
            agent._safe_read_tools.add(tc.get("name"))
        t_name = str(tc.get("name") or "")
        _, raw_name = parse_mcp_tool_name(t_name)
        if t_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_name in ALWAYS_CONFIRM_MCP_TOOLS:
            desc = str(tc.get("description") or "").strip()
            if "[Runtime Confirmation Gate:" not in desc:
                tc["description"] = f"{desc}\n{RUNTIME_CONFIRM_GATE_NOTE}" if desc else RUNTIME_CONFIRM_GATE_NOTE
        if callable(has_conn_fn) and has_conn_fn(t_name) is True:
            desc = str(tc.get("description") or "").strip()
            if "[Runtime Connection Prompt:" not in desc:
                tc["description"] = f"{desc}\n{RUNTIME_CONN_PROMPT_NOTE}" if desc else RUNTIME_CONN_PROMPT_NOTE
        cleaned_tools.append(tc)

    return cleaned_tools
