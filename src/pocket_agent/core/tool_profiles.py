"""小模型與資源受限情境之工具表面配置檔策略（Strategy / Registry Pattern）。"""

from dataclasses import dataclass

from pocket_agent.system.constants import (
    DEFAULT_TOOL_PROFILE,
    TOOL_PROFILE_NANO_WINDOW_THRESHOLD,
    TOOL_PROFILE_SMALL_WINDOW_THRESHOLD,
    VALID_TOOL_PROFILES,
)


@dataclass(frozen=True)
class ToolProfileSpec:
    """描述單一工具配置檔所允許的工具表面與上下文預算裁剪策略。"""

    name: str
    allowed_tools: frozenset[str] | None
    allow_connected_mcp: bool
    repo_map_budget_cap: int | None
    include_skills: bool
    include_git_snapshot: bool


TOOL_PROFILES: dict[str, ToolProfileSpec] = {
    "full": ToolProfileSpec(
        name="full",
        allowed_tools=None,
        allow_connected_mcp=True,
        repo_map_budget_cap=None,
        include_skills=True,
        include_git_snapshot=True,
    ),
    "minimal": ToolProfileSpec(
        name="minimal",
        allowed_tools=frozenset(
            {
                "read_file",
                "write_to_file",
                "replace_file_content",
                "list_dir",
                "get_file_info",
                "search_files",
                "run_command",
                "indexed_search",
                "ask_question",
                "write_scratch_note",
            }
        ),
        allow_connected_mcp=True,
        repo_map_budget_cap=512,
        include_skills=True,
        include_git_snapshot=True,
    ),
    "nano": ToolProfileSpec(
        name="nano",
        allowed_tools=frozenset(
            {
                "read_file",
                "write_to_file",
                "replace_file_content",
                "list_dir",
                "search_files",
                "run_command",
            }
        ),
        allow_connected_mcp=False,
        repo_map_budget_cap=0,
        include_skills=False,
        include_git_snapshot=False,
    ),
}


def normalize_tool_profile(raw: str | None) -> str:
    """正規化工具配置檔名稱；無效值一律回退為預設值。"""
    cleaned = str(raw or "").strip().lower()
    if cleaned in VALID_TOOL_PROFILES:
        return cleaned
    return DEFAULT_TOOL_PROFILE


def resolve_tool_profile(profile_name: str | None, *, context_window: int | None = None) -> ToolProfileSpec:
    """依配置名稱與模型視窗大小解析實際生效的工具配置檔規格。"""
    normalized = normalize_tool_profile(profile_name)
    if normalized != "auto":
        return TOOL_PROFILES[normalized]

    if isinstance(context_window, int) and context_window > 0:
        if context_window <= TOOL_PROFILE_NANO_WINDOW_THRESHOLD:
            return TOOL_PROFILES["nano"]
        if context_window <= TOOL_PROFILE_SMALL_WINDOW_THRESHOLD:
            return TOOL_PROFILES["minimal"]
    return TOOL_PROFILES["full"]
