import asyncio
import logging
from typing import Any, List

import httpx
from openai import AsyncOpenAI

from pocket_agent.system.config import resolve_stream_timeout_sec
from pocket_agent.system.constants import (
    DEFAULT_SDK_MAX_RETRIES,
    DEFAULT_STREAM_READ_TIMEOUT_SEC,
    PROVIDER_OPENAI_SIWC,
    SIWC_MODELS_TIMEOUT_SEC,
    SIWC_RESOURCE,
)
from pocket_agent.system.providers.base import BaseProvider

log = logging.getLogger("pocket-agent")


async def _attach_fresh_token(request: httpx.Request) -> None:
    """每次送出前取得有效的 access token；長時間對話中不需重建 client，也不在此開啟瀏覽器。"""
    from pocket_agent.system import siwc

    token = await asyncio.to_thread(siwc.get_access_token, interactive=False)
    request.headers["Authorization"] = f"Bearer {token}"


def parse_siwc_models(payload: dict[str, Any]) -> List[str]:
    """SIWC 的 /models 回傳 `models` 陣列；僅保留可列出者並維持原順序。"""
    return [
        m["slug"]
        for m in payload.get("models", [])
        if isinstance(m, dict) and m.get("visibility") == "list" and m.get("slug")
    ]


class OpenAISiwcProvider(BaseProvider):
    display_name = "OpenAI - Sign in with ChatGPT"

    @classmethod
    def setup_wizard(cls, config) -> None:
        from rich.console import Console

        from pocket_agent.system.i18n import t

        console = Console()
        console.print(f"[dim]{t('provider_setup.openai_siwc_hint')}[/dim]\n")
        cls.setup_oauth_flow(
            PROVIDER_OPENAI_SIWC,
            config,
            account_label="ChatGPT",
            display_label="ChatGPT",
            console=console,
        )

    def get_client(self) -> Any:
        from pocket_agent.system import siwc

        api_key = siwc.get_access_token()
        read_timeout = resolve_stream_timeout_sec(DEFAULT_STREAM_READ_TIMEOUT_SEC)
        effective_timeout = max(1800.0, read_timeout)
        http_timeout = httpx.Timeout(timeout=effective_timeout, connect=15.0, read=read_timeout)
        http_client = self.build_async_http_client(http_timeout)
        http_client.event_hooks = {"request": [_attach_fresh_token]}
        sdk_timeout = self.build_sdk_timeout(timeout=effective_timeout, connect=15.0, read=read_timeout)
        return AsyncOpenAI(
            api_key=api_key,
            base_url=SIWC_RESOURCE,
            http_client=http_client,
            timeout=sdk_timeout,
            max_retries=DEFAULT_SDK_MAX_RETRIES,
        )

    def fetch_models(self) -> List[str]:
        from pocket_agent.system import siwc
        from pocket_agent.system.auth import _SSL_VERIFY

        try:
            token = siwc.get_access_token(interactive=False)
            resp = httpx.get(
                f"{SIWC_RESOURCE}/models",
                headers={"Authorization": f"Bearer {token}"},
                timeout=SIWC_MODELS_TIMEOUT_SEC,
                verify=_SSL_VERIFY,
            )
            resp.raise_for_status()
            return parse_siwc_models(resp.json())
        except Exception as e:
            log.error("SIWC fetch models error: %s", e)
            return []
