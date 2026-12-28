import functools
import importlib.util
import logging
import socket
from abc import ABC, abstractmethod
from typing import Any, List
from urllib.parse import urlparse

import httpx

from pocket_agent.system.config import is_http2_enabled, resolve_stream_timeout_sec
from pocket_agent.system.constants import (
    DEFAULT_SDK_MAX_RETRIES,
    DEFAULT_STREAM_READ_TIMEOUT_SEC,
    TCP_KEEPALIVE_COUNT,
    TCP_KEEPALIVE_IDLE_SEC,
    TCP_KEEPALIVE_INTERVAL_SEC,
)

log = logging.getLogger("pocket-agent")


@functools.lru_cache(maxsize=1)
def _tcp_keepalive_socket_options() -> tuple[tuple[int, int, int], ...]:
    """探測並回傳目前作業系統支援的 TCP Keep-Alive socket 選項。"""
    candidates: list[tuple[int, int, int]] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    if hasattr(socket, "TCP_KEEPIDLE"):
        candidates.append((socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, TCP_KEEPALIVE_IDLE_SEC))
    elif hasattr(socket, "TCP_KEEPALIVE"):
        candidates.append((socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, TCP_KEEPALIVE_IDLE_SEC))
    if hasattr(socket, "TCP_KEEPINTVL"):
        candidates.append((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, TCP_KEEPALIVE_INTERVAL_SEC))
    if hasattr(socket, "TCP_KEEPCNT"):
        candidates.append((socket.IPPROTO_TCP, socket.TCP_KEEPCNT, TCP_KEEPALIVE_COUNT))

    supported: list[tuple[int, int, int]] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            for level, optname, value in candidates:
                try:
                    probe.setsockopt(level, optname, value)
                    supported.append((level, optname, value))
                except OSError:
                    continue
    except OSError:
        return ()
    return tuple(supported)


class _KeepAliveAsyncClient(httpx.AsyncClient):
    """為直連與 Proxy Transport 同步注入 TCP Keep-Alive，保留 trust_env 代理設定。"""

    def __init__(self, *args: Any, socket_options: Any = None, **kwargs: Any) -> None:
        self._socket_options = tuple(socket_options) if socket_options else None
        super().__init__(*args, **kwargs)

    def _init_transport(
        self,
        verify: Any = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits = httpx.Limits(),
        transport: Any = None,
    ) -> Any:
        if transport is not None:
            return transport
        return httpx.AsyncHTTPTransport(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
            socket_options=self._socket_options,
        )

    def _init_proxy_transport(
        self,
        proxy: httpx.Proxy,
        verify: Any = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits = httpx.Limits(),
    ) -> Any:
        return httpx.AsyncHTTPTransport(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
            proxy=proxy,
            socket_options=self._socket_options,
        )


class BaseProvider(ABC):
    """
    Provider 策略基礎類別。
    負責封裝特定模型供應商 (如 OpenAI, Ollama 等) 的 Client 初始化與模型清單獲取邏輯。
    """

    display_name: str = "Unknown Provider"

    @classmethod
    def setup_wizard(cls, config) -> None:
        """
        執行該供應商專屬的互動式 CLI 設定流程。
        各子類別實作自己的 API Key 提示或 OAuth 瀏覽器登入。
        """
        pass

    @staticmethod
    def unlock_vault_interactive(config, console: Any = None) -> bool:
        """提示使用者輸入主密碼以解鎖加密庫。"""
        from rich.console import Console
        from rich.prompt import Prompt

        from pocket_agent.system.i18n import t

        con = console or Console()
        con.print(f"\n[yellow]{t('provider_setup.vault_locked')}[/yellow]")
        pwd = Prompt.ask(t("provider_setup.master_password_prompt"), password=True)
        if config.unlock(pwd):
            con.print(f"[green]{t('provider_setup.unlock_success')}[/green]\n")
            return True
        con.print(f"[red]{t('provider_setup.unlock_failed')}[/red]")
        return False

    @staticmethod
    def create_vault_interactive(config, console: Any = None) -> None:
        """引導使用者建立主密碼並寫入 JWE 加密庫。"""
        from rich.console import Console
        from rich.prompt import Prompt

        from pocket_agent.system.i18n import t

        con = console or Console()
        con.print(f"\n[yellow]{t('provider_setup.vault_creating')}[/yellow]")
        while True:
            pwd1 = Prompt.ask(t("provider_setup.set_master_password"), password=True)
            pwd2 = Prompt.ask(t("provider_setup.confirm_master_password"), password=True)
            if pwd1 == pwd2 and pwd1:
                config.encrypted_provider.save_vault(pwd1)
                con.print(f"[green]{t('provider_setup.vault_created')}[/green]")
                return
            con.print(f"[red]{t('provider_setup.password_mismatch')}[/red]")

    @classmethod
    def prompt_secret(
        cls,
        config_key: str,
        display_name: str,
        config,
        *,
        current_prompt_key: str = "provider_setup.current_api_key",
        enter_prompt_key: str = "provider_setup.enter_api_key",
        updated_prompt_key: str | None = "provider_setup.api_key_updated",
        mask_input: bool = False,
        password_hint_mask: bool = False,
    ) -> None:
        """共用安全輸入樣板（Template Method）：處理加密庫解鎖、遮罩提示、隱藏輸入與建庫儲存。"""
        from rich.console import Console
        from rich.prompt import Prompt

        from pocket_agent.system.config import AuthException, MissingKeyException, RequireMasterPasswordException
        from pocket_agent.system.i18n import t

        console = Console()
        current_key = ""
        while True:
            try:
                current_key = config.get(config_key, "")
                break
            except MissingKeyException:
                current_key = ""
                break
            except AuthException:
                cls.unlock_vault_interactive(config, console)

        unset_label = t("provider_setup.unset")
        if password_hint_mask:
            hint = "***" if current_key else unset_label
            console.print(f"[dim]{t(current_prompt_key, val=hint)}[/dim]")
        else:
            hint = "*" * 10 + current_key[-4:] if current_key and len(current_key) > 4 else unset_label
            console.print(f"[dim]{t(current_prompt_key, hint=hint)}[/dim]")

        prompt_kwargs: dict[str, Any] = {"default": ""}
        if mask_input:
            prompt_kwargs["password"] = True
        enter_msg = (
            t(enter_prompt_key)
            if enter_prompt_key == "provider_setup.enter_client_secret"
            else t(enter_prompt_key, name=display_name)
        )
        new_key = Prompt.ask(enter_msg, **prompt_kwargs)

        if new_key.strip():
            while True:
                try:
                    config.set(config_key, new_key.strip())
                    break
                except AuthException:
                    cls.unlock_vault_interactive(config, console)
                except RequireMasterPasswordException:
                    cls.create_vault_interactive(config, console)
                    break

        if updated_prompt_key:
            console.print(f"[green]{t(updated_prompt_key, name=display_name)}[/green]\n")

    @classmethod
    def setup_oauth_flow(
        cls,
        provider_id: str,
        config,
        *,
        account_label: str,
        display_label: str,
        console: Any = None,
    ) -> None:
        """共用 OAuth 設定精靈流程（Template Method），支援 JWE 加密庫解鎖與建立。"""
        from rich.console import Console
        from rich.prompt import Confirm

        from pocket_agent.system import auth as auth_mod
        from pocket_agent.system.auth import _is_expired, _load_token, get_access_token, logout
        from pocket_agent.system.config import AuthException, RequireMasterPasswordException
        from pocket_agent.system.constants import SECRET_PLACEHOLDER_ENCRYPTED
        from pocket_agent.system.i18n import t

        con = console or Console()
        token = None
        while True:
            try:
                token = _load_token(provider_id)
                break
            except AuthException:
                cls.unlock_vault_interactive(config, con)

        if token and not _is_expired(token):
            con.print(f"[green]{t('provider_setup.oauth_logged_in', provider=display_label)}[/green]")
            if not Confirm.ask(t("provider_setup.oauth_relogin"), default=False):
                con.print()
                return
            logout(provider_id)

        con.print(f"{t('provider_setup.oauth_opening_browser', account=account_label)}\n")
        input(t("provider_setup.press_enter"))
        while True:
            try:
                get_access_token(provider=provider_id)
                break
            except AuthException:
                cls.unlock_vault_interactive(config, con)
            except RequireMasterPasswordException:
                cls.create_vault_interactive(config, con)
                norm = auth_mod._normalize_oauth_provider(provider_id)
                auth_mod._token_store._set_storage_marker(f"{norm}-token", SECRET_PLACEHOLDER_ENCRYPTED)
                break
        con.print()

    @classmethod
    def prompt_api_key(cls, config_key: str, display_name: str, config) -> None:
        """共用輔助函式：提示並更新 API Key"""
        cls.prompt_secret(config_key, display_name, config)

    @staticmethod
    def is_valid_http_url(url: str) -> bool:
        """檢查 URL 是否為合法的 http:// 或 https:// 端點位址。"""
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)

    @classmethod
    def prompt_base_url(
        cls,
        config_key: str,
        default_url: str,
        config,
        prompt_key: str = "provider_setup.enter_base_url",
    ) -> str:
        """共用輔助函式：提示並驗證更新 Base URL。"""
        from rich.console import Console
        from rich.prompt import Prompt

        from pocket_agent.system.i18n import t

        console = Console()
        current_url = (config.get(config_key) or default_url or "").strip().rstrip("/")
        display_url = current_url or t("provider_setup.unset")
        console.print(f"[dim]{t('provider_setup.current_base_url', url=display_url)}[/dim]")

        while True:
            raw_url = Prompt.ask(t(prompt_key), default=current_url).strip()
            cleaned_url = raw_url.rstrip("/")
            if cls.is_valid_http_url(cleaned_url):
                config.set(config_key, cleaned_url)
                return cleaned_url
            console.print(f"[red]{t('provider_setup.invalid_base_url')}[/red]")

    @staticmethod
    def build_async_http_client(
        timeout: httpx.Timeout,
        *,
        trust_env: bool = True,
        http2: bool | None = None,
    ) -> httpx.AsyncClient:
        """建立具備連線池、TCP Keep-Alive 與可選 HTTP/2 支援的共用非同步 HTTP Client。"""
        want_h2 = is_http2_enabled() if http2 is None else bool(http2)
        use_h2 = want_h2
        if want_h2 and importlib.util.find_spec("h2") is None:
            log.warning("已啟用 system.http2，但環境未安裝 h2 套件，自動回退 HTTP/1.1。")
            use_h2 = False
        limits = httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=60.0)
        return _KeepAliveAsyncClient(
            timeout=timeout,
            limits=limits,
            http2=use_h2,
            trust_env=trust_env,
            socket_options=_tcp_keepalive_socket_options(),
        )

    @staticmethod
    def build_sdk_timeout(
        *,
        timeout: float,
        connect: float,
        read: float | None = None,
    ) -> Any:
        """建立與目前 openai SDK 相容的 Timeout 物件（v3+ 為 httpx2.Timeout）。"""
        from openai import Timeout as OpenAITimeout

        if read is not None:
            return OpenAITimeout(timeout=timeout, connect=connect, read=read)
        return OpenAITimeout(timeout=timeout, connect=connect)

    @abstractmethod
    def get_client(self) -> Any:
        """回傳可用於該 Provider 的 Client (例如 AsyncOpenAI 的實例)"""
        pass

    @abstractmethod
    def fetch_models(self) -> List[str]:
        """回傳該 Provider 支援的模型清單"""
        pass


class OpenAICompatibleProvider(BaseProvider):
    """OpenAI 相容 API 供應商之共用樣板基底（Template Method）。"""

    config_key: str = ""
    base_url_config_key: str = ""
    base_url_prompt_i18n_key: str = ""
    api_key_label: str = ""
    base_url: str = ""
    fallback_models: tuple[str, ...] = ()
    missing_key_message: str = ""
    missing_key_i18n_key: str = ""
    timeout_seconds: float = 180.0
    connect_timeout_seconds: float = 10.0
    read_timeout_seconds: float | None = DEFAULT_STREAM_READ_TIMEOUT_SEC
    use_shared_http_client: bool = False
    fail_on_auth_error: bool = False

    @classmethod
    def setup_wizard(cls, config) -> None:
        if cls.base_url_config_key and cls.base_url_prompt_i18n_key:
            cls.prompt_base_url(
                cls.base_url_config_key,
                cls.base_url,
                config,
                prompt_key=cls.base_url_prompt_i18n_key,
            )
        if cls.config_key:
            cls.prompt_api_key(cls.config_key, cls.api_key_label or cls.display_name, config)

    def _resolve_api_key(self) -> str | None:
        from pocket_agent.system.config import config

        return config.get(self.config_key) if self.config_key else None

    def _resolve_base_url(self) -> str:
        from pocket_agent.system.config import config
        from pocket_agent.system.i18n import t

        if self.base_url_config_key:
            raw_url = (config.get(self.base_url_config_key) or "").strip().rstrip("/")
            if raw_url:
                if not self.is_valid_http_url(raw_url):
                    raise ValueError(t("provider_setup.invalid_base_url"))
                return raw_url
        return (self.base_url or "").strip().rstrip("/")

    def _resolve_missing_key_message(self) -> str:
        from pocket_agent.system.i18n import t

        if self.missing_key_i18n_key:
            return t(self.missing_key_i18n_key)
        if self.missing_key_message:
            return self.missing_key_message
        label = self.api_key_label or self.display_name
        return t("provider_setup.missing_api_key", name=label, config_key=self.config_key)

    def _resolve_fetch_token(self) -> str | None:
        return self._resolve_api_key()

    def _build_extra_headers(self) -> dict[str, str] | None:
        return None

    def _models_url(self) -> str:
        return f"{self._resolve_base_url().rstrip('/')}/models"

    def _parse_models_payload(self, data: dict[str, Any]) -> List[str]:
        items = data.get("models", data.get("data", []))
        return [m["id"] for m in items if "id" in m]

    def get_client(self) -> Any:
        import sys

        from openai import AsyncOpenAI as _DefaultAsyncOpenAI

        api_key = self._resolve_api_key()
        if not api_key or not str(api_key).strip():
            raise ValueError(self._resolve_missing_key_message())
        api_key = str(api_key).strip()

        read_timeout = (
            resolve_stream_timeout_sec(self.read_timeout_seconds) if self.read_timeout_seconds is not None else None
        )
        effective_timeout = (
            max(self.timeout_seconds, read_timeout) if read_timeout is not None else self.timeout_seconds
        )
        sdk_timeout = self.build_sdk_timeout(
            timeout=effective_timeout,
            connect=self.connect_timeout_seconds,
            read=read_timeout,
        )
        http_client: httpx.AsyncClient | None = None
        if self.use_shared_http_client:
            if read_timeout is not None:
                http_timeout = httpx.Timeout(
                    timeout=effective_timeout,
                    connect=self.connect_timeout_seconds,
                    read=read_timeout,
                )
            else:
                http_timeout = httpx.Timeout(timeout=effective_timeout, connect=self.connect_timeout_seconds)
            http_client = self.build_async_http_client(http_timeout)

        kwargs: dict[str, Any] = {
            "api_key": api_key,
            "http_client": http_client,
            "timeout": sdk_timeout,
            "max_retries": DEFAULT_SDK_MAX_RETRIES,
        }
        resolved_base_url = self._resolve_base_url()
        if resolved_base_url:
            kwargs["base_url"] = resolved_base_url
        extra_headers = self._build_extra_headers()
        if extra_headers:
            kwargs["default_headers"] = extra_headers
        mod = sys.modules.get(self.__class__.__module__)
        client_cls = getattr(mod, "AsyncOpenAI", _DefaultAsyncOpenAI)
        return client_cls(**kwargs)

    def fetch_models(self) -> List[str]:
        from pocket_agent.system.config import MissingKeyException

        try:
            token = self._resolve_fetch_token()
        except MissingKeyException:
            return []
        if not token or not str(token).strip():
            return []

        headers = {"Authorization": f"Bearer {str(token).strip()}"}
        extra_headers = self._build_extra_headers()
        if extra_headers:
            headers.update(extra_headers)

        try:
            models_url = self._models_url()
            with httpx.Client() as client:
                resp = client.get(models_url, headers=headers, timeout=10)
            if self.fail_on_auth_error and resp.status_code in (401, 403):
                log.error("%s auth error (%s): %s", self.display_name, resp.status_code, resp.text)
                return []
            if resp.status_code == 200:
                return self._parse_models_payload(resp.json())
            if self.fail_on_auth_error:
                resp.raise_for_status()
            return list(self.fallback_models)
        except Exception as e:
            log.error("%s fetch models error: %s", self.display_name, e)
            return list(self.fallback_models)
