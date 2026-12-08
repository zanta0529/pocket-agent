import logging
from typing import Any

from pocket_agent.engines.chat_engine import StandardChatCompletionsEngine
from pocket_agent.system.constants import DEFAULT_LOCAL_STREAM_READ_TIMEOUT_SEC

log = logging.getLogger("pocket-agent")


class OllamaChatEngine(StandardChatCompletionsEngine):
    provider_name = "ollama"
    supports_reasoning_effort = True
    stream_idle_timeout_sec = DEFAULT_LOCAL_STREAM_READ_TIMEOUT_SEC

    def format_reasoning_param(self, reasoning_effort: str | None) -> str | None:
        """將統一推理強度轉為 Ollama 相容等級；auto 不送出，避免非推理模型或舊版端點報錯。"""
        effort = (reasoning_effort or "auto").strip().lower()
        if effort in ("low", "medium", "high", "none"):
            return effort
        return None

    def _build_extra_body(self, reasoning_param: Any) -> dict[str, Any] | None:
        if not isinstance(reasoning_param, str) or not reasoning_param.strip():
            return None
        effort = reasoning_param.strip().lower()
        if effort in ("low", "medium", "high", "none"):
            return {"reasoning_effort": effort}
        return None

    def _record_reasoning_capability_from_show(self, data: dict[str, Any]) -> None:
        """從 Ollama /api/show 回應的 capabilities 與 thinking 欄位主動記錄模型推理能力。"""
        capabilities = data.get("capabilities")
        if not isinstance(capabilities, list):
            return
        caps = {c.strip().lower() for c in capabilities if isinstance(c, str) and c.strip()}
        if caps and "thinking" not in caps:
            self.record_reasoning_capability(supported=False)
            return
        if "thinking" not in caps:
            return

        thinking_meta = data.get("thinking")
        if isinstance(thinking_meta, dict) and isinstance(thinking_meta.get("values"), list):
            allowed: set[str] = set()
            for item in thinking_meta["values"]:
                if isinstance(item, bool):
                    if item:
                        allowed.update({"low", "medium", "high"})
                    else:
                        allowed.add("none")
                elif isinstance(item, str):
                    norm = item.strip().lower()
                    if norm in ("low", "medium", "high", "none"):
                        allowed.add(norm)
            if allowed:
                self.record_reasoning_capability(supported=True, allowed_efforts=allowed)
                return
        self.record_reasoning_capability(supported=True)

    async def fetch_context_window(self) -> int | None:
        import time

        import httpx

        try:
            base_url = str(getattr(self.client, "base_url", "http://localhost:11434/v1"))
            ollama_host = base_url.rstrip("/").removesuffix("/v1")
            async with httpx.AsyncClient(timeout=5.0) as http_client:
                resp = await http_client.post(f"{ollama_host}/api/show", json={"model": self.model})
                if resp.status_code != 200:
                    return None
                data = resp.json()
                if isinstance(data, dict):
                    self._record_reasoning_capability_from_show(data)
                model_info = data.get("model_info", {})
                for k, v in model_info.items():
                    if k.endswith(".context_length") and isinstance(v, int) and v > 0:
                        key = self._cache_key()
                        self._context_window_cache[key] = (v, time.time() + 3600)
                        return v
        except Exception as e:
            log.debug("查詢 Ollama context_length 失敗: %s", e)
        return None
