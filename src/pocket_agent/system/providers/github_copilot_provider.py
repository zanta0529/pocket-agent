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
    fetch_copilot_model_catalog,
    has_supported_copilot_http_endpoint,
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
            if not Confirm.ask(t("provider_setup.oauth_relogin"), default=False):
                return

        from pocket_agent.system.github_copilot_auth import clear_copilot_cache, request_github_access_token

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
        clear_copilot_cache()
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
            models = []
            for item in items:
                if not isinstance(item.get("id"), str):
                    continue
                endpoints = item.get("supported_endpoints")
                if isinstance(endpoints, list) and endpoints and not has_supported_copilot_http_endpoint(endpoints):
                    continue
                models.append(item["id"])
            return models
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {status}" if status else type(exc).__name__
            log.warning("GitHub Copilot fetch models failed (%s)", reason)
            return []
