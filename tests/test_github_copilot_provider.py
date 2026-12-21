import asyncio
import io
import time
from unittest.mock import Mock, patch

import httpx
import pytest
from openai import AsyncOpenAI
from rich.console import Console

from pocket_agent.engines import GitHubCopilotEngine
from pocket_agent.engines.base import BaseEngine
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.factory import ENGINE_MAP, EngineFactory
from pocket_agent.engines.github_copilot_engine import should_use_responses_api
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.system import auth as auth_module
from pocket_agent.system import github_copilot_auth, github_copilot_catalog
from pocket_agent.system.config import AuthException
from pocket_agent.system.constants import (
    GITHUB_COPILOT_ACCESS_TOKEN_URL,
    GITHUB_COPILOT_BASE_URL,
    GITHUB_COPILOT_CLIENT_ID,
    GITHUB_COPILOT_DEVICE_CODE_URL,
    GITHUB_COPILOT_EDITOR_PLUGIN_VERSION,
    GITHUB_COPILOT_EDITOR_VERSION,
    GITHUB_COPILOT_INTEGRATION_ID,
    GITHUB_COPILOT_TOKEN_URL,
    GITHUB_COPILOT_USER_AGENT,
    GITHUB_COPILOT_USER_URL,
    PROVIDER_GITHUB_COPILOT,
)
from pocket_agent.system.providers import PROVIDER_STRATEGIES, SUPPORTED_PROVIDERS
from pocket_agent.system.providers.github_copilot_provider import GitHubCopilotProvider


def _clear_copilot_context_window_cache() -> None:
    for key in list(BaseEngine._context_window_cache):
        if key[0] == PROVIDER_GITHUB_COPILOT:
            BaseEngine._context_window_cache.pop(key, None)


@pytest.fixture(autouse=True)
def clear_copilot_token_cache():
    github_copilot_catalog.clear_all_copilot_caches()
    _clear_copilot_context_window_cache()
    yield
    github_copilot_catalog.clear_all_copilot_caches()
    _clear_copilot_context_window_cache()


def _response(payload: dict, status_code: int = 200, url: str = "https://example.test") -> httpx.Response:
    request = httpx.Request("GET", url)
    return httpx.Response(status_code, json=payload, request=request)


def test_provider_registration_and_engine_factory():
    assert PROVIDER_GITHUB_COPILOT in SUPPORTED_PROVIDERS
    assert PROVIDER_STRATEGIES[PROVIDER_GITHUB_COPILOT] is GitHubCopilotProvider
    assert ENGINE_MAP[PROVIDER_GITHUB_COPILOT] is GitHubCopilotEngine
    assert issubclass(GitHubCopilotEngine, StandardChatCompletionsEngine)
    engine = EngineFactory.create(PROVIDER_GITHUB_COPILOT, object(), "gpt-4.1")
    assert isinstance(engine, GitHubCopilotEngine)
    assert engine.provider_name == PROVIDER_GITHUB_COPILOT


def test_copilot_api_version_header_reads_runtime_config():
    def fake_get(key: str, default=None):
        return "2027-01-15" if key == "providers.github_copilot.api_version" else ""

    with patch("pocket_agent.system.config.config.get", side_effect=fake_get):
        headers = github_copilot_auth.copilot_request_headers()

    assert headers["X-GitHub-Api-Version"] == "2027-01-15"
    assert headers["User-Agent"] == GITHUB_COPILOT_USER_AGENT
    assert headers["Editor-Version"] == GITHUB_COPILOT_EDITOR_VERSION
    assert headers["Editor-Plugin-Version"] == GITHUB_COPILOT_EDITOR_PLUGIN_VERSION
    assert headers["Copilot-Integration-Id"] == GITHUB_COPILOT_INTEGRATION_ID


def test_copilot_headers_support_runtime_config_overrides_and_reject_control_chars():
    overrides = {
        "providers.github_copilot.user_agent": " CustomAgent/1.0 ",
        "providers.github_copilot.editor_version": "vscode/2.0.0",
        "providers.github_copilot.editor_plugin_version": "copilot-chat/1.0.0",
        "providers.github_copilot.integration_id": "custom-chat",
        "providers.github_copilot.api_version": "2027-02-01",
    }
    with patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: overrides.get(k, "")):
        req_headers = github_copilot_auth.copilot_request_headers()
        internal_headers = github_copilot_auth.copilot_internal_headers("gh-token")

    assert req_headers["User-Agent"] == "CustomAgent/1.0"
    assert req_headers["Editor-Version"] == "vscode/2.0.0"
    assert req_headers["Editor-Plugin-Version"] == "copilot-chat/1.0.0"
    assert req_headers["Copilot-Integration-Id"] == "custom-chat"
    assert req_headers["X-GitHub-Api-Version"] == "2027-02-01"
    assert internal_headers["User-Agent"] == "CustomAgent/1.0"
    assert "Editor-Version" not in internal_headers

    bad_overrides = {
        "providers.github_copilot.editor_version": "vscode/2.0.0\r\nX-Injected: 1",
        "providers.github_copilot.user_agent": "bad\nagent",
    }
    with patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: bad_overrides.get(k, "")):
        fallback_headers = github_copilot_auth.copilot_request_headers()

    assert fallback_headers["Editor-Version"] == GITHUB_COPILOT_EDITOR_VERSION
    assert fallback_headers["User-Agent"] == GITHUB_COPILOT_USER_AGENT


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gpt-4.1", False),
        ("gpt-5.3-codex", True),
        ("gpt-5.4", True),
        ("gpt-5-mini", False),
        ("claude-sonnet-4.5", False),
    ],
)
def test_copilot_engine_routes_models_to_supported_protocol(model: str, expected: bool):
    assert should_use_responses_api(model) is expected
    engine = GitHubCopilotEngine(client=object(), model=model)
    assert engine.supports_reasoning_effort is expected


@pytest.mark.parametrize(
    ("model", "expected_route"),
    [("gpt-4.1", "chat"), ("gpt-5.3-codex", "responses")],
)
def test_engine_delegates_to_selected_protocol(monkeypatch, model: str, expected_route: str):
    routes = []

    async def fake_chat_stream(self, *_args, **_kwargs):
        routes.append("chat")
        yield "chat-event"

    async def fake_responses_stream(self, *_args, **_kwargs):
        routes.append("responses")
        yield "responses-event"

    monkeypatch.setattr(StandardChatCompletionsEngine, "stream_chat", fake_chat_stream)
    monkeypatch.setattr(OpenAIResponsesEngine, "stream_chat", fake_responses_stream)
    engine = GitHubCopilotEngine(client=object(), model=model)

    async def collect_events():
        return [event async for event in engine.stream_chat([], "", [], None)]

    events = asyncio.run(collect_events())

    assert routes == [expected_route]
    assert events == [f"{expected_route}-event"]


def test_model_catalog_endpoint_capabilities_override_name_heuristics():
    models = [
        {"id": "gpt-5.3-codex", "supported_endpoints": ["/chat/completions"]},
        {"id": "grok-4.6", "supported_endpoints": ["/responses"]},
        {"id": "gpt-5.4", "supported_endpoints": ["/chat/completions", "/responses"]},
        {"id": "gpt-4.1", "supported_endpoints": ["/chat/completions", "/responses"]},
        {"id": "gpt-4.2", "supported_endpoints": ["ws:/responses"]},
    ]
    github_copilot_catalog.cache_copilot_model_endpoints(
        models,
        base_url=GITHUB_COPILOT_BASE_URL,
        api_key="copilot-session-secret",
    )

    def route(model: str) -> bool:
        return should_use_responses_api(
            model,
            base_url=GITHUB_COPILOT_BASE_URL,
            api_key="copilot-session-secret",
        )

    assert route("gpt-5.3-codex") is False
    assert route("grok-4.6") is True
    assert route("gpt-5.4") is True
    assert route("gpt-4.1") is False
    assert route("gpt-4.2") is False


def test_model_catalog_cache_is_scoped_to_api_credential():
    github_copilot_catalog.cache_copilot_model_endpoints(
        [{"id": "gpt-5.3-codex", "supported_endpoints": ["/chat/completions"]}],
        base_url=GITHUB_COPILOT_BASE_URL,
        api_key="account-one-token",
    )
    assert (
        should_use_responses_api(
            "gpt-5.3-codex",
            base_url=GITHUB_COPILOT_BASE_URL,
            api_key="account-two-token",
        )
        is True
    )


def test_logout_uses_active_copilot_provider_and_clears_caches(monkeypatch):
    github_copilot_auth._TOKEN_CACHE.update({"access_token": "cached-token"})
    github_copilot_catalog.cache_copilot_model_endpoints(
        [{"id": "gpt-4.1", "supported_endpoints": ["/chat/completions"]}],
        base_url=GITHUB_COPILOT_BASE_URL,
        api_key="copilot-session-secret",
    )
    monkeypatch.setattr(auth_module.config, "get", lambda key, default=None: PROVIDER_GITHUB_COPILOT)
    delete_keys = Mock(return_value=(True, []))
    monkeypatch.setattr(auth_module._token_store, "delete_keys", delete_keys)
    monkeypatch.setattr(auth_module, "_cleanup_legacy_token_entries", lambda _keys: (False, ""))

    auth_module.logout()

    delete_keys.assert_called_once_with([f"{PROVIDER_GITHUB_COPILOT}-token"])
    assert github_copilot_auth._TOKEN_CACHE == {}
    assert (
        github_copilot_catalog.get_cached_copilot_model_endpoints(
            "gpt-4.1",
            base_url=GITHUB_COPILOT_BASE_URL,
            api_key="copilot-session-secret",
        )
        is None
    )


def test_engine_factory_resolves_copilot_host_with_strict_domain_match():
    client = type("Client", (), {"base_url": GITHUB_COPILOT_BASE_URL})()
    assert EngineFactory.resolve_provider(client) == PROVIDER_GITHUB_COPILOT

    client.base_url = "https://api.githubcopilot.com.attacker.example/v1"
    assert EngineFactory.resolve_provider(client) != PROVIDER_GITHUB_COPILOT


def test_device_flow_polls_until_authorized(monkeypatch):
    responses = [
        _response(
            {
                "device_code": "device-secret",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://github.com/login/device",
                "expires_in": 600,
                "interval": 1,
            }
        ),
        _response({"error": "authorization_pending"}),
        _response({"access_token": "github-oauth-secret"}),
    ]
    requests = []

    def fake_post(url, **kwargs):
        requests.append((url, kwargs))
        return responses.pop(0)

    output = io.StringIO()
    monkeypatch.setattr("pocket_agent.system.github_copilot_auth.httpx.post", fake_post)
    monkeypatch.setattr("pocket_agent.system.github_copilot_auth.time.sleep", lambda _seconds: None)
    monkeypatch.setattr("pocket_agent.system.github_copilot_auth.webbrowser.open", lambda _url: True)

    token = github_copilot_auth.request_github_access_token(console=Console(file=output))

    assert token == "github-oauth-secret"
    assert [url for url, _ in requests] == [
        GITHUB_COPILOT_DEVICE_CODE_URL,
        GITHUB_COPILOT_ACCESS_TOKEN_URL,
        GITHUB_COPILOT_ACCESS_TOKEN_URL,
    ]
    assert requests[0][1]["json"] == {"client_id": GITHUB_COPILOT_CLIENT_ID, "scope": "read:user"}
    assert requests[1][1]["json"] == {
        "client_id": GITHUB_COPILOT_CLIENT_ID,
        "device_code": "device-secret",
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    }
    assert "ABCD-EFGH" in output.getvalue()
    assert "github-oauth-secret" not in output.getvalue()


def test_device_flow_rejects_untrusted_verification_url(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.httpx.post",
        lambda *_args, **_kwargs: _response(
            {
                "device_code": "device-secret",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://github.com.attacker.example/login/device",
            }
        ),
    )
    with pytest.raises(RuntimeError):
        github_copilot_auth.request_github_access_token(console=Console(file=io.StringIO()))


def test_copilot_token_exchange_is_cached_and_uses_securely_stored_github_token(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.auth._load_token",
        lambda provider: {"access_token": "github-oauth-secret"} if provider == PROVIDER_GITHUB_COPILOT else None,
    )
    response = _response(
        {
            "token": "copilot-session-secret",
            "expires_at": time.time() + 600,
            "endpoints": {"api": GITHUB_COPILOT_BASE_URL},
        },
        url=GITHUB_COPILOT_TOKEN_URL,
    )
    with patch("pocket_agent.system.github_copilot_auth.httpx.get", return_value=response) as mock_get:
        credentials = github_copilot_auth.get_copilot_api_credentials()
        assert github_copilot_auth.get_copilot_api_credentials() == credentials

    assert credentials == ("copilot-session-secret", GITHUB_COPILOT_BASE_URL)
    assert mock_get.call_count == 1
    assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer github-oauth-secret"
    assert mock_get.call_args.kwargs["headers"]["User-Agent"] == GITHUB_COPILOT_USER_AGENT
    assert "X-GitHub-Api-Version" not in mock_get.call_args.kwargs["headers"]
    assert "Editor-Version" not in mock_get.call_args.kwargs["headers"]
    assert "Editor-Plugin-Version" not in mock_get.call_args.kwargs["headers"]
    assert "github-oauth-secret" not in repr(github_copilot_auth._TOKEN_CACHE)


def test_copilot_token_exchange_rejects_untrusted_endpoint(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.auth._load_token",
        lambda _provider: {"access_token": "github-oauth-secret"},
    )
    response = _response(
        {
            "token": "copilot-session-secret",
            "expires_at": time.time() + 600,
            "endpoints": {"api": "https://attacker.example"},
        },
        url=GITHUB_COPILOT_TOKEN_URL,
    )
    with patch("pocket_agent.system.github_copilot_auth.httpx.get", return_value=response):
        with pytest.raises(RuntimeError):
            github_copilot_auth.get_copilot_api_credentials()


def test_request_hook_refreshes_token_and_sets_request_metadata(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    request = httpx.Request(
        "POST",
        f"{GITHUB_COPILOT_BASE_URL}/chat/completions",
        json={"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
    )

    asyncio.run(github_copilot_auth.attach_copilot_token(request))

    assert request.headers["Authorization"] == "Bearer copilot-session-secret"
    assert request.headers["Openai-Intent"] == "conversation-edits"
    assert request.headers["x-initiator"] == "user"
    assert request.headers["Copilot-Vision-Request"] == "true"


def test_get_client_primes_model_capabilities_without_blocking_provider_setup(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.providers.github_copilot_provider.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    with patch(
        "pocket_agent.system.providers.github_copilot_provider.fetch_copilot_model_catalog",
        side_effect=RuntimeError("offline"),
    ) as fetch_catalog:
        client = GitHubCopilotProvider().get_client()

    try:
        assert isinstance(client, AsyncOpenAI)
        assert client.api_key == "copilot-session-secret"
        fetch_catalog.assert_called_once_with()
    finally:
        asyncio.run(client.close())


def test_fetch_models_uses_copilot_bearer_token(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    response = _response(
        {
            "data": [
                {"id": "gpt-4.1"},
                {"id": "claude-sonnet-5", "supported_endpoints": ["/v1/messages"]},
                {"id": "grok-4.6", "supported_endpoints": ["/responses"]},
                {"name": "invalid"},
            ]
        }
    )
    with patch("pocket_agent.system.github_copilot_catalog.httpx.get", return_value=response) as mock_get:
        models = GitHubCopilotProvider().fetch_models()

    assert models == ["auto", "gpt-4.1", "grok-4.6"]
    assert mock_get.call_args.args[0] == f"{GITHUB_COPILOT_BASE_URL}/models"
    assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer copilot-session-secret"
    assert mock_get.call_args.kwargs["headers"]["X-GitHub-Api-Version"] == "2026-08-01"
    assert mock_get.call_args.kwargs["headers"]["Editor-Version"] == GITHUB_COPILOT_EDITOR_VERSION
    assert mock_get.call_args.kwargs["headers"]["Editor-Plugin-Version"] == GITHUB_COPILOT_EDITOR_PLUGIN_VERSION
    assert mock_get.call_args.kwargs["headers"]["Copilot-Integration-Id"] == GITHUB_COPILOT_INTEGRATION_ID
    assert (
        should_use_responses_api(
            "grok-4.6",
            base_url=GITHUB_COPILOT_BASE_URL,
            api_key="copilot-session-secret",
        )
        is True
    )


def test_fetch_models_filters_non_chat_and_hidden_models_and_propagates_auth_error(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    response = _response(
        {
            "data": [
                {"id": "gpt-4.1", "capabilities": {"type": "chat"}, "model_picker_enabled": True},
                {"id": "text-embedding-3-small", "capabilities": {"type": "embeddings"}},
                {"id": "internal-hidden", "capabilities": {"type": "chat"}, "model_picker_enabled": False},
                {"id": "claude-sonnet-5", "supported_endpoints": ["/v1/messages"]},
            ]
        }
    )
    with patch("pocket_agent.system.github_copilot_catalog.httpx.get", return_value=response):
        models = GitHubCopilotProvider().fetch_models()

    assert models == ["auto", "gpt-4.1"]

    with patch(
        "pocket_agent.system.providers.github_copilot_provider.fetch_copilot_model_catalog",
        side_effect=AuthException("vault locked"),
    ):
        with pytest.raises(AuthException):
            GitHubCopilotProvider().fetch_models()


def test_fetch_models_falls_back_when_all_chat_models_have_picker_disabled(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    response = _response(
        {
            "data": [
                {
                    "id": "gpt-4.1",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "supported_endpoints": ["/chat/completions"],
                },
                {
                    "id": "gpt-5.4-nano",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "supported_endpoints": ["/responses", "ws:/responses"],
                },
                {
                    "id": "text-embedding-3-small",
                    "capabilities": {"type": "embeddings"},
                    "model_picker_enabled": False,
                },
                {
                    "id": "claude-only-messages",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "supported_endpoints": ["/v1/messages"],
                },
            ]
        }
    )
    with patch("pocket_agent.system.github_copilot_catalog.httpx.get", return_value=response):
        models = GitHubCopilotProvider().fetch_models()

    assert models == ["auto", "gpt-4.1", "gpt-5.4-nano"]


def test_fetch_models_filters_disabled_policies_and_ranks_default_and_fallback(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    response = _response(
        {
            "data": [
                {
                    "id": "claude-opus-5.5",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "model_picker_category": "powerful",
                    "policy": {"state": "disabled"},
                    "supported_endpoints": ["/chat/completions"],
                },
                {
                    "id": "gpt-6-luna",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "model_picker_category": "lightweight",
                    "policy": {"state": "enabled"},
                    "supported_endpoints": ["/responses"],
                },
                {
                    "id": "gpt-4.1-2025-04-14",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "policy": {"state": "enabled"},
                    "supported_endpoints": ["/chat/completions"],
                },
                {
                    "id": "gpt-4.1",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "model_picker_category": "versatile",
                    "is_chat_fallback": True,
                    "policy": {"state": "enabled"},
                    "supported_endpoints": ["/chat/completions"],
                },
                {
                    "id": "albatross",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "model_picker_category": "lightweight",
                    "is_chat_default": True,
                    "policy": {"state": "enabled"},
                    "supported_endpoints": ["/responses"],
                },
                {
                    "id": "gpt-4o-2024-11-20",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "supported_endpoints": ["/chat/completions"],
                },
            ]
        }
    )
    with patch("pocket_agent.system.github_copilot_catalog.httpx.get", return_value=response):
        models = GitHubCopilotProvider().fetch_models()

    assert models == ["auto", "albatross", "gpt-4.1", "gpt-6-luna"]


def test_copilot_engine_auto_model_resolves_from_cache_and_routes_endpoint():
    github_copilot_catalog.cache_copilot_model_endpoints(
        [
            {
                "id": "gpt-4.1",
                "capabilities": {"type": "chat", "limits": {"max_context_window_tokens": 128000}},
                "model_picker_enabled": False,
                "model_picker_category": "versatile",
                "is_chat_fallback": True,
                "policy": {"state": "enabled"},
                "supported_endpoints": ["/chat/completions"],
            },
            {
                "id": "albatross",
                "capabilities": {"type": "chat", "limits": {"max_context_window_tokens": 200000}},
                "model_picker_enabled": False,
                "model_picker_category": "lightweight",
                "is_chat_default": True,
                "policy": {"state": "enabled"},
                "supported_endpoints": ["/responses"],
            },
        ],
        base_url=GITHUB_COPILOT_BASE_URL,
        api_key="copilot-session-secret",
    )
    client = type("Client", (), {"base_url": GITHUB_COPILOT_BASE_URL, "api_key": "copilot-session-secret"})()
    engine = GitHubCopilotEngine(client=client, model="auto")

    assert engine.model == "albatross"
    assert engine._use_responses_api is True
    assert isinstance(engine._responses_engine, OpenAIResponsesEngine)
    assert asyncio.run(engine.fetch_context_window()) == 200000


def test_copilot_engine_auto_model_resolves_lazily_or_raises_when_unavailable(monkeypatch):
    routes = []

    async def fake_responses_stream(self, *_args, **_kwargs):
        routes.append(self.model)
        yield "responses-event"

    monkeypatch.setattr(OpenAIResponsesEngine, "stream_chat", fake_responses_stream)
    client = type("Client", (), {"base_url": GITHUB_COPILOT_BASE_URL, "api_key": "copilot-session-secret"})()
    engine = GitHubCopilotEngine(client=client, model="auto")

    with patch(
        "pocket_agent.engines.github_copilot_engine.fetch_copilot_model_catalog",
        return_value=[
            {
                "id": "albatross",
                "capabilities": {"type": "chat"},
                "model_picker_enabled": False,
                "model_picker_category": "lightweight",
                "is_chat_default": True,
                "policy": {"state": "enabled"},
                "supported_endpoints": ["/responses"],
            }
        ],
    ):
        with patch(
            "pocket_agent.engines.github_copilot_engine.get_copilot_api_credentials",
            return_value=("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
        ):
            events = asyncio.run(_collect_stream_events(engine))

    assert routes == ["albatross"]
    assert events == ["responses-event"]
    assert engine.model == "albatross"

    github_copilot_catalog.clear_copilot_model_endpoints()
    failing_engine = GitHubCopilotEngine(client=client, model="auto")
    with patch(
        "pocket_agent.engines.github_copilot_engine.fetch_copilot_model_catalog",
        side_effect=RuntimeError("offline"),
    ):
        with pytest.raises(RuntimeError, match="預設模型"):
            asyncio.run(_collect_stream_events(failing_engine))


async def _collect_stream_events(engine: GitHubCopilotEngine) -> list[object]:
    return [event async for event in engine.stream_chat([], "", [], None)]


def test_catalog_cache_stays_valid_after_short_lived_token_refresh(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.auth._load_token",
        lambda provider: {"access_token": "github-oauth-secret"} if provider == PROVIDER_GITHUB_COPILOT else None,
    )
    first_resp = _response(
        {
            "token": "copilot-session-v1",
            "expires_at": time.time() + 600,
            "endpoints": {"api": GITHUB_COPILOT_BASE_URL},
        },
        url=GITHUB_COPILOT_TOKEN_URL,
    )
    second_resp = _response(
        {
            "token": "copilot-session-v2",
            "expires_at": time.time() + 600,
            "endpoints": {"api": GITHUB_COPILOT_BASE_URL},
        },
        url=GITHUB_COPILOT_TOKEN_URL,
    )
    with patch("pocket_agent.system.github_copilot_auth.httpx.get", side_effect=[first_resp, second_resp]):
        token_v1, base_url = github_copilot_auth.get_copilot_api_credentials()
        github_copilot_auth._TOKEN_CACHE["expires_at"] = 0
        token_v2, _ = github_copilot_auth.get_copilot_api_credentials()

    assert token_v1 == "copilot-session-v1"
    assert token_v2 == "copilot-session-v2"

    github_copilot_catalog.cache_copilot_model_endpoints(
        [
            {
                "id": "gpt-5.3-codex",
                "supported_endpoints": ["/chat/completions"],
                "capabilities": {"limits": {"max_context_window_tokens": 200000}},
            }
        ],
        base_url=base_url,
        api_key=token_v2,
    )

    assert should_use_responses_api("gpt-5.3-codex", base_url=base_url, api_key=token_v1) is False
    assert (
        github_copilot_catalog.get_cached_copilot_model_context_window(
            "gpt-5.3-codex", base_url=base_url, api_key=token_v1
        )
        == 200000
    )
    assert should_use_responses_api("gpt-5.3-codex", base_url=base_url, api_key="other-account-token") is True


def test_copilot_engine_reuses_responses_delegate_and_enables_stream_usage():
    assert GitHubCopilotEngine.supports_stream_usage is True
    engine = GitHubCopilotEngine(client=object(), model="gpt-5.3-codex")
    first_delegate = engine._responses_engine
    assert isinstance(first_delegate, OpenAIResponsesEngine)

    param = engine.format_reasoning_param("high")
    assert param == {"effort": "high", "summary": "auto"}
    assert engine._responses_engine is first_delegate


def test_copilot_engine_fetches_context_window_from_catalog(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    response = _response(
        {
            "data": [
                {
                    "id": "gpt-4.1",
                    "capabilities": {"type": "chat", "limits": {"max_context_window_tokens": 128000}},
                }
            ]
        }
    )
    client = type("Client", (), {"base_url": GITHUB_COPILOT_BASE_URL, "api_key": "copilot-session-secret"})()
    engine = GitHubCopilotEngine(client=client, model="gpt-4.1")

    with patch("pocket_agent.system.github_copilot_catalog.httpx.get", return_value=response) as mock_get:
        window = asyncio.run(engine.fetch_context_window())

    assert window == 128000
    assert engine.context_window() == 128000
    assert mock_get.call_count == 1


def test_copilot_engine_get_quota_formats_snapshots_and_caches(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.auth._load_token",
        lambda provider: {"access_token": "github-oauth-secret"} if provider == PROVIDER_GITHUB_COPILOT else None,
    )
    response = _response(
        {
            "copilot_plan": "individual_pro",
            "quota_reset_date": "2027-01-01",
            "quota_snapshots": {
                "premium_interactions": {
                    "entitlement": 300,
                    "remaining": 225,
                    "percent_remaining": 75.0,
                    "unlimited": False,
                },
                "chat": {"unlimited": True},
            },
        },
        url=GITHUB_COPILOT_USER_URL,
    )
    engine = GitHubCopilotEngine(client=object(), model="gpt-4.1")

    with patch("pocket_agent.system.github_copilot_auth.httpx.get", return_value=response) as mock_get:
        quota = asyncio.run(engine.get_quota())
        quota_cached = asyncio.run(engine.get_quota())

    assert mock_get.call_count == 1
    assert mock_get.call_args.args[0] == GITHUB_COPILOT_USER_URL
    assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer github-oauth-secret"
    assert mock_get.call_args.kwargs["headers"]["User-Agent"] == GITHUB_COPILOT_USER_AGENT
    assert quota.is_supported is True
    assert quota.plan_type == "Pro"
    assert quota_cached == quota
    lines = quota.get_display_lines()
    assert any("Pro" in line for line in lines)
    assert any("225" in line and "300" in line and "75.0%" in line for line in lines)
    assert any("無限制" in line for line in lines)
    assert any("2027-01-01" in line for line in lines)


def test_copilot_engine_get_quota_supports_legacy_free_payload_and_graceful_failure(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.auth._load_token",
        lambda provider: {"access_token": "github-oauth-secret"} if provider == PROVIDER_GITHUB_COPILOT else None,
    )
    legacy_resp = _response(
        {
            "copilot_plan": "free_limited_copilot",
            "monthly_quotas": {"chat": 50, "completions": 2000},
            "limited_user_quotas": {"chat": 40, "completions": 1500},
            "limited_user_reset_date": "2027-01-01",
        },
        url=GITHUB_COPILOT_USER_URL,
    )
    engine = GitHubCopilotEngine(client=object(), model="gpt-4.1")

    with patch("pocket_agent.system.github_copilot_auth.httpx.get", return_value=legacy_resp):
        quota = asyncio.run(engine.get_quota())

    assert quota.is_supported is True
    assert quota.plan_type == "Free"
    lines = quota.get_display_lines()
    assert any("40" in line and "50" in line for line in lines)
    assert any("1,500" in line and "2,000" in line for line in lines)

    github_copilot_auth.clear_copilot_cache()
    with patch("pocket_agent.system.github_copilot_auth.httpx.get", side_effect=RuntimeError("offline")):
        fallback = asyncio.run(engine.get_quota())

    assert fallback.is_supported is False
    assert fallback.message


def test_format_copilot_http_error_includes_only_allowlisted_headers():
    request = httpx.Request("GET", GITHUB_COPILOT_TOKEN_URL)
    response = httpx.Response(
        502,
        headers={
            "Server": "github.com",
            "Via": "HTTPS/1.1 T101OADLPWCG",
            "X-GitHub-Request-Id": "REQ-1234",
            "x-copilot-service-request-id": "COP-5678",
            "Authorization": "Bearer super-secret-token",
            "Set-Cookie": "session=secret-cookie",
        },
        request=request,
    )
    exc = httpx.HTTPStatusError("bad gateway", request=request, response=response)

    formatted = github_copilot_auth.format_copilot_http_error(exc, response)

    assert "HTTP 502" in formatted
    assert "server=github.com" in formatted
    assert "via=HTTPS/1.1 T101OADLPWCG" in formatted
    assert "x-github-request-id=REQ-1234" in formatted
    assert "x-copilot-service-request-id=COP-5678" in formatted
    assert "authorization" not in formatted.lower()
    assert "super-secret-token" not in formatted
    assert "set-cookie" not in formatted.lower()
    assert "secret-cookie" not in formatted

    timeout_exc = httpx.ConnectTimeout("timed out", request=request)
    assert github_copilot_auth.format_copilot_http_error(timeout_exc) == "ConnectTimeout"


def test_setup_wizard_reports_saved_credentials_without_claiming_remote_validation(monkeypatch):
    output = io.StringIO()
    monkeypatch.setattr(
        auth_module,
        "_load_token",
        lambda provider: {"access_token": "github-oauth-secret"} if provider == PROVIDER_GITHUB_COPILOT else None,
    )
    monkeypatch.setattr(
        "pocket_agent.system.providers.github_copilot_provider.Confirm.ask",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        "pocket_agent.system.providers.github_copilot_provider.Console",
        lambda: Console(file=output),
    )

    GitHubCopilotProvider.setup_wizard(object())

    rendered = output.getvalue()
    assert "尚未向遠端驗證" in rendered
    assert "token 有效" not in rendered
    assert "github-oauth-secret" not in rendered


class _FakeAPIError(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def test_copilot_engine_non_retryable_error_classification():
    engine = GitHubCopilotEngine(client=object(), model="sample-model")

    assert engine.is_non_retryable_error(_FakeAPIError("The requested model is not supported.", 400)) is True
    assert engine.is_non_retryable_error(_FakeAPIError("model_not_supported", 400)) is True
    assert engine.is_non_retryable_error(_FakeAPIError("Forbidden", 403)) is True
    assert engine.is_non_retryable_error(_FakeAPIError("You have exceeded your monthly quota", 400)) is True
    assert engine.is_non_retryable_error(_FakeAPIError("Rate limit exceeded", 429)) is True
    assert engine.is_non_retryable_error(_FakeAPIError("Bad gateway", 502)) is False
    assert engine.is_non_retryable_error(_FakeAPIError("Invalid JSON parameter", 400)) is False


def test_copilot_engine_format_api_error_async_enriches_quota_and_model_errors(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.auth._load_token",
        lambda provider: {"access_token": "github-oauth-secret"} if provider == PROVIDER_GITHUB_COPILOT else None,
    )
    quota_payload = {
        "copilot_plan": "individual",
        "quota_reset_date": "2027-01-01",
        "quota_snapshots": {
            "chat": {"entitlement": 200, "remaining": 0, "percent_remaining": 0.0, "unlimited": False},
            "completions": {"entitlement": 2000, "remaining": 1775, "percent_remaining": 88.7, "unlimited": False},
        },
    }
    engine = GitHubCopilotEngine(client=object(), model="sample-model")

    with patch("pocket_agent.engines.github_copilot_engine.fetch_copilot_user_quota", return_value=quota_payload):
        model_err_msg = asyncio.run(
            engine.format_api_error_async(_FakeAPIError("Error code: 400 - The requested model is not supported.", 400))
        )
        forbidden_msg = asyncio.run(engine.format_api_error_async(_FakeAPIError("Access denied", 403)))

    assert "sample-model" in model_err_msg
    assert "API 用量已達上限" in model_err_msg
    assert "Individual" in model_err_msg
    assert "\n\n- Chat 額度：" in model_err_msg
    assert "\n- 程式碼補全額度：" in model_err_msg
    assert "\n\n⏳ 配額重置日期：2027-01-01" in model_err_msg
    assert "200" in model_err_msg
    assert "HTTP 403" in forbidden_msg
    assert "API 用量已達上限" in forbidden_msg


def test_copilot_engine_auto_model_falls_back_on_model_not_supported_and_caches(monkeypatch):
    monkeypatch.setattr(
        "pocket_agent.system.github_copilot_auth.get_copilot_api_credentials",
        lambda: ("copilot-session-secret", GITHUB_COPILOT_BASE_URL),
    )
    catalog_response = _response(
        {
            "data": [
                {
                    "id": "primary-auto-model",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "model_picker_category": "lightweight",
                    "is_chat_default": True,
                    "policy": {"state": "enabled"},
                    "supported_endpoints": ["/responses"],
                },
                {
                    "id": "fallback-auto-model",
                    "capabilities": {"type": "chat"},
                    "model_picker_enabled": False,
                    "model_picker_category": "versatile",
                    "is_chat_fallback": True,
                    "policy": {"state": "enabled"},
                    "supported_endpoints": ["/chat/completions"],
                },
            ]
        }
    )
    with patch("pocket_agent.system.github_copilot_catalog.httpx.get", return_value=catalog_response):
        github_copilot_catalog.fetch_copilot_model_catalog()

    attempts: list[str] = []

    async def fake_responses_stream(self, *_args, **_kwargs):
        attempts.append(f"responses:{self.model}")
        raise _FakeAPIError("Error code: 400 - The requested model is not supported.", 400)
        yield  # pragma: no cover

    async def fake_chat_stream(self, *_args, **_kwargs):
        attempts.append(f"chat:{self.model}")
        yield "fallback-event"

    monkeypatch.setattr(OpenAIResponsesEngine, "stream_chat", fake_responses_stream)
    monkeypatch.setattr(StandardChatCompletionsEngine, "stream_chat", fake_chat_stream)

    client = type("Client", (), {"base_url": GITHUB_COPILOT_BASE_URL, "api_key": "copilot-session-secret"})()
    engine = GitHubCopilotEngine(client=client, model="auto")

    events = asyncio.run(_collect_stream_events(engine))

    assert attempts == ["responses:primary-auto-model", "chat:fallback-auto-model"]
    assert events == ["fallback-event"]
    assert engine.model == "fallback-auto-model"
    assert (
        github_copilot_catalog.get_cached_copilot_default_model(
            base_url=GITHUB_COPILOT_BASE_URL,
            api_key="copilot-session-secret",
        )
        == "fallback-auto-model"
    )
