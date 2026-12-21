"""離線單元測試：OpenCode Console / Go 供應商策略與 Engine 轉接器。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pocket_agent.engines.base import BaseEngine
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.factory import ENGINE_MAP, EngineFactory
from pocket_agent.engines.opencode_engine import OpenCodeEngine
from pocket_agent.system.config import DEFAULT_CONFIG, AuthException, EnvConfigProvider, MissingKeyException
from pocket_agent.system.constants import PROVIDER_OLLAMA, PROVIDER_OPENCODE, SENSITIVE_ENV_EXACT_KEYS
from pocket_agent.system.i18n import set_locale
from pocket_agent.system.providers import PROVIDER_STRATEGIES, SUPPORTED_PROVIDERS, get_provider_strategy
from pocket_agent.system.providers.opencode_provider import (
    OPENCODE_BASE_URL,
    OpenCodeProvider,
    resolve_opencode_models_url,
)

_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"


@pytest.fixture(autouse=True)
def clear_context_window_cache():
    """隔離並清理引擎視窗快取，避免測試案例互相污染。"""
    BaseEngine._context_window_cache.clear()
    yield
    BaseEngine._context_window_cache.clear()


def test_opencode_registration_and_constants():
    assert PROVIDER_OPENCODE == "opencode"
    assert PROVIDER_OPENCODE in PROVIDER_STRATEGIES
    assert PROVIDER_OPENCODE in SUPPORTED_PROVIDERS
    assert isinstance(get_provider_strategy(PROVIDER_OPENCODE), OpenCodeProvider)
    assert ENGINE_MAP[PROVIDER_OPENCODE] is OpenCodeEngine
    assert "OPENCODE_API_KEY" in SENSITIVE_ENV_EXACT_KEYS
    assert DEFAULT_CONFIG["providers"]["opencode"] == {
        "api_key": "",
        "base_url": OPENCODE_BASE_URL,
    }
    assert EnvConfigProvider.ENV_MAP["providers.opencode.api_key"] == "OPENCODE_API_KEY"
    assert EnvConfigProvider.ENV_MAP["providers.opencode.base_url"] == "OPENCODE_BASE_URL"


@pytest.mark.parametrize(
    ("base_url", "expected_provider"),
    [
        (OPENCODE_BASE_URL, PROVIDER_OPENCODE),
        (_GO_BASE_URL, PROVIDER_OPENCODE),
        ("https://api.opencode.ai/v1", PROVIDER_OPENCODE),
        ("https://opencode.ai.evil.com/v1", PROVIDER_OLLAMA),
    ],
)
def test_engine_factory_resolves_opencode_with_spoof_guard(base_url: str, expected_provider: str):
    dummy_client = MagicMock()
    dummy_client.base_url = base_url
    assert EngineFactory.resolve_provider(dummy_client) == expected_provider


@pytest.mark.parametrize(
    ("base_url", "expected_url"),
    [
        (OPENCODE_BASE_URL, "https://opencode.ai/inference/v1/models"),
        (f"{OPENCODE_BASE_URL}/", "https://opencode.ai/inference/v1/models"),
        (_GO_BASE_URL, "https://opencode.ai/inference/go/v1/models"),
        ("https://opencode.ai/zen/v1", "https://opencode.ai/zen/v1/models"),
        ("https://proxy.corp.internal/opencode/v1/", "https://proxy.corp.internal/opencode/v1/models"),
        ("https://proxy.corp.internal/openai/v1", "https://proxy.corp.internal/openai/v1/models"),
        ("https://proxy.corp.internal/inference/openai/v1", "https://proxy.corp.internal/inference/v1/models"),
        ("", "https://opencode.ai/inference/v1/models"),
        ("not-a-valid-url", "https://opencode.ai/inference/v1/models"),
    ],
)
def test_resolve_opencode_models_url(base_url: str, expected_url: str):
    assert resolve_opencode_models_url(base_url) == expected_url


def test_opencode_provider_get_client_default_and_go_url():
    provider = OpenCodeProvider()
    captured_kwargs: dict = {}

    for base_url, expected_url in (("", OPENCODE_BASE_URL), (f"{_GO_BASE_URL}/", _GO_BASE_URL)):
        captured_kwargs.clear()
        mapping = {"providers.opencode.api_key": "oc_sk_test", "providers.opencode.base_url": base_url}
        with (
            patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: mapping.get(k, d)),
            patch("openai.AsyncOpenAI", side_effect=lambda **kw: (captured_kwargs.update(kw), MagicMock())[1]),
        ):
            provider.get_client()
        assert captured_kwargs["api_key"] == "oc_sk_test"
        assert captured_kwargs["base_url"] == expected_url


def test_opencode_provider_invalid_url_and_missing_key_i18n():
    provider = OpenCodeProvider()
    invalid_map = {"providers.opencode.api_key": "oc_sk_test", "providers.opencode.base_url": "not-a-url"}
    with patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: invalid_map.get(k, d)):
        with pytest.raises(ValueError, match="Base URL"):
            provider.get_client()

    with patch("pocket_agent.system.config.config.get", return_value=""):
        set_locale("zh_TW")
        with pytest.raises(ValueError, match="尚未設定 OpenCode API Key"):
            provider.get_client()
        set_locale("en_US")
        with pytest.raises(ValueError, match="OpenCode API Key is not configured"):
            provider.get_client()


@pytest.mark.parametrize(("exc_cls", "msg"), [(AuthException, "vault locked"), (MissingKeyException, "missing key")])
def test_opencode_provider_propagates_auth_exceptions(exc_cls, msg):
    provider = OpenCodeProvider()
    with patch("pocket_agent.system.config.config.get", side_effect=exc_cls(msg)):
        with pytest.raises(exc_cls, match=msg):
            provider.get_client()


def test_opencode_provider_setup_wizard_prints_hint_and_saves_config():
    fake_cfg = MagicMock()

    def fake_get(key: str, default: str = "") -> str:
        return OPENCODE_BASE_URL if key == "providers.opencode.base_url" else default

    fake_cfg.get.side_effect = fake_get

    with (
        patch("rich.prompt.Prompt.ask", side_effect=["invalid-url", f"{_GO_BASE_URL}/", "oc_sk_new"]),
        patch("rich.console.Console.print") as mock_print,
    ):
        OpenCodeProvider.setup_wizard(fake_cfg)

    printed = " ".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
    assert "OpenCode Console" in printed
    assert "403" in printed
    fake_cfg.set.assert_any_call("providers.opencode.base_url", _GO_BASE_URL)
    fake_cfg.set.assert_any_call("providers.opencode.api_key", "oc_sk_new")


@pytest.mark.parametrize(
    ("base_url", "expected_models_url"),
    [
        (OPENCODE_BASE_URL, "https://opencode.ai/inference/v1/models"),
        (_GO_BASE_URL, "https://opencode.ai/inference/go/v1/models"),
    ],
)
def test_opencode_provider_fetch_models_success(base_url: str, expected_models_url: str):
    provider = OpenCodeProvider()
    mapping = {"providers.opencode.api_key": "oc_sk_token", "providers.opencode.base_url": base_url}
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.get.return_value = SimpleNamespace(
        status_code=200,
        json=lambda: {"data": [{"id": "kimi-k3"}, {"id": "glm-5"}]},
    )

    with (
        patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: mapping.get(k, d)),
        patch("pocket_agent.system.providers.base.httpx.Client", return_value=mock_http),
    ):
        models = provider.fetch_models()

    assert models == ["kimi-k3", "glm-5"]
    mock_http.get.assert_called_once_with(
        expected_models_url,
        headers={"Authorization": "Bearer oc_sk_token"},
        timeout=10,
    )


def test_opencode_provider_fetch_models_errors_return_empty():
    provider = OpenCodeProvider()
    mapping = {"providers.opencode.api_key": "oc_sk_token", "providers.opencode.base_url": OPENCODE_BASE_URL}
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http

    for status in (401, 403):
        mock_http.get.return_value = SimpleNamespace(status_code=status, text="Denied")
        with (
            patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: mapping.get(k, d)),
            patch("pocket_agent.system.providers.base.httpx.Client", return_value=mock_http),
        ):
            assert provider.fetch_models() == []

    mock_http.get.side_effect = RuntimeError("network down")
    with (
        patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: mapping.get(k, d)),
        patch("pocket_agent.system.providers.base.httpx.Client", return_value=mock_http),
    ):
        assert provider.fetch_models() == []

    with patch("pocket_agent.system.config.config.get", side_effect=MissingKeyException("missing")):
        assert provider.fetch_models() == []


def test_opencode_engine_flags_and_reasoning_params():
    dummy_client = MagicMock()
    engine = EngineFactory.create(PROVIDER_OPENCODE, dummy_client, "kimi-k3")
    assert isinstance(engine, OpenCodeEngine)
    assert isinstance(engine, StandardChatCompletionsEngine)
    assert engine.provider_name == PROVIDER_OPENCODE
    assert engine.supports_stream_usage is True
    assert engine.supports_header_quota is True
    assert engine.supports_reasoning_effort is True
    assert engine.supports_image_generation is False

    assert engine.format_reasoning_param(None) is None
    assert engine.format_reasoning_param("") is None
    assert engine.format_reasoning_param("auto") is None
    assert engine._build_extra_body(None) is None
    assert engine._build_extra_body("auto") is None

    for effort in ("low", "medium", "high", "none"):
        assert engine.format_reasoning_param(effort) == effort
        assert engine._build_extra_body(effort) == {"reasoning_effort": effort}


@pytest.mark.parametrize(
    ("base_url", "expected_models_url", "model_item", "expected_window"),
    [
        (
            OPENCODE_BASE_URL,
            "https://opencode.ai/inference/v1/models",
            {"id": "kimi-k3", "context_window": 200_000},
            200_000,
        ),
        (
            _GO_BASE_URL,
            "https://opencode.ai/inference/go/v1/models",
            {"id": "kimi-k3", "context_length": 131_072},
            131_072,
        ),
        (
            OPENCODE_BASE_URL,
            "https://opencode.ai/inference/v1/models",
            {"id": "kimi-k3", "limit": {"context": 262_144}},
            262_144,
        ),
    ],
)
def test_opencode_engine_fetch_context_window(
    base_url: str,
    expected_models_url: str,
    model_item: dict,
    expected_window: int,
):
    dummy_client = MagicMock()
    dummy_client.base_url = base_url
    dummy_client.api_key = "oc_sk_token"
    engine = OpenCodeEngine(client=dummy_client, model="kimi-k3", provider=PROVIDER_OPENCODE)
    fake_resp = SimpleNamespace(status_code=200, json=lambda: {"data": [model_item]})

    with patch.object(engine, "_http_get", new=AsyncMock(return_value=fake_resp)) as mock_get:
        window = asyncio.run(engine.fetch_context_window())

    assert window == expected_window
    mock_get.assert_awaited_once_with(
        expected_models_url,
        headers={"Authorization": "Bearer oc_sk_token"},
        timeout=10.0,
    )


def test_opencode_engine_parse_api_error_free_tier_and_429_fallback():
    dummy_client = MagicMock()
    engine = OpenCodeEngine(client=dummy_client, model="free-model", provider=PROVIDER_OPENCODE)

    free_tier_exc = SimpleNamespace(
        status_code=403,
        body={
            "type": "error",
            "error": {
                "type": "FreeTierError",
                "message": "OpenCode's free tier can only be used from within OpenCode.",
            },
        },
        response=SimpleNamespace(status_code=403, headers={}),
    )
    set_locale("zh_TW")
    hint_zh = engine.parse_api_error(free_tier_exc)
    assert hint_zh is not None and "FreeTierError" in hint_zh and "OpenCode Go" in hint_zh

    set_locale("en_US")
    hint_en = engine.parse_api_error(free_tier_exc)
    assert hint_en is not None and "FreeTierError" in hint_en and "OpenCode Go" in hint_en

    rate_limit_exc = SimpleNamespace(
        status_code=429,
        body={"error": {"message": "Rate limit exceeded"}},
        response=SimpleNamespace(status_code=429, headers={"retry-after": "30"}),
    )
    hint_429 = engine.parse_api_error(rate_limit_exc)
    assert hint_429 is not None and "30" in hint_429

    assert engine.is_non_retryable_error(free_tier_exc) is True
    assert engine.is_non_retryable_error(rate_limit_exc) is True
    assert engine.is_non_retryable_error(SimpleNamespace(status_code=500, body={})) is False
