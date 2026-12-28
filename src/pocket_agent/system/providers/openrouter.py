import logging
from typing import Any, List

import httpx
from openai import AsyncOpenAI

from pocket_agent.system.config import config, resolve_stream_timeout_sec
from pocket_agent.system.constants import DEFAULT_SDK_MAX_RETRIES, DEFAULT_STREAM_READ_TIMEOUT_SEC
from pocket_agent.system.providers.base import BaseProvider

log = logging.getLogger("pocket-agent")


def _is_free_openrouter_model(model_id: str) -> bool:
    """判斷 OpenRouter 模型是否為免費模型（:free 後綴或 openrouter/free）。"""
    normalized = model_id.strip().lower()
    return normalized == "openrouter/free" or normalized.endswith(":free")


class OpenRouterProvider(BaseProvider):
    display_name = "OpenRouter"

    @classmethod
    def setup_wizard(cls, config) -> None:
        from rich.console import Console
        from rich.prompt import Prompt

        from pocket_agent.system.i18n import t

        console = Console()
        current_url = config.get("providers.openrouter.base_url", "https://openrouter.ai/api/v1")
        console.print(f"[dim]{t('provider_setup.current_base_url', url=current_url)}[/dim]")
        new_url = Prompt.ask(t("provider_setup.enter_base_url"), default=current_url)
        config.set("providers.openrouter.base_url", new_url)
        cls.prompt_api_key("providers.openrouter.api_key", "OpenRouter", config)

    def get_client(self) -> Any:
        base_url = config.get("providers.openrouter.base_url")
        if not base_url:
            from pocket_agent.system.i18n import t

            raise ValueError(t("provider_setup.openrouter_missing_url"))
        base_url = base_url.rstrip("/")
        api_key = config.get("providers.openrouter.api_key") or ""

        extra_headers = {
            "HTTP-Referer": config.get("providers.openrouter.referer", "https://github.com/pocket-agent"),
            "X-Title": config.get("providers.openrouter.title", "Pocket Agent"),
        }

        read_timeout = resolve_stream_timeout_sec(DEFAULT_STREAM_READ_TIMEOUT_SEC)
        effective_timeout = max(1800.0, read_timeout)
        http_timeout = httpx.Timeout(timeout=effective_timeout, connect=10.0, read=read_timeout)
        sdk_timeout = self.build_sdk_timeout(timeout=effective_timeout, connect=10.0, read=read_timeout)
        return AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            default_headers=extra_headers,
            http_client=self.build_async_http_client(http_timeout),
            timeout=sdk_timeout,
            max_retries=DEFAULT_SDK_MAX_RETRIES,
        )

    def fetch_models(self) -> List[str]:
        try:
            base_url = config.get("providers.openrouter.base_url")
            if base_url:
                base_url = base_url.rstrip("/")
            else:
                base_url = "https://openrouter.ai/api/v1"

            with httpx.Client() as client:
                resp = client.get(f"{base_url}/models", timeout=10)
            if resp.status_code == 200:
                models = [
                    m["id"]
                    for m in resp.json().get("data", [])
                    if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()
                ]
                models.sort(key=lambda model_id: 0 if _is_free_openrouter_model(model_id) else 1)
                return models
            return []
        except Exception as e:
            log.error(f"OpenRouter fetch models error: {e}")
            return []
