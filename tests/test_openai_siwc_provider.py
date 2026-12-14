"""Sign in with ChatGPT provider 離線測試（不連網、不讀寫真實憑證）。"""

import asyncio
import base64
import json
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from openai import AsyncOpenAI
from openai import Timeout as OpenAITimeout

from pocket_agent.engines.base import BaseEngine
from pocket_agent.engines.factory import ENGINE_MAP
from pocket_agent.engines.openai_siwc_engine import OpenAISiwcEngine
from pocket_agent.system import auth, siwc
from pocket_agent.system.config import DEFAULT_CONFIG
from pocket_agent.system.constants import (
    DEFAULT_STREAM_READ_TIMEOUT_SEC,
    PROVIDER_OPENAI_SIWC,
    SIWC_DEFAULT_AGENT_NAME,
    SIWC_ISSUER,
    SIWC_RESOURCE,
)
from pocket_agent.system.providers import PROVIDER_STRATEGIES, SUPPORTED_PROVIDERS
from pocket_agent.system.providers.openai_siwc_provider import (
    OpenAISiwcProvider,
    _attach_fresh_token,
    parse_siwc_models,
)


@pytest.fixture(autouse=True)
def _clear_siwc_engine_caches():
    BaseEngine._context_window_cache.clear()
    yield
    BaseEngine._context_window_cache.clear()


def _engine(client: object | None = None) -> OpenAISiwcEngine:
    return OpenAISiwcEngine(client=client or object(), model="test-model", provider=PROVIDER_OPENAI_SIWC)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _make_rsa_jwks_and_token(
    *,
    kid: str = "k1",
    alg: str = "RS256",
    iss: str = SIWC_ISSUER,
    aud: str = "oaiapp_a",
    exp_offset: float = 60.0,
    nonce: str = "n",
    sub: str = "s",
) -> tuple[dict, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    jwks = {
        "keys": [
            {
                "kid": kid,
                "kty": "RSA",
                "use": "sig",
                "n": _b64(numbers.n.to_bytes(256, "big")),
                "e": _b64(numbers.e.to_bytes(3, "big")),
            }
        ]
    }
    claims = {"iss": iss, "aud": aud, "exp": time.time() + exp_offset, "nonce": nonce, "sub": sub}
    head = _b64(json.dumps({"alg": alg, "kid": kid}).encode())
    body = _b64(json.dumps(claims).encode())
    signature = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return jwks, f"{head}.{body}.{_b64(signature)}"


def test_registered_and_default_config():
    assert ENGINE_MAP[PROVIDER_OPENAI_SIWC] is OpenAISiwcEngine
    assert PROVIDER_STRATEGIES[PROVIDER_OPENAI_SIWC] is OpenAISiwcProvider
    assert PROVIDER_OPENAI_SIWC in SUPPORTED_PROVIDERS
    assert DEFAULT_CONFIG["providers"]["openai_siwc"] == {
        "agent_name_hint": SIWC_DEFAULT_AGENT_NAME,
        "client_id": "",
        "host_id": "",
    }


def test_engine_capabilities_and_request_kwargs():
    engine = _engine()
    assert engine.supports_image_generation is False
    assert engine.supports_reasoning_effort is True

    history = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function", "name": "f"}, {"type": "image_generation"}]

    kwargs = engine._build_request_kwargs(history, "sys", tools, None)

    assert "tools" not in kwargs
    assert kwargs["store"] is False and kwargs["stream"] is True
    assert kwargs["input"][0] == {"type": "additional_tools", "role": "developer", "tools": [tools[0]]}
    assert history == [{"role": "user", "content": "hi"}]


def test_system_role_becomes_developer():
    items = _engine().sanitize_input_items([{"role": "system", "content": "x"}])
    assert items == [{"role": "developer", "content": "x"}]


@pytest.mark.parametrize(
    ("code", "expected_snippet"),
    [
        ("subscription_sharing_usage_limit_exceeded", "https://chatgpt.com/settings/usage"),
        ("subscription_sharing_user_not_eligible", "不符合使用資格"),
        ("subscription_sharing_unsupported_capability", "尚未支援"),
        ("subscription_sharing_invalid_user", "ChatGPT 帳號"),
        ("subscription_sharing_route_not_supported", "ChatGPT 帳號"),
        ("chatpass_v2_scope_not_authorized", "ChatGPT 帳號"),
    ],
)
def test_siwc_errors_are_non_retryable_and_localized(code: str, expected_snippet: str):
    exc = RuntimeError(code)
    engine = _engine()
    assert engine.is_non_retryable_error(exc) is True
    hint = engine.parse_api_error(exc)
    assert hint is not None and expected_snippet in hint


def test_siwc_error_and_transient_error_retry_policy():
    engine = _engine()
    assert engine.is_non_retryable_error(siwc.SiwcError("auth failed")) is True

    transient = Exception("subscription_sharing_usage_unavailable")
    transient.status_code = 503
    assert engine.is_non_retryable_error(transient) is False


def test_format_api_error_async_and_get_quota_do_not_call_codex():
    engine = _engine()
    exc = Exception("subscription_sharing_usage_limit_exceeded")
    exc.status_code = 429
    formatted = asyncio.run(engine.format_api_error_async(exc))
    assert "https://chatgpt.com/settings/usage" in formatted

    quota = asyncio.run(engine.get_quota())
    assert quota.is_supported is False
    assert "https://chatgpt.com/settings/usage" in (quota.message or "")


def test_fetch_context_window_parses_models_or_returns_none():
    fake_resp = SimpleNamespace(
        status_code=200,
        json=lambda: {"models": [{"slug": "test-model", "context_window": 200000}]},
    )

    async def _fake_get(*_args, **_kwargs):
        return fake_resp

    engine = _engine(client=SimpleNamespace(api_key="tok", base_url=SIWC_RESOURCE))
    engine._http_get = _fake_get  # type: ignore[method-assign]
    assert asyncio.run(engine.fetch_context_window()) == 200000
    assert engine.context_window() == 200000

    empty_resp = SimpleNamespace(status_code=200, json=lambda: {"models": [{"slug": "other", "context_window": 1000}]})

    async def _fake_empty(*_args, **_kwargs):
        return empty_resp

    BaseEngine._context_window_cache.clear()
    engine._http_get = _fake_empty  # type: ignore[method-assign]
    assert asyncio.run(engine.fetch_context_window()) is None


def test_parse_models_keeps_listed_in_order():
    payload = {
        "models": [
            {"slug": "b", "visibility": "list"},
            {"slug": "x", "visibility": "hide"},
            {"slug": "a", "visibility": "list"},
        ]
    }
    assert parse_siwc_models(payload) == ["b", "a"]


def test_provider_get_client_and_attach_fresh_token_hook(monkeypatch):
    monkeypatch.setattr(siwc, "get_access_token", lambda **_kwargs: "fresh-siwc-tok")
    client = OpenAISiwcProvider().get_client()
    try:
        assert isinstance(client, AsyncOpenAI)
        assert isinstance(client.timeout, OpenAITimeout)
        assert client.timeout.read == DEFAULT_STREAM_READ_TIMEOUT_SEC
        assert str(client.base_url).rstrip("/") == SIWC_RESOURCE

        req = httpx.Request("POST", f"{SIWC_RESOURCE}/responses")
        asyncio.run(_attach_fresh_token(req))
        assert req.headers["Authorization"] == "Bearer fresh-siwc-tok"
    finally:
        asyncio.run(client.close())


def test_build_authorize_url_first_time_vs_returning(monkeypatch):
    stored: dict[str, str] = {}

    def fake_get(key: str, default=None):
        return stored.get(key, default)

    def fake_set(key: str, val: str):
        stored[key] = val

    monkeypatch.setattr(siwc.config, "get", fake_get)
    monkeypatch.setattr(siwc.config, "set", fake_set)

    first_url = siwc.build_authorize_url(
        redirect_uri="http://127.0.0.1:9999/auth/callback",
        state="st",
        nonce="nn",
        challenge="ch",
        client_id="",
    )
    q1 = parse_qs(urlparse(first_url).query)
    assert q1["client_id"] == ["dynamic_agent_client"]
    assert q1["agent_name_hint"] == [SIWC_DEFAULT_AGENT_NAME]
    assert q1["ext_agent_host_id"][0].startswith("urn:uuid:")

    returning_url = siwc.build_authorize_url(
        redirect_uri="http://127.0.0.1:9999/auth/callback",
        state="st",
        nonce="nn",
        challenge="ch",
        client_id="oaiapp_123",
    )
    q2 = parse_qs(urlparse(returning_url).query)
    assert q2["client_id"] == ["oaiapp_123"]
    assert "agent_name_hint" not in q2
    assert q2["ext_agent_host_id"] == q1["ext_agent_host_id"]


def test_dynamic_client_id_is_never_saved():
    with pytest.raises(siwc.SiwcError):
        siwc.resolve_issued_client_id("", "dynamic_agent_client")
    with pytest.raises(siwc.SiwcError):
        siwc.resolve_issued_client_id("oaiapp_a", "oaiapp_b")
    assert siwc.resolve_issued_client_id("oaiapp_a", "") == "oaiapp_a"


def test_validate_id_token_variants():
    jwks, token = _make_rsa_jwks_and_token()
    assert siwc.validate_id_token(token, jwks=jwks, client_id="oaiapp_a", nonce="n")["sub"] == "s"

    with pytest.raises(siwc.SiwcError):
        siwc.validate_id_token(token, jwks=jwks, client_id="oaiapp_a", nonce="other")
    with pytest.raises(siwc.SiwcError):
        siwc.validate_id_token("not-a-jwt", jwks=jwks, client_id="oaiapp_a", nonce="n")

    _, expired_token = _make_rsa_jwks_and_token(exp_offset=-60.0)
    with pytest.raises(siwc.SiwcError):
        siwc.validate_id_token(expired_token, jwks=jwks, client_id="oaiapp_a", nonce="n")


def test_get_access_token_respects_cancel_before_login(monkeypatch):
    monkeypatch.setattr(auth, "_load_token", lambda _p: None)
    called = False

    def fail_login(*_args, **_kwargs):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(siwc, "_login", fail_login)
    ev = threading.Event()
    ev.set()
    with pytest.raises(siwc.SiwcError):
        siwc.get_access_token(cancel_event=ev)
    assert called is False


def test_refresh_rotation_and_terminal_cleanup(monkeypatch):
    saved: list[tuple[str, dict]] = []
    deleted: list[list[str]] = []

    monkeypatch.setattr(auth, "_save_token", lambda p, tok: saved.append((p, tok)))
    monkeypatch.setattr(auth._token_store, "delete_keys", lambda keys: deleted.append(keys) or (True, []))

    ok_resp = httpx.Response(
        200,
        json={"access_token": "acc2", "refresh_token": "ref2", "expires_in": 3600, "id_token": "dropme"},
        request=httpx.Request("POST", "https://auth.openai.com/api/accounts/oauth/token"),
    )
    monkeypatch.setattr(siwc.httpx, "post", lambda *_a, **_k: ok_resp)
    renewed = siwc._refresh({"client_id": "oaiapp_1", "refresh_token": "ref1", "expires_at": 10})
    assert renewed is not None
    assert renewed["access_token"] == "acc2"
    assert "id_token" not in renewed
    assert saved and saved[0][0] == PROVIDER_OPENAI_SIWC

    term_resp = httpx.Response(
        400,
        json={"error": "invalid_grant"},
        request=httpx.Request("POST", "https://auth.openai.com/api/accounts/oauth/token"),
    )
    monkeypatch.setattr(siwc.httpx, "post", lambda *_a, **_k: term_resp)
    assert siwc._refresh({"client_id": "oaiapp_1", "refresh_token": "ref1"}) is None
    assert deleted == [[f"{PROVIDER_OPENAI_SIWC}-token"]]


def test_revoke_blocks_untrusted_origin_and_posts_valid_origin(monkeypatch):
    monkeypatch.setattr(auth, "_load_token", lambda _p: {"refresh_token": "rt", "client_id": "oaiapp_1"})
    posted: list[str] = []

    monkeypatch.setattr(
        siwc.httpx,
        "get",
        lambda *_a, **_k: httpx.Response(
            200,
            json={"revocation_endpoint": "https://evil.example/revoke"},
            request=httpx.Request("GET", "https://auth.openai.com/.well-known/openid-configuration"),
        ),
    )
    monkeypatch.setattr(siwc.httpx, "post", lambda url, **_k: posted.append(url))
    siwc.revoke()
    assert posted == []

    monkeypatch.setattr(
        siwc.httpx,
        "get",
        lambda *_a, **_k: httpx.Response(
            200,
            json={"revocation_endpoint": "https://auth.openai.com/api/accounts/oauth/revoke"},
            request=httpx.Request("GET", "https://auth.openai.com/.well-known/openid-configuration"),
        ),
    )
    monkeypatch.setattr(
        siwc.httpx,
        "post",
        lambda url, **_k: posted.append(url) or httpx.Response(200, request=httpx.Request("POST", url)),
    )
    siwc.revoke()
    assert posted == ["https://auth.openai.com/api/accounts/oauth/revoke"]


def test_logout_scopes_siwc_and_codex_independently(monkeypatch):
    revoked: list[bool] = []
    deleted_batches: list[list[str]] = []

    monkeypatch.setattr(siwc, "revoke", lambda: revoked.append(True))
    monkeypatch.setattr(auth._token_store, "delete_keys", lambda keys: deleted_batches.append(keys) or (False, []))
    monkeypatch.setattr(auth, "_cleanup_legacy_token_entries", lambda _k: (False, ""))
    monkeypatch.setattr(
        auth.config,
        "get",
        lambda key, default=None: PROVIDER_OPENAI_SIWC if key == "active_provider" else default,
    )

    auth.logout("openai")
    assert revoked == []
    assert deleted_batches[-1] == ["openai-token"]

    auth.logout()
    assert revoked == [True]
    assert deleted_batches[-1] == [f"{PROVIDER_OPENAI_SIWC}-token"]


def test_format_siwc_token_error_includes_sanitized_description():
    req = httpx.Request("POST", "https://auth.openai.com/api/accounts/oauth/token")
    long_desc = "Invalid\nredirect_uri\tparameter: " + ("x" * 220)
    resp = httpx.Response(
        400,
        json={"error": "invalid_grant", "error_description": long_desc},
        headers={"x-request-id": "req-siwc-1"},
        request=req,
    )
    msg = siwc._format_siwc_token_error(resp)
    assert "400" in msg
    assert "invalid_grant" in msg
    assert "req-siwc-1" in msg
    assert "\n" not in msg
    assert msg.endswith("...")

    non_json = httpx.Response(400, text="bad gateway", request=req)
    assert siwc._format_siwc_token_error(non_json) == auth._format_oauth_token_error(non_json)
