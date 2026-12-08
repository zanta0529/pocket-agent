"""會話進階工作流指令：/rewind（Turn 級回溯）、/fork（分支複製）與 /share（離線去敏匯出）。"""

import copy

from pocket_agent.frontend.cli.commands.core import CliCommand, CommandContext, CommandResult
from pocket_agent.frontend.cli.state import sync_session_context
from pocket_agent.system.i18n import t


class RewindCommand(CliCommand):
    """回溯至指定 Prompt Turn 開始前的程式碼與／或對話狀態（/rewind）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        if args.strip():
            raise ValueError(t("session_cmd.rewind_no_args"))
        snapshots = list(getattr(ctx.agent, "turn_snapshots", []) or [])
        if not snapshots:
            ctx.renderer.message(t("session_cmd.rewind_empty"))
            return CommandResult()

        cancel_label = t("session_cmd.cancel")
        choices: list[str] = []
        index_by_choice: dict[str, int] = {}
        for idx in range(len(snapshots) - 1, -1, -1):
            snap = snapshots[idx]
            label = t(
                "session_cmd.rewind_turn_item",
                idx=idx + 1,
                files=len(snap.file_changes),
                prompt=snap.prompt_preview or "—",
            )
            choices.append(label)
            index_by_choice[label] = idx
        choices.append(cancel_label)

        picked = await ctx.reader.choose(t("session_cmd.rewind_pick_turn"), choices)
        if not picked or picked == cancel_label or picked not in index_by_choice:
            ctx.renderer.message(t("session_cmd.rewind_cancelled"))
            return CommandResult()

        turn_idx = index_by_choice[picked]
        mode_both = t("session_cmd.rewind_mode_both")
        mode_chat = t("session_cmd.rewind_mode_chat")
        mode_code = t("session_cmd.rewind_mode_code")
        mode_choice = await ctx.reader.choose(
            t("session_cmd.rewind_pick_mode"),
            [mode_both, mode_chat, mode_code, cancel_label],
        )
        if not mode_choice or mode_choice == cancel_label:
            ctx.renderer.message(t("session_cmd.rewind_cancelled"))
            return CommandResult()

        restore_code = mode_choice in (mode_both, mode_code)
        restore_chat = mode_choice in (mode_both, mode_chat)
        result = ctx.agent.rewind_to_turn(
            turn_idx,
            restore_code=restore_code,
            restore_conversation=restore_chat,
        )
        if restore_chat:
            ctx.state.context_used_tokens = 0
        ctx.renderer.message(
            t(
                "session_cmd.rewind_done",
                prompt=result["prompt"],
                restored=len(result["restored"]),
                deleted=len(result["deleted"]),
                messages=result["history_len"],
            ),
            "green",
        )
        return CommandResult()


class ForkCommand(CliCommand):
    """複製目前對話為獨立新會話並切換過去繼續探索（/fork [新標題]）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        if not ctx.agent.history:
            ctx.renderer.message(t("session_cmd.fork_empty"))
            return CommandResult()
        if getattr(ctx.agent, "is_sensitive_session", False) is True:
            ctx.renderer.message(t("session_cmd.fork_sensitive"), "yellow")
            return CommandResult()

        from pocket_agent.core.sessions import load_session, make_title, new_session_id, save_session

        orig_id = ctx.state.session_id
        save_session(orig_id, ctx.agent.history)
        orig_data = load_session(orig_id) or {}
        orig_title = str(orig_data.get("title") or make_title(ctx.agent.history))

        fork_title = args.strip().replace("\n", " ")[:60] or f"{orig_title[:48]} (fork)"
        new_sid = new_session_id()
        forked_history = copy.deepcopy(ctx.agent.history)
        save_session(new_sid, forked_history, title=fork_title)
        sync_session_context(ctx.state, ctx.agent, new_sid)
        ctx.renderer.message(t("session_cmd.fork_done", id=new_sid, title=fork_title), "green")
        return CommandResult()


class ShareCommand(CliCommand):
    """將目前會話匯出為離線靜態 HTML 或確定性 JSON，預設自動去敏（/share [--json] [--no-redact] [path]）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        if not ctx.agent.history:
            ctx.renderer.message(t("session_cmd.share_empty"))
            return CommandResult()
        if getattr(ctx.agent, "is_sensitive_session", False) is True:
            ctx.renderer.message(t("session_cmd.share_sensitive"), "yellow")
            return CommandResult()

        as_json = False
        redact = True
        path_tokens: list[str] = []
        for token in args.split():
            if token == "--json":
                as_json = True
            elif token == "--no-redact":
                redact = False
            else:
                path_tokens.append(token)
        out_path = " ".join(path_tokens).strip() or None

        from pocket_agent.core.session_share import write_share_export
        from pocket_agent.core.sessions import make_title

        title = make_title(ctx.agent.history)
        try:
            written, redacted_count = write_share_export(
                ctx.agent.history,
                title=title,
                output_path=out_path,
                as_json=as_json,
                redact=redact,
                workspace_dirs=getattr(ctx.agent, "workspace_dirs", None),
            )
        except Exception as exc:
            ctx.renderer.message(t("session_cmd.share_failed", error=exc), "red")
            return CommandResult()

        ctx.renderer.message(
            t("session_cmd.share_done", path=written, redacted=redacted_count),
            "green",
        )
        return CommandResult()
