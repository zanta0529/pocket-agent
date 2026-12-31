import base64
import json
import os
import socket
import ssl
import struct
import sys
import time
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import getproxies

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

# 匯入 auth 會自動注入 truststore（套用 Windows 企業憑證庫）
from pocket_agent.system.auth import _extract_account_id, get_access_token
from pocket_agent.system.config import config

HOST = "chatgpt.com"
PORT = 443
PATH = "/backend-api/codex/responses"


def recv_exact(sock: ssl.SSLSocket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("連線已關閉")
        buf.extend(chunk)
    return bytes(buf)


def read_http_head(sock: socket.socket) -> bytes:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def send_ws_frame(sock: ssl.SSLSocket, opcode: int, data: bytes) -> None:
    n = len(data)
    if n < 126:
        header = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
    elif n < 65536:
        header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    sock.sendall(header + mask + masked)


def recv_ws_frame(sock: ssl.SSLSocket) -> tuple[bool, int, bytes]:
    b1, b2 = recv_exact(sock, 2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", recv_exact(sock, 8))
    mask = recv_exact(sock, 4) if masked else b""
    payload = recv_exact(sock, length)
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload


def open_tls_socket() -> ssl.SSLSocket:
    proxies = getproxies()
    proxy_url = proxies.get("https") or proxies.get("http")
    if proxy_url:
        p = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
        print(f"[Proxy] 偵測到代理：{p.hostname}:{p.port}")
        raw = socket.create_connection((p.hostname, p.port or 8080), timeout=20)
        connect_req = f"CONNECT {HOST}:{PORT} HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n\r\n"
        raw.sendall(connect_req.encode("ascii"))
        head = read_http_head(raw).decode("latin-1", "replace")
        status_line = head.splitlines()[0] if head else ""
        print(f"[Proxy] CONNECT 回應：{status_line}")
        if " 200 " not in status_line:
            raise RuntimeError(f"Proxy CONNECT 失敗：{head[:300]}")
    else:
        print("[Proxy] 未設定顯式代理，直連（或走透明企業閘道）")
        raw = socket.create_connection((HOST, PORT), timeout=20)

    ctx = ssl.create_default_context()
    tls = ctx.wrap_socket(raw, server_hostname=HOST)
    tls.settimeout(60)
    return tls


def main() -> None:
    token = get_access_token(provider="openai")
    account_id = _extract_account_id(token)
    model = sys.argv[1] if len(sys.argv) > 1 else (config.get("active_model") or "gpt-5.3-codex")
    print(f"[Info] 測試模型：{model}，account_id={'已取得' if account_id else '無'}")

    t0 = time.monotonic()
    sock = open_tls_socket()
    try:
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        headers = [
            f"GET {PATH} HTTP/1.1",
            f"Host: {HOST}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            f"Authorization: Bearer {token}",
            "originator: pocket-agent",
            "OpenAI-Beta: responses_websockets=2026-02-06",
        ]
        if account_id:
            headers.append(f"chatgpt-account-id: {account_id}")
        req = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        sock.sendall(req)

        raw_head = read_http_head(sock)
        head_text = raw_head.decode("utf-8", "replace")
        status_line = head_text.splitlines()[0] if head_text else "(空回應)"
        print(f"[+{time.monotonic() - t0:6.2f}s] 握手回應：{status_line}")
        if " 101 " not in status_line:
            print(head_text[:600])
            return

        payload = {
            "type": "response.create",
            "model": model,
            "store": False,
            "instructions": "請用繁體中文分三小段簡短回答。",
            "input": [{"role": "user", "content": "簡單介紹 HTTP 和 WebSocket 的差異。"}],
        }
        send_ws_frame(sock, 0x1, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        print(f"[+{time.monotonic() - t0:6.2f}s] 已送出 response.create，等待事件串流…")

        text_deltas = 0
        frag = bytearray()
        while True:
            fin, opcode, data = recv_ws_frame(sock)
            elapsed = time.monotonic() - t0
            if opcode == 0x9:  # Ping
                send_ws_frame(sock, 0xA, data)
                continue
            if opcode == 0x8:  # Close
                code = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else None
                reason = data[2:].decode("utf-8", "replace") if len(data) > 2 else ""
                print(f"[+{elapsed:6.2f}s] 伺服器關閉連線 code={code} reason={reason}")
                break
            if opcode in (0x0, 0x1):
                frag.extend(data)
                if not fin:
                    continue
                msg = frag.decode("utf-8", "replace")
                frag.clear()
                ev = json.loads(msg)
                etype = ev.get("type", "?")
                if etype == "response.output_text.delta":
                    text_deltas += 1
                    if text_deltas <= 5 or text_deltas % 20 == 0:
                        print(f"[+{elapsed:6.2f}s] {etype} (#{text_deltas})")
                else:
                    print(f"[+{elapsed:6.2f}s] {etype}")
                    if etype in ("error", "response.failed"):
                        print("  detail:", str(ev)[:400])
                if etype in ("response.completed", "response.done", "response.failed", "error"):
                    print(f"[Done] 總共收到 {text_deltas} 個文字 delta")
                    break
    finally:
        sock.close()


if __name__ == "__main__":
    main()
