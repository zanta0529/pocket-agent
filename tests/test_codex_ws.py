"""Codex OAuth WebSocket (RFC 6455) 傳輸層離線單元測試。"""

import asyncio
import base64
import hashlib
import json
import struct
from unittest.mock import patch

import pytest

from pocket_agent.engines.codex_ws import (
    CodexWebSocketHandshakeError,
    _encode_ws_frame,
    _read_ws_frame,
    build_codex_ws_url,
    open_codex_ws_stream,
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _encode_server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        return struct.pack("!BB", b1, length) + payload
    if length < 65536:
        return struct.pack("!BBH", b1, 126, length) + payload
    return struct.pack("!BBQ", b1, 127, length) + payload


async def _read_http_request(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = await reader.read(4096)
        if not chunk:
            break
        buf.extend(chunk)
    lines = buf.decode("latin-1").split("\r\n")
    req_line = lines[0] if lines else ""
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return req_line, headers


def _accept_for(ws_key: str) -> str:
    return base64.b64encode(hashlib.sha1(f"{ws_key}{_WS_GUID}".encode("ascii")).digest()).decode("ascii")


def test_build_codex_ws_url():
    assert (
        build_codex_ws_url("https://chatgpt.com/backend-api/codex") == "wss://chatgpt.com/backend-api/codex/responses"
    )
    assert (
        build_codex_ws_url("https://chatgpt.com/backend-api/codex/responses/")
        == "wss://chatgpt.com/backend-api/codex/responses"
    )
    assert build_codex_ws_url("http://127.0.0.1:9000/v1") == "ws://127.0.0.1:9000/v1/responses"
    assert build_codex_ws_url("wss://chatgpt.com/backend-api/codex/responses") == (
        "wss://chatgpt.com/backend-api/codex/responses"
    )
    with pytest.raises(ValueError, match="不支援"):
        build_codex_ws_url("ftp://example.com")


def test_ws_frame_encode_decode_sizes():
    async def _run():
        for payload in (b"hello", b"a" * 300, b"b" * 70000):
            encoded = _encode_ws_frame(0x1, payload)
            assert encoded[1] & 0x80 == 0x80  # 客戶端 Frame 必須設定 Mask
            reader = asyncio.StreamReader()
            reader.feed_data(encoded)
            reader.feed_eof()
            fin, opcode, decoded = await _read_ws_frame(reader)
            assert fin is True
            assert opcode == 0x1
            assert decoded == payload

    asyncio.run(_run())


def test_open_codex_ws_stream_end_to_end_fragment_and_ping_pong():
    async def _run():
        captured: dict[str, object] = {}

        async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                req_line, headers = await _read_http_request(reader)
                captured["req_line"] = req_line
                captured["headers"] = headers
                accept = _accept_for(headers["sec-websocket-key"])
                writer.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                await writer.drain()

                fin, opcode, raw_payload = await _read_ws_frame(reader)
                assert fin is True and opcode == 0x1
                captured["payload"] = json.loads(raw_payload.decode("utf-8"))

                # 主動送出 Ping，驗證客戶端自動回 Pong
                writer.write(_encode_server_frame(0x9, b"hb"))
                await writer.drain()
                _, pong_op, pong_data = await _read_ws_frame(reader)
                captured["pong"] = (pong_op, pong_data)

                # 等待客戶端主動 Ping 保活 Frame
                _, cli_ping_op, _ = await asyncio.wait_for(_read_ws_frame(reader), timeout=1.0)
                captured["client_ping_op"] = cli_ping_op

                # 送出進度事件、分片文字 delta 與完成事件
                writer.write(_encode_server_frame(0x1, json.dumps({"type": "codex.rate_limits"}).encode()))
                writer.write(_encode_server_frame(0x1, json.dumps({"type": "response.created"}).encode()))
                frag_msg = json.dumps({"type": "response.output_text.delta", "delta": "你好"}).encode("utf-8")
                writer.write(_encode_server_frame(0x1, frag_msg[:12], fin=False))
                writer.write(_encode_server_frame(0x0, frag_msg[12:], fin=True))
                writer.write(
                    _encode_server_frame(
                        0x1,
                        json.dumps({"type": "response.completed", "response": {"usage": None}}).encode(),
                    )
                )
                await writer.drain()
                await asyncio.sleep(0.05)
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            stream = await open_codex_ws_stream(
                ws_url=f"ws://127.0.0.1:{port}/backend-api/codex/responses",
                headers={
                    "Authorization": "Bearer fake-token",
                    "originator": "pocket-agent",
                    "OpenAI-Beta": "responses_websockets=2026-02-06",
                    "chatgpt-account-id": "acc_123",
                    "session_id": "sess_abc",
                },
                payload={"type": "response.create", "model": "gpt-6.3-astra", "input": []},
                read_timeout=5.0,
                ping_interval_sec=0.05,
            )
            try:
                events = [ev async for ev in stream]
            finally:
                await stream.close()

        assert captured["req_line"] == "GET /backend-api/codex/responses HTTP/1.1"
        req_headers = captured["headers"]
        assert isinstance(req_headers, dict)
        assert req_headers["authorization"] == "Bearer fake-token"
        assert req_headers["openai-beta"] == "responses_websockets=2026-02-06"
        assert req_headers["originator"] == "pocket-agent"
        assert req_headers["chatgpt-account-id"] == "acc_123"
        assert req_headers["session_id"] == "sess_abc"
        assert captured["payload"] == {"type": "response.create", "model": "gpt-6.3-astra", "input": []}
        assert captured["pong"] == (0xA, b"hb")
        assert captured["client_ping_op"] == 0x9
        assert [ev.type for ev in events] == [
            "codex.rate_limits",
            "response.created",
            "response.output_text.delta",
            "response.completed",
        ]
        assert events[2].delta == "你好"

    asyncio.run(_run())


@pytest.mark.parametrize("mode", ["http_403", "bad_accept"])
def test_open_codex_ws_handshake_errors(mode: str):
    async def _run():
        async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                await _read_http_request(reader)
                if mode == "http_403":
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                else:
                    writer.write(
                        b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"Upgrade: websocket\r\n"
                        b"Connection: Upgrade\r\n"
                        b"Sec-WebSocket-Accept: invalid\r\n\r\n"
                    )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            with pytest.raises(CodexWebSocketHandshakeError):
                await open_codex_ws_stream(
                    ws_url=f"ws://127.0.0.1:{port}/responses",
                    headers={},
                    payload={"type": "response.create"},
                    ping_interval_sec=0,
                )

    asyncio.run(_run())


def test_open_codex_ws_abnormal_close_raises_connection_error():
    async def _run():
        async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                _, headers = await _read_http_request(reader)
                accept = _accept_for(headers["sec-websocket-key"])
                writer.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                await writer.drain()
                await _read_ws_frame(reader)
                writer.write(_encode_server_frame(0x8, struct.pack("!H", 1011) + b"upstream error"))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            stream = await open_codex_ws_stream(
                ws_url=f"ws://127.0.0.1:{port}/responses",
                headers={},
                payload={"type": "response.create"},
                ping_interval_sec=0,
            )
            try:
                with pytest.raises(ConnectionError, match="1011"):
                    async for _ in stream:
                        pass
            finally:
                await stream.close()

    asyncio.run(_run())


def test_open_codex_ws_through_http_proxy_connect():
    async def _run():
        proxy_seen: list[str] = []

        async def _ws_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                _, headers = await _read_http_request(reader)
                accept = _accept_for(headers["sec-websocket-key"])
                writer.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                await writer.drain()
                await _read_ws_frame(reader)
                writer.write(
                    _encode_server_frame(
                        0x1,
                        json.dumps({"type": "response.completed", "response": {"usage": None}}).encode(),
                    )
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter):
            try:
                while data := await src.read(4096):
                    dst.write(data)
                    await dst.drain()
            except Exception:
                pass
            finally:
                dst.close()

        async def _proxy_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            req_line, headers = await _read_http_request(reader)
            proxy_seen.append(req_line)
            if "proxy-authorization" in headers:
                proxy_seen.append(headers["proxy-authorization"])
            target = req_line.split()[1]
            t_host, t_port = target.rsplit(":", 1)
            up_r, up_w = await asyncio.open_connection(t_host, int(t_port))
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))

        ws_srv = await asyncio.start_server(_ws_handler, "127.0.0.1", 0)
        ws_port = ws_srv.sockets[0].getsockname()[1]
        proxy_srv = await asyncio.start_server(_proxy_handler, "127.0.0.1", 0)
        proxy_port = proxy_srv.sockets[0].getsockname()[1]

        async with ws_srv, proxy_srv:
            with (
                patch("pocket_agent.engines.codex_ws.proxy_bypass", return_value=False),
                patch(
                    "pocket_agent.engines.codex_ws.getproxies",
                    return_value={"http": f"http://127.0.0.1:{proxy_port}"},
                ),
            ):
                stream = await open_codex_ws_stream(
                    ws_url=f"ws://127.0.0.1:{ws_port}/responses",
                    headers={},
                    payload={"type": "response.create"},
                    ping_interval_sec=0,
                )
                try:
                    events = [ev async for ev in stream]
                finally:
                    await stream.close()

        assert proxy_seen == [f"CONNECT 127.0.0.1:{ws_port} HTTP/1.1"]
        assert [ev.type for ev in events] == ["response.completed"]

    asyncio.run(_run())


def test_open_codex_ws_handshake_429_preserves_headers_and_body():
    async def _run():
        err_body = json.dumps({"error": {"message": "The usage limit has been reached"}}).encode("utf-8")

        async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                await _read_http_request(reader)
                writer.write(
                    (
                        "HTTP/1.1 429 Too Many Requests\r\n"
                        "Content-Type: application/json\r\n"
                        "x-codex-primary-used-percent: 100\r\n"
                        f"Content-Length: {len(err_body)}\r\n\r\n"
                    ).encode("ascii")
                    + err_body
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            with pytest.raises(CodexWebSocketHandshakeError) as exc_info:
                await open_codex_ws_stream(
                    ws_url=f"ws://127.0.0.1:{port}/responses",
                    headers={},
                    payload={"type": "response.create"},
                    ping_interval_sec=0,
                )

        err = exc_info.value
        assert err.status_code == 429
        assert isinstance(err.headers, dict)
        assert err.headers["x-codex-primary-used-percent"] == "100"
        assert err.body_text == err_body.decode("utf-8")

    asyncio.run(_run())
