"""設定精靈 — python main.py setup"""

import yaml
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.rule import Rule
from rich.text import Text

from pocket_agent.system.i18n import get_available_locales, get_locale, set_locale, t
from pocket_agent.system.paths import mcp_config_path

console = Console()


def _init_setup_locale() -> None:
    """初始化精靈語系：若 config.json 有明確設定 locale 則採用，否則預設英文。"""
    import json

    from pocket_agent.system.config import CONFIG_PATH

    initial_locale = "en_US"
    if CONFIG_PATH.is_file():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("locale"), str) and raw["locale"].strip():
                initial_locale = raw["locale"].strip()
        except Exception:
            pass
    set_locale(initial_locale)


def run_setup() -> None:
    _init_setup_locale()

    console.print()
    console.print(
        Panel(
            Text(t("wizard.title"), justify="center", style="bold cyan"),
            subtitle=t("wizard.subtitle"),
            border_style="cyan",
        )
    )
    console.print()

    try:
        _step_locale()
        provider = _step_provider()
        _step_login(provider)
        _step_model(provider)
        _step_mcp()
    except KeyboardInterrupt:
        console.print(f"\n[yellow]{t('wizard.cancelled')}[/yellow]")
        return

    console.print()
    console.print(Rule(style="green"))
    completed_msg = t("wizard.completed", command="python main.py")
    console.print(f"[bold green]{completed_msg}[/bold green]")
    console.print()


def _step_locale() -> str:
    from pocket_agent.system.config import config

    console.print(Rule(t("wizard.step_locale_title")))
    console.print()

    current_locale = get_locale()
    locales = get_available_locales()
    for i, loc in enumerate(locales, 1):
        tag = f" [green]{t('wizard.current_tag')}[/green]" if loc == current_locale else ""
        console.print(f"  [cyan]{i}[/cyan]. [bold]{loc}[/bold]{tag}")

    default_idx = str(locales.index(current_locale) + 1) if current_locale in locales else "1"
    choice = Prompt.ask(
        t("wizard.choose_prompt"),
        choices=[str(i) for i in range(1, len(locales) + 1)],
        default=default_idx,
    )
    selected = locales[int(choice) - 1]
    config.set("locale", selected)
    set_locale(selected)
    console.print(f"[green]{t('wizard.locale_configured', locale=selected)}[/green]\n")
    return selected


def _step_provider() -> str:
    from pocket_agent.system.config import config
    from pocket_agent.system.providers import PROVIDER_STRATEGIES, SUPPORTED_PROVIDERS

    console.print(Rule(t("wizard.step_provider_title")))
    console.print()

    current_provider = config.get("active_provider", "openai")

    providers = SUPPORTED_PROVIDERS
    for i, p in enumerate(providers, 1):
        tag = f" [green]{t('wizard.current_tag')}[/green]" if p == current_provider else ""
        display = PROVIDER_STRATEGIES[p].display_name
        console.print(f"  [cyan]{i}[/cyan]. [bold]{display}[/bold]{tag}")

    choice = Prompt.ask(
        t("wizard.choose_prompt"),
        choices=[str(i) for i in range(1, len(providers) + 1)],
        default=str(providers.index(current_provider) + 1 if current_provider in providers else 1),
    )
    selected = providers[int(choice) - 1]

    config.set("active_provider", selected)
    configured_msg = t(
        "wizard.provider_configured",
        provider=PROVIDER_STRATEGIES[selected].display_name,
    )
    console.print(f"[green]{configured_msg}[/green]\n")
    return selected


def _step_login(provider: str) -> None:
    from pocket_agent.system.config import config
    from pocket_agent.system.providers import PROVIDER_STRATEGIES

    console.print(Rule(t("wizard.step_login_title")))
    console.print()

    strategy_cls = PROVIDER_STRATEGIES.get(provider)
    if strategy_cls and hasattr(strategy_cls, "setup_wizard"):
        strategy_cls.setup_wizard(config)


def _provider_supports_reasoning(provider: str) -> bool:
    from pocket_agent.engines.factory import ENGINE_MAP

    engine_cls = ENGINE_MAP.get(provider.lower())
    return bool(getattr(engine_cls, "supports_reasoning_effort", False))


def _prompt_valid_model_name(prompt_key: str) -> str:
    while True:
        val = Prompt.ask(t(prompt_key)).strip()
        if val and not any(ch.isspace() for ch in val):
            return val
        console.print(f"[red]{t('system_cmd.auto_route_invalid_model')}[/red]")


def _wizard_pick_single_model(
    fetched: list[str],
    *,
    current: str = "",
    prompt_title: str | None = None,
) -> str:
    if prompt_title:
        console.print(f"\n[bold cyan]{prompt_title}[/bold cyan]")

    if not fetched:
        console.print(f"[yellow]{t('wizard.model_unavailable')}[/yellow]")
        return _prompt_valid_model_name("wizard.model_name_prompt")

    for i, name in enumerate(fetched, 1):
        tag = f" [green]{t('wizard.current_tag')}[/green]" if name == current else ""
        console.print(f"  [cyan]{i}[/cyan]. [bold]{name}[/bold]  {t('wizard.model_from_remote')}{tag}")
    custom_idx = len(fetched) + 1
    console.print(f"  [cyan]{custom_idx}[/cyan]. {t('wizard.model_custom')}")
    console.print()

    default_choice = str(fetched.index(current) + 1) if current in fetched else "1"
    choice = Prompt.ask(
        t("wizard.choose_prompt"),
        choices=[str(i) for i in range(1, custom_idx + 1)],
        default=default_choice,
    )
    if int(choice) == custom_idx:
        return _prompt_valid_model_name("wizard.model_input_prompt")
    return fetched[int(choice) - 1]


def _wizard_pick_reasoning(
    *,
    current_effort: str,
    default_effort: str,
    role_label: str | None = None,
) -> str:
    from pocket_agent.system.constants import VALID_REASONING_EFFORTS

    title = t("wizard.reasoning_role_title", role=role_label) if role_label else t("wizard.reasoning_title")
    console.print(f"\n[bold cyan]{title}[/bold cyan]")
    for i, lvl in enumerate(VALID_REASONING_EFFORTS, 1):
        tag = f" [green]{t('wizard.current_tag')}[/green]" if lvl == current_effort else ""
        console.print(f"  [cyan]{i}[/cyan]. {t(f'system_cmd.reasoning_{lvl}')}{tag}")
    console.print()

    default_idx = (
        str(VALID_REASONING_EFFORTS.index(default_effort) + 1) if default_effort in VALID_REASONING_EFFORTS else "1"
    )
    choice = Prompt.ask(
        t("wizard.choose_prompt"),
        choices=[str(i) for i in range(1, len(VALID_REASONING_EFFORTS) + 1)],
        default=default_idx,
    )
    return VALID_REASONING_EFFORTS[int(choice) - 1]


def _wizard_configure_auto_route(provider: str, fetched: list[str]):
    from pocket_agent.core.routing import AutoRouteConfig, RoleModelConfig, load_auto_route_profile
    from pocket_agent.system.constants import DEFAULT_AUTO_ROUTE_MAX_REPLANS, PROVIDER_OLLAMA

    existing = load_auto_route_profile(provider)
    if existing is not None:
        console.print()
        keep_msg = t(
            "wizard.auto_route_keep_existing",
            planner=existing.planner.model,
            planner_effort=existing.planner.reasoning_effort.capitalize(),
            executor=existing.executor.model,
            executor_effort=existing.executor.reasoning_effort.capitalize(),
        )
        console.print(f"  [cyan]1[/cyan]. {keep_msg}")
        console.print(f"  [cyan]2[/cyan]. {t('wizard.auto_route_reconfigure')}")
        console.print()
        pick = Prompt.ask(t("wizard.choose_prompt"), choices=["1", "2"], default="1")
        if pick == "1":
            return existing

    supports_reasoning = _provider_supports_reasoning(provider)
    if not supports_reasoning:
        console.print(f"[dim]{t('wizard.reasoning_unsupported', provider=provider)}[/dim]")

    planner_model = _wizard_pick_single_model(
        fetched,
        current=existing.planner.model if existing else "",
        prompt_title=t("wizard.auto_route_planner_model"),
    )
    if supports_reasoning:
        p_def = existing.planner.reasoning_effort if existing else "high"
        planner_effort = _wizard_pick_reasoning(current_effort=p_def, default_effort=p_def, role_label="Planner")
    else:
        planner_effort = "auto"

    executor_model = _wizard_pick_single_model(
        fetched,
        current=existing.executor.model if existing else "",
        prompt_title=t("wizard.auto_route_executor_model"),
    )
    if supports_reasoning:
        e_def = existing.executor.reasoning_effort if existing else "medium"
        executor_effort = _wizard_pick_reasoning(current_effort=e_def, default_effort=e_def, role_label="Executor")
    else:
        executor_effort = "auto"

    if provider == PROVIDER_OLLAMA and planner_model != executor_model:
        console.print(f"[yellow]{t('system_cmd.auto_route_ollama_vram_hint')}[/yellow]")

    return AutoRouteConfig(
        provider=provider,
        planner=RoleModelConfig(model=planner_model, reasoning_effort=planner_effort),
        executor=RoleModelConfig(model=executor_model, reasoning_effort=executor_effort),
        max_replans=existing.max_replans if existing else DEFAULT_AUTO_ROUTE_MAX_REPLANS,
    )


def _step_model(provider: str) -> None:
    from pocket_agent.core.routing import (
        is_auto_route_enabled,
        load_auto_route_profile,
        save_auto_route_profile,
        set_auto_route_enabled,
    )
    from pocket_agent.system.config import config
    from pocket_agent.system.constants import VALID_REASONING_EFFORTS

    console.print(Rule(t("wizard.step_model_title")))
    console.print()

    current = config.get("active_model", "gpt-4o")
    existing_ar = load_auto_route_profile(provider)
    ar_active = is_auto_route_enabled() and existing_ar is not None
    console.print(f"[dim]{t('wizard.model_current', model=current)}[/dim]\n")

    # 嘗試動態取得遠端/本地可用模型
    fetched: list[str] = []
    try:
        from pocket_agent.system.auth import fetch_available_models

        fetched = fetch_available_models(provider)
    except Exception:
        pass

    if existing_ar is not None:
        ar_label = t(
            "wizard.model_auto_route_configured",
            planner=existing_ar.planner.model,
            planner_effort=existing_ar.planner.reasoning_effort.capitalize(),
            executor=existing_ar.executor.model,
            executor_effort=existing_ar.executor.reasoning_effort.capitalize(),
        )
    else:
        ar_label = t("wizard.model_auto_route_option")
    ar_tag = f" [green]{t('wizard.current_tag')}[/green]" if ar_active else ""
    console.print(f"  [cyan]1[/cyan]. [bold]{ar_label}[/bold]{ar_tag}")

    if not fetched:
        console.print(f"[yellow]{t('wizard.model_unavailable')}[/yellow]")
        custom_idx = 2
        console.print(f"  [cyan]{custom_idx}[/cyan]. {t('wizard.model_custom')}")
        console.print()
        choice = Prompt.ask(t("wizard.choose_prompt"), choices=["1", "2"], default="1" if ar_active else "2")
    else:
        for idx, name in enumerate(fetched, 2):
            tag = f" [green]{t('wizard.current_tag')}[/green]" if (not ar_active and name == current) else ""
            console.print(f"  [cyan]{idx}[/cyan]. [bold]{name}[/bold]  {t('wizard.model_from_remote')}{tag}")
        custom_idx = len(fetched) + 2
        console.print(f"  [cyan]{custom_idx}[/cyan]. {t('wizard.model_custom')}")
        console.print()

        if ar_active:
            default_idx = "1"
        elif current in fetched:
            default_idx = str(fetched.index(current) + 2)
        else:
            default_idx = "2"

        choice = Prompt.ask(
            t("wizard.choose_prompt"),
            choices=[str(i) for i in range(1, custom_idx + 1)],
            default=default_idx,
        )

    if choice == "1":
        cfg = _wizard_configure_auto_route(provider, fetched)
        save_auto_route_profile(cfg)
        set_auto_route_enabled(True)
        config.set("active_model", cfg.planner.model)
        ar_msg = t(
            "wizard.auto_route_configured",
            planner=cfg.planner.model,
            planner_effort=cfg.planner.reasoning_effort.capitalize(),
            executor=cfg.executor.model,
            executor_effort=cfg.executor.reasoning_effort.capitalize(),
        )
        console.print(f"[green]{ar_msg}[/green]\n")
        return

    if not fetched or int(choice) == custom_idx:
        prompt_key = "wizard.model_name_prompt" if not fetched else "wizard.model_input_prompt"
        model = _prompt_valid_model_name(prompt_key)
    else:
        model = fetched[int(choice) - 2]

    config.set("active_model", model)
    set_auto_route_enabled(False)
    console.print(f"[green]{t('wizard.model_configured', model=model)}[/green]")

    if _provider_supports_reasoning(provider):
        cur_eff = str(config.get("system.reasoning_effort", "auto") or "auto").strip().lower()
        default_eff = cur_eff if cur_eff in VALID_REASONING_EFFORTS else "auto"
        effort = _wizard_pick_reasoning(current_effort=default_eff, default_effort=default_eff)
        config.set("system.reasoning_effort", effort)
        console.print(f"[green]{t('wizard.reasoning_configured', level=effort.capitalize())}[/green]\n")
    else:
        console.print(f"[dim]{t('wizard.reasoning_unsupported', provider=provider)}[/dim]\n")


def _step_mcp() -> None:
    console.print(Rule(t("wizard.step_mcp_title")))
    console.print()
    console.print(f"[dim]{t('wizard.mcp_desc')}[/dim]\n")

    mcp_path = mcp_config_path()
    cfg = yaml.safe_load(mcp_path.read_text(encoding="utf-8")) if mcp_path.exists() else {}
    servers: dict = cfg.get("servers") or {}

    from pocket_agent.extensions.mcp import resolve_mcp_server_mode

    def _format_mcp_item(name: str, spec: object) -> str:
        mode = resolve_mcp_server_mode(spec, server_name=name)
        if mode == "lazy":
            return f"{name}{t('wizard.mcp_lazy_tag')}"
        if mode == "disabled":
            return f"{name}{t('wizard.mcp_disabled_tag')}"
        return name

    configured = [_format_mcp_item(k, v) for k, v in servers.items() if v is not None]
    if configured:
        console.print(f"[dim]{t('wizard.mcp_configured_list', servers=', '.join(configured))}[/dim]\n")

    if not Confirm.ask(t("wizard.mcp_ask_add"), default=False):
        console.print(f"[dim]{t('wizard.mcp_skipped')}[/dim]\n")
        return

    while True:
        name = Prompt.ask(t("wizard.mcp_server_name")).strip()
        transport = Prompt.ask(
            t("wizard.mcp_transport"),
            choices=["stdio", "sse", "streamable-http"],
            default="stdio",
        )

        if transport == "stdio":
            command = Prompt.ask(t("wizard.mcp_command")).strip()
            args_raw = Prompt.ask(t("wizard.mcp_args"), default="").strip()
            servers[name] = {"transport": "stdio", "command": command, "args": args_raw.split() if args_raw else []}
        elif transport == "streamable-http":
            url = Prompt.ask(t("wizard.mcp_streamable_url")).strip()
            servers[name] = {"transport": "streamable-http", "url": url}
        else:
            url = Prompt.ask(t("wizard.mcp_sse_url")).strip()
            servers[name] = {"transport": "sse", "url": url}

        console.print(f"[green]{t('wizard.mcp_added', name=name)}[/green]")
        if not Confirm.ask(t("wizard.mcp_ask_more"), default=False):
            break

    cfg["servers"] = servers
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_path.write_text(yaml.dump(cfg, allow_unicode=True, default_flow_style=False), encoding="utf-8")
    console.print(f"[green]{t('wizard.mcp_updated')}[/green]\n")
