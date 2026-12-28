import logging
from typing import Any, List

import httpx
from openai import AsyncOpenAI

from pocket_agent.system.config import config, resolve_stream_timeout_sec
from pocket_agent.system.constants import DEFAULT_SDK_MAX_RETRIES, DEFAULT_STREAM_READ_TIMEOUT_SEC
from pocket_agent.system.providers.base import BaseProvider

log = logging.getLogger("pocket-agent")


class OllamaCloudProvider(BaseProvider):
    display_name = "Ollama Cloud"

    @classmethod
    def setup_wizard(cls, config) -> None:
        from rich.console import Console
        from rich.prompt import Prompt

        from pocket_agent.system.i18n import t

        console = Console()
        current_url = config.get("providers.ollama_cloud.base_url", "https://ollama.com/v1")
        console.print(f"[dim]{t('provider_setup.current_base_url', url=current_url)}[/dim]")
        new_url = Prompt.ask(t("provider_setup.enter_base_url"), default=current_url)
        config.set("providers.ollama_cloud.base_url", new_url)
        cls.prompt_api_key("providers.ollama_cloud.api_key", "Ollama Cloud", config)

    def get_client(self) -> Any:
        base_url = config.get("providers.ollama_cloud.base_url") or "https://ollama.com/v1"
        base_url = base_url.rstrip("/")
        api_key = config.get("providers.ollama_cloud.api_key") or ""
        if not api_key:
            from pocket_agent.system.i18n import t

            raise ValueError(t("provider_setup.ollama_cloud_missing_key"))

        read_timeout = resolve_stream_timeout_sec(DEFAULT_STREAM_READ_TIMEOUT_SEC)
        effective_timeout = max(1800.0, read_timeout)
        http_timeout = httpx.Timeout(timeout=effective_timeout, connect=60.0, read=read_timeout)
        sdk_timeout = self.build_sdk_timeout(timeout=effective_timeout, connect=60.0, read=read_timeout)
        http_client = self.build_async_http_client(http_timeout, trust_env=False)
        return AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            default_headers={},
            http_client=http_client,
            timeout=sdk_timeout,
            max_retries=DEFAULT_SDK_MAX_RETRIES,
        )

    def fetch_models(self) -> List[str]:
        try:
            base_url = config.get("providers.ollama_cloud.base_url") or "https://ollama.com/v1"
            base_url = base_url.rstrip("/")
            api_key = config.get("providers.ollama_cloud.api_key") or ""
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            with httpx.Client(trust_env=False) as client:
                resp = client.get(f"{base_url}/models", headers=headers, timeout=10)
            if resp.status_code == 200:
                return [m["id"] for m in resp.json().get("data", [])]
            return []
        except Exception as e:
            log.error(f"Ollama Cloud fetch models error: {e}")
            return []
