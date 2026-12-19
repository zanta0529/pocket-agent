import asyncio
import io
import time
from unittest.mock import Mock, patch

import httpx
import pytest
from openai import AsyncOpenAI
from rich.console import Console

from pocket_agent.engines import GitHubCopilotEngine
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.factory import ENGINE_MAP, EngineFactory
from pocket_agent.engines.github_copilot_engine import should_use_responses_api
from pocket_agent.engines.openai_engine import OpenAIResponsesEngine
from pocket_agent.system import auth as auth_module
from pocket_agent.system import github_copilot_auth, github_copilot_catalog
from pocket_agent.system.constants import (
    GITHUB_COPILOT_ACCESS_TOKEN_URL,
    GITHUB_COPILOT_BASE_URL,
    GITHUB_COPILOT_CLIENT_ID,
    GITHUB_COPILOT_DEVICE_CODE_URL,
    GITHUB_COPILOT_TOKEN_URL,
    PROVIDER_GITHUB_COPILOT,
)
from pocket_agent.system.providers import PROVIDER_STRATEGIES, SUPPORTED_PROVIDERS
from pocket_agent.system.providers.github_copilot_provider import GitHubCopilotProvider


@pytest.fixture(autouse=True)
def clear_copilot_token_cache():
    github_copilot_auth._TOKEN_CACHE.clear()
    github_copilot_catalog.clear_copilot_model_endpoints()
    yield
    github_copilot_auth._TOKEN_CACHE.clear()
    github_copilot_catalog.clear_copilot_model_endpoints()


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
    with patch("pocket_agent.system.config.config.get", return_value="2027-01-15"):
        headers = github_copilot_auth.copilot_request_headers()

    assert headers["X-GitHub-Api-Version"] == "2027-01-15"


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
    assert "X-GitHub-Api-Version" not in mock_get.call_args.kwargs["headers"]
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

    assert models == ["gpt-4.1", "grok-4.6"]
    assert mock_get.call_args.args[0] == f"{GITHUB_COPILOT_BASE_URL}/models"
    assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer copilot-session-secret"
    assert mock_get.call_args.kwargs["headers"]["X-GitHub-Api-Version"] == "2026-08-01"
    assert (
        should_use_responses_api(
            "grok-4.6",
            base_url=GITHUB_COPILOT_BASE_URL,
            api_key="copilot-session-secret",
        )
        is True
    )
