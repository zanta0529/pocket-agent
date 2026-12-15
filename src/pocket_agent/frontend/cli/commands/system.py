import difflib
from pathlib import Path

from rich.markdown import Markdown
from rich.syntax import Syntax
from rich.text import Text

from pocket_agent.frontend.cli.commands.core import CliCommand, CommandContext, CommandResult
from pocket_agent.system.i18n import t


async def switch_model(
    agent,
    state,
    provider: str,
    model: str,
    renderer,
) -> None:
    from pocket_agent.core.routing import set_auto_route_enabled
    from pocket_agent.system.auth import get_provider_client
    from pocket_agent.system.config import config
    from pocket_agent.system.providers import SUPPORTED_PROVIDERS

    if provider not in SUPPORTED_PROVIDERS or not model or any(c.isspace() for c in model):
        raise ValueError(t("system_cmd.model_usage", providers="|".join(SUPPORTED_PROVIDERS)))
    new_client = get_provider_client(provider=provider, model=model)
    old_client = agent.client
    was_auto_route = bool(getattr(state, "auto_route_enabled", False) or getattr(agent, "auto_route", None) is not None)
    # No await between construction and commit: all consumers see one state.
    agent.client, agent.model, agent.provider = new_client, model, provider
    if callable(getattr(type(agent), "_prune_stale_model_engines", None)):
        agent._prune_stale_model_engines()
    if was_auto_route:
        from pocket_agent.system.constants import DEFAULT_REASONING_EFFORT, VALID_REASONING_EFFORTS

        raw_effort = config.get("system.reasoning_effort")
        cleaned_effort = str(raw_effort).strip().lower() if raw_effort else DEFAULT_REASONING_EFFORT
        restored_effort = cleaned_effort if cleaned_effort in VALID_REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
        if callable(getattr(type(agent), "set_auto_route", None)):
            agent.set_auto_route(None)
        else:
            agent.auto_route = None
            agent.reasoning_effort = restored_effort
        state.auto_route_enabled = False
        state.active_phase = None
        state.reasoning_effort = getattr(agent, "reasoning_effort", restored_effort)
    state.provider, state.model = provider, model
    config.set("active_provider", provider)
    config.set("active_model", model)
    set_auto_route_enabled(False)
    renderer.message(t("system_cmd.model_switched", provider=provider, model=model), "green")

    if not config.get("system.context_window"):
        try:
            if hasattr(agent, "spawn_background_task"):
                agent.spawn_background_task(agent.engine.fetch_context_window())
        except Exception:
            pass

    try:
        await old_client.close()
    except Exception:
        renderer.message(t("system_cmd.model_close_warn"), "yellow")


async def switch_auto_route(
    agent,
    state,
    cfg,
    renderer,
) -> None:
    """原子性切換並持久化 Auto-Route 雙模型路由組態。"""
    from pocket_agent.core.routing import save_auto_route_profile, set_auto_route_enabled
    from pocket_agent.system.auth import get_provider_client
    from pocket_agent.system.config import config
    from pocket_agent.system.providers import SUPPORTED_PROVIDERS

    if cfg.provider not in SUPPORTED_PROVIDERS:
        raise ValueError(t("system_cmd.model_usage", providers="|".join(SUPPORTED_PROVIDERS)))

    new_client = get_provider_client(provider=cfg.provider, model=cfg.planner.model)
    old_client = agent.client
    # No await between construction and commit: all consumers see one state.
    agent.client = new_client
    agent.provider = cfg.provider
    if callable(getattr(type(agent), "set_auto_route", None)):
        agent.set_auto_route(cfg)
    else:
        agent.auto_route = cfg
        agent.model = cfg.planner.model
        agent.reasoning_effort = cfg.planner.reasoning_effort

    state.provider = cfg.provider
    state.model = cfg.planner.model
    state.reasoning_effort = cfg.planner.reasoning_effort
    state.auto_route_enabled = True
    state.planner_model = cfg.planner.model
    state.planner_effort = cfg.planner.reasoning_effort
    state.executor_model = cfg.executor.model
    state.executor_effort = cfg.executor.reasoning_effort
    state.active_phase = None

    save_auto_route_profile(cfg)
    set_auto_route_enabled(True)
    config.set("active_provider", cfg.provider)
    config.set("active_model", cfg.planner.model)

    renderer.message(
        t(
            "system_cmd.auto_route_switched",
            provider=cfg.provider,
            planner=cfg.planner.model,
            planner_effort=cfg.planner.reasoning_effort.capitalize(),
            executor=cfg.executor.model,
            executor_effort=cfg.executor.reasoning_effort.capitalize(),
        ),
        "green",
    )

    try:
        await old_client.close()
    except Exception:
        renderer.message(t("system_cmd.model_close_warn"), "yellow")


def _provider_supports_reasoning(provider: str) -> bool:
    from pocket_agent.engines.factory import provider_supports_reasoning

    return provider_supports_reasoning(provider)


def _agent_supports_reasoning(agent: object, state: object) -> bool:
    if agent is not None:
        flag = getattr(agent, "supports_reasoning_effort", None)
        if isinstance(flag, bool):
            return flag
    return _provider_supports_reasoning(str(getattr(state, "provider", "") or ""))


async def _choose_role_model(ctx: CommandContext, prompt_key: str, models: list[str]) -> str | None:
    selected = await ctx.reader.choose(t(prompt_key), models)
    if not selected:
        return None
    cleaned = selected.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError(t("system_cmd.auto_route_invalid_model"))
    return cleaned


async def _choose_role_effort(
    ctx: CommandContext,
    role_name: str,
    current_effort: str,
    *,
    recommended: str,
) -> str | None:
    base_keys = list(ReasoningCommand._CHOICE_KEYS)
    ordered_keys = sorted(
        base_keys,
        key=lambda item: 0 if item[0] == recommended else 1,
    )
    choices_resolved = [(key, t(i18n_key)) for key, i18n_key in ordered_keys]
    labels = [label for _, label in choices_resolved]
    selected = await ctx.reader.choose(
        t("system_cmd.auto_route_choose_role_effort", role=role_name, current=current_effort.capitalize()),
        labels,
    )
    if not selected:
        return None
    return next((key for key, label in choices_resolved if label == selected), None)


async def _configure_auto_route_role(
    ctx: CommandContext,
    role_name: str,
    prompt_key: str,
    models: list[str],
    *,
    current_effort: str = "auto",
    recommended_effort: str = "auto",
    supports_reasoning: bool = True,
):
    from pocket_agent.core.routing import RoleModelConfig

    model = await _choose_role_model(ctx, prompt_key, models)
    if not model:
        return None
    if not supports_reasoning:
        return RoleModelConfig(model=model, reasoning_effort="auto")
    effort = await _choose_role_effort(
        ctx,
        role_name,
        current_effort,
        recommended=recommended_effort,
    )
    if not effort:
        return None
    return RoleModelConfig(model=model, reasoning_effort=effort)


async def _run_auto_route_wizard(ctx: CommandContext, provider: str, models: list[str]):
    from pocket_agent.core.routing import (
        AutoRouteConfig,
        resolve_auto_route_review_settings,
        resolve_auto_route_subagent_role,
    )
    from pocket_agent.system.constants import DEFAULT_AUTO_ROUTE_MAX_REPLANS, PROVIDER_OLLAMA

    supports_reasoning = _provider_supports_reasoning(provider)
    if not supports_reasoning:
        ctx.renderer.message(t("system_cmd.auto_route_reasoning_unsupported", provider=provider), "dim")

    planner = await _configure_auto_route_role(
        ctx,
        "Planner",
        "system_cmd.auto_route_choose_planner_model",
        models,
        current_effort="high",
        recommended_effort="high",
        supports_reasoning=supports_reasoning,
    )
    if planner is None:
        return None

    executor = await _configure_auto_route_role(
        ctx,
        "Executor",
        "system_cmd.auto_route_choose_executor_model",
        models,
        current_effort="medium",
        recommended_effort="medium",
        supports_reasoning=supports_reasoning,
    )
    if executor is None:
        return None

    if provider == PROVIDER_OLLAMA and planner.model != executor.model:
        ctx.renderer.message(t("system_cmd.auto_route_ollama_vram_hint"), "yellow")

    max_reviews, review_interval, final_review = resolve_auto_route_review_settings()
    subagent_role = resolve_auto_route_subagent_role()
    return AutoRouteConfig(
        provider=provider,
        planner=planner,
        executor=executor,
        max_replans=DEFAULT_AUTO_ROUTE_MAX_REPLANS,
        max_reviews=max_reviews,
        review_interval=review_interval,
        final_review=final_review,
        subagent_role=subagent_role,
    )


async def _run_auto_route_menu(ctx: CommandContext, provider: str, models: list[str]):
    from pocket_agent.core.routing import AutoRouteConfig, load_auto_route_profile

    existing = load_auto_route_profile(provider)
    if existing is None:
        return await _run_auto_route_wizard(ctx, provider, models)

    enable_label = t("system_cmd.auto_route_action_enable")
    edit_p_label = t("system_cmd.auto_route_action_edit_planner")
    edit_e_label = t("system_cmd.auto_route_action_edit_executor")
    reconfig_label = t("system_cmd.auto_route_action_reconfigure")
    cancel_label = t("session_cmd.cancel")

    action = await ctx.reader.choose(
        t(
            "system_cmd.auto_route_menu_title",
            provider=provider,
            planner=existing.planner.model,
            planner_effort=existing.planner.reasoning_effort.capitalize(),
            executor=existing.executor.model,
            executor_effort=existing.executor.reasoning_effort.capitalize(),
        ),
        [enable_label, edit_p_label, edit_e_label, reconfig_label, cancel_label],
    )
    if not action or action == cancel_label:
        return None
    if action == enable_label:
        return existing
    if action == reconfig_label:
        return await _run_auto_route_wizard(ctx, provider, models)
    if action == edit_p_label:
        supports_reasoning = _provider_supports_reasoning(provider)
        if not supports_reasoning:
            ctx.renderer.message(t("system_cmd.auto_route_reasoning_unsupported", provider=provider), "dim")
        planner = await _configure_auto_route_role(
            ctx,
            "Planner",
            "system_cmd.auto_route_choose_planner_model",
            models,
            current_effort=existing.planner.reasoning_effort,
            recommended_effort=existing.planner.reasoning_effort,
            supports_reasoning=supports_reasoning,
        )
        if planner is None:
            return None
        return AutoRouteConfig(
            provider=provider,
            planner=planner,
            executor=existing.executor,
            max_replans=existing.max_replans,
            max_reviews=existing.max_reviews,
            review_interval=existing.review_interval,
            final_review=existing.final_review,
            subagent_role=existing.subagent_role,
        )
    if action == edit_e_label:
        supports_reasoning = _provider_supports_reasoning(provider)
        if not supports_reasoning:
            ctx.renderer.message(t("system_cmd.auto_route_reasoning_unsupported", provider=provider), "dim")
        executor = await _configure_auto_route_role(
            ctx,
            "Executor",
            "system_cmd.auto_route_choose_executor_model",
            models,
            current_effort=existing.executor.reasoning_effort,
            recommended_effort=existing.executor.reasoning_effort,
            supports_reasoning=supports_reasoning,
        )
        if executor is None:
            return None
        return AutoRouteConfig(
            provider=provider,
            planner=existing.planner,
            executor=executor,
            max_replans=existing.max_replans,
            max_reviews=existing.max_reviews,
            review_interval=existing.review_interval,
            final_review=existing.final_review,
            subagent_role=existing.subagent_role,
        )
    return None


def _build_model_choices_with_auto_route(provider: str, models: list[str]) -> tuple[str, list[str]]:
    from pocket_agent.core.routing import load_auto_route_profile

    existing = load_auto_route_profile(provider)
    if existing is not None:
        ar_label = t(
            "system_cmd.model_auto_route_configured",
            planner=existing.planner.model,
            planner_effort=existing.planner.reasoning_effort.capitalize(),
            executor=existing.executor.model,
            executor_effort=existing.executor.reasoning_effort.capitalize(),
        )
    else:
        ar_label = t("system_cmd.model_auto_route_option")
    return ar_label, [ar_label, *models]


async def do_model_flow(ctx: CommandContext, args: str) -> None:
    from pocket_agent.core.routing import load_auto_route_profile
    from pocket_agent.system.auth import fetch_available_models
    from pocket_agent.system.constants import AUTO_ROUTE_MODEL_SENTINEL
    from pocket_agent.system.providers import PROVIDER_STRATEGIES, SUPPORTED_PROVIDERS

    if args:
        parts = args.split()
        if len(parts) == 1:
            from pocket_agent.system.config import config

            active_provider = config.get("active_provider", "openai")
            candidate = parts[0]
            if candidate in SUPPORTED_PROVIDERS and not (active_provider == "ollama" and candidate == "mistral"):
                provider = candidate
                try:
                    models = fetch_available_models(provider)
                except Exception:
                    models = []
                if not models:
                    ctx.renderer.message(t("system_cmd.model_fetch_failed"), "yellow")
                ar_label, choices = _build_model_choices_with_auto_route(provider, models)
                model = await ctx.reader.choose(t("system_cmd.model_choose_name"), choices)
                if not model:
                    return
                if model == ar_label:
                    cfg = await _run_auto_route_menu(ctx, provider, models)
                    if cfg is not None:
                        await switch_auto_route(ctx.agent, ctx.state, cfg, ctx.renderer)
                    return
            elif candidate.lower() == AUTO_ROUTE_MODEL_SENTINEL:
                provider = getattr(ctx.state, "provider", None) or active_provider
                cfg = load_auto_route_profile(provider)
                if cfg is None:
                    try:
                        models = fetch_available_models(provider)
                    except Exception:
                        models = []
                    cfg = await _run_auto_route_wizard(ctx, provider, models)
                if cfg is not None:
                    await switch_auto_route(ctx.agent, ctx.state, cfg, ctx.renderer)
                return
            else:
                provider = active_provider
                model = candidate
        elif len(parts) == 2:
            provider, model = parts
            if model.lower() == AUTO_ROUTE_MODEL_SENTINEL:
                if provider not in SUPPORTED_PROVIDERS:
                    raise ValueError(
                        t("system_cmd.model_unsupported_provider", providers=", ".join(SUPPORTED_PROVIDERS))
                    )
                cfg = load_auto_route_profile(provider)
                if cfg is None:
                    try:
                        models = fetch_available_models(provider)
                    except Exception:
                        models = []
                    cfg = await _run_auto_route_wizard(ctx, provider, models)
                if cfg is not None:
                    await switch_auto_route(ctx.agent, ctx.state, cfg, ctx.renderer)
                return
        else:
            raise ValueError(t("system_cmd.model_usage_opt", providers="|".join(SUPPORTED_PROVIDERS)))
    else:
        # 轉換為 display_name 顯示
        display_choices = [PROVIDER_STRATEGIES[p].display_name for p in SUPPORTED_PROVIDERS]
        chosen_display = await ctx.reader.choose(t("system_cmd.model_choose_provider"), display_choices)
        if not chosen_display:
            return

        # 轉回 internal ID
        provider = next((p for p in SUPPORTED_PROVIDERS if PROVIDER_STRATEGIES[p].display_name == chosen_display), None)
        if not provider or provider not in SUPPORTED_PROVIDERS:
            raise ValueError(t("system_cmd.model_unsupported_provider", providers=", ".join(SUPPORTED_PROVIDERS)))

        try:
            models = fetch_available_models(provider)
        except Exception:
            models = []
        if not models:
            ctx.renderer.message(t("system_cmd.model_fetch_failed"), "yellow")
        ar_label, choices = _build_model_choices_with_auto_route(provider, models)
        model = await ctx.reader.choose(t("system_cmd.model_choose_name"), choices)
        if not model:
            return
        if model == ar_label:
            cfg = await _run_auto_route_menu(ctx, provider, models)
            if cfg is not None:
                await switch_auto_route(ctx.agent, ctx.state, cfg, ctx.renderer)
            return
    await switch_model(ctx.agent, ctx.state, provider, model, ctx.renderer)


class ReasoningCommand(CliCommand):
    """在對話中即時切換 LLM 推理強度 (auto / high / medium / low / none)。"""

    _CHOICE_KEYS = (
        ("auto", "system_cmd.reasoning_auto"),
        ("high", "system_cmd.reasoning_high"),
        ("medium", "system_cmd.reasoning_medium"),
        ("low", "system_cmd.reasoning_low"),
        ("none", "system_cmd.reasoning_none"),
    )

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        if not _agent_supports_reasoning(ctx.agent, ctx.state):
            provider = str(getattr(ctx.state, "provider", "") or getattr(ctx.agent, "provider", "") or "")
            ctx.renderer.message(t("system_cmd.auto_route_reasoning_unsupported", provider=provider), "yellow")
            return CommandResult()

        from pocket_agent.core.routing import AutoRouteConfig, RoleModelConfig, save_auto_route_profile
        from pocket_agent.system.constants import VALID_REASONING_EFFORTS

        if getattr(ctx.state, "auto_route_enabled", False) and getattr(ctx.agent, "auto_route", None) is not None:
            ar_cfg = ctx.agent.auto_route
            parts = args.strip().lower().split()
            if not parts:
                p_label = t(
                    "system_cmd.reasoning_role_planner_label",
                    model=ar_cfg.planner.model,
                    effort=ar_cfg.planner.reasoning_effort.capitalize(),
                )
                e_label = t(
                    "system_cmd.reasoning_role_executor_label",
                    model=ar_cfg.executor.model,
                    effort=ar_cfg.executor.reasoning_effort.capitalize(),
                )
                selected_role = await ctx.reader.choose(t("system_cmd.reasoning_choose_role"), [p_label, e_label])
                if not selected_role:
                    return CommandResult()
                role = "planner" if selected_role == p_label else "executor"
                current = ar_cfg.planner.reasoning_effort if role == "planner" else ar_cfg.executor.reasoning_effort
                choices_resolved = [(key, t(i18n_key)) for key, i18n_key in self._CHOICE_KEYS]
                selected = await ctx.reader.choose(
                    t("system_cmd.reasoning_choose", current=current.capitalize()),
                    [label for _, label in choices_resolved],
                )
                if not selected:
                    return CommandResult()
                level = next((key for key, label in choices_resolved if label == selected), None)
                if not level:
                    return CommandResult()
            elif len(parts) == 2 and parts[0] in ("planner", "executor") and parts[1] in VALID_REASONING_EFFORTS:
                role, level = parts
            else:
                raise ValueError(t("system_cmd.reasoning_auto_route_usage", efforts="|".join(VALID_REASONING_EFFORTS)))

            if role == "planner":
                updated_cfg = AutoRouteConfig(
                    provider=ar_cfg.provider,
                    planner=RoleModelConfig(model=ar_cfg.planner.model, reasoning_effort=level),
                    executor=ar_cfg.executor,
                    max_replans=ar_cfg.max_replans,
                )
                ctx.state.planner_effort = level
                ctx.state.reasoning_effort = level
            else:
                updated_cfg = AutoRouteConfig(
                    provider=ar_cfg.provider,
                    planner=ar_cfg.planner,
                    executor=RoleModelConfig(model=ar_cfg.executor.model, reasoning_effort=level),
                    max_replans=ar_cfg.max_replans,
                )
                ctx.state.executor_effort = level

            ctx.agent.set_auto_route(updated_cfg)
            save_auto_route_profile(updated_cfg)
            role_title = "Planner" if role == "planner" else "Executor"
            ctx.renderer.message(
                t("system_cmd.reasoning_role_set", role=role_title, level=level.capitalize()),
                "green",
            )
            return CommandResult()

        raw = args.strip().lower()
        if not raw:
            current = str(getattr(ctx.agent, "reasoning_effort", "auto") or "auto").lower()
            choices_resolved = [(key, t(i18n_key)) for key, i18n_key in self._CHOICE_KEYS]
            labels = [label for _, label in choices_resolved]
            selected = await ctx.reader.choose(
                t("system_cmd.reasoning_choose", current=current.capitalize()),
                labels,
            )
            if not selected:
                return CommandResult()
            level = next((key for key, label in choices_resolved if label == selected), None)
            if not level:
                return CommandResult()
        else:
            if raw not in VALID_REASONING_EFFORTS:
                raise ValueError(t("system_cmd.reasoning_usage", efforts="|".join(VALID_REASONING_EFFORTS)))
            level = raw

        from pocket_agent.system.config import config

        ctx.agent.reasoning_effort = level
        ctx.state.reasoning_effort = level
        config.set("system.reasoning_effort", level)
        ctx.renderer.message(t("system_cmd.reasoning_set", level=level.capitalize()), "green")
        return CommandResult()


class AddDirCommand(CliCommand):
    """授權額外工作區目錄（/add-dir <path>）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        if not args.strip():
            raise ValueError(t("system_cmd.add_dir_usage"))
        status, msg, target_dir = ctx.agent.check_new_workspace_dir(args.strip())
        if status in ("invalid", "not_found"):
            raise ValueError(msg)
        if status in ("in_default", "already_authorized"):
            ctx.renderer.message(f"✓ {msg}", "green")
            return CommandResult()

        warn_text = Text()
        warn_text.append(t("system_cmd.add_dir_warning"), style="bold red")
        warn_text.append(t("system_cmd.add_dir_confirm_msg", msg=msg))
        ctx.renderer.console.print(warn_text)

        allow_label = t("system_cmd.allow")
        deny_label = t("system_cmd.deny")
        confirm = await ctx.reader.choose(t("system_cmd.choose_prompt"), [allow_label, deny_label])
        if confirm == allow_label and target_dir is not None:
            ctx.agent.add_workspace_dir(target_dir)
            ctx.renderer.message(t("system_cmd.add_dir_authorized", path=target_dir), "green")
        else:
            ctx.renderer.message(t("system_cmd.add_dir_denied"), "yellow")
        return CommandResult()


class RmDirCommand(CliCommand):
    """移除額外授權的工作區目錄（/rm-dir [<path>]）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        target = args.strip()
        if not target:
            dirs = list(getattr(ctx.agent, "workspace_dirs", []))
            if not dirs:
                ctx.renderer.message(t("system_cmd.rm_dir_empty"))
                return CommandResult()
            cancel_label = t("session_cmd.cancel")
            selected = await ctx.reader.choose(t("system_cmd.rm_dir_choose"), [*dirs, cancel_label])
            if not selected or selected == cancel_label:
                ctx.renderer.message(t("system_cmd.rm_dir_cancelled"))
                return CommandResult()
            target = selected

        success, msg = ctx.agent.remove_workspace_dir(target)
        if not success:
            raise ValueError(msg)
        ctx.renderer.message(f"✓ {msg}", "green")
        return CommandResult()


class WorkspaceCommand(CliCommand):
    """顯示目前預設與額外授權之工作區目錄（/workspace）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        lines = [t("system_cmd.workspace_default"), f"  {Path.cwd().resolve()}"]
        if ctx.agent.workspace_dirs:
            lines.append(t("system_cmd.workspace_extra"))
            for wd in ctx.agent.workspace_dirs:
                lines.append(f"  {wd}")
        else:
            lines.append(t("system_cmd.workspace_extra_none"))
        ctx.renderer.message("\n".join(lines), "cyan")
        return CommandResult()


class ModelCommand(CliCommand):
    """切換供應商與模型（/model [<provider>] <model>）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        await do_model_flow(ctx, args)
        return CommandResult()


class LearnCommand(CliCommand):
    """從對話歷史萃取並儲存 Skill（/learn）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        from pocket_agent.extensions.skills import save_skill
        from pocket_agent.system.registry import parse_frontmatter

        ctx.renderer.message(t("system_cmd.learn_extracting"), "dim")
        skill_content = await ctx.agent.extract_skill()
        meta, body = parse_frontmatter(skill_content)
        suggested_name = meta.get("name", "")
        suggested_desc = meta.get("description", "")

        ctx.renderer.console.print(Markdown(skill_content))

        skill_name = await ctx.reader.read(
            t("system_cmd.learn_name_prompt"),
            default=suggested_name,
        )
        if not skill_name:
            ctx.renderer.message(t("system_cmd.learn_cancelled"))
            return CommandResult()

        skill_desc = await ctx.reader.read(t("system_cmd.learn_desc_prompt"), default=suggested_desc)
        scope = await ctx.reader.choose(t("system_cmd.learn_scope_choose"), ["workspace", "global"])
        if scope:
            save_path = save_skill(skill_name.strip(), skill_desc.strip(), body.strip(), scope)
            ctx.renderer.message(t("system_cmd.learn_saved", path=save_path), "green")
        else:
            ctx.renderer.message(t("system_cmd.learn_cancelled"))
        return CommandResult()


class UndoCommand(CliCommand):
    """檢視差異並還原最近一次備份之檔案（/undo [<path>]）。"""

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        from pocket_agent.system.sys_commands import sys_registry

        target = args.strip()
        if target:
            res = sys_registry.execute(f"/undo {target}", ctx.agent)
            if res is None or res.status == "error":
                raise ValueError(res.message if res else t("system_cmd.undo_failed"))
            ctx.renderer.message(res.message, "green")
            return CommandResult()

        res = sys_registry.execute("/undo", ctx.agent)
        if res is None or res.status == "error":
            raise ValueError(res.message if res else t("system_cmd.undo_no_backup"))

        mapping = res.payload.get("mapping", {})
        if not mapping:
            ctx.renderer.message(t("system_cmd.undo_no_backup_msg"))
            return CommandResult()

        choices = []
        choice_map = {}
        for orig, bkup in reversed(mapping.items()):
            parts = Path(bkup).name.split("_")
            if len(parts) >= 2 and len(parts[0]) == 8 and len(parts[1]) == 6:
                d_str = f"{parts[0][:4]}-{parts[0][4:6]}-{parts[0][6:8]} {parts[1][:2]}:{parts[1][2:4]}:{parts[1][4:6]}"
                display = f"[{d_str}] {orig}"
            else:
                display = orig
            choices.append(display)
            choice_map[display] = orig
        cancel_label = t("session_cmd.cancel")
        choices.append(cancel_label)

        selected = await ctx.reader.choose(t("system_cmd.undo_choose"), choices)
        if not selected or selected == cancel_label:
            ctx.renderer.message(t("system_cmd.undo_cancelled"))
            return CommandResult()

        orig_path_str = choice_map[selected]
        backup_path_str = mapping[orig_path_str]
        try:
            op = Path(orig_path_str)
            bp = Path(backup_path_str)
            orig_lines = op.read_text(encoding="utf-8").splitlines(keepends=True) if op.exists() else []
            bkup_lines = bp.read_text(encoding="utf-8").splitlines(keepends=True) if bp.exists() else []
            diff = list(
                difflib.unified_diff(
                    orig_lines, bkup_lines, fromfile=f"Current: {op.name}", tofile=f"Backup: {bp.name}", n=5
                )
            )
            if not diff:
                ctx.renderer.message(t("system_cmd.undo_no_backup_msg"), "yellow")
                return CommandResult()
            ctx.renderer.console.print(f"\n[bold cyan]{t('system_cmd.undo_diff_header')}[/bold cyan]")
            ctx.renderer.console.print(Syntax("".join(diff), "diff", theme="monokai", background_color="default"))
            ctx.renderer.console.print("[bold cyan]───────────────────────────────────────────────[/bold cyan]\n")
        except UnicodeDecodeError:
            ctx.renderer.message(t("system_cmd.undo_diff_binary"), "yellow")
        except Exception as exc:
            ctx.renderer.message(t("system_cmd.undo_diff_error", error=exc), "yellow")

        confirm_yes = t("system_cmd.undo_confirm_yes")
        confirm = await ctx.reader.choose(t("system_cmd.undo_confirm_prompt"), [confirm_yes, cancel_label])
        if confirm != confirm_yes:
            ctx.renderer.message(t("system_cmd.undo_cancelled"))
            return CommandResult()

        restore_result = sys_registry.execute(f"/undo {orig_path_str}", ctx.agent)
        if restore_result and restore_result.status == "success":
            ctx.renderer.message(restore_result.message, "green")
        else:
            ctx.renderer.message(
                restore_result.message if restore_result else t("system_cmd.undo_failed"),
                "red",
            )
        return CommandResult()


class ConfigCommand(CliCommand):
    """互動式檢視與編輯全域設定（/config [set <key> <value>]）。"""

    @staticmethod
    def _flatten(data: dict, parent_key: str = "", sep: str = ".") -> dict:
        items: dict = {}
        for k, v in data.items():
            new_key = f"{parent_key}{sep}{k}" if parent_key else k
            if isinstance(v, dict):
                items.update(ConfigCommand._flatten(v, new_key, sep=sep))
            else:
                items[new_key] = v
        return items

    @staticmethod
    def _is_secret_key(key: str) -> bool:
        from pocket_agent.system.config import is_secret_config_key

        return is_secret_config_key(key)

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        from pocket_agent.system.config import config
        from pocket_agent.system.constants import VALID_EDIT_POLICIES
        from pocket_agent.system.sys_commands import sys_registry

        if args.strip():
            res = sys_registry.execute(f"/config {args}", ctx.agent)
            if res is None or res.status == "error":
                raise ValueError(res.message if res else t("system_cmd.config_cmd_failed"))
            if ctx.agent is not None and hasattr(ctx.agent, "edit_policy"):
                ctx.state.edit_policy = getattr(ctx.agent, "edit_policy", ctx.state.edit_policy)
                ctx.state.accept_edits = bool(getattr(ctx.agent, "accept_edits", ctx.state.accept_edits))
            ctx.renderer.console.print(res.message)
            return CommandResult()

        add_item_label = t("system_cmd.config_add_item")
        exit_label = t("system_cmd.config_exit")

        while True:
            flat_data = self._flatten(config.to_dict())
            choices = []
            keys_list = []
            for k, v in flat_data.items():
                if self._is_secret_key(k):
                    display_v = f"{v[:3]}********{v[-3:]}" if isinstance(v, str) and len(v) > 6 else "********"
                else:
                    display_v = str(v)
                choices.append(f"{k} = {display_v}")
                keys_list.append(k)

            choices.extend([add_item_label, exit_label])
            selected = await ctx.reader.choose(t("system_cmd.config_menu_title"), choices)
            if not selected or selected == exit_label:
                ctx.renderer.message(t("system_cmd.config_exited"))
                return CommandResult()

            if selected == add_item_label:
                new_key = await ctx.reader.read(t("system_cmd.config_new_key_prompt"))
                if not new_key:
                    continue
                is_secret = self._is_secret_key(new_key)
                new_val = await ctx.reader.read(
                    t("system_cmd.config_new_val_prompt", key=new_key),
                    is_password=is_secret,
                )
                if new_val:
                    res = sys_registry.execute(f"/config set {new_key.strip()} {new_val.strip()}", ctx.agent)
                    if res:
                        ctx.renderer.message(res.message, "cyan")
                continue

            idx = choices.index(selected)
            key = keys_list[idx]
            current_val = str(flat_data[key])
            is_secret = self._is_secret_key(key)

            if key == "locale":
                from pocket_agent.system.i18n import get_available_locales

                available_locales = get_available_locales()
                new_val = await ctx.reader.choose(t("system_cmd.config_choose_key", key=key), available_locales)
            elif key == "system.edit_policy":
                new_val = await ctx.reader.choose(
                    t("system_cmd.config_choose_key", key=key),
                    list(VALID_EDIT_POLICIES),
                )
            else:
                prompt_msg = (
                    t("system_cmd.config_edit_secret", key=key)
                    if is_secret
                    else t("system_cmd.config_edit_normal", key=key)
                )
                new_val = await ctx.reader.read(
                    prompt_msg, default="" if is_secret else current_val, is_password=is_secret
                )

            if new_val is not None and new_val.strip() and new_val != current_val:
                res = sys_registry.execute(f"/config set {key} {new_val.strip()}", ctx.agent)
                if res:
                    if ctx.agent is not None and hasattr(ctx.agent, "edit_policy"):
                        ctx.state.edit_policy = getattr(ctx.agent, "edit_policy", ctx.state.edit_policy)
                        ctx.state.accept_edits = bool(getattr(ctx.agent, "accept_edits", ctx.state.accept_edits))
                    ctx.renderer.message(res.message, "cyan")


class TuneCommand(CliCommand):
    """切換工具表面與上下文精簡配置檔（/tune [auto|full|minimal|nano]）。"""

    _CHOICE_KEYS = (
        ("auto", "system_cmd.tune_opt_auto"),
        ("full", "system_cmd.tune_opt_full"),
        ("minimal", "system_cmd.tune_opt_minimal"),
        ("nano", "system_cmd.tune_opt_nano"),
    )

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        from pocket_agent.core.tool_profiles import normalize_tool_profile
        from pocket_agent.system.config import config
        from pocket_agent.system.constants import DEFAULT_TOOL_PROFILE, VALID_TOOL_PROFILES

        raw = args.strip().lower()
        if not raw:
            current = normalize_tool_profile(getattr(ctx.agent, "tool_profile", DEFAULT_TOOL_PROFILE))
            eff = ctx.agent.effective_tool_profile()
            choices_resolved = [(key, t(i18n_key)) for key, i18n_key in self._CHOICE_KEYS]
            labels = [label for _, label in choices_resolved]
            selected = await ctx.reader.choose(
                t("system_cmd.tune_choose", current=current, effective=eff.name),
                labels,
            )
            if not selected:
                return CommandResult()
            chosen = next((key for key, label in choices_resolved if label == selected), None)
            if not chosen:
                return CommandResult()
        else:
            if raw not in VALID_TOOL_PROFILES:
                raise ValueError(t("system_cmd.tune_usage", profiles="|".join(VALID_TOOL_PROFILES)))
            chosen = raw

        ctx.agent.tool_profile = chosen
        config.set("system.tool_profile", chosen)
        effective_spec = ctx.agent.effective_tool_profile()
        tool_count = len(ctx.agent._build_tools())
        ctx.renderer.message(
            t("system_cmd.tune_set", profile=chosen, effective=effective_spec.name, tools=tool_count),
            "green",
        )
        return CommandResult()


class EditPolicyCommand(CliCommand):
    """即時切換檔案編輯確認策略（/edit-policy [auto|ask|strict]）。"""

    _CHOICE_KEYS = (
        ("auto", "system_cmd.edit_policy_opt_auto"),
        ("ask", "system_cmd.edit_policy_opt_ask"),
        ("strict", "system_cmd.edit_policy_opt_strict"),
    )

    async def execute(self, ctx: CommandContext, args: str) -> CommandResult:
        from pocket_agent.system.config import config
        from pocket_agent.system.constants import DEFAULT_EDIT_POLICY, VALID_EDIT_POLICIES
        from pocket_agent.system.permissions import normalize_edit_policy

        raw = args.strip().lower()
        if not raw:
            eff_fn = getattr(ctx.agent, "effective_edit_policy", None)
            current = (
                eff_fn()
                if callable(eff_fn)
                else normalize_edit_policy(getattr(ctx.state, "edit_policy", DEFAULT_EDIT_POLICY))
            )
            choices_resolved = [(key, t(i18n_key)) for key, i18n_key in self._CHOICE_KEYS]
            labels = [label for _, label in choices_resolved]
            selected = await ctx.reader.choose(
                t("system_cmd.edit_policy_choose", current=current),
                labels,
            )
            if not selected:
                return CommandResult()
            chosen = next((key for key, label in choices_resolved if label == selected), None)
            if not chosen:
                return CommandResult()
        else:
            if raw not in VALID_EDIT_POLICIES:
                raise ValueError(t("system_cmd.edit_policy_usage", policies="|".join(VALID_EDIT_POLICIES)))
            chosen = raw

        setter = getattr(ctx.agent, "set_edit_policy", None)
        if callable(setter):
            setter(chosen)
        else:
            ctx.agent.edit_policy = chosen
            ctx.agent.accept_edits = chosen == "auto"
            for sub in getattr(ctx.agent, "active_subagents", []):
                sub.edit_policy = chosen
                sub.accept_edits = chosen == "auto"

        ctx.state.edit_policy = chosen
        ctx.state.accept_edits = chosen == "auto"
        config.set("system.edit_policy", chosen)
        ctx.renderer.message(t("system_cmd.edit_policy_set", policy=chosen), "green")
        return CommandResult()
