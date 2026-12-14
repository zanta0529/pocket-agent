"""OpenAI 官方 Sign in with ChatGPT（動態註冊公開客戶端 + PKCE）。

與 auth.py 的 Codex OAuth 完全分離：憑證鍵名、client_id、端點與推論路徑皆不共用。
規格來源：https://developers.openai.com/siwc
"""

import base64
import json
import logging
import secrets
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from pocket_agent.system import auth
from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    PROVIDER_OPENAI_SIWC,
    SIWC_AUTH_URL,
    SIWC_CALLBACK_PATH,
    SIWC_DEFAULT_AGENT_NAME,
    SIWC_DISCOVERY_TIMEOUT_SEC,
    SIWC_DISCOVERY_URL,
    SIWC_DYNAMIC_CLIENT_ID,
    SIWC_HTTP_TIMEOUT_SEC,
    SIWC_ISSUER,
    SIWC_JWKS_URL,
    SIWC_LOGIN_TIMEOUT_SEC,
    SIWC_MODELS_TIMEOUT_SEC,
    SIWC_REQUIRED_SCOPES,
    SIWC_RESOURCE,
    SIWC_SCOPE,
    SIWC_TOKEN_URL,
)
from pocket_agent.system.i18n import t

log = logging.getLogger("pocket-agent")

# refresh token 會輪替，同一行程內必須序列化換發，避免重複使用舊 token。
_token_lock = threading.Lock()

_TERMINAL_REFRESH_ERRORS = frozenset(
    {
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    }
)
_SAFE_ID_TOKEN_REASONS = frozenset({"format", "alg", "kid", "iss", "aud", "exp", "nonce", "sub"})


class SiwcError(RuntimeError):
    """Sign in with ChatGPT 登入或換發失敗。"""


def _token_key() -> str:
    return f"{PROVIDER_OPENAI_SIWC}-token"


def _saved_client_id() -> str:
    return str(config.get("providers.openai_siwc.client_id", "") or "").strip()


def _host_id() -> str:
    """每台主機一組固定識別碼（非機密），首次使用時產生並保存。"""
    host_id = str(config.get("providers.openai_siwc.host_id", "") or "").strip()
    if not host_id:
        host_id = f"urn:uuid:{uuid.uuid4()}"
        config.set("providers.openai_siwc.host_id", host_id)
    return host_id


def build_authorize_url(*, redirect_uri: str, state: str, nonce: str, challenge: str, client_id: str) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id or SIWC_DYNAMIC_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": SIWC_SCOPE,
        "resource": SIWC_RESOURCE,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "ext_agent_host_id": _host_id(),
    }
    if not client_id:
        params["agent_name_hint"] = str(
            config.get("providers.openai_siwc.agent_name_hint", SIWC_DEFAULT_AGENT_NAME) or SIWC_DEFAULT_AGENT_NAME
        )
    return f"{SIWC_AUTH_URL}?{urlencode(params)}"


def resolve_issued_client_id(saved: str, returned: str) -> str:
    """決定本次換發要用的 client_id；絕不使用或保存 dynamic_agent_client。"""
    returned = (returned or "").strip()
    if returned == SIWC_DYNAMIC_CLIENT_ID:
        returned = ""
    if saved and returned and returned != saved:
        raise SiwcError(t("auth.siwc_client_mismatch"))
    issued = saved or returned
    if not issued:
        raise SiwcError(t("auth.siwc_missing_client_id"))
    return issued


def _b64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def validate_id_token(id_token: str, *, jwks: dict, client_id: str, nonce: str) -> dict:
    """驗證 ID token 的 RS256 簽章與 iss / aud / exp / nonce / sub。"""
    try:
        parts = id_token.split(".")
        if len(parts) != 3:
            raise ValueError("format")
        header_b64, payload_b64, signature_b64 = parts
        header = json.loads(_b64url(header_b64))
        claims = json.loads(_b64url(payload_b64))
        if header.get("alg") != "RS256":
            raise ValueError("alg")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise ValueError("kid")
        jwk = next(
            (
                k
                for k in jwks.get("keys", [])
                if k.get("kid") == kid and k.get("kty") == "RSA" and k.get("use", "sig") == "sig"
            ),
            None,
        )
        if jwk is None:
            raise ValueError("kid")
        public_key = rsa.RSAPublicNumbers(
            e=int.from_bytes(_b64url(jwk["e"]), "big"),
            n=int.from_bytes(_b64url(jwk["n"]), "big"),
        ).public_key()
        public_key.verify(
            _b64url(signature_b64),
            f"{header_b64}.{payload_b64}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        if claims.get("iss") != SIWC_ISSUER:
            raise ValueError("iss")
        if client_id not in audiences:
            raise ValueError("aud")
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool) or float(exp) <= time.time():
            raise ValueError("exp")
        if claims.get("nonce") != nonce:
            raise ValueError("nonce")
        if not claims.get("sub"):
            raise ValueError("sub")
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) in _SAFE_ID_TOKEN_REASONS else type(exc).__name__
        raise SiwcError(t("auth.siwc_invalid_id_token", reason=reason)) from exc
    return claims


def _accept_callback(query: dict, bucket: dict, state: str) -> bool:
    """state 相符才接受回呼內容；不相符時忽略，不中止進行中的登入。"""
    got_state = query.get("state", [""])[0]
    if not got_state or not secrets.compare_digest(got_state, state):
        return False
    if "error" in query:
        bucket["error"] = auth._sanitize_oauth_error_code(query["error"][0])
    elif "code" in query:
        bucket["code"] = query["code"][0]
        bucket["client_id"] = query.get("client_id", [""])[0]
    else:
        return False
    return True


def _wait_for_callback(server: HTTPServer, bucket: dict, state: str, opened: bool, cancel_event) -> None:
    deadline = time.monotonic() + SIWC_LOGIN_TIMEOUT_SEC
    server.timeout = 1.0
    if not opened and cancel_event is None and sys.stdin is not None:
        pasted = input(f"\n{t('auth.siwc_paste_redirect')}\n> ").strip()
        if pasted:
            parsed_q = parse_qs(urlparse(pasted).query)
            if not _accept_callback(parsed_q, bucket, state) and ("code" in parsed_q or "error" in parsed_q):
                raise SiwcError(t("auth.state_mismatch_error"))
    while not bucket:
        if cancel_event is not None and cancel_event.is_set():
            raise SiwcError(t("auth.siwc_cancelled"))
        if time.monotonic() > deadline:
            raise SiwcError(t("auth.siwc_timeout"))
        server.handle_request()


def _login(on_auth_url=None, cancel_event=None) -> dict:
    verifier, challenge = auth._pkce_pair()
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    saved_client_id = _saved_client_id()
    bucket: dict = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != SIWC_CALLBACK_PATH:
                self.send_error(404)
                return
            if not _accept_callback(parse_qs(parsed.query), bucket, state):
                page = auth.render_oauth_callback_page(
                    "#c0392b",
                    t("auth.callback_state_mismatch_title"),
                    t("auth.callback_state_mismatch_detail"),
                )
            elif "error" in bucket:
                page = auth.render_oauth_callback_page(
                    "#c0392b",
                    t("auth.callback_error_title"),
                    t("auth.callback_error_detail"),
                )
            else:
                page = auth.render_oauth_callback_page("#10a37f", t("auth.callback_success"))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page.body)))
            self.end_headers()
            self.wfile.write(page.body)

        def log_message(self, *args):  # 避免授權碼寫入主控台
            pass

    # 埠號 0：由作業系統配發；官方僅允許 redirect_uri 的埠號變動。
    with HTTPServer(("127.0.0.1", 0), CallbackHandler) as server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}{SIWC_CALLBACK_PATH}"
        auth_url = build_authorize_url(
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce,
            challenge=challenge,
            client_id=saved_client_id,
        )
        try:
            opened = webbrowser.open(auth_url)
        except Exception:
            opened = False
        if on_auth_url is not None:
            on_auth_url(auth_url, opened)
        print(f"\n{t('auth.siwc_open_url')}\n\n  {auth_url}\n")
        _wait_for_callback(server, bucket, state, opened, cancel_event)

    if "error" in bucket:
        raise SiwcError(t("auth.siwc_denied", code=bucket["error"]))
    if "code" not in bucket:
        raise SiwcError(t("auth.callback_missing_code"))

    client_id = resolve_issued_client_id(saved_client_id, bucket.get("client_id", ""))
    resp = httpx.post(
        SIWC_TOKEN_URL,
        headers={"Accept": "application/json"},
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": bucket["code"],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "resource": SIWC_RESOURCE,
        },
        timeout=SIWC_HTTP_TIMEOUT_SEC,
        verify=auth._SSL_VERIFY,
    )
    if resp.status_code != 200:
        err_msg = _format_siwc_token_error(resp)
        log.warning("SIWC token exchange failed: %s", err_msg)
        raise SiwcError(err_msg)
    token = resp.json()

    jwks_resp = httpx.get(SIWC_JWKS_URL, timeout=SIWC_MODELS_TIMEOUT_SEC, verify=auth._SSL_VERIFY)
    jwks_resp.raise_for_status()
    claims = validate_id_token(token.get("id_token", ""), jwks=jwks_resp.json(), client_id=client_id, nonce=nonce)

    # RFC 6749 §5.1：回應未附 scope 代表與請求相同。
    granted = str(token.get("scope") or SIWC_SCOPE)
    if not SIWC_REQUIRED_SCOPES.issubset(granted.split()):
        raise SiwcError(t("auth.siwc_missing_plan_scope"))

    config.set("providers.openai_siwc.client_id", client_id)
    token.update(scope=granted, client_id=client_id, sub=claims["sub"])
    token.pop("id_token", None)  # 驗證完即丟棄，不落地保存
    return token


def _format_siwc_token_error(resp: httpx.Response) -> str:
    """在既有 OAuth 錯誤摘要上補充去敏且截斷的 error_description，便於診斷拒絕原因。"""
    base = auth._format_oauth_token_error(resp)
    raw_desc: object = None
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            raw_desc = payload.get("error_description")
            if not raw_desc and isinstance(payload.get("error"), dict):
                err_obj = payload["error"]
                raw_desc = err_obj.get("message") or err_obj.get("code")
    except Exception:
        return base

    if not isinstance(raw_desc, str):
        return base
    cleaned = "".join(ch if ch.isprintable() else " " for ch in raw_desc)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return base
    if len(cleaned) > 200:
        cleaned = f"{cleaned[:200]}..."
    return f"{base} — {cleaned}"


def _error_code(resp: httpx.Response) -> str:
    try:
        error = resp.json().get("error")
    except Exception:
        return ""
    if isinstance(error, dict):
        error = error.get("code")
    return str(error or "")


def _refresh(token: dict) -> dict | None:
    """換發 token。回傳 None 代表 refresh token 已失效、需重新授權；暫時性錯誤則拋出例外。"""
    resp = httpx.post(
        SIWC_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "client_id": token["client_id"],
            "refresh_token": token["refresh_token"],
            "resource": SIWC_RESOURCE,
        },
        timeout=SIWC_HTTP_TIMEOUT_SEC,
        verify=auth._SSL_VERIFY,
    )
    if resp.status_code != 200:
        if _error_code(resp) in _TERMINAL_REFRESH_ERRORS:
            auth._token_store.delete_keys([_token_key()])
            return None
        raise SiwcError(t("auth.siwc_refresh_failed", status=resp.status_code))

    renewed = {**token, **resp.json()}
    renewed.pop("id_token", None)
    renewed.pop("expires_at", None)  # 交由 _save_token 依新的 expires_in 重算
    auth._save_token(PROVIDER_OPENAI_SIWC, renewed)
    return renewed


def get_access_token(*, interactive: bool = True, on_auth_url=None, cancel_event=None) -> str:
    with _token_lock:
        token = auth._load_token(PROVIDER_OPENAI_SIWC)
        if token and not auth._is_expired(token):
            return token["access_token"]
        if cancel_event is not None and cancel_event.is_set():
            raise SiwcError(t("auth.siwc_cancelled"))
        if token and token.get("refresh_token") and token.get("client_id"):
            renewed = _refresh(token)
            if renewed:
                return renewed["access_token"]
        if not interactive:
            raise SiwcError(t("auth.siwc_login_required"))
        if cancel_event is not None and cancel_event.is_set():
            raise SiwcError(t("auth.siwc_cancelled"))
        token = _login(on_auth_url, cancel_event)
        auth._save_token(PROVIDER_OPENAI_SIWC, token)
        return token["access_token"]


def revoke() -> None:
    """登出前盡力撤銷 refresh token；失敗不阻擋本機清除。"""
    try:
        token = auth._load_token(PROVIDER_OPENAI_SIWC)
        if not token or not token.get("refresh_token"):
            return
        discovery = httpx.get(SIWC_DISCOVERY_URL, timeout=SIWC_DISCOVERY_TIMEOUT_SEC, verify=auth._SSL_VERIFY).json()
        revocation_url = str(discovery.get("revocation_endpoint") or "").strip()
        parsed = urlparse(revocation_url)
        issuer_host = urlparse(SIWC_ISSUER).hostname
        if parsed.scheme != "https" or parsed.hostname != issuer_host:
            log.warning("SIWC revocation_endpoint origin mismatch; skipped")
            return
        httpx.post(
            revocation_url,
            data={
                "token": token["refresh_token"],
                "token_type_hint": "refresh_token",
                "client_id": token.get("client_id", ""),
            },
            timeout=SIWC_DISCOVERY_TIMEOUT_SEC,
            verify=auth._SSL_VERIFY,
        ).raise_for_status()
    except Exception as exc:
        log.warning("SIWC token revocation failed: %s", type(exc).__name__)
