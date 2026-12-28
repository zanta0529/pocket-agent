"""Codex OAuth 專用零依賴非同步 WebSocket (RFC 6455) 傳輸層。

設計用於繞過企業 SSL 檢測 Proxy 對 HTTPS POST 回應的整包緩衝與 120 秒 TTFB 逾時，
直接以 Python 標準庫 asyncio + ssl（沿用 truststore 企業憑證庫）與系統 Proxy CONNECT 連線。
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import ssl
import struct
from types import SimpleNamespace
from typing import Any, AsyncIterator
from urllib.parse import unquote, urlparse
from urllib.request import getproxies, proxy_bypass

from pocket_agent.system.constants import CODEX_WEBSOCKET_PING_INTERVAL_SEC
from pocket_agent.system.providers.base import _tcp_keepalive_socket_options

log = logging.getLogger("pocket-agent")

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_HTTP_HEAD_BYTES = 16384
_TERMINAL_EVENT_TYPES: frozenset[str] = frozenset(
    {"response.completed", "response.done", "response.failed", "error", "response.incomplete"}
)


class CodexWebSocketHandshakeError(ConnectionError):
    """WebSocket 握手完成前失敗（TCP/Proxy/TLS/非 101 回應），可供上層安全降級 HTTP SSE。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body_text: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers
        self.body_text = body_text


class CodexWebSocketSendError(ConnectionError):
    """WebSocket 握手完成後，送出請求荷載時失敗；無法確認伺服器是否已受理，禁止自動重送。"""

    retryable: bool = False


class CodexWebSocketAPIError(RuntimeError):
    """由 WebSocket 錯誤事件轉換而成的結構化 API 例外，相容既有限流／超載解析介面。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        param: str | None = None,
        body: dict[str, Any] | None = None,
        response: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.param = param
        self.body = body
        self.response = response


def build_codex_ws_url(base_url: str) -> str:
    """將 Codex HTTPS/HTTP Base URL 轉換為 WebSocket `/responses` 端點網址。"""
    cleaned = str(base_url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        ws_scheme = "wss"
    elif scheme == "http":
        ws_scheme = "ws"
    elif scheme in ("wss", "ws"):
        ws_scheme = scheme
    else:
        raise ValueError(f"不支援的 Codex 協定 scheme：{scheme or '(空)'}")
    path = parsed.path.rstrip("/")
    if not path.endswith("/responses"):
        path = f"{path}/responses"
    return parsed._replace(scheme=ws_scheme, path=path).geturl()


def _to_event_obj(value: Any, *, attach_raw: bool = False) -> Any:
    """遞迴將 JSON 物件轉為 SimpleNamespace，模擬 OpenAI SDK 事件屬性介面。"""
    if isinstance(value, dict):
        ns = SimpleNamespace(**{k: _to_event_obj(v) for k, v in value.items()})
        if attach_raw:
            ns.raw_payload = value
        return ns
    if isinstance(value, list):
        return [_to_event_obj(item) for item in value]
    return value


def _encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    """依 RFC 6455 編碼客戶端 WebSocket Frame（強制設定 Mask 位元）。"""
    length = len(payload)
    first_byte = 0x80 | (opcode & 0x0F)
    if length < 126:
        header = struct.pack("!BB", first_byte, 0x80 | length)
    elif length < 65536:
        header = struct.pack("!BBH", first_byte, 0x80 | 126, length)
    else:
        header = struct.pack("!BBQ", first_byte, 0x80 | 127, length)
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return header + mask + masked


async def _read_ws_frame(reader: asyncio.StreamReader) -> tuple[bool, int, bytes]:
    """依 RFC 6455 讀取並解碼單一 WebSocket Frame。"""
    try:
        b1, b2 = await reader.readexactly(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", await reader.readexactly(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", await reader.readexactly(8))
        mask = await reader.readexactly(4) if masked else b""
        payload = await reader.readexactly(length) if length > 0 else b""
    except asyncio.IncompleteReadError as exc:
        raise ConnectionError("WebSocket 連線於讀取 Frame 時中斷") from exc
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


async def _read_http_head(reader: asyncio.StreamReader, max_bytes: int = _MAX_HTTP_HEAD_BYTES) -> bytes:
    """讀取 HTTP 回應標頭區塊至 `\\r\\n\\r\\n`，精準停在標頭尾端避免吞掉後續資料。"""
    try:
        data = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError as exc:
        raise CodexWebSocketHandshakeError("HTTP 握手回應標頭超過安全上限") from exc
    except asyncio.IncompleteReadError as exc:
        return exc.partial
    if len(data) > max_bytes:
        raise CodexWebSocketHandshakeError("HTTP 握手回應標頭超過安全上限")
    return data


async def _read_handshake_error_body(
    reader: asyncio.StreamReader,
    resp_headers: dict[str, str],
    *,
    timeout: float = 2.0,
    max_bytes: int = 8192,
) -> str | None:
    """於握手回傳 402/429 時嘗試讀取精簡錯誤本文，供上層解析額度與訊息。"""
    raw_len = resp_headers.get("content-length", "").strip()
    try:
        if raw_len.isdigit():
            n = int(raw_len)
            if n <= 0:
                return None
            chunk = await asyncio.wait_for(reader.readexactly(min(n, max_bytes)), timeout=timeout)
        else:
            chunk = await asyncio.wait_for(reader.read(max_bytes), timeout=timeout)
    except Exception:
        return None
    text = chunk.decode("utf-8", "replace").strip()
    return text or None


def _resolve_proxy_url(host: str, scheme: str) -> str | None:
    """依環境變數與系統設定解析 Proxy URL，並尊重 NO_PROXY 繞過規則。"""
    if proxy_bypass(host):
        return None
    proxies = getproxies()
    if scheme == "wss":
        return proxies.get("https") or proxies.get("http")
    return proxies.get("http")


def _apply_keepalive(writer: asyncio.StreamWriter) -> None:
    """對底層 TCP Socket 套用專案共用的 Keep-Alive 探測參數。"""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    for level, optname, value in _tcp_keepalive_socket_options():
        try:
            sock.setsockopt(level, optname, value)
        except OSError:
            continue


def _expected_accept_key(ws_key: str) -> str:
    digest = hashlib.sha1(f"{ws_key}{_WS_GUID}".encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _parse_http_status_code(status_line: str) -> int | None:
    parts = status_line.split()
    if len(parts) >= 2 and parts[1].isdigit():
        return int(parts[1])
    return None


def _parse_http_headers(head_text: str) -> tuple[str, dict[str, str]]:
    lines = head_text.split("\r\n")
    status_line = lines[0] if lines else ""
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    return status_line, headers


class CodexWebSocketStream:
    """相容 OpenAI SDK 非同步串流介面（__aiter__ + close）的 WebSocket 事件流。"""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        read_timeout: float | None = None,
        ping_interval_sec: float = CODEX_WEBSOCKET_PING_INTERVAL_SEC,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._read_timeout = read_timeout
        self._ping_interval_sec = ping_interval_sec
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._ping_task: asyncio.Task[None] | None = None
        if ping_interval_sec and ping_interval_sec > 0:
            self._ping_task = asyncio.create_task(self._ping_loop())

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        async with self._write_lock:
            if self._closed:
                return
            self._writer.write(_encode_ws_frame(opcode, payload))
            await self._writer.drain()

    async def _ping_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._ping_interval_sec)
                if self._closed:
                    break
                await self._send_frame(0x9, b"")
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iter_events()

    async def _iter_events(self) -> AsyncIterator[Any]:
        frag = bytearray()
        saw_terminal = False
        while not self._closed:
            coro = _read_ws_frame(self._reader)
            if self._read_timeout is not None and self._read_timeout > 0:
                fin, opcode, data = await asyncio.wait_for(coro, timeout=self._read_timeout)
            else:
                fin, opcode, data = await coro

            if opcode == 0x9:  # Ping
                await self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                close_code = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else None
                reason = data[2:].decode("utf-8", "replace") if len(data) > 2 else ""
                if not saw_terminal and close_code not in (None, 1000, 1001):
                    raise ConnectionError(f"WebSocket 連線異常關閉 (code={close_code}, reason={reason})")
                break
            if opcode in (0x0, 0x1):
                frag.extend(data)
                if not fin:
                    continue
                raw_text = frag.decode("utf-8", "replace")
                frag.clear()
                ev_data = json.loads(raw_text)
                if not isinstance(ev_data, dict):
                    continue
                ev_obj = _to_event_obj(ev_data, attach_raw=True)
                etype = str(ev_data.get("type") or "")
                yield ev_obj
                if etype in _TERMINAL_EVENT_TYPES:
                    saw_terminal = True
                    break

    async def close(self) -> None:
        """冪等關閉 Ping 背景任務與底層 WebSocket 連線。"""
        if self._closed:
            return
        self._closed = True
        if self._ping_task is not None:
            self._ping_task.cancel()
            try:
                await self._ping_task
            except asyncio.CancelledError, Exception:
                pass
            self._ping_task = None
        try:
            self._writer.write(_encode_ws_frame(0x8, struct.pack("!H", 1000)))
            await asyncio.wait_for(self._writer.drain(), timeout=1.0)
        except Exception:
            pass
        try:
            self._writer.close()
            await asyncio.wait_for(self._writer.wait_closed(), timeout=2.0)
        except Exception:
            pass


def _create_default_ssl_context() -> ssl.SSLContext:
    # 確保 Windows 環境下已套用 truststore 企業憑證庫注入
    import pocket_agent.system.auth  # noqa: F401

    return ssl.create_default_context()


async def _close_writer_quietly(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
    except Exception:
        pass


async def _connect_socket(
    host: str,
    port: int,
    scheme: str,
    ssl_ctx: ssl.SSLContext | None,
    connect_timeout: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    proxy_url = _resolve_proxy_url(host, scheme)
    if not proxy_url:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl_ctx, server_hostname=host if ssl_ctx else None),
            timeout=connect_timeout,
        )
        _apply_keepalive(writer)
        return reader, writer

    parsed_proxy = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    proxy_scheme = (parsed_proxy.scheme or "http").lower()
    if proxy_scheme not in ("http", "https"):
        raise CodexWebSocketHandshakeError(f"不支援的 Proxy 協定：{proxy_scheme}")
    proxy_host = parsed_proxy.hostname
    proxy_port = parsed_proxy.port or (443 if proxy_scheme == "https" else 8080)
    if not proxy_host:
        raise CodexWebSocketHandshakeError("無法解析 Proxy 主機位址")

    if proxy_scheme == "https":
        proxy_ssl_ctx = ssl_ctx if ssl_ctx is not None else _create_default_ssl_context()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                proxy_host,
                proxy_port,
                ssl=proxy_ssl_ctx,
                server_hostname=proxy_host,
            ),
            timeout=connect_timeout,
        )
    else:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(proxy_host, proxy_port),
            timeout=connect_timeout,
        )
    _apply_keepalive(writer)
    try:
        connect_lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
        if parsed_proxy.username is not None:
            user = unquote(parsed_proxy.username)
            pwd = unquote(parsed_proxy.password or "")
            basic = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            connect_lines.append(f"Proxy-Authorization: Basic {basic}")
        writer.write(("\r\n".join(connect_lines) + "\r\n\r\n").encode("latin-1"))
        await asyncio.wait_for(writer.drain(), timeout=connect_timeout)
        proxy_head = (await asyncio.wait_for(_read_http_head(reader), timeout=connect_timeout)).decode(
            "latin-1", "replace"
        )
        status_line, _ = _parse_http_headers(proxy_head)
        status_code = _parse_http_status_code(status_line)
        if status_code != 200:
            raise CodexWebSocketHandshakeError(
                f"Proxy CONNECT 失敗：{status_line or '(空回應)'}",
                status_code=status_code,
            )
        if ssl_ctx is not None:
            await asyncio.wait_for(writer.start_tls(ssl_ctx, server_hostname=host), timeout=connect_timeout)
        return reader, writer
    except Exception:
        await _close_writer_quietly(writer)
        raise


async def open_codex_ws_stream(
    ws_url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    connect_timeout: float = 15.0,
    read_timeout: float | None = None,
    ping_interval_sec: float = CODEX_WEBSOCKET_PING_INTERVAL_SEC,
    ssl_context: ssl.SSLContext | None = None,
) -> CodexWebSocketStream:
    """建立 Codex WebSocket 連線、完成 RFC 6455 握手並送出 `response.create` 請求。"""
    parsed = urlparse(ws_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("wss", "ws") or not parsed.hostname:
        raise CodexWebSocketHandshakeError(f"無效的 WebSocket URL：{ws_url}")
    host = parsed.hostname
    default_port = 443 if scheme == "wss" else 80
    port = parsed.port or default_port
    host_header = f"[{host}]" if ":" in host else host
    if parsed.port and parsed.port != default_port:
        host_header = f"{host_header}:{parsed.port}"
    target_path = parsed.path or "/"
    if parsed.query:
        target_path = f"{target_path}?{parsed.query}"

    ssl_ctx: ssl.SSLContext | None = None
    if scheme == "wss":
        ssl_ctx = ssl_context if ssl_context is not None else _create_default_ssl_context()

    try:
        reader, writer = await _connect_socket(host, port, scheme, ssl_ctx, connect_timeout)
    except CodexWebSocketHandshakeError:
        raise
    except Exception as exc:
        raise CodexWebSocketHandshakeError(f"WebSocket 連線建立失敗：{exc}") from exc

    try:
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req_lines = [
            f"GET {target_path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in headers.items():
            if v is None:
                continue
            req_lines.append(f"{k}: {v}")
        writer.write(("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1"))
        await asyncio.wait_for(writer.drain(), timeout=connect_timeout)

        raw_head = await asyncio.wait_for(_read_http_head(reader), timeout=connect_timeout)
        status_line, resp_headers = _parse_http_headers(raw_head.decode("utf-8", "replace"))
        status_code = _parse_http_status_code(status_line)
        if status_code != 101:
            body_text = await _read_handshake_error_body(reader, resp_headers) if status_code in (402, 429) else None
            raise CodexWebSocketHandshakeError(
                f"WebSocket 握手失敗：{status_line or '(空回應)'}",
                status_code=status_code,
                headers=resp_headers,
                body_text=body_text,
            )
        accept = resp_headers.get("sec-websocket-accept", "")
        if accept != _expected_accept_key(ws_key):
            raise CodexWebSocketHandshakeError("WebSocket Sec-WebSocket-Accept 驗證失敗", status_code=status_code)
    except Exception as exc:
        await _close_writer_quietly(writer)
        if isinstance(exc, CodexWebSocketHandshakeError):
            raise
        raise CodexWebSocketHandshakeError(f"WebSocket 握手異常：{exc}") from exc

    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except Exception:
        await _close_writer_quietly(writer)
        raise

    try:
        writer.write(_encode_ws_frame(0x1, body))
        await asyncio.wait_for(writer.drain(), timeout=connect_timeout)
    except Exception as exc:
        await _close_writer_quietly(writer)
        raise CodexWebSocketSendError(f"WebSocket 請求送出異常：{exc}") from exc

    return CodexWebSocketStream(
        reader,
        writer,
        read_timeout=read_timeout,
        ping_interval_sec=ping_interval_sec,
    )
