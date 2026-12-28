"""統一測試各 LLM 供應商策略（Azure / OpenAI-Compatible / Cerebras / Ollama / Codex）。"""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import httpx
import pytest
from openai import AsyncOpenAI
from openai import Timeout as OpenAITimeout

from pocket_agent.engines.azure_engine import AzureEngine
from pocket_agent.engines.base import EventStreamProgress, EventText, iter_stream_with_idle_timeout
from pocket_agent.engines.cerebras_engine import CerebrasEngine
from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.engines.factory import EngineFactory
from pocket_agent.engines.gemini_engine import GeminiEngine
from pocket_agent.system.auth import CODEX_BASE_URL, fetch_available_models, get_provider_client
from pocket_agent.system.config import DEFAULT_CONFIG, AuthException, EnvConfigProvider, MissingKeyException, config
from pocket_agent.system.constants import (
    DEFAULT_LOCAL_STREAM_READ_TIMEOUT_SEC,
    DEFAULT_STREAM_READ_TIMEOUT_SEC,
    PROVIDER_AZURE,
    PROVIDER_CEREBRAS,
    PROVIDER_GEMINI,
    PROVIDER_GEMINI_OAUTH,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI_COMPATIBLE,
    SENSITIVE_ENV_EXACT_KEYS,
)
from pocket_agent.system.i18n import set_locale
from pocket_agent.system.providers import PROVIDER_STRATEGIES, SUPPORTED_PROVIDERS, get_provider_strategy
from pocket_agent.system.providers.azure_provider import (
    AzureOpenAIProvider,
    _is_v1_endpoint,
    _normalize_v1_base_url,
)
from pocket_agent.system.providers.base import BaseProvider
from pocket_agent.system.providers.cerebras_provider import CEREBRAS_BASE_URL, CerebrasProvider
from pocket_agent.system.providers.gemini_provider import GeminiProvider
from pocket_agent.system.providers.groq_provider import GroqProvider
from pocket_agent.system.providers.mistral_provider import MistralProvider
from pocket_agent.system.providers.openai_compatible_provider import (
    OpenAICompatibleCustomProvider,
    _is_loopback_url,
)
from pocket_agent.system.providers.sambanova_provider import SambaNovaProvider


@pytest.mark.parametrize(
    ("provider_id", "strategy_cls", "sensitive_key", "env_mappings"),
    [
        (
            PROVIDER_AZURE,
            AzureOpenAIProvider,
            "AZURE_OPENAI_API_KEY",
            {
                "providers.azure.endpoint": "AZURE_OPENAI_ENDPOINT",
                "providers.azure.api_key": "AZURE_OPENAI_API_KEY",
                "providers.azure.api_version": "AZURE_OPENAI_API_VERSION",
            },
        ),
        (
            PROVIDER_OPENAI_COMPATIBLE,
            OpenAICompatibleCustomProvider,
            "OPENAI_COMPATIBLE_API_KEY",
            {
                "providers.openai_compatible.base_url": "OPENAI_COMPATIBLE_BASE_URL",
                "providers.openai_compatible.api_key": "OPENAI_COMPATIBLE_API_KEY",
            },
        ),
        (
            PROVIDER_CEREBRAS,
            CerebrasProvider,
            "CEREBRAS_API_KEY",
            {
                "providers.cerebras.api_key": "CEREBRAS_API_KEY",
                "providers.cerebras.base_url": "CEREBRAS_BASE_URL",
            },
        ),
    ],
)
def test_provider_registration_and_env_constants(provider_id, strategy_cls, sensitive_key, env_mappings):
    assert provider_id in PROVIDER_STRATEGIES
    assert provider_id in SUPPORTED_PROVIDERS
    assert isinstance(get_provider_strategy(provider_id), strategy_cls)
    assert sensitive_key in SENSITIVE_ENV_EXACT_KEYS
    for cfg_key, env_name in env_mappings.items():
        assert EnvConfigProvider.ENV_MAP[cfg_key] == env_name
    assert DEFAULT_CONFIG["providers"]["cerebras"] == {
        "api_key": "",
        "base_url": CEREBRAS_BASE_URL,
    }


@pytest.mark.parametrize(
    ("base_url", "expected_provider"),
    [
        ("https://my-resource.openai.azure.com/openai/v1", PROVIDER_AZURE),
        ("https://my-proj.services.ai.azure.com/openai/v1", PROVIDER_AZURE),
        (CEREBRAS_BASE_URL, PROVIDER_CEREBRAS),
        ("https://api.cerebras.ai.evil.com/v1", PROVIDER_OLLAMA),
    ],
)
def test_engine_factory_resolves_provider_with_spoof_guard(base_url: str, expected_provider: str):
    dummy_client = MagicMock()
    dummy_client.base_url = base_url
    assert EngineFactory.resolve_provider(dummy_client) == expected_provider


def test_engine_factory_creates_provider_engines():
    dummy_client = MagicMock()
    az = EngineFactory.create(PROVIDER_AZURE, dummy_client, "gpt-4o-deploy")
    assert isinstance(az, AzureEngine)
    assert isinstance(az, StandardChatCompletionsEngine)
    assert az.supports_stream_usage is True
    assert az.provider_name == PROVIDER_AZURE

    compat = EngineFactory.create(PROVIDER_OPENAI_COMPATIBLE, dummy_client, "llama-3.3-70b")
    assert isinstance(compat, StandardChatCompletionsEngine)
    assert compat.provider_name == PROVIDER_OPENAI_COMPATIBLE

    cer = EngineFactory.create(PROVIDER_CEREBRAS, dummy_client, "gpt-oss-120b")
    assert isinstance(cer, CerebrasEngine)
    assert cer.provider_name == PROVIDER_CEREBRAS
    assert cer.supports_image_generation is False
    assert cer.supports_stream_usage is False

    gem = EngineFactory.create(PROVIDER_GEMINI, dummy_client, "gemini-4-neon")
    assert isinstance(gem, GeminiEngine)
    assert gem.supports_reasoning_effort is True

    gem_oauth = EngineFactory.create(PROVIDER_GEMINI_OAUTH, dummy_client, "gemini-4-hydrogen")
    assert isinstance(gem_oauth, GeminiEngine)
    assert gem_oauth.supports_reasoning_effort is True


# ── Azure OpenAI Provider ─────────────────────────────────


@pytest.mark.parametrize(
    ("endpoint", "is_v1", "normalized"),
    [
        ("https://my-res.openai.azure.com/", False, "https://my-res.openai.azure.com/openai/v1"),
        ("https://my-res.openai.azure.com/openai/v1/", True, "https://my-res.openai.azure.com/openai/v1"),
        ("https://my-proj.services.ai.azure.com/models", True, "https://my-proj.services.ai.azure.com/models"),
    ],
)
def test_azure_v1_endpoint_normalization(endpoint: str, is_v1: bool, normalized: str):
    assert _is_v1_endpoint(endpoint) is is_v1
    assert _normalize_v1_base_url(endpoint) == normalized


def test_azure_get_client_missing_endpoint_raises():
    provider = AzureOpenAIProvider()
    with patch("pocket_agent.system.providers.azure_provider.config") as mock_cfg:
        mock_cfg.get.return_value = ""
        with pytest.raises(ValueError, match="Azure"):
            provider.get_client()


@pytest.mark.parametrize(
    ("api_version", "target_attr", "expected_kwargs"),
    [
        (
            "",
            "_DefaultAsyncOpenAI",
            {"base_url": "https://my-res.openai.azure.com/openai/v1", "api_key": "az-key-123"},
        ),
        (
            "2024-10-21",
            "_DefaultAsyncAzureOpenAI",
            {
                "azure_endpoint": "https://my-res.openai.azure.com",
                "api_key": "az-key-legacy",
                "api_version": "2024-10-21",
            },
        ),
    ],
)
def test_azure_get_client_v1_and_legacy_modes(api_version: str, target_attr: str, expected_kwargs: dict):
    provider = AzureOpenAIProvider()
    mapping = {
        "providers.azure.endpoint": "https://my-res.openai.azure.com/",
        "providers.azure.api_key": expected_kwargs["api_key"],
        "providers.azure.api_version": api_version,
    }
    captured_kwargs: dict = {}

    def fake_client(**kwargs):
        captured_kwargs.update(kwargs)
        return MagicMock()

    with (
        patch("pocket_agent.system.providers.azure_provider.config") as mock_cfg,
        patch(f"pocket_agent.system.providers.azure_provider.{target_attr}", side_effect=fake_client),
    ):
        mock_cfg.get.side_effect = lambda key, default=None: mapping.get(key, default)
        provider.get_client()

    for k, v in expected_kwargs.items():
        assert captured_kwargs[k] == v


@pytest.mark.parametrize(
    ("exc_cls", "msg"),
    [(AuthException, "vault locked"), (MissingKeyException, "missing key")],
)
def test_azure_get_client_propagates_auth_and_missing_key_exceptions(exc_cls, msg):
    provider = AzureOpenAIProvider()

    def fake_get(key: str, default=None):
        if key == "providers.azure.endpoint":
            return "https://my-res.openai.azure.com"
        if key == "providers.azure.api_key":
            raise exc_cls(msg)
        return default

    with patch("pocket_agent.system.providers.azure_provider.config") as mock_cfg:
        mock_cfg.get.side_effect = fake_get
        with pytest.raises(exc_cls, match=msg):
            provider.get_client()


@pytest.mark.parametrize(
    ("api_version", "expected_url", "expected_params"),
    [
        ("", "https://my-res.openai.azure.com/openai/v1/models", None),
        ("2024-10-21", "https://my-res.openai.azure.com/openai/models", {"api-version": "2024-10-21"}),
    ],
)
def test_azure_fetch_models_v1_and_legacy_modes(api_version: str, expected_url: str, expected_params):
    provider = AzureOpenAIProvider()
    mapping = {
        "providers.azure.endpoint": "https://my-res.openai.azure.com",
        "providers.azure.api_key": "az-token",
        "providers.azure.api_version": api_version,
    }
    fake_resp = SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "gpt-4o"}, {"id": "o3-mini"}]})
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.get.return_value = fake_resp

    with (
        patch("pocket_agent.system.providers.azure_provider.config") as mock_cfg,
        patch("pocket_agent.system.providers.azure_provider.httpx.Client", return_value=mock_http),
    ):
        mock_cfg.get.side_effect = lambda key, default=None: mapping.get(key, default)
        models = provider.fetch_models()

    assert models == ["gpt-4o", "o3-mini"]
    mock_http.get.assert_called_once_with(
        expected_url,
        headers={"api-key": "az-token", "Authorization": "Bearer az-token"},
        params=expected_params,
        timeout=10,
    )


# ── OpenAI-Compatible Custom Provider ─────────────────────


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:1234/v1", True),
        ("http://127.0.0.1:8000/v1", True),
        ("http://[::1]:8080/v1", True),
        ("https://gateway.corp.internal/v1", False),
        ("https://api.example.com/openai/v1", False),
        ("", False),
    ],
)
def test_is_loopback_url(url: str, expected: bool):
    assert _is_loopback_url(url) is expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:1234/v1", True),
        ("https://gateway.corp.internal/openai/v1", True),
        ("ftp://example.com/v1", False),
        ("localhost:1234/v1", False),
        ("", False),
    ],
)
def test_is_valid_http_url(url: str, expected: bool):
    assert BaseProvider.is_valid_http_url(url) is expected


def test_openai_compatible_get_client_missing_base_url_raises():
    provider = OpenAICompatibleCustomProvider()
    with patch("pocket_agent.system.providers.openai_compatible_provider.config") as mock_cfg:
        mock_cfg.get.return_value = ""
        with pytest.raises(ValueError, match="OpenAI-Compatible"):
            provider.get_client()


@pytest.mark.parametrize(
    ("raw_url", "api_key_or_exc", "expected_trust_env", "expected_url", "expected_api_key"),
    [
        ("http://localhost:1234/v1/", MissingKeyException("missing"), False, "http://localhost:1234/v1", "not-needed"),
        (
            "https://llm-gateway.corp.internal/openai/v1",
            "sk-corp-secret",
            True,
            "https://llm-gateway.corp.internal/openai/v1",
            "sk-corp-secret",
        ),
    ],
)
def test_openai_compatible_get_client_local_and_remote(
    raw_url: str, api_key_or_exc, expected_trust_env: bool, expected_url: str, expected_api_key: str
):
    provider = OpenAICompatibleCustomProvider()

    def fake_get(key: str, default=None):
        if key == "providers.openai_compatible.base_url":
            return raw_url
        if key == "providers.openai_compatible.api_key":
            if isinstance(api_key_or_exc, Exception):
                raise api_key_or_exc
            return api_key_or_exc
        return default

    captured_http_kwargs: dict = {}
    captured_openai_kwargs: dict = {}

    with (
        patch("pocket_agent.system.providers.openai_compatible_provider.config") as mock_cfg,
        patch(
            "pocket_agent.system.providers.base.BaseProvider.build_async_http_client",
            side_effect=lambda timeout, **kw: (captured_http_kwargs.update(kw), MagicMock())[1],
        ),
        patch(
            "pocket_agent.system.providers.openai_compatible_provider._DefaultAsyncOpenAI",
            side_effect=lambda **kw: (captured_openai_kwargs.update(kw), MagicMock())[1],
        ),
    ):
        mock_cfg.get.side_effect = fake_get
        provider.get_client()

    assert captured_http_kwargs["trust_env"] is expected_trust_env
    assert captured_openai_kwargs["base_url"] == expected_url
    assert captured_openai_kwargs["api_key"] == expected_api_key
    assert captured_openai_kwargs["max_retries"] == 0


def test_openai_compatible_get_client_propagates_auth_exception_when_vault_locked():
    provider = OpenAICompatibleCustomProvider()

    def fake_get(key: str, default=None):
        if key == "providers.openai_compatible.base_url":
            return "https://llm-gateway.corp.internal/v1"
        if key == "providers.openai_compatible.api_key":
            raise AuthException("vault locked")
        return default

    with patch("pocket_agent.system.providers.openai_compatible_provider.config") as mock_cfg:
        mock_cfg.get.side_effect = fake_get
        with pytest.raises(AuthException, match="vault locked"):
            provider.get_client()


@pytest.mark.parametrize(
    ("raw_url", "api_key_or_exc", "expected_trust_env", "expected_url", "expected_headers", "expected_models"),
    [
        (
            "http://127.0.0.1:1234/v1/",
            MissingKeyException("missing"),
            False,
            "http://127.0.0.1:1234/v1/models",
            {},
            ["local-llama", "local-mistral"],
        ),
        (
            "https://gateway.corp.internal/v1",
            "sk-test-token",
            True,
            "https://gateway.corp.internal/v1/models",
            {"Authorization": "Bearer sk-test-token"},
            ["corp-gpt"],
        ),
    ],
)
def test_openai_compatible_fetch_models_local_and_remote(
    raw_url: str,
    api_key_or_exc,
    expected_trust_env: bool,
    expected_url: str,
    expected_headers: dict,
    expected_models: list[str],
):
    provider = OpenAICompatibleCustomProvider()

    def fake_get(key: str, default=None):
        if key == "providers.openai_compatible.base_url":
            return raw_url
        if key == "providers.openai_compatible.api_key":
            if isinstance(api_key_or_exc, Exception):
                raise api_key_or_exc
            return api_key_or_exc
        return default

    fake_resp = SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": m} for m in expected_models]})
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.get.return_value = fake_resp

    with (
        patch("pocket_agent.system.providers.openai_compatible_provider.config") as mock_cfg,
        patch(
            "pocket_agent.system.providers.openai_compatible_provider.httpx.Client",
            return_value=mock_http,
        ) as mock_client_cls,
    ):
        mock_cfg.get.side_effect = fake_get
        models = provider.fetch_models()

    assert models == expected_models
    mock_client_cls.assert_called_once_with(trust_env=expected_trust_env)
    mock_http.get.assert_called_once_with(expected_url, headers=expected_headers, timeout=10)


# ── OpenAICompatibleProvider 基底契約（經由 CerebrasProvider 驗證） ──


def test_openai_compatible_base_get_client_default_and_custom_url():
    """驗證 OpenAICompatibleProvider 基底樣板之預設／自訂 Base URL 正規化。"""
    provider = CerebrasProvider()
    captured_kwargs: dict = {}

    for base_url, expected_url in (
        ("", CEREBRAS_BASE_URL),
        ("https://cerebras-proxy.corp.internal/v1/", "https://cerebras-proxy.corp.internal/v1"),
    ):
        captured_kwargs.clear()
        mapping = {"providers.cerebras.api_key": "csk-test", "providers.cerebras.base_url": base_url}
        with (
            patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: mapping.get(k, d)),
            patch("openai.AsyncOpenAI", side_effect=lambda **kw: (captured_kwargs.update(kw), MagicMock())[1]),
        ):
            provider.get_client()
        assert captured_kwargs["api_key"] == "csk-test"
        assert captured_kwargs["base_url"] == expected_url


def test_openai_compatible_base_invalid_url_and_missing_key_i18n():
    """驗證 OpenAICompatibleProvider 基底對無效 URL 與缺 Key 雙語系錯誤訊息處理。"""
    provider = CerebrasProvider()
    invalid_map = {"providers.cerebras.api_key": "csk-test", "providers.cerebras.base_url": "not-a-valid-url"}
    with patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: invalid_map.get(k, d)):
        with pytest.raises(ValueError, match="Base URL"):
            provider.get_client()

    with patch("pocket_agent.system.config.config.get", return_value=""):
        set_locale("zh_TW")
        with pytest.raises(ValueError, match="尚未設定 Cerebras API Key"):
            provider.get_client()
        set_locale("en_US")
        with pytest.raises(ValueError, match="Cerebras API Key is not configured"):
            provider.get_client()


@pytest.mark.parametrize(("exc_cls", "msg"), [(AuthException, "vault locked"), (MissingKeyException, "missing key")])
def test_openai_compatible_base_propagates_auth_exceptions(exc_cls, msg):
    provider = CerebrasProvider()
    with patch("pocket_agent.system.config.config.get", side_effect=exc_cls(msg)):
        with pytest.raises(exc_cls, match=msg):
            provider.get_client()


def test_openai_compatible_base_setup_wizard_retries_invalid_url():
    fake_cfg = MagicMock()
    fake_cfg.get.side_effect = lambda key, default="": CEREBRAS_BASE_URL if key == "providers.cerebras.base_url" else ""

    with (
        patch("rich.prompt.Prompt.ask", side_effect=["invalid-url", "https://custom.cerebras.local/v1/", "csk-new"]),
        patch("rich.console.Console.print"),
    ):
        CerebrasProvider.setup_wizard(fake_cfg)

    fake_cfg.set.assert_any_call("providers.cerebras.base_url", "https://custom.cerebras.local/v1")
    fake_cfg.set.assert_any_call("providers.cerebras.api_key", "csk-new")


def test_openai_compatible_base_fetch_models_success_401_fallback_and_missing_key():
    """驗證 OpenAICompatibleProvider 基底：200 解析、401 必回空串列不降級 fallback、網路異常降級。"""
    provider = CerebrasProvider()
    mapping = {
        "providers.cerebras.api_key": "csk-token",
        "providers.cerebras.base_url": "https://custom.cerebras.local/v1/",
    }

    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.get.return_value = SimpleNamespace(
        status_code=200,
        json=lambda: {"data": [{"id": "gpt-oss-120b"}, {"id": "qwen-3.8-27b"}]},
    )

    with (
        patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: mapping.get(k, d)),
        patch("pocket_agent.system.providers.base.httpx.Client", return_value=mock_http),
    ):
        models = provider.fetch_models()

    assert models == ["gpt-oss-120b", "qwen-3.8-27b"]
    mock_http.get.assert_called_once_with(
        "https://custom.cerebras.local/v1/models",
        headers={"Authorization": "Bearer csk-token"},
        timeout=10,
    )

    mock_http.get.return_value = SimpleNamespace(status_code=401, text="Unauthorized")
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
        assert provider.fetch_models() == list(CerebrasProvider.fallback_models)

    with patch("pocket_agent.system.config.config.get", side_effect=MissingKeyException("missing")):
        assert provider.fetch_models() == []


# ── Ollama & OpenAI Codex Provider ────────────────────────


@pytest.mark.parametrize("env_url", ["http://192.168.1.100:11434", "http://192.168.1.100:11434/v1"])
def test_fetch_available_models_ollama_normalizes_v1_and_disables_proxy(env_url: str):
    """驗證 Ollama 抓取模型時正確處理 /v1 後綴並固定 trust_env=False。"""
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"models": [{"name": "llama3:8b"}, {"name": "qwen2.5:7b"}]}
    mock_client_instance = MagicMock()
    mock_client_instance.get.return_value = mock_resp
    mock_client_cls = MagicMock()
    mock_client_cls.return_value.__enter__.return_value = mock_client_instance

    with (
        patch("pocket_agent.system.providers.ollama.httpx.Client", mock_client_cls),
        patch.object(config.json_provider, "get", return_value=None),
        patch("dotenv.load_dotenv"),
        patch.dict(os.environ, {"OLLAMA_BASE_URL": env_url}),
    ):
        models = fetch_available_models(provider="ollama")

    assert models == ["llama3:8b", "qwen2.5:7b"]
    mock_client_cls.assert_called_with(trust_env=False)
    mock_client_instance.get.assert_called_once()
    assert mock_client_instance.get.call_args.args[0] == "http://192.168.1.100:11434/api/tags"


def test_fetch_available_models_ollama_exception_returns_empty():
    mock_client_instance = MagicMock()
    mock_client_instance.get.side_effect = Exception("Connection Timeout")
    mock_client_cls = MagicMock()
    mock_client_cls.return_value.__enter__.return_value = mock_client_instance

    with (
        patch("pocket_agent.system.providers.ollama.httpx.Client", mock_client_cls),
        patch("pocket_agent.system.config.config.get", return_value=None),
        patch("dotenv.load_dotenv"),
    ):
        assert fetch_available_models(provider="ollama") == []


@pytest.mark.parametrize("use_config_override", [True, False])
def test_explicit_ollama_client_uses_config_or_env_fallback(use_config_override: bool):
    with (
        patch("dotenv.load_dotenv"),
        patch("pocket_agent.system.providers.base.BaseProvider.build_async_http_client") as http,
        patch("pocket_agent.system.providers.ollama.AsyncOpenAI") as client,
    ):
        if use_config_override:
            with patch(
                "pocket_agent.system.config.config.get",
                side_effect=lambda k, d=None: (
                    "http://environment:11434" if k == "providers.ollama.base_url" else "ollama"
                ),
            ):
                result = get_provider_client(provider="ollama", model="test-model")
        else:
            with (
                patch.object(config.json_provider, "get", return_value=None),
                patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://environment:11434/"}),
            ):
                result = get_provider_client(provider="ollama")

    http.assert_called_once_with(ANY, trust_env=False)
    client.assert_called_once_with(
        api_key="ollama",
        base_url="http://environment:11434/v1",
        default_headers={},
        http_client=http.return_value,
        timeout=ANY,
        max_retries=0,
    )
    assert result is client.return_value


def test_explicit_openai_client_preserves_headers():
    with (
        patch("pocket_agent.system.config.config.get", return_value="openai"),
        patch("pocket_agent.system.auth.get_access_token", return_value="mock-token") as token,
        patch("pocket_agent.system.auth._extract_account_id", return_value="mock-account"),
        patch("pocket_agent.system.providers.openai_provider.AsyncOpenAI") as client,
    ):
        get_provider_client(provider="openai")
        token.assert_called_once_with(provider="openai")
        client.assert_called_once_with(
            api_key="mock-token",
            base_url=CODEX_BASE_URL,
            http_client=ANY,
            default_headers={
                "originator": "pocket-agent",
                "OpenAI-Beta": "responses=experimental",
                "chatgpt-account-id": "mock-account",
            },
            timeout=ANY,
            max_retries=0,
        )
        assert isinstance(client.call_args.kwargs["http_client"], httpx.AsyncClient)


@pytest.mark.parametrize(
    ("provider_cls", "config_key"),
    [
        (MistralProvider, "providers.mistral.api_key"),
        (GroqProvider, "providers.groq.api_key"),
        (SambaNovaProvider, "providers.sambanova.api_key"),
        (GeminiProvider, "providers.gemini.api_key"),
        (CerebrasProvider, "providers.cerebras.api_key"),
    ],
)
def test_openai_compatible_providers_instantiate_real_async_openai_client(provider_cls, config_key: str):
    """驗證 Mistral/Groq/SambaNova/Gemini/Cerebras 建立真實 AsyncOpenAI 時不會因 httpx.Timeout 相容性失敗。"""
    provider = provider_cls()

    def fake_get(key: str, default=None):
        if key == config_key:
            return "test-api-key"
        return default

    with patch("pocket_agent.system.config.config.get", side_effect=fake_get):
        client = provider.get_client()

    try:
        import socket

        assert isinstance(client, AsyncOpenAI)
        assert isinstance(client.timeout, OpenAITimeout)
        assert client.timeout.read == DEFAULT_STREAM_READ_TIMEOUT_SEC
        assert client.max_retries == 0
        assert isinstance(client._client, httpx.AsyncClient)
        assert client._client._transport._pool._http2 is False
        expected_opt = (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        assert expected_opt in (client._client._transport._pool._socket_options or ())
    finally:
        asyncio.run(client.close())


def test_cloud_and_local_providers_configure_stream_read_timeout():
    """雲端供應商（含 OpenRouter / Ollama Cloud）應設定 120s read timeout，本機 Ollama / loopback 應設 300s。"""
    from pocket_agent.system.providers.ollama import OllamaLocalProvider
    from pocket_agent.system.providers.ollama_cloud import OllamaCloudProvider
    from pocket_agent.system.providers.openai_compatible_provider import OpenAICompatibleCustomProvider
    from pocket_agent.system.providers.openrouter import OpenRouterProvider

    def fake_get(key: str, default=None):
        mapping = {
            "providers.openrouter.base_url": "https://openrouter.ai/api/v1",
            "providers.openrouter.api_key": "or-key",
            "providers.ollama_cloud.base_url": "https://ollama.com/v1",
            "providers.ollama_cloud.api_key": "oc-key",
            "providers.ollama.base_url": "http://localhost:11434",
            "providers.openai_compatible.base_url": "http://127.0.0.1:1234/v1",
            "providers.openai_compatible.api_key": "",
        }
        return mapping.get(key, default)

    with patch("pocket_agent.system.config.config.get", side_effect=fake_get):
        or_client = OpenRouterProvider().get_client()
        oc_client = OllamaCloudProvider().get_client()
        ol_client = OllamaLocalProvider().get_client()
        compat_client = OpenAICompatibleCustomProvider().get_client()

    try:
        assert or_client.timeout.read == DEFAULT_STREAM_READ_TIMEOUT_SEC
        assert oc_client.timeout.read == DEFAULT_STREAM_READ_TIMEOUT_SEC
        assert ol_client.timeout.read == DEFAULT_LOCAL_STREAM_READ_TIMEOUT_SEC
        assert compat_client.timeout.read == DEFAULT_LOCAL_STREAM_READ_TIMEOUT_SEC
    finally:
        for c in (or_client, oc_client, ol_client, compat_client):
            asyncio.run(c.close())


def test_iter_stream_with_idle_timeout_raises_and_closes_stream():
    """串流長期無實質事件時應拋出 TimeoutError，並確實關閉底層非同步生成器。"""
    closed = False

    async def stalled_stream():
        nonlocal closed
        try:
            yield "chunk-1"
            await asyncio.sleep(5.0)
            yield "chunk-2"
        finally:
            closed = True

    async def _run():
        items = []
        with pytest.raises(TimeoutError, match="idle timeout"):
            async for item in iter_stream_with_idle_timeout(stalled_stream(), 0.05):
                items.append(item)
        return items

    collected = asyncio.run(_run())
    assert collected == ["chunk-1"]
    assert closed is True


def test_stream_timeout_config_resolution_and_clamping(monkeypatch):
    """驗證 system.stream_idle_timeout_sec 解析、環境變數覆寫、邊界裁切與無效值防呆。"""
    from pocket_agent.system.config import get_configured_stream_timeout_sec, resolve_stream_timeout_sec

    with patch.object(config, "get", return_value=None):
        assert get_configured_stream_timeout_sec() is None
        assert resolve_stream_timeout_sec(120.0) == 120.0

    for invalid_val in (True, False, "", "  ", "openai", "-5", "0", "nan", "inf"):
        with patch.object(config, "get", return_value=invalid_val):
            assert get_configured_stream_timeout_sec() is None
            assert resolve_stream_timeout_sec(120.0) == 120.0

    with patch.object(config, "get", return_value="5"):
        assert get_configured_stream_timeout_sec() == 15.0
        assert resolve_stream_timeout_sec(120.0) == 15.0

    with patch.object(config, "get", return_value=9999):
        assert get_configured_stream_timeout_sec() == 1800.0
        assert resolve_stream_timeout_sec(120.0) == 1800.0

    monkeypatch.setenv("POCKET_AGENT_STREAM_IDLE_TIMEOUT_SEC", "420")
    assert EnvConfigProvider().get("system.stream_idle_timeout_sec") == "420"
    assert resolve_stream_timeout_sec(120.0) == 420.0


def test_providers_apply_configured_stream_timeout():
    """驗證 OpenAI / OpenRouter / Ollama / OpenAIApi Provider 同步套用 stream_idle_timeout_sec。"""
    from pocket_agent.system.providers.ollama import OllamaLocalProvider
    from pocket_agent.system.providers.openai_provider import OpenAIApiProvider, OpenAIProvider
    from pocket_agent.system.providers.openrouter import OpenRouterProvider

    def fake_get(key: str, default=None):
        mapping = {
            "system.stream_idle_timeout_sec": 450,
            "providers.openrouter.base_url": "https://openrouter.ai/api/v1",
            "providers.openrouter.api_key": "or-key",
            "providers.openai-api.api_key": "sk-test",
            "providers.ollama.base_url": "http://localhost:11434",
        }
        return mapping.get(key, default)

    with (
        patch("pocket_agent.system.config.config.get", side_effect=fake_get),
        patch("pocket_agent.system.auth.get_access_token", return_value="codex-tok"),
        patch("pocket_agent.system.auth._extract_account_id", return_value="acc-1"),
    ):
        oai_client = OpenAIProvider().get_client()
        oai_api_client = OpenAIApiProvider().get_client()
        or_client = OpenRouterProvider().get_client()
        ol_client = OllamaLocalProvider().get_client()

    try:
        for client in (oai_client, oai_api_client, or_client, ol_client):
            assert client.timeout.read == 450.0
    finally:
        for client in (oai_client, oai_api_client, or_client, ol_client):
            asyncio.run(client.close())


def test_iter_stream_with_idle_timeout_handles_progress_events_and_cap():
    """EventStreamProgress 應重置單段等待且不往下游拋出，但仍受總進度上限保護。"""

    async def progress_then_text():
        await asyncio.sleep(0.03)
        yield EventStreamProgress("response.in_progress")
        await asyncio.sleep(0.03)
        yield EventStreamProgress("reasoning.added")
        await asyncio.sleep(0.03)
        yield EventText("ok")

    async def endless_progress():
        while True:
            await asyncio.sleep(0.02)
            yield EventStreamProgress("response.in_progress")

    async def silent_stream():
        await asyncio.sleep(1.0)
        yield EventText("never")

    async def _run():
        items = [
            ev
            async for ev in iter_stream_with_idle_timeout(
                progress_then_text(),
                0.05,
                max_progress_wait_sec=0.3,
            )
        ]
        assert items == [EventText("ok")]

        with pytest.raises(TimeoutError, match=r"idle timeout.*last_event=response\.in_progress"):
            async for _ in iter_stream_with_idle_timeout(
                endless_progress(),
                0.05,
                max_progress_wait_sec=0.09,
            ):
                pass

        with pytest.raises(TimeoutError, match=r"idle timeout.*last_event=none"):
            async for _ in iter_stream_with_idle_timeout(silent_stream(), 0.03):
                pass

    asyncio.run(_run())


def test_openrouter_fetch_models_prioritizes_free_models_preserving_order():
    """OpenRouter 擷取模型時應將 :free 與 openrouter/free 置頂，並維持各群組原順序。"""
    from pocket_agent.system.providers.openrouter import OpenRouterProvider

    payload = {
        "data": [
            {"id": "openai/gpt-4o"},
            {"id": "meta-llama/llama-3.3-70b-instruct:free"},
            {"name": "invalid-without-id"},
            {"id": "anthropic/claude-sonnet-4"},
            {"id": "openrouter/free"},
            {"id": "google/gemini-2.0-flash:FREE"},
        ]
    }
    mock_resp = SimpleNamespace(status_code=200, json=lambda: payload)
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.get.return_value = mock_resp

    with (
        patch("pocket_agent.system.providers.openrouter.config.get", return_value="https://openrouter.ai/api/v1"),
        patch("pocket_agent.system.providers.openrouter.httpx.Client", return_value=mock_http),
    ):
        models = OpenRouterProvider().fetch_models()

    assert models == [
        "meta-llama/llama-3.3-70b-instruct:free",
        "openrouter/free",
        "google/gemini-2.0-flash:FREE",
        "openai/gpt-4o",
        "anthropic/claude-sonnet-4",
    ]


def test_is_http2_enabled_parsing_and_env(monkeypatch):
    """驗證 system.http2 嚴格布林解析與 POCKET_AGENT_HTTP2 環境變數覆寫。"""
    from pocket_agent.system.config import is_http2_enabled

    with patch.object(config, "get", return_value=None):
        assert is_http2_enabled() is False

    for false_val in (False, "false", "0", "no", "off", "openai", "", 1):
        with patch.object(config, "get", return_value=false_val):
            assert is_http2_enabled() is False

    for true_val in (True, "true", "TRUE", "1", "yes", "on", " True "):
        with patch.object(config, "get", return_value=true_val):
            assert is_http2_enabled() is True

    monkeypatch.setenv("POCKET_AGENT_HTTP2", "true")
    assert EnvConfigProvider().get("system.http2") == "true"
    assert is_http2_enabled() is True


def test_build_async_http_client_http2_toggle_fallback_and_keepalive_proxy(monkeypatch):
    """驗證預設 HTTP/1.1、可切換 HTTP/2、缺 h2 安全回退，以及保留代理與 TCP Keep-Alive。"""
    import socket

    timeout = httpx.Timeout(timeout=120.0, connect=10.0, read=120.0)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.internal:8080")

    with patch("pocket_agent.system.providers.base.is_http2_enabled", return_value=False):
        c_h1 = BaseProvider.build_async_http_client(timeout)
    with (
        patch("pocket_agent.system.providers.base.is_http2_enabled", return_value=True),
        patch("pocket_agent.system.providers.base.importlib.util.find_spec", return_value=object()),
    ):
        c_h2 = BaseProvider.build_async_http_client(timeout)
    with (
        patch("pocket_agent.system.providers.base.is_http2_enabled", return_value=True),
        patch("pocket_agent.system.providers.base.importlib.util.find_spec", return_value=None),
    ):
        c_fallback = BaseProvider.build_async_http_client(timeout)

    try:
        assert isinstance(c_h1, httpx.AsyncClient)
        assert c_h1._transport._pool._http2 is False
        assert c_h2._transport._pool._http2 is True
        assert c_fallback._transport._pool._http2 is False

        proxy_transports = [t for t in c_h1._mounts.values() if t is not None]
        assert len(proxy_transports) >= 1
        expected_opt = (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        assert expected_opt in (c_h1._transport._pool._socket_options or ())
        for p_transport in proxy_transports:
            assert expected_opt in (p_transport._pool._socket_options or ())
    finally:
        for client in (c_h1, c_h2, c_fallback):
            asyncio.run(client.aclose())


def test_remaining_providers_disable_sdk_retries():
    """驗證非 OpenAICompatibleProvider 子類與自訂 Client 建置皆統一設定與 Keep-Alive。"""
    import socket

    from pocket_agent.system.providers.github_copilot_provider import GitHubCopilotProvider
    from pocket_agent.system.providers.ollama import OllamaLocalProvider
    from pocket_agent.system.providers.ollama_cloud import OllamaCloudProvider
    from pocket_agent.system.providers.openai_provider import OpenAIProvider
    from pocket_agent.system.providers.openai_siwc_provider import OpenAISiwcProvider
    from pocket_agent.system.providers.openrouter import OpenRouterProvider

    mapping = {
        "providers.openrouter.base_url": "https://openrouter.ai/api/v1",
        "providers.openrouter.api_key": "or-key",
        "providers.ollama.base_url": "http://localhost:11434",
        "providers.ollama_cloud.base_url": "https://ollama.com/v1",
        "providers.ollama_cloud.api_key": "oc-key",
        "providers.azure.endpoint": "https://my-res.openai.azure.com",
        "providers.azure.api_key": "az-key",
        "providers.azure.api_version": "",
        "providers.openai_compatible.base_url": "http://127.0.0.1:1234/v1",
        "providers.openai_compatible.api_key": "",
    }
    clients = []
    with (
        patch("pocket_agent.system.config.config.get", side_effect=lambda k, d=None: mapping.get(k, d)),
        patch("pocket_agent.system.auth.get_access_token", return_value="codex-tok"),
        patch("pocket_agent.system.auth._extract_account_id", return_value="acc-1"),
        patch("pocket_agent.system.siwc.get_access_token", return_value="siwc-tok"),
        patch(
            "pocket_agent.system.providers.github_copilot_provider.get_copilot_api_credentials",
            return_value=("cp-tok", "https://api.githubcopilot.com"),
        ),
        patch("pocket_agent.system.providers.github_copilot_provider.fetch_copilot_model_catalog"),
    ):
        clients.extend(
            [
                OpenAIProvider().get_client(),
                OpenAISiwcProvider().get_client(),
                GitHubCopilotProvider().get_client(),
                OpenRouterProvider().get_client(),
                AzureOpenAIProvider().get_client(),
                OllamaLocalProvider().get_client(),
                OllamaCloudProvider().get_client(),
                OpenAICompatibleCustomProvider().get_client(),
            ]
        )
    try:
        expected_opt = (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for client in clients:
            assert client.max_retries == 0
            assert isinstance(client._client, httpx.AsyncClient)
            assert client._client._transport._pool._http2 is False
            assert expected_opt in (client._client._transport._pool._socket_options or ())
    finally:
        for client in clients:
            asyncio.run(client.close())
