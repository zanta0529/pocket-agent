"""GitHub Copilot Chat / Responses API routing adapter."""

import re
from typing import Any, AsyncGenerator, Callable, Optional

from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.system.constants import PROVIDER_GITHUB_COPILOT
from pocket_agent.system.github_copilot_catalog import get_cached_copilot_model_endpoints

_GPT_MODEL_VERSION = re.compile(r"^gpt-(\d+)(?:[.-]|$)")


def _supports_http_endpoint(endpoints: frozenset[str], suffix: str) -> bool:
    return any(
        not endpoint.startswith("ws:") and (endpoint == suffix or endpoint.endswith(suffix)) for endpoint in endpoints
    )


def should_use_responses_api(model: str, *, base_url: str = "", api_key: str = "") -> bool:
    """優先依 Copilot 模型目錄選擇端點；中繼資料缺漏或同時支援時才採名稱後備規則。"""
    endpoints = (
        get_cached_copilot_model_endpoints(model, base_url=base_url, api_key=api_key) if base_url or api_key else None
    )
    if endpoints is not None:
        supports_responses = _supports_http_endpoint(endpoints, "/responses")
        supports_chat = _supports_http_endpoint(endpoints, "/chat/completions")
        if supports_responses != supports_chat:
            return supports_responses

    normalized = str(model or "").strip().lower()
    if normalized.startswith("gpt-5-mini"):
        return False
    match = _GPT_MODEL_VERSION.match(normalized)
    return bool(match and int(match.group(1)) >= 5)


class GitHubCopilotEngine(StandardChatCompletionsEngine):
    """依模型路由 Copilot Chat 與 Responses API，重用既有串流轉接器。"""

    provider_name = PROVIDER_GITHUB_COPILOT
    supports_image_generation = False
    supports_reasoning_effort = True

    def __init__(self, client: Any, model: str, provider: str | None = None):
        super().__init__(client=client, model=model, provider=provider or PROVIDER_GITHUB_COPILOT)
        base_url = str(getattr(client, "base_url", ""))
        api_key = str(getattr(client, "api_key", "") or "")
        self._use_responses_api = should_use_responses_api(self.model, base_url=base_url, api_key=api_key)
        self.supports_reasoning_effort = self._use_responses_api

    def _uses_responses_api(self) -> bool:
        return self._use_responses_api

    def format_reasoning_param(self, reasoning_effort: str | None) -> Any:
        if not self._uses_responses_api():
            return None
        engine = OpenAIResponsesEngine(self.client, self.model, provider=PROVIDER_GITHUB_COPILOT)
        return engine.format_reasoning_param(reasoning_effort)

    async def stream_chat(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        reasoning_param: Any,
        cancel_check: Optional[Callable[[], bool]] = None,
        build_tools_callback: Optional[Callable[[], list]] = None,
    ) -> AsyncGenerator[Any, None]:
        if not self._uses_responses_api():
            async for event in super().stream_chat(
                input_items,
                instructions,
                tools,
                reasoning_param,
                cancel_check=cancel_check,
                build_tools_callback=build_tools_callback,
            ):
                yield event
            return

        engine = OpenAIResponsesEngine(self.client, self.model, provider=PROVIDER_GITHUB_COPILOT)
        async for event in engine.stream_chat(
            input_items,
            instructions,
            tools,
            reasoning_param,
            cancel_check=cancel_check,
            build_tools_callback=build_tools_callback,
        ):
            yield event
