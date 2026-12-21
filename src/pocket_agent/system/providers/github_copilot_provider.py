"""GitHub Copilot OAuth Device Flow Provider。"""

import logging
from typing import Any, List

import httpx
from openai import AsyncOpenAI
from rich.console import Console
from rich.prompt import Confirm

from pocket_agent.system.config import AuthException, RequireMasterPasswordException, resolve_stream_timeout_sec
from pocket_agent.system.constants import (
    DEFAULT_NETWORK_TIMEOUT_SEC,
    DEFAULT_STREAM_READ_TIMEOUT_SEC,
    MAX_STREAM_READ_TIMEOUT_SEC,
    PROVIDER_GITHUB_COPILOT,
)
from pocket_agent.system.github_copilot_auth import (
    attach_copilot_token,
    copilot_request_headers,
    get_copilot_api_credentials,
)
from pocket_agent.system.github_copilot_catalog import (
    clear_all_copilot_caches,
    fetch_copilot_model_catalog,
    is_selectable_copilot_chat_model,
)
from pocket_agent.system.i18n import t
from pocket_agent.system.providers.base import BaseProvider

log = logging.getLogger("pocket-agent")


class GitHubCopilotProvider(BaseProvider):
    """GitHub Copilot Device Flow 與 OpenAI Chat Completions Provider。"""

    display_name = "GitHub Copilot (OAuth)"

    @classmethod
    def setup_wizard(cls, config) -> None:
        from pocket_agent.system import auth

        console = Console()
        console.print(f"[dim]{t('provider_setup.github_copilot_hint')}[/dim]\n")
        while True:
            try:
                current = auth._load_token(PROVIDER_GITHUB_COPILOT)
                break
            except AuthException:
                cls.unlock_vault_interactive(config, console)

        if current and current.get("access_token"):
            console.print(f"[green]{t('provider_setup.oauth_logged_in', provider=cls.display_name)}[/green]")
            if not Confirm.ask(t("provider_setup.oauth_relogin"), default=False):
                return

        from pocket_agent.system.github_copilot_auth import request_github_access_token

        github_token = request_github_access_token(console=console)
        token_data = {"access_token": github_token}
        while True:
            try:
                auth._save_token(PROVIDER_GITHUB_COPILOT, token_data)
                break
            except AuthException:
                cls.unlock_vault_interactive(config, console)
            except RequireMasterPasswordException:
                cls.create_vault_interactive(config, console)
        clear_all_copilot_caches()
        console.print(t("provider_setup.github_copilot_connected"))

    def get_client(self) -> Any:
        access_token, base_url = get_copilot_api_credentials()
        try:
            fetch_copilot_model_catalog()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {status}" if status else type(exc).__name__
            log.warning("GitHub Copilot model endpoint metadata unavailable (%s)", reason)
        read_timeout = resolve_stream_timeout_sec(DEFAULT_STREAM_READ_TIMEOUT_SEC)
        timeout = httpx.Timeout(
            timeout=max(MAX_STREAM_READ_TIMEOUT_SEC, read_timeout),
            connect=DEFAULT_NETWORK_TIMEOUT_SEC,
            read=read_timeout,
        )
        http_client = self.build_async_http_client(timeout)
        http_client.event_hooks = {"request": [attach_copilot_token]}
        return AsyncOpenAI(
            api_key=access_token,
            base_url=base_url,
            default_headers=copilot_request_headers(),
            http_client=http_client,
            timeout=self.build_sdk_timeout(
                timeout=max(MAX_STREAM_READ_TIMEOUT_SEC, read_timeout),
                connect=DEFAULT_NETWORK_TIMEOUT_SEC,
                read=read_timeout,
            ),
        )

    def fetch_models(self) -> List[str]:
        try:
            items = fetch_copilot_model_catalog()
            return [item["id"] for item in items if is_selectable_copilot_chat_model(item)]
        except AuthException:
            raise
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {status}" if status else type(exc).__name__
            log.warning("GitHub Copilot fetch models failed (%s)", reason)
            return []
