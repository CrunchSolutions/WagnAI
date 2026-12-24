"""MCP stdio server providing internet access to WagnAI.

Implements JSON-RPC 2.0 over newline-delimited stdio (MCP 2024-11-05 / 2025-03-26)
with no third-party dependencies so it works with WagnAI's minimal install.

Tools:
    web_search   - Search the web (DuckDuckGo HTML, or Tavily/Brave/Serper via API key)
    web_fetch    - Fetch a public URL and return readable text / title / links
    http_request - Make an HTTP request to a public endpoint (GET/POST/PUT/PATCH/DELETE/HEAD)

Security:
    Private, loopback, link-local and reserved addresses are blocked by default to
    prevent the local agent from reaching the host's own services (SSRF). Set
    WAGNAI_MCP_ALLOW_PRIVATE=1 only for local testing of this server.
"""

from __future__ import annotations

import html
import ipaddress
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

SERVER_NAME = "wagnai-web"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

USER_AGENT = "WagnAI-MCP-Web/1.0 (+local coding agent)"
DEFAULT_TIMEOUT = 12
MAX_TIMEOUT = 25
MAX_DOWNLOAD_BYTES = 2_000_000

_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


class WebAccessError(Exception):
    """Raised when a URL or HTTP response cannot be safely handled."""


def _allow_private() -> bool:
    return os.environ.get("WAGNAI_MCP_ALLOW_PRIVATE", "").strip() == "1"


def _is_blocked_ip(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError:
        return True
    return any(addr in network for network in _BLOCKED_NETWORKS)


def _validate_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise WebAccessError("url is required")
    url = url.strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise WebAccessError(f"Only http/https URLs are allowed: {url[:120]}")
    host = parsed.hostname
    if not host:
        raise WebAccessError(f"URL has no host: {url[:120]}")
    host_lower = host.lower().rstrip(".")
    if not _allow_private():
        if host_lower == "localhost" or host_lower.endswith(_BLOCKED_SUFFIXES):
            raise WebAccessError(f"Blocked local/private hostname: {host}")
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except socket.gaierror as exc:
            raise WebAccessError(f"Could not resolve host {host}: {exc}") from exc
        for info in infos:
            ip_text = info[4][0]
            if _is_blocked_ip(ip_text):
                raise WebAccessError(f"Blocked private/loopback address for {host}: {ip_text}")
    return url


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, dict[str, str], bytes, str]:
    _validate_url(url)
    timeout = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        for k, v in headers.items():
            req_headers[str(k)] = str(v)
    request = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    opener = urllib.request.build_opener(_ValidatingRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as resp:
            status = int(resp.status)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read(MAX_DOWNLOAD_BYTES + 1)
            final_url = resp.geturl()
    except urllib.error.HTTPError as exc:
        body = exc.read(MAX_DOWNLOAD_BYTES + 1)
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        status = int(exc.code)
        final_url = exc.geturl() or url
    except urllib.error.URLError as exc:
        raise WebAccessError(f"Network error for {url[:120]}: {exc.reason}") from exc
    except (OSError, TimeoutError) as exc:
        raise WebAccessError(f"Request failed for {url[:120]}: {exc}") from exc

    truncated = len(body) > MAX_DOWNLOAD_BYTES
    if truncated:
        body = body[:MAX_DOWNLOAD_BYTES]
    return status, resp_headers, body, final_url


def _decode_bytes(body: bytes, content_type: str) -> str:
    match = re.search(r"charset=([^\s;]+)", content_type, re.IGNORECASE)
    encodings = [match.group(1).strip('"\'')] if match else []
    encodings.extend(("utf-8", "cp1252", "latin-1"))
    for enc in encodings:
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


class _ReadableTextParser(HTMLParser):
    """Strip markup/scripts and extract readable page text, title and links."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe"}
    _BLOCK_TAGS = {
        "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "table",
        "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header",
        "footer", "nav", "blockquote", "pre", "form", "hr", "main", "aside",
        "figcaption", "dt", "dd",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._skip_depth = 0
        self._in_title = False
        self._link_href: str | None = None
        self._link_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = True
        attrs_dict = dict(attrs)
        if tag == "a" and attrs_dict.get("href"):
            self._link_href = attrs_dict["href"]
            self._link_parts = []
        if tag in self._BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = False
        if tag == "a" and self._link_href is not None:
            label = " ".join("".join(self._link_parts).split())
            href = self._link_href.strip()
            if label and href and not href.startswith(("#", "javascript:", "mailto:")):
                self.links.append((label, href))
            self._link_href = None
            self._link_parts = []
        if tag in self._BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_data(self, data: str):
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._link_href is not None:
            self._link_parts.append(data)
        self.text_parts.append(data)

    def parse_bytes(self, body: bytes, content_type: str = "") -> tuple[str, str, list[tuple[str, str]]]:
        self.feed(_decode_bytes(body, content_type))
        self.close()
        return self.result()

    def result(self) -> tuple[str, str, list[tuple[str, str]]]:
        title = " ".join("".join(self.title_parts).split())
        raw = "".join(self.text_parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        text = "\n".join(line for line in lines if line)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return title, text, self.links


class _DDGResultParser(HTMLParser):
    """Parse DuckDuckGo html.duckduckgo.com and lite.duckduckgo.com result pages."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._capture: str | None = None
        self._href: str | None = None
        self._buffer: list[str] = []
        self._current_title: str | None = None
        self._current_url: str | None = None
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        attrs_dict = dict(attrs)
        classes = set((attrs_dict.get("class") or "").split())
        if tag == "a" and (
            "result__a" in classes or "result-link" in classes
        ):
            self._capture = "title"
            self._href = attrs_dict.get("href") or ""
            self._buffer = []
        elif tag == "a" and "result__snippet" in classes:
            self._capture = "snippet"
            self._buffer = []
        elif tag in ("td", "div") and (
            "result-snippet" in classes or "result__snippet" in classes
        ):
            self._capture = "snippet"
            self._buffer = []
        elif tag in ("br", "p", "div", "tr") and self._capture:
            self._buffer.append(" ")

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth or self._capture is None:
            return
        value = " ".join("".join(self._buffer).split())
        if self._capture == "title" and tag == "a":
            self._current_title = value
            self._current_url = _clean_ddg_url(self._href or "")
            self._capture = None
            if self._current_title and self._current_url:
                self.results.append(
                    {"title": self._current_title, "url": self._current_url, "snippet": ""}
                )
        elif self._capture == "snippet" and tag in ("a", "td", "div") and self.results:
            if value:
                if self.results[-1]["snippet"]:
                    self.results[-1]["snippet"] += " " + value
                else:
                    self.results[-1]["snippet"] = value
            self._capture = None

    def handle_data(self, data: str):
        if self._skip_depth:
            return
        if self._capture is not None:
            self._buffer.append(data)


def _clean_ddg_url(href: str) -> str:
    href = html.unescape(href.strip())
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    if "duckduckgo.com" in parsed.netloc and "/l/" in parsed.path:
        query = urllib.parse.parse_qs(parsed.query)
        target = query.get("uddg") or query.get("u")
        if target:
            return html.unescape(target[0])
    return href


class _BingResultParser(HTMLParser):
    """Parse Bing's li.b_algo / h2 a / p result blocks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._in_algo = False
        self._capture: str | None = None
        self._buffer: list[str] = []
        self._href: str | None = None
        self._current: dict[str, str] = {"title": "", "url": "", "snippet": ""}
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        attrs_dict = dict(attrs)
        classes = set((attrs_dict.get("class") or "").split())
        if tag == "li" and "b_algo" in classes:
            self._in_algo = True
            self._current = {"title": "", "url": "", "snippet": ""}
        elif self._in_algo and tag == "h2":
            self._capture = "title"
            self._buffer = []
            self._href = None
        elif self._capture == "title" and tag == "a":
            self._href = attrs_dict.get("href") or ""
        elif self._in_algo and tag == "p" and self._capture != "title":
            self._capture = "snippet"
            self._buffer = []

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        value = " ".join("".join(self._buffer).split())
        if self._capture == "title" and tag == "h2":
            self._current["title"] = value
            self._current["url"] = _clean_bing_url(self._href or "")
            self._capture = None
        elif self._capture == "snippet" and tag == "p":
            if value and not self._current["snippet"]:
                self._current["snippet"] = value
            self._capture = None
        elif tag == "li" and self._in_algo:
            if self._current["url"]:
                self.results.append(self._current)
            self._in_algo = False

    def handle_data(self, data: str):
        if not self._skip_depth and self._capture:
            self._buffer.append(data)


def _clean_bing_url(href: str) -> str:
    href = html.unescape(href.strip())
    parsed = urllib.parse.urlparse(href)
    if "bing.com" in parsed.netloc and "/ck/a" in parsed.path:
        query = urllib.parse.parse_qs(parsed.query)
        encoded = (query.get("u") or [""])[0]
        if encoded.startswith("a1"):
            import base64

            raw = encoded[2:] + "=" * (-len(encoded[2:]) % 4)
            try:
                return base64.urlsafe_b64decode(raw).decode("utf-8", errors="replace")
            except (ValueError, UnicodeDecodeError):
                pass
    return href


def _search_bing(query: str, max_results: int) -> list[dict[str, str]]:
    params = urllib.parse.urlencode({"q": query, "setlang": "en"})
    _status, headers, body, _final = _open_url(
        f"https://www.bing.com/search?{params}", timeout=DEFAULT_TIMEOUT
    )
    parser = _BingResultParser()
    parser.feed(_decode_bytes(body, headers.get("content-type", "")))
    return parser.results[:max_results]


def _search_wikipedia(query: str, max_results: int) -> list[dict[str, str]]:
    params = urllib.parse.urlencode(
        {"action": "query", "list": "search", "srsearch": query, "srlimit": max_results, "format": "json", "utf8": 1}
    )
    _status, headers, body, _final = _open_url(
        f"https://en.wikipedia.org/w/api.php?{params}", timeout=DEFAULT_TIMEOUT
    )
    data = json.loads(_decode_bytes(body, headers.get("content-type", "")))
    results: list[dict[str, str]] = []
    for item in data.get("query", {}).get("search", [])[:max_results]:
        title = str(item.get("title") or "")
        if not title:
            continue
        snippet = html.unescape(re.sub(r"<[^>]+>", "", str(item.get("snippet") or "")))
        results.append(
            {
                "title": title,
                "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
                "snippet": snippet,
            }
        )
    return results


def _search_duckduckgo(query: str, max_results: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    endpoints = (
        ("https://html.duckduckgo.com/html/", {"q": query}),
        ("https://lite.duckduckgo.com/lite/", {"q": query}),
    )
    seen: set[str] = set()
    for endpoint, form in endpoints:
        if len(results) >= max_results:
            break
        try:
            data = urllib.parse.urlencode(form).encode("utf-8")
            _status, headers, body, _final = _open_url(
                endpoint,
                method="POST",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=DEFAULT_TIMEOUT,
            )
            page = _decode_bytes(body, headers.get("content-type", ""))
            parser = _DDGResultParser()
            parser.feed(page)
            for item in parser.results:
                if item["url"] in seen:
                    continue
                seen.add(item["url"])
                results.append(item)
                if len(results) >= max_results:
                    break
        except WebAccessError:
            continue
    return results[:max_results]


def _search_tavily(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    payload = json.dumps({"api_key": api_key, "query": query, "max_results": max_results}).encode("utf-8")
    _status, headers, body, _final = _open_url(
        "https://api.tavily.com/search",
        method="POST",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    data = json.loads(_decode_bytes(body, headers.get("content-type", "")))
    return [
        {
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "snippet": str(item.get("content") or ""),
        }
        for item in data.get("results", [])[:max_results]
        if item.get("url")
    ]


def _search_brave(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    params = urllib.parse.urlencode({"q": query, "count": max_results})
    _status, headers, body, _final = _open_url(
        f"https://api.search.brave.com/res/v1/web/search?{params}",
        headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
    )
    data = json.loads(_decode_bytes(body, headers.get("content-type", "")))
    return [
        {
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "snippet": str(item.get("description") or ""),
        }
        for item in data.get("web", {}).get("results", [])[:max_results]
        if item.get("url")
    ]


def _search_serper(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    payload = json.dumps({"q": query, "num": max_results}).encode("utf-8")
    _status, headers, body, _final = _open_url(
        "https://google.serper.dev/search",
        method="POST",
        data=payload,
        headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
    )
    data = json.loads(_decode_bytes(body, headers.get("content-type", "")))
    return [
        {
            "title": str(item.get("title") or ""),
            "url": str(item.get("link") or ""),
            "snippet": str(item.get("snippet") or ""),
        }
        for item in data.get("organic", [])[:max_results]
        if item.get("link")
    ]


def tool_web_search(arguments: dict[str, Any]) -> str:
    query = str(arguments.get("query") or "").strip()
    if not query:
        return "Error: query is required."
    try:
        max_results = max(1, min(int(arguments.get("max_results", 5) or 5), 10))
    except (TypeError, ValueError):
        max_results = 5

    provider = str(arguments.get("provider") or "auto").strip().lower()
    api_providers = {
        "tavily": (os.environ.get("TAVILY_API_KEY"), _search_tavily),
        "brave": (os.environ.get("BRAVE_SEARCH_API_KEY"), _search_brave),
        "serper": (os.environ.get("SERPER_API_KEY"), _search_serper),
    }
    no_key_providers = {
        "duckduckgo": lambda q, n: _search_duckduckgo(q, n),
        "bing": _search_bing,
        "wikipedia": _search_wikipedia,
    }
    known = set(api_providers) | set(no_key_providers)
    if provider in known:
        order = [provider]
    else:
        order = list(api_providers) + list(no_key_providers)

    errors: list[str] = []
    results: list[dict[str, str]] = []
    seen: set[str] = set()

    for name in order:
        if len(results) >= max_results:
            break
        if name in api_providers:
            api_key, fn = api_providers[name]
            if not api_key:
                if provider == name:
                    errors.append(f"{name}: API key not set")
                continue
            call = lambda q, n, _fn=fn, _key=api_key: _fn(q, n, _key)
        else:
            call = no_key_providers[name]
        try:
            found = call(query, max_results)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            continue
        added = 0
        for item in found:
            url = str(item.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            results.append(item)
            added += 1
            if len(results) >= max_results:
                break
        if added == 0 and not found:
            errors.append(f"{name}: no results")

    if not results:
        detail = "; ".join(errors) if errors else "no matches"
        return f"Web search failed for {query!r}: {detail}"

    lines = [f"Search results for {query!r} ({len(results)}):"]
    for idx, item in enumerate(results, 1):
        lines.append(f"{idx}. {item['title'] or '(untitled)'}")
        lines.append(f"   URL: {item['url']}")
        if item["snippet"]:
            lines.append(f"   Snippet: {item['snippet']}")
    return "\n".join(lines)


def tool_web_fetch(arguments: dict[str, Any]) -> str:
    url = str(arguments.get("url") or "").strip()
    try:
        max_chars = max(500, min(int(arguments.get("max_chars", 12000) or 12000), 40000))
        timeout = max(1, min(int(arguments.get("timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    except (TypeError, ValueError):
        max_chars, timeout = 12000, DEFAULT_TIMEOUT

    try:
        status, headers, body, final_url = _open_url(url, timeout=timeout)
    except WebAccessError as exc:
        return f"Error: {exc}"

    content_type = headers.get("content-type", "")
    if "html" in content_type.lower() or body.lstrip()[:1] == b"<":
        title, text, links = _ReadableTextParser().parse_bytes(body, content_type)
        body_text = f"Title: {title}\n\n{text}" if title else text
        if arguments.get("include_links"):
            shown = links[:25]
            if shown:
                body_text += "\n\nLinks:\n" + "\n".join(
                    f"- {label} -> {urllib.parse.urljoin(final_url, href)}"
                    for label, href in shown
                )
    elif "json" in content_type.lower():
        body_text = _decode_bytes(body, content_type)
        try:
            body_text = json.dumps(json.loads(body_text), indent=2, ensure_ascii=False)
        except json.JSONDecodeError:
            pass
    elif content_type.lower().startswith(("text/", "application/xml", "application/javascript")) or not content_type:
        body_text = _decode_bytes(body, content_type)
    else:
        body_text = f"(binary content: {content_type or 'unknown type'}, {len(body)} bytes)"

    truncated = ""
    if len(body_text) > max_chars:
        body_text = body_text[:max_chars]
        truncated = f"\n... [truncated at {max_chars} chars]"
    return f"URL: {final_url}\nHTTP {status}\n\n{body_text}{truncated}"


def tool_http_request(arguments: dict[str, Any]) -> str:
    url = str(arguments.get("url") or "").strip()
    method = str(arguments.get("method") or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
        return f"Error: unsupported HTTP method: {method}"
    headers = arguments.get("headers") or {}
    if not isinstance(headers, dict):
        return "Error: headers must be an object of string key/value pairs."
    headers = {str(k): str(v) for k, v in headers.items()}

    body = arguments.get("body")
    data: bytes | None = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        else:
            data = str(body).encode("utf-8")
    try:
        max_chars = max(200, min(int(arguments.get("max_chars", 8000) or 8000), 40000))
        timeout = max(1, min(int(arguments.get("timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    except (TypeError, ValueError):
        max_chars, timeout = 8000, DEFAULT_TIMEOUT

    try:
        status, resp_headers, raw, final_url = _open_url(
            url, method=method, headers=headers, data=data, timeout=timeout
        )
    except WebAccessError as exc:
        return f"Error: {exc}"

    text = "" if method == "HEAD" else _decode_bytes(raw, resp_headers.get("content-type", ""))
    truncated = ""
    if len(text) > max_chars:
        text = text[:max_chars]
        truncated = f"\n... [truncated at {max_chars} chars]"
    interesting = {
        k: v for k, v in resp_headers.items()
        if k in ("content-type", "content-length", "location", "etag", "last-modified", "server")
    }
    return (
        f"HTTP {status} {method} {final_url}\n"
        f"Headers: {json.dumps(interesting, ensure_ascii=False)}\n\n"
        f"{text}{truncated}"
    )


TOOLS: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "description": (
            "Search the public internet for current information. Returns titles, URLs and "
            "snippets. Automatically falls back across configured API providers and free "
            "providers (DuckDuckGo, Bing, Wikipedia). Set provider to 'tavily', 'brave', "
            "'serper', 'duckduckgo', 'bing' or 'wikipedia' to force one."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of results (1-10, default 5).",
                    "minimum": 1,
                    "maximum": 10,
                },
                "provider": {
                    "type": "string",
                    "description": "Optional search provider: auto, duckduckgo, bing, wikipedia, tavily, brave, serper.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": (
            "Fetch a public http/https URL and return its final URL, HTTP status, page title "
            "and readable text (HTML is stripped of scripts/markup). Use this to read search "
            "results, documentation, articles or APIs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute http/https URL."},
                "max_chars": {
                    "type": "integer",
                    "description": "Maximum characters of extracted text to return (default 12000).",
                },
                "include_links": {
                    "type": "boolean",
                    "description": "Include up to 25 links from the page (default false).",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Request timeout in seconds (default 12).",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "http_request",
        "description": (
            "Make an HTTP request (GET/POST/PUT/PATCH/DELETE/HEAD) to a public API endpoint. "
            "Useful for JSON APIs; object/array bodies are sent as JSON automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute http/https URL."},
                "method": {
                    "type": "string",
                    "description": "HTTP method (default GET).",
                    "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
                },
                "headers": {
                    "type": "object",
                    "description": "Optional request headers as string key/value pairs.",
                },
                "body": {
                    "description": "Optional request body (string, object, or array).",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Maximum response characters to return (default 8000).",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Request timeout in seconds (default 12).",
                },
            },
            "required": ["url"],
        },
    },
]

TOOL_HANDLERS = {
    "web_search": tool_web_search,
    "web_fetch": tool_web_fetch,
    "http_request": tool_http_request,
}


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Return a JSON-RPC response dict, or None for notifications."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    if "id" not in message:
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def err(code: int, text: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": text}}

    if method == "initialize":
        client_version = params.get("protocolVersion") or PROTOCOL_VERSION
        return ok(
            {
                "protocolVersion": client_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "resources/list":
        return ok({"resources": []})
    if method == "prompts/list":
        return ok({"prompts": []})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return err(-32602, "arguments must be an object")
        handler = TOOL_HANDLERS.get(str(name))
        if handler is None:
            return err(-32602, f"Unknown tool: {name}")
        try:
            text = handler(args)
            return ok({"content": [{"type": "text", "text": text}], "isError": False})
        except Exception as exc:
            return ok({"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True})
    return err(-32601, f"Method not found: {method}")


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        else:
            response = handle_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
