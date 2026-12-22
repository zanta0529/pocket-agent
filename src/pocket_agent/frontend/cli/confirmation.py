"""同步工具與非同步確認提示的橋接，不在 worker 讀取 stdin。"""

import asyncio
import concurrent.futures
import ipaddress
import json
import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from prompt_toolkit import PromptSession
from prompt_toolkit.key_binding import KeyBindings
from rich.panel import Panel
from rich.text import Text

from pocket_agent.core.cancellation import check_cancelled, current_scope
from pocket_agent.core.tool_catalog import resolve_mcp_tool_name
from pocket_agent.extensions.mcp import parse_mcp_tool_name
from pocket_agent.frontend.cli.render import reset_live_render_shape, toolbar
from pocket_agent.system.config import get_active_isolated_sandbox_mode
from pocket_agent.system.constants import (
    ALWAYS_CONFIRM_MCP_TOOLS,
    CONFIRM_PREVIEW_MAX_FIELDS,
    CONFIRM_PREVIEW_MAX_LIST_ITEMS,
    CONFIRM_PREVIEW_MAX_TOTAL_CHARS,
    CONFIRM_PREVIEW_MAX_VALUE_CHARS,
)
from pocket_agent.system.i18n import t
from pocket_agent.system.permissions import (
    CommandVerdict,
    PermissionDecision,
    add_command_to_allowlist,
    add_permission_rule,
    classify_command_safety,
    evaluate_mcp_permission,
    evaluate_shell_permission,
    format_mcp_rule,
    is_command_allowed,
    matches_shell_rule,
    suggest_shell_prefix_rule,
)
from pocket_agent.tools.fs_security import classify_fs_write_risk
from pocket_agent.tools.shell import ShellConfirmationHandler


def _classify_netdiag_target_scope(target: str) -> str:
    """僅依 URL 字面值分類目標網段屬性（絕不觸發任何 DNS 解析）。"""
    host = (urlsplit((target or "").strip()).hostname or "").strip().strip("[]").lower()
    if not host:
        return t("confirmation.netdiag_scope_domain")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or host.endswith(".localhost"):
            return t("confirmation.netdiag_scope_loopback")
        return t("confirmation.netdiag_scope_domain")
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return t("confirmation.netdiag_scope_loopback")
    if not ip.is_global:
        return t("confirmation.netdiag_scope_private")
    return t("confirmation.netdiag_scope_public")


def _format_github_create_pr(tool_name: str, payload: dict[str, Any]) -> str:
    owner = payload.get("owner", "")
    repo = payload.get("repo", "")
    head = payload.get("head", "")
    base = payload.get("base") or t("confirmation.pr_auto_base")
    title = payload.get("title", "")
    body = payload.get("body", "")
    body_str = str(body) if body is not None else ""
    preview_body = body_str if body_str.strip() else t("confirmation.pr_body_empty_warning")
    draft_label = t("confirmation.pr_mode_draft") if payload.get("draft") else t("confirmation.pr_mode_ready")
    lines = [
        t("confirmation.pr_action"),
        t("confirmation.pr_tool", tool_name=tool_name),
        t("confirmation.pr_repo", owner=owner, repo=repo),
        t("confirmation.pr_branch", head=head, base=base),
        t("confirmation.pr_mode", mode=draft_label),
        t("confirmation.pr_title", title=title),
    ]
    labels = payload.get("labels")
    if isinstance(labels, list) and labels:
        lines.append(t("confirmation.pr_labels", labels=", ".join(str(x) for x in labels)))
    reviewers = payload.get("reviewers")
    if isinstance(reviewers, list) and reviewers:
        lines.append(t("confirmation.pr_reviewers", reviewers=", ".join(str(x) for x in reviewers)))
    lines.extend(
        [
            t("confirmation.pr_body_preview"),
            "─" * 40,
            preview_body,
            "─" * 40,
        ]
    )
    return "\n".join(lines)


def _format_github_update_pr(tool_name: str, payload: dict[str, Any]) -> str:
    lines = [
        t("confirmation.pr_update_action"),
        t("confirmation.pr_tool", tool_name=tool_name),
        t("confirmation.pr_repo", owner=payload.get("owner", ""), repo=payload.get("repo", "")),
        t("confirmation.pr_update_number", pull_number=payload.get("pull_number", "?")),
    ]
    if payload.get("title") is not None:
        lines.append(t("confirmation.pr_title", title=payload.get("title", "")))
    if payload.get("state") is not None:
        lines.append(t("confirmation.pr_update_state", state=payload.get("state", "")))
    if payload.get("base") is not None:
        lines.append(t("confirmation.pr_update_base", base=payload.get("base", "")))
    if payload.get("body") is not None:
        lines.extend(
            [
                t("confirmation.pr_body_preview"),
                "─" * 40,
                str(payload.get("body", "")),
                "─" * 40,
            ]
        )
    return "\n".join(lines)


def _format_github_create_pr_review(tool_name: str, payload: dict[str, Any]) -> str:
    comments = payload.get("comments")
    inline_count = len(comments) if isinstance(comments, list) else 0
    lines = [
        t("confirmation.pr_review_action"),
        t("confirmation.pr_tool", tool_name=tool_name),
        t("confirmation.pr_repo", owner=payload.get("owner", ""), repo=payload.get("repo", "")),
        t("confirmation.pr_update_number", pull_number=payload.get("pull_number", "?")),
        t("confirmation.pr_review_event", event=payload.get("event", "COMMENT")),
        t("confirmation.pr_review_inline_count", count=inline_count),
    ]
    body = payload.get("body") or ""
    if body:
        lines.extend(
            [
                t("confirmation.pr_review_body_preview"),
                "─" * 40,
                str(body),
                "─" * 40,
            ]
        )
    return "\n".join(lines)


def _format_github_issue_fields(lines: list[str], payload: dict[str, Any]) -> None:
    if payload.get("title") is not None:
        lines.append(t("confirmation.issue_title", title=payload.get("title", "")))
    if payload.get("state") is not None:
        lines.append(t("confirmation.issue_state", state=payload.get("state", "")))
    if payload.get("state_reason") is not None:
        lines.append(t("confirmation.issue_state_reason", state_reason=payload.get("state_reason", "")))
    labels = payload.get("labels")
    if isinstance(labels, list):
        lines.append(t("confirmation.issue_labels", labels=", ".join(str(x) for x in labels) or "（清空）"))
    assignees = payload.get("assignees")
    if isinstance(assignees, list):
        lines.append(t("confirmation.issue_assignees", assignees=", ".join(str(x) for x in assignees) or "（清空）"))
    if payload.get("milestone") is not None:
        lines.append(t("confirmation.issue_milestone", milestone=payload.get("milestone")))
    if payload.get("body") is not None and payload.get("body") != "":
        lines.extend(
            [
                t("confirmation.issue_body_preview"),
                "─" * 40,
                str(payload.get("body", "")),
                "─" * 40,
            ]
        )


def _format_github_create_issue(tool_name: str, payload: dict[str, Any]) -> str:
    lines = [
        t("confirmation.issue_create_action"),
        t("confirmation.pr_tool", tool_name=tool_name),
        t("confirmation.pr_repo", owner=payload.get("owner", ""), repo=payload.get("repo", "")),
    ]
    _format_github_issue_fields(lines, payload)
    return "\n".join(lines)


def _format_github_update_issue(tool_name: str, payload: dict[str, Any]) -> str:
    lines = [
        t("confirmation.issue_update_action"),
        t("confirmation.pr_tool", tool_name=tool_name),
        t("confirmation.pr_repo", owner=payload.get("owner", ""), repo=payload.get("repo", "")),
        t("confirmation.issue_number", issue_number=payload.get("issue_number", "?")),
    ]
    _format_github_issue_fields(lines, payload)
    return "\n".join(lines)


def _format_github_create_comment(tool_name: str, payload: dict[str, Any]) -> str:
    return "\n".join(
        [
            t("confirmation.comment_create_action"),
            t("confirmation.pr_tool", tool_name=tool_name),
            t("confirmation.pr_repo", owner=payload.get("owner", ""), repo=payload.get("repo", "")),
            t("confirmation.issue_number", issue_number=payload.get("issue_number", "?")),
            t("confirmation.comment_body_preview"),
            "─" * 40,
            str(payload.get("body", "")),
            "─" * 40,
        ]
    )


def _format_netdiag_timeout(payload: dict[str, Any]) -> str:
    timeout_val = payload.get("timeout_sec")
    if timeout_val is None:
        return t("confirmation.netdiag_timeout_default")
    return t("confirmation.netdiag_timeout", timeout=timeout_val)


def _format_netdiag_diagnose(tool_name: str, payload: dict[str, Any]) -> str:
    target = str(payload.get("target") or "")
    lines = [
        t("confirmation.netdiag_action"),
        t("confirmation.netdiag_tool", tool_name=tool_name),
        t("confirmation.netdiag_target", target=target),
        t("confirmation.netdiag_target_scope", scope=_classify_netdiag_target_scope(target)),
    ]
    host_header = str(payload.get("host_header") or "").strip()
    if host_header:
        lines.append(t("confirmation.netdiag_host_header", host_header=host_header))
    ip_family = str(payload.get("ip_family") or "auto").strip().lower()
    if ip_family and ip_family != "auto":
        lines.append(t("confirmation.netdiag_ip_family", ip_family=ip_family))
    lines.extend(
        [
            t("confirmation.netdiag_stage", max_stage=payload.get("max_stage") or "http"),
            t("confirmation.netdiag_method", method=payload.get("method") or "HEAD"),
            t("confirmation.netdiag_samples", samples=payload.get("samples", 1)),
            _format_netdiag_timeout(payload),
        ]
    )
    return "\n".join(lines)


def _format_netdiag_dns_compare(tool_name: str, payload: dict[str, Any]) -> str:
    nameservers = str(payload.get("nameservers") or "").strip() or t("confirmation.netdiag_nameservers_system")
    return "\n".join(
        [
            t("confirmation.netdiag_dns_action"),
            t("confirmation.netdiag_tool", tool_name=tool_name),
            t("confirmation.netdiag_domain", domain=payload.get("domain") or ""),
            t("confirmation.netdiag_record_types", record_types=payload.get("record_types") or "A,AAAA,CNAME"),
            t("confirmation.netdiag_nameservers", nameservers=nameservers),
            _format_netdiag_timeout(payload),
        ]
    )


def _format_browser_fill(tool_name: str, payload: dict[str, Any]) -> str:
    ref = payload.get("ref", "?")
    raw_text = payload.get("text")
    length = len(str(raw_text)) if raw_text is not None else 0
    return "\n".join(
        [
            t("confirmation.browser_fill_action"),
            t("confirmation.browser_fill_tool", tool_name=tool_name),
            t("confirmation.browser_fill_ref", ref=ref),
            t("confirmation.browser_fill_hidden_text", length=length),
            t("confirmation.browser_fill_boundary_notice"),
        ]
    )


def _truncate_preview_text(text: str, max_chars: int) -> str:
    single = " ".join(text.split())
    if len(single) <= max_chars:
        return single
    return f"{single[: max_chars - 1]}… ({len(single)} chars)"


def _summarize_preview_value(value: Any, *, max_chars: int = CONFIRM_PREVIEW_MAX_VALUE_CHARS) -> str:
    """將任意 JSON 參數值濃縮為單行高可讀性摘要，避免確認面板被長內容洗版。"""
    if isinstance(value, str):
        stripped = value.strip()
        if (stripped.startswith("[") and stripped.endswith("]")) or (
            stripped.startswith("{") and stripped.endswith("}")
        ):
            try:
                parsed = json.loads(stripped)
            except Exception:
                parsed = None
            if isinstance(parsed, (list, dict)):
                return _summarize_preview_value(parsed, max_chars=max_chars)
        return _truncate_preview_text(value, max_chars)

    if isinstance(value, dict):
        pairs = []
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 4:
                pairs.append(f"...+{len(value) - 4}")
                break
            pairs.append(f"{k}={_summarize_preview_value(v, max_chars=48)}")
        return _truncate_preview_text("{ " + ", ".join(pairs) + " }", max_chars)

    if isinstance(value, list):
        count = len(value)
        if count == 0:
            return "[]"
        preview_items = [
            _summarize_preview_value(item, max_chars=72) for item in value[:CONFIRM_PREVIEW_MAX_LIST_ITEMS]
        ]
        joined = "; ".join(preview_items)
        if count > CONFIRM_PREVIEW_MAX_LIST_ITEMS:
            joined += "; " + t("confirmation.mcp_generic_more_items", count=count - CONFIRM_PREVIEW_MAX_LIST_ITEMS)
        return f"{t('confirmation.mcp_generic_list_count', count=count)} [{joined}]"

    return _truncate_preview_text(json.dumps(value, ensure_ascii=False), max_chars)


def _format_generic_mcp_call(
    tool_name: str,
    mcp_server: str | None,
    raw_tool: str,
    payload: dict[str, Any],
) -> str:
    """為未客製 formatter 的 MCP 工具產生結構化精簡預覽摘要。"""
    server_label = mcp_server or "mcp"
    lines = [t("confirmation.mcp_generic_tool", server=server_label, tool=raw_tool, full_name=tool_name)]
    if not payload:
        lines.append(t("confirmation.mcp_generic_args_empty"))
        return "\n".join(lines)

    lines.append(t("confirmation.mcp_generic_args_header"))
    items = list(payload.items())
    for key, val in items[:CONFIRM_PREVIEW_MAX_FIELDS]:
        lines.append(f"  • {key}: {_summarize_preview_value(val)}")
    if len(items) > CONFIRM_PREVIEW_MAX_FIELDS:
        lines.append("  " + t("confirmation.mcp_generic_more_items", count=len(items) - CONFIRM_PREVIEW_MAX_FIELDS))

    rendered = "\n".join(lines)
    if len(rendered) > CONFIRM_PREVIEW_MAX_TOTAL_CHARS:
        rendered = (
            rendered[: CONFIRM_PREVIEW_MAX_TOTAL_CHARS - 20].rstrip()
            + "\n"
            + t("confirmation.mcp_generic_truncated", total=len(rendered))
        )
    return rendered


@dataclass(frozen=True)
class ConfirmationPolicy:
    """結構化確認安全政策（與顯示文案完全解耦）。"""

    is_fs_edit: bool = False
    allow_auto_approve: bool = True
    allow_allowlist: bool = True
    allow_permanent_allowlist: bool = True
    allowlist_blocked_key: str | None = None


@dataclass(frozen=True)
class ConfirmationRequest:
    """結構化確認請求：同時攜帶顯示文字、安全政策與選用之工具／檔案識別。"""

    display_text: str
    policy: ConfirmationPolicy = ConfirmationPolicy()
    tool_name: str | None = None
    target_path: str | None = None
    risk_tier: str = "normal"
    risk_reason_key: str = ""
    out_of_plan: bool = False
    mcp_server: str | None = None
    permission_rule: str | None = None
    raw_command: str | None = None


@dataclass(frozen=True)
class _McpConfirmSpec:
    """單一 MCP 工具之確認預覽格式化函式與安全政策宣告。"""

    formatter: Callable[[str, dict[str, Any]], str]
    policy: ConfirmationPolicy = ConfirmationPolicy()


_DEFAULT_POLICY = ConfirmationPolicy()
_FS_EDIT_POLICY = ConfirmationPolicy(is_fs_edit=True, allow_permanent_allowlist=False)
_PR_CONFIRM_POLICY = ConfirmationPolicy(allow_auto_approve=False, allow_allowlist=False)
_NETDIAG_CONFIRM_POLICY = ConfirmationPolicy(
    allow_auto_approve=False,
    allow_allowlist=False,
    allowlist_blocked_key="confirmation.netdiag_allowlist_blocked",
)
_BROWSER_FILL_CONFIRM_POLICY = ConfirmationPolicy(
    allow_auto_approve=False,
    allow_allowlist=False,
    allowlist_blocked_key="confirmation.browser_fill_allowlist_blocked",
)
# 內部字首（由 tools/fs.py 產生，供判定檔案編輯）對應顯示用語系鍵；字首本身不可翻譯。
_FS_EDIT_PREFIX_KEYS: dict[str, str] = {
    "建立新檔：": "confirmation.fs_action_create",
    "修改檔案：": "confirmation.fs_action_modify",
    "覆寫既有檔案：": "confirmation.fs_action_overwrite",
    "附加內容至檔案：": "confirmation.fs_action_append",
    "局部修改檔案：": "confirmation.fs_action_replace",
}
_FS_EDIT_PREFIXES: tuple[str, ...] = tuple(_FS_EDIT_PREFIX_KEYS)


def _localize_fs_edit_text(command: str) -> str:
    """將檔案編輯確認字串的內部中文字首轉為目前語系的顯示文字。"""
    for prefix, key in _FS_EDIT_PREFIX_KEYS.items():
        if command.startswith(prefix):
            return t(key) + command[len(prefix) :]
    return command


_MCP_CONFIRM_SPECS: dict[str, _McpConfirmSpec] = {
    "github_create_pr": _McpConfirmSpec(_format_github_create_pr, _PR_CONFIRM_POLICY),
    "github_update_pr": _McpConfirmSpec(_format_github_update_pr, _PR_CONFIRM_POLICY),
    "github_create_pr_review": _McpConfirmSpec(_format_github_create_pr_review, _PR_CONFIRM_POLICY),
    "github_create_issue": _McpConfirmSpec(_format_github_create_issue, _DEFAULT_POLICY),
    "github_update_issue": _McpConfirmSpec(_format_github_update_issue, _DEFAULT_POLICY),
    "github_create_comment": _McpConfirmSpec(_format_github_create_comment, _DEFAULT_POLICY),
    "netdiag_diagnose": _McpConfirmSpec(_format_netdiag_diagnose, _NETDIAG_CONFIRM_POLICY),
    "netdiag_dns_compare": _McpConfirmSpec(_format_netdiag_dns_compare, _NETDIAG_CONFIRM_POLICY),
    "browser_fill": _McpConfirmSpec(_format_browser_fill, _BROWSER_FILL_CONFIRM_POLICY),
}


def _is_agent_untrusted_escalated(agent: Any, *, for_fs_edit: bool = False) -> bool:
    if agent is None:
        return False
    fn = getattr(agent, "should_escalate_confirmation", None)
    if not callable(fn):
        return False
    if for_fs_edit:
        try:
            return fn(for_fs_edit=True) is True
        except TypeError:
            return fn() is True
    return fn() is True


def _is_agent_non_fs_escalated(agent: Any) -> bool:
    if agent is None:
        return False
    fn = getattr(agent, "is_untrusted_escalation_active", None)
    if callable(fn):
        return fn() is True
    return _is_agent_untrusted_escalated(agent, for_fs_edit=False)


def _normalize_fs_approval_path(raw_path: str) -> str:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return ""
    try:
        resolved = str(Path(cleaned).expanduser().resolve(strict=False))
    except Exception:
        resolved = cleaned
    return os.path.normcase(resolved)


def _extract_fs_edit_target(command: str) -> str:
    for prefix in _FS_EDIT_PREFIXES:
        if command.startswith(prefix):
            return command[len(prefix) :].strip()
    return ""


def _get_agent_untrusted_sources(agent: Any) -> str:
    if agent is not None:
        fn = getattr(agent, "untrusted_source_summary", None)
        if callable(fn):
            res = fn()
            if isinstance(res, str) and res.strip():
                return res.strip()
    return "external_content"


def _get_agent_untrusted_source_set(agent: Any) -> frozenset[str]:
    if agent is None:
        return frozenset()
    fn = getattr(agent, "untrusted_source_set", None)
    if callable(fn):
        res = fn()
        if isinstance(res, (set, frozenset)):
            return frozenset(str(s) for s in res if str(s).strip())
    sources = getattr(agent, "untrusted_content_sources", None)
    if isinstance(sources, (list, tuple, set, frozenset)):
        return frozenset(str(s).strip() for s in sources if str(s).strip())
    return frozenset()


class ConfirmationBridge(ShellConfirmationHandler):
    def __init__(self, agent: Any, state: Any, renderer: Any) -> None:
        self.agent = agent
        self.state = state
        self.renderer = renderer
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()

    def __call__(self, *args: Any) -> bool | str:
        check_cancelled()
        # Agent 的確認契約是同步回呼，呼叫點須在 worker 中。
        if self.loop.is_closed():
            return self._sync_confirm(*args)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            return self._sync_confirm(*args)

        import builtins

        if (
            getattr(builtins.input, "_mock_wraps", None)
            or hasattr(builtins.input, "assert_called")
            or hasattr(builtins.input, "side_effect")
        ):
            return self._sync_confirm(*args)

        future = asyncio.run_coroutine_threadsafe(self.confirm(*args), self.loop)
        try:
            decision = future.result()
        except concurrent.futures.CancelledError:
            return False
        check_cancelled()
        return decision

    def confirm_shell(self, command: str, display_text: str, *, force_confirm: bool = False) -> bool | str:
        """保留原始命令供權限判定，另提供執行環境資訊供確認畫面顯示。"""
        request = self._build_request((command,))
        if force_confirm:
            return self(
                replace(
                    request,
                    display_text=display_text,
                    policy=ConfirmationPolicy(allow_auto_approve=False, allow_allowlist=False),
                    permission_rule=None,
                )
            )
        return self(replace(request, display_text=display_text))

    @staticmethod
    def _is_fs_edit(command: str) -> bool:
        return command.startswith(_FS_EDIT_PREFIXES)

    @staticmethod
    def _build_request(args_tuple: tuple[Any, ...]) -> ConfirmationRequest:
        if len(args_tuple) == 1 and isinstance(args_tuple[0], ConfirmationRequest):
            return args_tuple[0]
        if len(args_tuple) == 1 and isinstance(args_tuple[0], str):
            raw_command = args_tuple[0]
            display_text = raw_command
            if ConfirmationBridge._is_fs_edit(raw_command):
                raw_target = _extract_fs_edit_target(raw_command)
                norm_target = _normalize_fs_approval_path(raw_target)
                risk_tier = "normal"
                risk_reason_key = ""
                if raw_target:
                    try:
                        risk_tier, risk_reason_key = classify_fs_write_risk(Path(raw_target))
                    except Exception:
                        risk_tier, risk_reason_key = "normal", ""
                return ConfirmationRequest(
                    display_text=_localize_fs_edit_text(raw_command),
                    policy=_FS_EDIT_POLICY,
                    target_path=norm_target or None,
                    risk_tier=risk_tier,
                    risk_reason_key=risk_reason_key,
                )
            safety = classify_command_safety(raw_command)
            if safety.verdict == CommandVerdict.CAUTION:
                cmd_policy = ConfirmationPolicy(allow_auto_approve=False, allow_allowlist=False)
                perm_rule = None
            else:
                cmd_policy = _DEFAULT_POLICY
                perm_rule = suggest_shell_prefix_rule(raw_command)
            return ConfirmationRequest(
                display_text=display_text,
                policy=cmd_policy,
                permission_rule=perm_rule,
                raw_command=raw_command,
            )
        if len(args_tuple) == 2 and isinstance(args_tuple[0], str) and isinstance(args_tuple[1], dict):
            tool_name, payload = args_tuple[0], args_tuple[1]
            mcp_server, raw_tool = parse_mcp_tool_name(tool_name)
            mcp_rule = format_mcp_rule(mcp_server, raw_tool)
            spec = _MCP_CONFIRM_SPECS.get(raw_tool)
            is_hard_floor = tool_name in ALWAYS_CONFIRM_MCP_TOOLS or raw_tool in ALWAYS_CONFIRM_MCP_TOOLS
            if spec is not None:
                policy = spec.policy
                if is_hard_floor and (policy.allow_auto_approve or policy.allow_allowlist):
                    policy = ConfirmationPolicy(
                        allow_auto_approve=False,
                        allow_allowlist=False,
                        allowlist_blocked_key=policy.allowlist_blocked_key,
                    )
                return ConfirmationRequest(
                    display_text=spec.formatter(tool_name, payload),
                    policy=policy,
                    tool_name=raw_tool,
                    mcp_server=mcp_server,
                    permission_rule=mcp_rule,
                )
            policy = (
                ConfirmationPolicy(allow_auto_approve=False, allow_allowlist=False)
                if is_hard_floor
                else _DEFAULT_POLICY
            )
            return ConfirmationRequest(
                display_text=_format_generic_mcp_call(tool_name, mcp_server, raw_tool, payload),
                policy=policy,
                tool_name=raw_tool,
                mcp_server=mcp_server,
                permission_rule=mcp_rule,
            )
        fallback_text = " ".join(
            json.dumps(a, ensure_ascii=False) if isinstance(a, (dict, list)) else str(a) for a in args_tuple
        )
        return ConfirmationRequest(display_text=fallback_text, policy=_DEFAULT_POLICY)

    def _enrich_request(self, request: ConfirmationRequest) -> ConfirmationRequest:
        if request.policy.is_fs_edit and request.target_path:
            agent = getattr(self, "agent", None)
            in_plan_fn = getattr(agent, "is_target_file_in_active_plan", None) if agent is not None else None
            if callable(in_plan_fn) and in_plan_fn(Path(request.target_path)) is False:
                return replace(request, out_of_plan=True)
        return request

    def _current_edit_policy(self) -> str:
        agent = getattr(self, "agent", None)
        if agent is not None:
            fn = getattr(agent, "effective_edit_policy", None)
            if callable(fn):
                res = fn()
                if res in ("auto", "ask", "strict"):
                    return res
            if getattr(agent, "edit_policy", None) == "strict":
                return "strict"
        state = getattr(self, "state", None)
        if state is not None:
            if getattr(state, "edit_policy", None) == "strict" and getattr(state, "accept_edits", False) is not True:
                return "strict"
            if getattr(state, "accept_edits", False) is True:
                return "auto"
        return "ask"

    def _current_untrusted_epoch(self) -> int:
        agent = getattr(self, "agent", None)
        raw = getattr(agent, "untrusted_epoch", 0) if agent is not None else 0
        return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0

    def _is_fs_escalated(self) -> bool:
        return _is_agent_untrusted_escalated(getattr(self, "agent", None), for_fs_edit=True)

    def _is_non_fs_escalated(self) -> bool:
        return _is_agent_non_fs_escalated(getattr(self, "agent", None))

    def _is_shell_epoch_acknowledged(self) -> bool:
        current_epoch = self._current_untrusted_epoch()
        if current_epoch <= 0:
            return True
        agent = getattr(self, "agent", None)
        agent_ack = getattr(agent, "_acknowledged_untrusted_epoch", 0) if agent is not None else 0
        if isinstance(agent_ack, int) and not isinstance(agent_ack, bool) and agent_ack >= current_epoch:
            return True
        state_ack = getattr(self.state, "acknowledged_shell_sandbox_epoch", 0)
        return isinstance(state_ack, int) and not isinstance(state_ack, bool) and state_ack >= current_epoch

    def _can_use_sandbox_epoch_shell(self, request: ConfirmationRequest | None) -> bool:
        if request is None or request.policy.is_fs_edit or self._is_mcp_request(request):
            return False
        if request.raw_command is None:
            return False
        if request.policy.allow_auto_approve is not True or request.policy.allow_allowlist is not True:
            return False
        if not request.permission_rule or not request.permission_rule.startswith("shell("):
            return False
        if evaluate_shell_permission(request.raw_command.strip()) in (
            PermissionDecision.DENY,
            PermissionDecision.ASK,
        ):
            return False
        return get_active_isolated_sandbox_mode(platform=sys.platform) is not None

    def _canonicalize_mcp_args(self, args_tuple: tuple[Any, ...]) -> tuple[Any, ...]:
        if len(args_tuple) == 2 and isinstance(args_tuple[0], str) and isinstance(args_tuple[1], dict):
            canonical = resolve_mcp_tool_name(getattr(self, "agent", None), args_tuple[0])
            if canonical and canonical != args_tuple[0]:
                return (canonical, args_tuple[1])
        return args_tuple

    def _build_mcp_grant_sources(self, request: ConfirmationRequest) -> frozenset[str]:
        grant_sources = set(_get_agent_untrusted_source_set(getattr(self, "agent", None)))
        source_tag = (
            f"mcp:{request.mcp_server}"
            if request.mcp_server
            else (f"mcp:{request.tool_name}" if request.tool_name else "")
        )
        if source_tag:
            grant_sources.add(source_tag)
        return frozenset(grant_sources)

    @staticmethod
    def _is_mcp_request(request: ConfirmationRequest) -> bool:
        return request.tool_name is not None and (request.permission_rule or "").startswith("mcp(")

    def _is_explicitly_denied(self, request: ConfirmationRequest) -> bool:
        if self._is_mcp_request(request):
            return evaluate_mcp_permission(request.mcp_server, request.tool_name or "") == PermissionDecision.DENY
        if not request.policy.is_fs_edit and request.raw_command is not None:
            return evaluate_shell_permission(request.raw_command) == PermissionDecision.DENY
        return False

    def _is_auto_allowed(self, request: ConfirmationRequest) -> bool:
        policy = request.policy
        if not policy.allow_auto_approve:
            return False

        if policy.is_fs_edit:
            current_policy = self._current_edit_policy()
            if current_policy == "strict":
                return False
            current_epoch = self._current_untrusted_epoch()
            approved_files = getattr(self.state, "session_approved_files", None)
            if isinstance(approved_files, dict) and request.target_path:
                if approved_files.get(request.target_path) == current_epoch:
                    return True
            if self._is_fs_escalated():
                return False
            if request.risk_tier != "normal" or request.out_of_plan:
                return False
            if current_policy == "auto" or getattr(self.state, "accept_edits", False) is True:
                return True
            return False

        if self._is_mcp_request(request):
            decision = evaluate_mcp_permission(request.mcp_server, request.tool_name or "")
            if decision in (PermissionDecision.DENY, PermissionDecision.ASK):
                return False
            escalated = self._is_non_fs_escalated()
            current_sources = _get_agent_untrusted_source_set(getattr(self, "agent", None))
            approved_mcp = getattr(self.state, "session_approved_mcp_tools", None)
            if isinstance(approved_mcp, dict) and request.permission_rule in approved_mcp:
                if not escalated or current_sources <= approved_mcp[request.permission_rule]:
                    return True
            if decision == PermissionDecision.ALLOW:
                if not escalated:
                    return True
                if request.mcp_server and current_sources <= {f"mcp:{request.mcp_server}"}:
                    return True
                return False
            return False

        cmd_text = (request.raw_command or request.display_text).strip()
        decision = evaluate_shell_permission(cmd_text)
        if decision in (PermissionDecision.DENY, PermissionDecision.ASK):
            return False
        if self._is_non_fs_escalated():
            if not self._can_use_sandbox_epoch_shell(request):
                return False
            current_epoch = self._current_untrusted_epoch()
            epoch_rules = getattr(self.state, "session_approved_shell_epoch_rules", None)
            if isinstance(epoch_rules, dict):
                for rule, granted_epoch in epoch_rules.items():
                    if granted_epoch == current_epoch and matches_shell_rule(rule, cmd_text):
                        return True
            return decision == PermissionDecision.ALLOW and self._is_shell_epoch_acknowledged()
        if decision == PermissionDecision.ALLOW:
            return True
        if is_command_allowed(request.display_text):
            return True
        approved_cmds = getattr(self.state, "session_approved_commands", set())
        if request.display_text.strip() in approved_cmds:
            return True
        approved_shell = getattr(self.state, "session_approved_shell_rules", set())
        return any(matches_shell_rule(rule, cmd_text) for rule in approved_shell)

    def _enable_accept_edits(self, *, acknowledge_taint: bool = False) -> None:
        self.state.edit_policy = "auto"
        self.state.accept_edits = True
        setter = getattr(self.agent, "set_edit_policy", None)
        if callable(setter):
            setter("auto")
        else:
            legacy_setter = getattr(self.agent, "set_accept_edits", None)
            if callable(legacy_setter):
                legacy_setter(True)
            else:
                self.agent.edit_policy = "auto"
                self.agent.accept_edits = True
                for sub in getattr(self.agent, "active_subagents", []):
                    sub.edit_policy = "auto"
                    sub.accept_edits = True
        if acknowledge_taint:
            ack_fn = getattr(self.agent, "acknowledge_untrusted_content", None)
            if callable(ack_fn):
                ack_fn()
            self.renderer.message(t("confirmation.untrusted_acknowledged_accept_edits"), "green")
        else:
            self.renderer.message(t("confirmation.accept_edits_enabled"), "green")

    def _permission_scope_key(self, request: ConfirmationRequest | None) -> str | None:
        """回傳確認面板應顯示的授權規則語系鍵；不應顯示時回傳 None。"""
        if request is None or request.policy.is_fs_edit or not request.policy.allow_allowlist:
            return None
        if not request.permission_rule:
            return None
        if self._is_mcp_request(request):
            if evaluate_mcp_permission(request.mcp_server, request.tool_name or "") == PermissionDecision.ASK:
                return None
            return "confirmation.permission_scope_line"
        if self._is_non_fs_escalated():
            if self._can_use_sandbox_epoch_shell(request):
                return "confirmation.permission_scope_epoch_line"
            return None
        if request.raw_command is not None and evaluate_shell_permission(request.raw_command) == PermissionDecision.ASK:
            return None
        return "confirmation.permission_scope_line"

    def _show_permission_scope_in_panel(self, request: ConfirmationRequest | None) -> bool:
        """判斷確認面板是否應顯示 a / A 對應的結構化授權規則。"""
        return self._permission_scope_key(request) is not None

    def _render_confirm_panel(
        self,
        command: str,
        *,
        is_fs_edit: bool = False,
        request: ConfirmationRequest | None = None,
    ) -> Any:
        self.renderer._ensure_newline()
        status = getattr(self.renderer, "_active_status", None)
        if status:
            status.stop()
            reset_live_render_shape(status)
        if is_fs_edit:
            title = t("confirmation.file_panel_title")
            planned = t("confirmation.planned_file_edit", command=command)
            border_style = "bold yellow"
            body_style = ""
        else:
            title = t("confirmation.panel_title")
            use_inline_header = (
                request is not None
                and request.raw_command is not None
                and "\n" not in request.raw_command
                and not command.startswith("[")
            )
            planned_key = "confirmation.planned_command_inline" if use_inline_header else "confirmation.planned_command"
            planned = t(planned_key, command=command)
            border_style = "bold red"
            body_style = "yellow"

        agent = getattr(self, "agent", None)
        notices: list[str] = []
        escalated = self._is_fs_escalated() if is_fs_edit else self._is_non_fs_escalated()
        if escalated:
            notice_key = (
                "confirmation.untrusted_hard_floor_notice"
                if request is not None and not request.policy.allow_auto_approve
                else "confirmation.untrusted_escalation_notice"
            )
            notices.append(t(notice_key, sources=_get_agent_untrusted_sources(agent)))
        if is_fs_edit and request is not None:
            if request.risk_tier == "elevated" and request.risk_reason_key:
                notices.append(t(request.risk_reason_key))
            if request.out_of_plan:
                notices.append(t("confirmation.fs_risk_out_of_plan"))
        scope_key = self._permission_scope_key(request)
        if scope_key is not None and request is not None and request.permission_rule:
            planned = f"{planned}\n{t(scope_key, rule=request.permission_rule)}"
        if notices:
            planned = "\n".join(notices) + f"\n\n{planned}"
            border_style = "bold red"

        self.renderer.console.print(
            Panel(
                Text(planned, style=body_style),
                title=title,
                title_align="left",
                border_style=border_style,
                expand=False,
            )
        )
        return status

    def _build_prompt_options(self, request: ConfirmationRequest, *, is_sync: bool) -> tuple[str, bool]:
        """依據安全政策與風險分級組裝誠實的確認提示文字與 Shift+Tab 允許旗標。"""
        if request.policy.is_fs_edit:
            current_policy = self._current_edit_policy()
            is_strict = current_policy == "strict"
            allow_file_session = not is_strict and request.policy.allow_allowlist and bool(request.target_path)
            allow_shift_tab = not is_strict and request.risk_tier == "normal" and not request.out_of_plan
            prompt = (
                t("confirmation.prompt_options_file") if allow_file_session else t("confirmation.prompt_options_single")
            )
            if allow_shift_tab:
                if self._is_fs_escalated():
                    prompt += t("confirmation.prompt_ack_accept_edits")
                elif is_sync:
                    prompt += t("confirmation.prompt_accept_edits_sync")
                else:
                    prompt += t("confirmation.prompt_accept_edits_async")
            return prompt, allow_shift_tab

        if self._is_mcp_request(request):
            decision = evaluate_mcp_permission(request.mcp_server, request.tool_name or "")
            if not request.policy.allow_allowlist or decision == PermissionDecision.ASK or not request.permission_rule:
                return t("confirmation.prompt_options_single"), False
            return t("confirmation.prompt_options_scoped"), False

        if self._is_non_fs_escalated():
            if self._can_use_sandbox_epoch_shell(request):
                return t("confirmation.prompt_options_shell_epoch"), False
            return t("confirmation.prompt_options_single"), False
        if not request.policy.allow_allowlist or (
            request.raw_command is not None and evaluate_shell_permission(request.raw_command) == PermissionDecision.ASK
        ):
            return t("confirmation.prompt_options_single"), False
        if request.permission_rule:
            return t("confirmation.prompt_options_scoped"), False
        return t("confirmation.prompt_options"), False

    def _apply_fixed_choice(self, answer: str, request: ConfirmationRequest) -> bool | None:
        """處理非自訂指示類的確認選項；若需進入自訂指示或直接輸入則回傳 None。"""
        if answer == "__ACCEPT_EDITS__":
            if self._current_edit_policy() == "strict" or request.risk_tier != "normal" or request.out_of_plan:
                return True
            self._enable_accept_edits(acknowledge_taint=self._is_fs_escalated())
            return True
        if answer in ("y", "Y"):
            return True
        if answer == "a":
            if not request.policy.allow_allowlist:
                if request.policy.allowlist_blocked_key:
                    self.renderer.message(t(request.policy.allowlist_blocked_key), "yellow")
                return True
            if request.policy.is_fs_edit:
                if self._current_edit_policy() == "strict":
                    self.renderer.message(t("confirmation.strict_single_only"), "yellow")
                    return True
                if request.target_path:
                    approved_files = getattr(self.state, "session_approved_files", None)
                    if not isinstance(approved_files, dict):
                        approved_files = {}
                        self.state.session_approved_files = approved_files
                    approved_files[request.target_path] = self._current_untrusted_epoch()
                    self.renderer.message(
                        t("confirmation.session_file_approved", command=request.display_text),
                        "green",
                    )
                    return True
            if self._is_mcp_request(request):
                if evaluate_mcp_permission(request.mcp_server, request.tool_name or "") == PermissionDecision.ASK:
                    self.renderer.message(t("confirmation.mcp_ask_single_only"), "yellow")
                    return True
                if request.permission_rule:
                    approved_mcp = getattr(self.state, "session_approved_mcp_tools", None)
                    if not isinstance(approved_mcp, dict):
                        approved_mcp = {}
                        self.state.session_approved_mcp_tools = approved_mcp
                    approved_mcp[request.permission_rule] = self._build_mcp_grant_sources(request)
                    self.renderer.message(
                        t("confirmation.session_mcp_approved", rule=request.permission_rule),
                        "green",
                    )
                    return True
            if not request.policy.is_fs_edit and self._is_non_fs_escalated():
                if self._can_use_sandbox_epoch_shell(request) and request.permission_rule:
                    current_epoch = self._current_untrusted_epoch()
                    epoch_rules = getattr(self.state, "session_approved_shell_epoch_rules", None)
                    if not isinstance(epoch_rules, dict):
                        epoch_rules = {}
                        self.state.session_approved_shell_epoch_rules = epoch_rules
                    epoch_rules[request.permission_rule] = current_epoch
                    self.state.acknowledged_shell_sandbox_epoch = current_epoch
                    self.renderer.message(
                        t("confirmation.session_shell_epoch_approved", rule=request.permission_rule),
                        "green",
                    )
                    return True
                self.renderer.message(t("confirmation.untrusted_shell_single_only"), "yellow")
                return True
            self.state.session_approved_commands.add(request.display_text.strip())
            if request.permission_rule and request.permission_rule.startswith("shell("):
                approved_shell = getattr(self.state, "session_approved_shell_rules", None)
                if not isinstance(approved_shell, set):
                    approved_shell = set()
                    self.state.session_approved_shell_rules = approved_shell
                approved_shell.add(request.permission_rule)
            self.renderer.message(
                t("confirmation.session_approved", command=request.permission_rule or request.display_text),
                "green",
            )
            return True
        if answer == "A":
            if not request.policy.allow_allowlist or not request.policy.allow_permanent_allowlist:
                if request.policy.allowlist_blocked_key:
                    self.renderer.message(t(request.policy.allowlist_blocked_key), "yellow")
                elif request.policy.is_fs_edit:
                    self.renderer.message(t("confirmation.fs_permanent_allowlist_blocked"), "yellow")
                return True
            if self._is_mcp_request(request):
                if evaluate_mcp_permission(request.mcp_server, request.tool_name or "") == PermissionDecision.ASK:
                    self.renderer.message(t("confirmation.mcp_ask_single_only"), "yellow")
                    return True
                if request.permission_rule:
                    added_rule = add_permission_rule("allow", request.permission_rule)
                    approved_mcp = getattr(self.state, "session_approved_mcp_tools", None)
                    if not isinstance(approved_mcp, dict):
                        approved_mcp = {}
                        self.state.session_approved_mcp_tools = approved_mcp
                    approved_mcp[request.permission_rule] = self._build_mcp_grant_sources(request)
                    self.renderer._ensure_newline()
                    self.renderer.message(
                        t("confirmation.permission_rule_added", rule=added_rule or request.permission_rule),
                        "green",
                    )
                    return True
            if not request.policy.is_fs_edit and self._is_non_fs_escalated():
                self.renderer.message(t("confirmation.untrusted_shell_single_only"), "yellow")
                return True
            if request.permission_rule and request.permission_rule.startswith("shell("):
                added_rule = add_permission_rule("allow", request.permission_rule)
                if added_rule:
                    approved_shell = getattr(self.state, "session_approved_shell_rules", None)
                    if not isinstance(approved_shell, set):
                        approved_shell = set()
                        self.state.session_approved_shell_rules = approved_shell
                    approved_shell.add(added_rule)
                    self.renderer._ensure_newline()
                    self.renderer.message(t("confirmation.permission_rule_added", rule=added_rule), "green")
                    return True
            allowed_cmd = add_command_to_allowlist(request.display_text)
            self.renderer._ensure_newline()
            self.renderer.message(t("confirmation.allowlisted", command=allowed_cmd), "green")
            return True
        if answer in ("n", "N"):
            return False
        return None

    @staticmethod
    def _is_likely_choice_typo(answer: str) -> bool:
        """辨識手滑誤按選項鍵（如 aa、yy、nn、ya），避免誤當成自訂指示拒絕工具並寫入規範。"""
        cleaned = answer.strip()
        if not cleaned:
            return False
        if cleaned.isascii() and not any(ch.isspace() for ch in cleaned) and len(cleaned) <= 3:
            return True
        unique_chars = {ch.lower() for ch in cleaned}
        return len(unique_chars) == 1 and next(iter(unique_chars)) in ("y", "a", "n", "c")

    def _record_custom_instruction(self, custom_inst: str) -> bool | str:
        if not custom_inst:
            self.renderer.message(t("confirmation.custom_instruction_empty"), "yellow")
            return False
        if hasattr(self.agent, "user_instructions"):
            self.agent.user_instructions.append(custom_inst)
        self.renderer.message(
            t("confirmation.custom_instruction_received", instruction=custom_inst),
            "green",
        )
        return custom_inst

    def _sync_confirm(self, *args_tuple: Any) -> bool | str:
        import builtins

        request = self._enrich_request(self._build_request(self._canonicalize_mcp_args(args_tuple)))
        command = request.display_text
        is_fs_edit = request.policy.is_fs_edit
        if self._is_explicitly_denied(request):
            self.renderer._ensure_newline()
            self.renderer.message(
                t("confirmation.rule_denied", rule=request.permission_rule or request.display_text),
                "red",
            )
            return False
        if self._is_auto_allowed(request):
            return True

        status = self._render_confirm_panel(command, is_fs_edit=is_fs_edit, request=request)
        prompt_msg, allow_shift_tab = self._build_prompt_options(request, is_sync=True)
        try:
            while True:
                if allow_shift_tab and sys.stdin.isatty():
                    import prompt_toolkit
                    from prompt_toolkit.keys import Keys

                    bindings = KeyBindings()

                    @bindings.add(Keys.BackTab)
                    def _accept_all(event: Any) -> None:
                        event.app.exit(result="__ACCEPT_EDITS__")

                    ans = prompt_toolkit.prompt(
                        prompt_msg,
                        key_bindings=bindings,
                        bottom_toolbar=lambda: toolbar(self.state, shutil.get_terminal_size().columns),
                    )
                    ans = ans.strip() if ans is not None else ""
                else:
                    ans = builtins.input(prompt_msg).strip()

                fixed = self._apply_fixed_choice(ans, request)
                if fixed is not None:
                    return fixed
                if ans in ("c", "C"):
                    self.renderer._ensure_newline()
                    inst_prompt = t("confirmation.custom_instruction_prompt")
                    custom_inst = builtins.input(inst_prompt).strip()
                    return self._record_custom_instruction(custom_inst)
                if ans:
                    if self._is_likely_choice_typo(ans):
                        self.renderer.message(t("confirmation.invalid_choice_retry", choice=ans), "yellow")
                        continue
                    return self._record_custom_instruction(ans)
                return False
        except EOFError, KeyboardInterrupt:
            return False
        finally:
            if status:
                reset_live_render_shape(status)
                status.start()

    async def confirm(self, *args: Any) -> bool | str:
        scope = current_scope.get()
        task = asyncio.current_task()
        if scope is not None and task is not None:
            scope.prompts.add(task)
        status = None
        try:
            async with self.lock:
                check_cancelled()
                request = self._enrich_request(self._build_request(self._canonicalize_mcp_args(args)))
                command = request.display_text
                is_edit = request.policy.is_fs_edit
                if self._is_explicitly_denied(request):
                    self.renderer._ensure_newline()
                    self.renderer.message(
                        t("confirmation.rule_denied", rule=request.permission_rule or request.display_text),
                        "red",
                    )
                    return False
                if self._is_auto_allowed(request):
                    return True

                status = self._render_confirm_panel(command, is_fs_edit=is_edit, request=request)
                prompt, allow_shift_tab = self._build_prompt_options(request, is_sync=False)
                bindings = KeyBindings()
                if allow_shift_tab:

                    @bindings.add("s-tab")
                    def accept_edits(event: Any) -> None:
                        event.app.exit(result="__ACCEPT_EDITS__")

                session: PromptSession[str] = PromptSession()
                while True:
                    answer = (
                        await session.prompt_async(
                            prompt,
                            key_bindings=bindings,
                            bottom_toolbar=lambda: toolbar(self.state, shutil.get_terminal_size().columns),
                            handle_sigint=False,
                        )
                    ).strip()
                    check_cancelled()

                    fixed = self._apply_fixed_choice(answer, request)
                    if fixed is not None:
                        return fixed
                    if answer in ("c", "C"):
                        inst_prompt = t("confirmation.custom_instruction_prompt")
                        answer = (await session.prompt_async(inst_prompt, handle_sigint=False)).strip()
                        check_cancelled()
                        return self._record_custom_instruction(answer)
                    if answer:
                        if self._is_likely_choice_typo(answer):
                            self.renderer.message(t("confirmation.invalid_choice_retry", choice=answer), "yellow")
                            continue
                        return self._record_custom_instruction(answer)
                    return False
        except EOFError:
            return False
        finally:
            if scope is not None and task is not None:
                scope.prompts.discard(task)
            if status and not (scope is not None and scope.cancelled.is_set()):
                reset_live_render_shape(status)
                status.start()
