"""管理權限規則檔 (permissions.json) 與會話暫時核准狀態的 CLI 指令 (/permissions)。"""

from pocket_agent.frontend.cli.commands.core import CliCommand, CommandContext, CommandResult
from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    DEFAULT_EDIT_POLICY,
    DEFAULT_UNTRUSTED_CONTENT_ESCALATE,
    VALID_PERMISSION_LISTS,
)
from pocket_agent.system.i18n import t
from pocket_agent.system.permissions import (
    PERMISSIONS_PATH,
    _load_allowlist,
    add_permission_rule,
    is_hard_floor_mcp_rule,
    load_permission_rules,
    normalize_edit_policy,
    parse_permission_rule,
    remove_permission_rule,
)


def _clear_session_approvals(state: object) -> None:
    """清空本次會話所有暫時性工具／指令／檔案核准快取。"""
    for attr in (
        "session_approved_mcp_tools",
        "session_approved_files",
        "session_approved_commands",
        "session_approved_shell_rules",
    ):
        container = getattr(state, attr, None)
        if isinstance(container, (dict, set)):
            container.clear()


class PermissionsCommand(CliCommand):
    """檢視與管理權限規則（/permissions [list|allow|ask|deny|remove|reset-session]）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        raw = args.strip()
        if not raw or raw.lower() == "list":
            self._render_summary(ctx)
            return CommandResult()

        parts = raw.split(maxsplit=1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub in VALID_PERMISSION_LISTS:
            if not rest:
                raise ValueError(t("perm_cmd.usage_add", action=sub))
            parsed = parse_permission_rule(rest)
            if parsed is None:
                raise ValueError(t("perm_cmd.invalid_rule", rule=rest))
            if sub == "allow" and is_hard_floor_mcp_rule(parsed.raw):
                raise ValueError(t("perm_cmd.hard_floor_blocked", rule=parsed.raw))
            added = add_permission_rule(sub, parsed.raw)
            if not added:
                raise ValueError(t("perm_cmd.invalid_rule", rule=rest))
            ctx.renderer.message(t("perm_cmd.rule_added", action=sub, rule=added), "green")
            return CommandResult()

        if sub == "remove":
            await self._handle_remove(ctx, rest)
            return CommandResult()

        if sub == "reset-session":
            _clear_session_approvals(ctx.state)
            ctx.renderer.message(t("perm_cmd.session_reset"), "green")
            return CommandResult()

        raise ValueError(t("perm_cmd.usage"))

    @staticmethod
    def _render_summary(ctx: CommandContext) -> None:
        edit_policy = normalize_edit_policy(
            getattr(ctx.state, "edit_policy", config.get("system.edit_policy", DEFAULT_EDIT_POLICY))
        )
        escalate_raw = config.get("system.untrusted_content_escalate", DEFAULT_UNTRUSTED_CONTENT_ESCALATE)
        escalate_on = (
            escalate_raw.strip().lower() not in ("0", "false", "no", "off")
            if isinstance(escalate_raw, str)
            else bool(escalate_raw)
        )
        escalate_label = t("perm_cmd.state_on") if escalate_on else t("perm_cmd.state_off")

        ctx.renderer.message(
            t("perm_cmd.header", edit_policy=edit_policy, escalate=escalate_label, path=PERMISSIONS_PATH),
            "cyan",
        )
        rules = load_permission_rules()
        for list_name in VALID_PERMISSION_LISTS:
            entries = rules.get(list_name, [])
            ctx.renderer.message(t("perm_cmd.section_title", list_name=list_name.upper(), count=len(entries)), "bold")
            if not entries:
                ctx.renderer.message(f"  {t('perm_cmd.empty_list')}", "dim")
            else:
                for entry in entries:
                    ctx.renderer.message(f"  • {entry}")

        legacy_cmds = _load_allowlist()
        if legacy_cmds:
            ctx.renderer.message(t("perm_cmd.legacy_allowlist", count=len(legacy_cmds)), "dim")

        approved_mcp = getattr(ctx.state, "session_approved_mcp_tools", None) or {}
        approved_shell = getattr(ctx.state, "session_approved_shell_rules", None) or set()
        approved_cmds = getattr(ctx.state, "session_approved_commands", None) or set()
        approved_files = getattr(ctx.state, "session_approved_files", None) or {}
        session_items: list[str] = [
            *sorted(approved_mcp),
            *sorted(approved_shell),
            *[f"shell({c})" for c in sorted(approved_cmds) if not c.startswith("shell(")],
            *[f"file({p})" for p in sorted(approved_files)],
        ]
        ctx.renderer.message(t("perm_cmd.session_header", count=len(session_items)), "bold")
        if not session_items:
            ctx.renderer.message(f"  {t('perm_cmd.empty_list')}", "dim")
        else:
            for item in session_items:
                ctx.renderer.message(f"  • {item}", "dim")

        ctx.renderer.message(t("perm_cmd.tip"), "dim")

    @staticmethod
    async def _handle_remove(ctx: CommandContext, rest: str) -> None:
        if rest:
            parts = rest.split(maxsplit=1)
            target_list: str | None = None
            rule_text = rest
            if parts[0].lower() in VALID_PERMISSION_LISTS and len(parts) == 2:
                target_list = parts[0].lower()
                rule_text = parts[1].strip()
            if remove_permission_rule(rule_text, list_name=target_list):
                ctx.renderer.message(t("perm_cmd.rule_removed", rule=rule_text), "green")
            else:
                ctx.renderer.message(t("perm_cmd.rule_not_found", rule=rule_text), "yellow")
            return

        rules = load_permission_rules()
        choices: list[str] = []
        choice_map: dict[str, tuple[str, str]] = {}
        for list_name in VALID_PERMISSION_LISTS:
            for entry in rules.get(list_name, []):
                label = f"[{list_name.upper()}] {entry}"
                choices.append(label)
                choice_map[label] = (list_name, entry)
        if not choices:
            ctx.renderer.message(t("perm_cmd.no_rules_to_remove"), "dim")
            return

        cancel_label = t("session_cmd.cancel")
        choices.append(cancel_label)
        selected = await ctx.reader.choose(t("perm_cmd.choose_remove"), choices)
        if not selected or selected == cancel_label or selected not in choice_map:
            ctx.renderer.message(t("perm_cmd.remove_cancelled"))
            return
        list_name, entry = choice_map[selected]
        if remove_permission_rule(entry, list_name=list_name):
            ctx.renderer.message(t("perm_cmd.rule_removed", rule=entry), "green")
