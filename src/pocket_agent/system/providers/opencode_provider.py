"""OpenCode Console / Go 供應商策略實作（API Key 模式）。"""

from urllib.parse import urlparse

from pocket_agent.system.constants import DEFAULT_STREAM_READ_TIMEOUT_SEC
from pocket_agent.system.i18n import t
from pocket_agent.system.providers.base import OpenAICompatibleProvider

OPENCODE_BASE_URL = "https://opencode.ai/inference/openai/v1"
_OPENCODE_DEFAULT_MODELS_URL = "https://opencode.ai/inference/v1/models"


def resolve_opencode_models_url(base_url: str) -> str:
    """依 OpenCode 推論 Base URL 推導對應的模型清單端點。

    Console（`/inference/openai/v1`）與 Go（`/inference/go/openai/v1`）的模型目錄位於
    `/inference/v1/models` 與 `/inference/go/v1/models`；舊版 `/zen/v1` 或自訂代理則附加 `/models`。
    """
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return _OPENCODE_DEFAULT_MODELS_URL
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return _OPENCODE_DEFAULT_MODELS_URL
    path = parsed.path.rstrip("/")
    if path.endswith(("/inference/openai/v1", "/inference/go/openai/v1")):
        models_path = f"{path[: -len('/openai/v1')]}/v1/models"
    else:
        models_path = f"{path}/models"
    return f"{parsed.scheme}://{parsed.netloc}{models_path}"


class OpenCodeProvider(OpenAICompatibleProvider):
    """OpenCode Console／Go 供應商策略（支援自訂 Base URL 與 API Key）。"""

    display_name = "OpenCode (API Key)"
    config_key = "providers.opencode.api_key"
    base_url_config_key = "providers.opencode.base_url"
    base_url_prompt_i18n_key = "provider_setup.enter_opencode_base_url"
    api_key_label = "OpenCode"
    base_url = OPENCODE_BASE_URL
    missing_key_i18n_key = "provider_setup.opencode_missing_key"
    timeout_seconds = 180.0
    connect_timeout_seconds = 15.0
    read_timeout_seconds = DEFAULT_STREAM_READ_TIMEOUT_SEC
    use_shared_http_client = True
    fail_on_auth_error = True
    fallback_models = ()

    @classmethod
    def setup_wizard(cls, config) -> None:
        from rich.console import Console

        console = Console()
        console.print(f"[dim]{t('provider_setup.opencode_hint')}[/dim]\n")
        super().setup_wizard(config)

    def _models_url(self) -> str:
        return resolve_opencode_models_url(self._resolve_base_url())
