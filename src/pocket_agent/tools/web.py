import html as html_lib
import ipaddress
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from pocket_agent.core.cancellation import OperationCancelled, check_cancelled
from pocket_agent.system.constants import (
    DEFAULT_ALLOWED_SSRF_DOMAINS,
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_NETWORK_TIMEOUT_SEC,
    DEFAULT_WEB_CONTENT_MAX_CHARS,
    DEFAULT_WEB_FALLBACK_MAX_RESULTS,
    DEFAULT_WEB_SEARCH_MAX_RESULTS,
    DEFAULT_WEB_STREAM_CHUNK_BYTES,
    MAX_RESPONSE_BYTES,
)
from pocket_agent.tools.fs_security import escape_external_content_tags, wrap_external_content

log = logging.getLogger("pocket-agent")

_DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"),
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

_BLOCK_TAGS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"})
_IGNORED_HTML_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})

WEB_TOOLS = [
    {
        "type": "function",
        "name": "search_web",
        "description": (
            "Perform a lightweight web search using DuckDuckGo to find information, documentation, or solutions."
        ),
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "The search query."}},
            "required": ["query"],
        },
        "_is_safe_read": True,
    },
    {
        "type": "function",
        "name": "read_url_content",
        "description": (
            "Fetch the content of a specific URL and extract its text. Useful for reading documentation or articles."
        ),
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "The absolute URL to fetch."}},
            "required": ["url"],
        },
        "_is_safe_read": True,
    },
]


def is_web_tool(name: str) -> bool:
    return any(t["name"] == name for t in WEB_TOOLS)


def is_soft_web_error(result: object) -> bool:
    """判斷是否為外部網站回傳的軟性狀態錯誤（如 HTTP 404/403/410），避免觸發工具系統連續崩潰熔斷。"""
    if not isinstance(result, str) or not result.startswith("[ERROR]"):
        return False
    return any(code in result for code in ("HTTP 404", "HTTP 403", "HTTP 410"))


def _build_404_fallback_query(url: str) -> str:
    """從 404 網址萃取網域與路徑關鍵字，供自動退避搜尋使用。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return ""
    ignore_tokens = {"html", "htm", "php", "asp", "aspx", "jsp", "md", "txt", "xml", "json", "index", "docs", "doc"}
    raw_tokens = re.split(r"[/\-_.]+", parsed.path or "")
    keywords: list[str] = []
    for tok in raw_tokens:
        clean = tok.strip().lower()
        if len(clean) < 2 or clean.isdigit() or clean in ignore_tokens:
            continue
        if clean not in keywords:
            keywords.append(clean)
    if keywords:
        return f"site:{host} {' '.join(keywords[:6])}"
    return f"site:{host}"


def _extract_ddg_link(raw_href: str) -> str:
    """反跳脫 DuckDuckGo 結果連結並解開 uddg 轉址參數。"""
    link = html_lib.unescape(raw_href.strip())
    if link.startswith("//duckduckgo.com/l/?"):
        parsed = parse_qs(urlparse(link).query)
        if "uddg" in parsed:
            link = parsed["uddg"][0]
    return link


class _DDGResultParser(HTMLParser):
    """線性掃描 DuckDuckGo HTML 搜尋結果，避免跨筆錯配與正規回溯。"""

    def __init__(self) -> None:
        super().__init__()
        self.pairs: list[tuple[str, str]] = []
        self._current_url: str | None = None
        self._snippet_href: str | None = None
        self._snippet_a_depth = 0
        self._snippet_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        if self._snippet_a_depth > 0:
            self._snippet_a_depth += 1
            return
        attr_map = dict(attrs)
        classes = set((attr_map.get("class") or "").split())
        if "result__url" in classes or "result__a" in classes:
            href = (attr_map.get("href") or "").strip()
            if href:
                self._current_url = href
        elif "result__snippet" in classes:
            self._snippet_a_depth = 1
            self._snippet_buf = []
            self._snippet_href = (attr_map.get("href") or "").strip() or None

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._snippet_a_depth > 0:
            self._snippet_a_depth -= 1
            if self._snippet_a_depth == 0:
                snippet = " ".join("".join(self._snippet_buf).split())
                resolved_url = self._current_url or self._snippet_href
                if resolved_url:
                    self.pairs.append((resolved_url, snippet))
                self._current_url = None
                self._snippet_href = None
                self._snippet_buf = []

    def handle_data(self, data: str) -> None:
        if self._snippet_a_depth > 0:
            self._snippet_buf.append(data)


def _parse_ddg_html(html_text: str, max_results: int) -> list[str]:
    """解析 DuckDuckGo HTML 結果為格式化摘要清單。"""
    parser = _DDGResultParser()
    parser.feed(html_text)
    parser.close()
    results: list[str] = []
    for i, (raw_url, snippet_text) in enumerate(parser.pairs[:max_results]):
        link = _extract_ddg_link(raw_url)
        results.append(f"{i + 1}. {snippet_text}\n   URL: {link}")
    return results


def _search_ddg_snippets(
    query: str,
    headers: dict,
    max_results: int = DEFAULT_WEB_SEARCH_MAX_RESULTS,
) -> tuple[list[str], str | None]:
    """向 DuckDuckGo HTML 介面查詢並解析前 max_results 筆結果。回傳 (結果列表, 錯誤訊息或 None)。"""
    check_cancelled()
    url = "https://html.duckduckgo.com/html/"
    body = b""
    content_type = "text/html"
    curl_error: Exception | None = None

    try:
        from curl_cffi import requests as c_requests

        resp = c_requests.post(
            url,
            data={"q": query},
            headers=headers,
            impersonate="chrome",
            timeout=DEFAULT_NETWORK_TIMEOUT_SEC,
            allow_redirects=False,
            stream=True,
        )
        try:
            resp.raise_for_status()
            body, _ = _read_limited(resp.iter_content(chunk_size=DEFAULT_WEB_STREAM_CHUNK_BYTES))
            content_type = str(resp.headers.get("content-type", "text/html"))
        finally:
            resp.close()
    except OperationCancelled:
        raise
    except Exception as curl_e:
        if _is_timeout_error(curl_e):
            return [], f"[ERROR] 網路操作失敗 (curl_cffi 逾時: {curl_e})"
        curl_error = curl_e
        log.debug("search_web: curl_cffi 失敗，降級 httpx: %s", curl_e)
        try:
            with httpx.Client(timeout=DEFAULT_NETWORK_TIMEOUT_SEC, follow_redirects=False) as client:
                with client.stream("POST", url, data={"q": query}, headers=headers) as resp:
                    resp.raise_for_status()
                    body, _ = _read_limited(resp.iter_bytes())
                    content_type = str(resp.headers.get("content-type", "text/html"))
        except OperationCancelled:
            raise
        except httpx.HTTPError as httpx_e:
            err = (
                f"[ERROR] 網路操作失敗 (curl_cffi: {curl_error} | httpx: {httpx_e})\n\n"
                "(提示：如果您頻繁被擋，可以嘗試使用 Browser 等其他工具)"
            )
            return [], err

    html_text = _decode_body(body, content_type)
    return _parse_ddg_html(html_text, max_results), None


_404_LOCAL_HINT = (
    "\n\n[提示] 目標網頁不存在或路徑已改版。請優先使用 `search_web` 取得真實存在的網址，切勿憑記憶猜測深層文件路徑。"
)


def _should_skip_404_fallback(hostname: str, resolved_ip: str) -> bool:
    """白名單內網／企業代理網域或解析為非公開 IP 時，禁止向第三方搜尋引擎外洩路徑。"""
    if _is_allowed_domain(hostname):
        return True
    try:
        return _is_blocked_ip(ipaddress.ip_address(resolved_ip))
    except ValueError:
        return False


def _format_404_fallback(url: str, headers: dict) -> str:
    """當讀取網址遭遇 HTTP 404 時，自動以網址關鍵字檢索相近頁面並包裹 <external_content>。"""
    check_cancelled()
    fallback_query = _build_404_fallback_query(url)
    if not fallback_query:
        return _404_LOCAL_HINT
    try:
        results, err = _search_ddg_snippets(fallback_query, headers, max_results=DEFAULT_WEB_FALLBACK_MAX_RESULTS)
        if not err and results:
            safe_query = escape_external_content_tags(fallback_query)
            wrapped_results = wrap_external_content("\n\n".join(results))
            return (
                f"\n\n[404 自動退避檢索] 系統已自動以「{safe_query}」搜尋該站點相近頁面：\n\n"
                f"{wrapped_results}{_404_LOCAL_HINT}"
            )
    except OperationCancelled:
        raise
    except Exception as e:
        log.debug("404 fallback search failed: %s", e)
    return _404_LOCAL_HINT


class _MLStripper(HTMLParser):
    """簡易 HTML 純文字抽取器，略過腳本/樣式標籤並在區塊標籤補換行。"""

    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self.ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _IGNORED_HTML_TAGS:
            self.ignored_depth += 1
        elif self.ignored_depth == 0 and tag in _BLOCK_TAGS:
            self.text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _IGNORED_HTML_TAGS and self.ignored_depth > 0:
            self.ignored_depth -= 1
        elif self.ignored_depth == 0 and tag in _BLOCK_TAGS:
            self.text.append("\n")

    def handle_data(self, d: str) -> None:
        if self.ignored_depth == 0:
            self.text.append(d)

    def get_data(self) -> str:
        return "".join(self.text)


def _strip_html(html_str: str) -> str:
    """簡易移除 HTML 標籤並抽取純文字 (避免 bs4 依賴)"""
    s = _MLStripper()
    s.feed(html_str)
    s.close()
    text = s.get_data()
    return re.sub(r"\n\s*\n", "\n\n", text).strip()


# 向後相容別名 (對齊 constants.py)
MAX_REDIRECTS = DEFAULT_MAX_REDIRECTS
_REDIRECT_CODES = (301, 302, 303, 307, 308)


class _BlockedAddressError(Exception):
    """目標位址屬於內部或保留網段。"""


def _normalize_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """展開 IPv4-mapped IPv6 位址，確保與原生 IPv4 套用一致的安全檢查。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判斷位址是否非公開（含私有、loopback、link-local、保留、未指定、CGNAT、IPv4-mapped 內網）。"""
    norm = _normalize_ip(ip)
    return (not norm.is_global) or norm.is_multicast


def _is_allowed_domain(hostname: str) -> bool:
    """檢查主機名稱是否屬於允許內部/代理解析的受信任白名單網域。"""
    if not hostname:
        return False
    host_lower = hostname.lower().strip(".")
    allowed_list = [d.strip().strip(".").lower() for d in DEFAULT_ALLOWED_SSRF_DOMAINS if d.strip().strip(".")]
    try:
        from pocket_agent.system.config import config

        custom = config.get("web.ssrf_allowed_domains")
        if custom:
            if isinstance(custom, str):
                entries = [d.strip().strip(".").lower() for d in custom.split(",")]
                allowed_list.extend(d for d in entries if d)
            elif isinstance(custom, (list, tuple, set)):
                entries = [str(d).strip().strip(".").lower() for d in custom]
                allowed_list.extend(d for d in entries if d)
    except Exception:
        pass

    for domain in allowed_list:
        if host_lower == domain or host_lower.endswith(f".{domain}"):
            return True
    return False


def _resolve_public_ip(hostname: str, port: int) -> str:
    """解析主機名稱（IPv4 與 IPv6），所有結果皆須為公開位址，回傳第一個供固定連線使用。

    若環境解析為內部/保留位址，但主機名稱符合受信任白名單，且非本機 loopback / link-local / 未指定位址，則予以放行。
    """
    if not hostname:
        raise ValueError("缺少主機名稱")
    infos = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    addrs: list[str] = []
    is_allowed = _is_allowed_domain(hostname)
    for info in infos:
        ip_str = str(info[4][0]).split("%")[0]
        ip_obj = ipaddress.ip_address(ip_str)
        norm_ip = _normalize_ip(ip_obj)
        if _is_blocked_ip(ip_obj):
            # 高風險本機 loopback、link-local (雲端 metadata) 與未指定位址絕不放行
            if norm_ip.is_loopback or norm_ip.is_link_local or norm_ip.is_unspecified:
                raise _BlockedAddressError(f"{hostname} -> {ip_str}")
            if is_allowed:
                log.info("SSRF 豁免白名單網域: %s -> %s (企業代理/內網解析)", hostname, ip_str)
            else:
                raise _BlockedAddressError(f"{hostname} -> {ip_str}")
        addrs.append(ip_str)
    if not addrs:
        raise ValueError("DNS 無解析結果")
    return addrs[0]


def _read_limited(chunks) -> tuple[bytes, bool]:
    """從區塊迭代器讀取資料，超過 MAX_RESPONSE_BYTES 即截斷。回傳 (內容, 是否被截斷)。"""
    buf = bytearray()
    for chunk in chunks:
        check_cancelled()
        buf.extend(chunk)
        if len(buf) > MAX_RESPONSE_BYTES:
            return bytes(buf[:MAX_RESPONSE_BYTES]), True
    return bytes(buf), False


def _decode_body(body: bytes, content_type: str) -> str:
    """依 Content-Type 的 charset 解碼，失敗時退回 UTF-8（替代字元）。"""
    match = re.search(r"charset=([\w-]+)", content_type, re.IGNORECASE)
    for enc in ([match.group(1)] if match else []) + ["utf-8"]:
        try:
            return body.decode(enc)
        except UnicodeDecodeError, LookupError:
            continue
    return body.decode("utf-8", errors="replace")


def _is_timeout_error(exc: BaseException) -> bool:
    """判斷網路例外是否為連線或讀取逾時，避免重覆降級重試導致逾時加倍。"""
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return True
    detail = f"{type(exc).__name__} {exc}".lower()
    return "timed out" in detail or "timeout" in detail


def _build_curl_resolve(host: str, port: int, ip: str) -> list[str] | None:
    """為 curl_cffi 建置固定 IP 解析清單，若 host 本身為 IP 字面值則回傳 None。"""
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        ip_literal = f"[{ip}]" if ":" in ip else ip
        return [f"{host}:{port}:{ip_literal}"]


def _fetch_pinned(url: str, ip: str, headers: dict) -> tuple[int, dict, bytes, bool, bool]:
    """以已驗證的 IP 連線（避免 DNS rebinding），串流讀取並限制大小。

    回傳 (狀態碼, 小寫鍵標頭, 內容, 是否截斷, curl_cffi 是否缺套件)。
    """
    check_cancelled()
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    curl_missing = False

    try:
        from curl_cffi import requests as c_requests
    except ImportError:
        c_requests = None
        curl_missing = True

    if c_requests is not None:
        try:
            curl_kwargs: dict = {
                "headers": headers,
                "impersonate": "chrome",
                "timeout": DEFAULT_NETWORK_TIMEOUT_SEC,
                "allow_redirects": False,
                "stream": True,
                "proxies": {"http": "", "https": ""},
            }
            resolve_list = _build_curl_resolve(host, port, ip)
            if resolve_list is not None:
                curl_kwargs["resolve"] = resolve_list
            resp = c_requests.get(url, **curl_kwargs)
            try:
                body, truncated = _read_limited(resp.iter_content(chunk_size=DEFAULT_WEB_STREAM_CHUNK_BYTES))
            finally:
                resp.close()
            return resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, body, truncated, False
        except OperationCancelled:
            raise
        except Exception as e:
            if _is_timeout_error(e):
                raise OSError(f"連線逾時: {e}") from e
            log.debug("curl_cffi 請求失敗，改用 httpx: %s", e)

    ip_host = f"[{ip}]" if ":" in ip else ip
    pinned_url = parsed._replace(netloc=f"{ip_host}:{port}").geturl()
    pinned_headers = dict(headers)
    default_port = 443 if parsed.scheme == "https" else 80
    host_header = f"[{host}]" if ":" in host else host
    if parsed.port and parsed.port != default_port:
        host_header = f"{host_header}:{parsed.port}"
    pinned_headers["Host"] = host_header
    extensions = {"sni_hostname": host} if parsed.scheme == "https" else {}
    # trust_env=False：避免環境 proxy 重新解析主機名稱而繞過固定 IP
    with httpx.Client(timeout=DEFAULT_NETWORK_TIMEOUT_SEC, follow_redirects=False, trust_env=False) as client:
        with client.stream("GET", pinned_url, headers=pinned_headers, extensions=extensions) as r:
            body, truncated = _read_limited(r.iter_bytes())
            return r.status_code, {k.lower(): v for k, v in r.headers.items()}, body, truncated, curl_missing


def _extract_response_text(body: bytes, content_type: str, truncated: bool) -> tuple[str | None, bool, str | None]:
    """依回應 Content-Type 分流為 PDF 擷取、二進位阻擋或純文字/HTML 抽取。"""
    ct_lower = content_type.lower()
    is_pdf = "application/pdf" in ct_lower or body.startswith(b"%PDF-")

    if is_pdf:
        from pocket_agent.tools.document import extract_pdf_bytes_text

        try:
            pdf_text, total_pages, _, _ = extract_pdf_bytes_text(body)
        except OperationCancelled:
            raise
        except Exception as e:
            return None, True, f"[ERROR] 遠端 PDF 解析失敗: {e}"
        header = f"[遠端 PDF 文件，共 {total_pages} 頁]"
        if truncated:
            header += f"（原始下載已達 {MAX_RESPONSE_BYTES:,} 位元組上限，內容可能不完整）"
        return f"{header}\n{pdf_text}".strip(), True, None

    if _is_binary_response(ct_lower, body):
        ct_label = content_type or "unknown"
        return (
            None,
            False,
            f"[ERROR] 目標網址回傳非純文字二進位內容 (Content-Type: {ct_label})，無法以網頁純文字工具直接閱讀。",
        )

    text = _decode_body(body, content_type)
    if "text/html" in ct_lower or "application/xhtml+xml" in ct_lower:
        text = _strip_html(text)
    return text, False, None


def _read_url(url: str, headers: dict) -> str:
    """讀取網址內容：逐跳驗證公開位址、固定 IP 連線、限制大小，並跳脫隔離標籤。"""
    current_url = url
    status = 0
    resp_headers: dict = {}
    body = b""
    truncated = False
    logged_curl_missing = False

    for _ in range(MAX_REDIRECTS + 1):
        check_cancelled()
        parsed = urlparse(current_url)
        if parsed.scheme not in ("http", "https"):
            return "[ERROR] 僅支援 http / https 網址"

        # SSRF 防護：解析一次並驗證，之後以該 IP 連線
        hostname = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            ip = _resolve_public_ip(hostname, port)
        except _BlockedAddressError as e:
            return f"[ERROR] 安全限制：禁止存取內部或保留網段 ({e})"
        except Exception as e:
            return f"[ERROR] DNS 解析失敗或位址無效: {e}"

        try:
            status, resp_headers, body, truncated, curl_missing = _fetch_pinned(current_url, ip, headers)
        except OperationCancelled:
            raise
        except (httpx.HTTPError, OSError) as e:
            return f"[ERROR] 網路操作失敗: {e}"
        if curl_missing and not logged_curl_missing:
            logged_curl_missing = True
            log.info("curl_cffi 未安裝，read_url_content 已降級使用 httpx")

        if status in _REDIRECT_CODES:
            location = resp_headers.get("location")
            if not location:
                if not body:
                    return f"[ERROR] 網路操作失敗: HTTP {status} (缺少 Location 標頭)"
                break
            current_url = urljoin(current_url, location)
            continue

        if status == 404:
            if _should_skip_404_fallback(hostname, ip):
                return f"[ERROR] 網路操作失敗: HTTP 404{_404_LOCAL_HINT}"
            fallback_block = _format_404_fallback(current_url, headers)
            return f"[ERROR] 網路操作失敗: HTTP 404{fallback_block}"

        if status >= 400:
            return f"[ERROR] 網路操作失敗: HTTP {status}"
        break
    else:
        return "[ERROR] 重新導向次數過多"

    content_type = resp_headers.get("content-type", "")
    text, is_pdf, err_msg = _extract_response_text(body, content_type, truncated)
    if err_msg is not None:
        return err_msg
    assert text is not None

    # 限制長度避免爆 Context
    max_len = DEFAULT_WEB_CONTENT_MAX_CHARS
    inner = text
    if len(text) > max_len:
        inner = text[:max_len] + f"\n\n... (內容過長，已截斷前 {max_len} 字元)"
    elif truncated and not is_pdf:
        inner = text + f"\n\n... (回應超過 {MAX_RESPONSE_BYTES} 位元組，已截斷)"

    return wrap_external_content(inner)


_BINARY_CONTENT_PREFIXES = ("image/", "audio/", "video/", "font/")
_BINARY_CONTENT_TYPES = (
    "application/octet-stream",
    "application/zip",
    "application/gzip",
    "application/x-tar",
    "application/vnd.",
)


def _is_binary_response(content_type_lower: str, body: bytes) -> bool:
    """偵測非純文字的二進位 HTTP 回應，避免將亂碼塞入模型上下文。"""
    if any(content_type_lower.startswith(p) or p in content_type_lower for p in _BINARY_CONTENT_PREFIXES):
        return True
    if any(t_name in content_type_lower for t_name in _BINARY_CONTENT_TYPES):
        return True
    text_like = any(
        tok in content_type_lower
        for tok in ("text/", "json", "xml", "javascript", "ecmascript", "x-www-form-urlencoded")
    )
    if not text_like and b"\x00" in body[:1024]:
        return True
    return False


def call_web_tool(name: str, args: dict) -> str:
    """執行輕量級網路工具。"""
    try:
        headers = dict(_DEFAULT_HEADERS)

        if name == "search_web":
            raw_query = args.get("query")
            query = raw_query.strip() if isinstance(raw_query, str) else ""
            if not query:
                return "[ERROR] 缺少必填參數 'query'"

            results, err = _search_ddg_snippets(query, headers, max_results=DEFAULT_WEB_SEARCH_MAX_RESULTS)
            if err:
                return err

            if not results:
                return "搜尋無結果，或遭到搜尋引擎阻擋（亦可能是搜尋頁面結構已改版，導致解析失敗）。"
            return wrap_external_content("搜尋結果 (DuckDuckGo)：\n\n" + "\n\n".join(results))

        elif name == "read_url_content":
            raw_url = args.get("url")
            url = raw_url.strip() if isinstance(raw_url, str) else ""
            if not url:
                return "[ERROR] 缺少必填參數 'url'"
            return _read_url(url, headers)

        return f"[ERROR] 未知的工具名稱: {name}"

    except OperationCancelled as e:
        log.info("Web Tool %s 已取消: %s", name, e)
        return f"[ERROR] {e}"
    except Exception as e:
        log.info(f"Web Tool {name} 執行失敗: {e}")
        return f"[ERROR] 網路操作失敗: {e}"
