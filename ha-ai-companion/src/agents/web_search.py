"""Web search providers and SSRF-safe public URL fetching."""
import asyncio
import ipaddress
import logging
import os
import re
import socket
from html.parser import HTMLParser
from typing import Any, Dict
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp

_LOG = logging.getLogger(__name__)
_TIMEOUT = aiohttp.ClientTimeout(total=15)


def resolve_search_provider() -> str:
    provider = os.getenv("WEB_SEARCH_PROVIDER", "auto").strip().lower() or "auto"
    key = os.getenv("WEB_SEARCH_API_KEY", "").strip()
    searx = os.getenv("SEARXNG_URL", "").strip()
    allowed = {"disabled", "duckduckgo", "tavily", "brave", "searxng"}
    if provider in allowed:
        return provider
    if provider != "auto":
        _LOG.warning("Unknown WEB_SEARCH_PROVIDER %r; selecting automatically", provider)
    if searx:
        return "searxng"
    if key.startswith("tvly-"):
        return "tavily"
    return "brave" if key else "duckduckgo"


def is_web_search_enabled() -> bool:
    return resolve_search_provider() != "disabled"


class _DDGParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results = []
        self.current = None
        self.field = None
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        if self.field:
            self._depth += 1
            return
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if "result__a" in classes:
            self.current = {"title": "", "url": attrs.get("href", ""), "snippet": ""}
            self.field = "title"
            self._depth = 1
        elif "result__snippet" in classes and self.results:
            self.current = self.results[-1]
            self.field = "snippet"
            self._depth = 1

    def handle_endtag(self, tag):
        if not self.field:
            return
        self._depth -= 1
        if self._depth > 0:
            return
        if self.field == "title" and self.current:
            target = self.current["url"]
            parsed = urlparse(target)
            if parsed.path == "/l/" or target.startswith("//duckduckgo.com/l/"):
                target = parse_qs(parsed.query).get("uddg", [target])[0]
            self.current["url"] = target
            self.current["title"] = self.current["title"].strip()
            self.results.append(self.current)
        elif self.field == "snippet" and self.current:
            self.current["snippet"] = self.current["snippet"].strip()
        self.current, self.field = None, None

    def handle_data(self, data):
        if self.current and self.field:
            self.current[self.field] += data


class _TextParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}
    BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif not self.skip and tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif not self.skip and tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


async def search_web(query: str, max_results: int = 5) -> Dict[str, Any]:
    query = (query or "").strip()
    if not query:
        return {"success": False, "error": "Search query must not be empty."}
    try:
        max_results = max(1, min(10, int(max_results)))
    except (TypeError, ValueError):
        max_results = 5
    provider = resolve_search_provider()
    if provider == "disabled":
        return {"success": False, "error": "Web search is disabled in configuration."}
    key, searx = os.getenv("WEB_SEARCH_API_KEY", "").strip(), os.getenv("SEARXNG_URL", "").strip()
    _DDG_RATE_LIMIT = {
        "success": False,
        "provider": "duckduckgo",
        "error": "DuckDuckGo rate-limited this request. Retry shortly or configure Tavily, Brave, or SearXNG in settings.",
    }
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            if provider == "duckduckgo":
                async with session.post("https://html.duckduckgo.com/html/", data={"q": query},
                                        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}) as r:
                    if r.status in (202, 403, 429):
                        return _DDG_RATE_LIMIT
                    if r.status != 200:
                        return {"success": False, "provider": provider, "error": f"HTTP {r.status}"}
                    body = await r.text()
                parser = _DDGParser()
                parser.feed(body)
                if not parser.results and re.search(r"captcha|anomaly|challenge", body, re.I):
                    return _DDG_RATE_LIMIT
                results = parser.results[:max_results]
            elif provider == "tavily":
                if not key:
                    return {"success": False, "error": "WEB_SEARCH_API_KEY is required for Tavily."}
                async with session.post("https://api.tavily.com/search", json={"api_key": key, "query": query, "max_results": max_results, "search_depth": "basic"}) as r:
                    if r.status != 200: return {"success": False, "provider": provider, "error": f"HTTP {r.status}"}
                    data = await r.json()
                results = [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")} for x in data.get("results", [])[:max_results]]
            elif provider == "brave":
                if not key:
                    return {"success": False, "error": "WEB_SEARCH_API_KEY is required for Brave."}
                async with session.get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": max_results}, headers={"X-Subscription-Token": key, "Accept": "application/json"}) as r:
                    if r.status != 200: return {"success": False, "provider": provider, "error": f"HTTP {r.status}"}
                    data = await r.json()
                results = [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("description", "")} for x in data.get("web", {}).get("results", [])[:max_results]]
            else:
                parsed = urlparse(searx)
                if parsed.scheme not in ("http", "https") or not parsed.netloc:
                    return {"success": False, "error": "SEARXNG_URL must be an HTTP(S) URL."}
                async with session.get(searx.rstrip("/") + "/search", params={"q": query, "format": "json"}) as r:
                    if r.status != 200: return {"success": False, "provider": provider, "error": f"HTTP {r.status}"}
                    data = await r.json()
                results = [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")} for x in data.get("results", [])[:max_results]]
        return {"success": True, "provider": provider, "query": query, "results": results}
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        return {"success": False, "provider": provider, "error": str(err)}


def _validate_public_url(url: str):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Invalid or unsafe URL")
        host = parsed.hostname.lower().rstrip(".")
        blocked = {"localhost", "supervisor", "homeassistant", "hassio"}
        if host in blocked or host.endswith((".local", ".internal", ".localhost", ".home.arpa")):
            raise ValueError("Internal hostnames are not allowed")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return parsed, host, port
    except (ValueError, UnicodeError) as e:
        raise ValueError(str(e) or "Invalid URL")


def _is_public_ip(ip) -> bool:
    check = getattr(ip, "ipv4_mapped", None) or ip
    return (
        check.is_global
        and not check.is_private
        and not check.is_loopback
        and not check.is_link_local
        and not check.is_multicast
        and not check.is_reserved
        and not check.is_unspecified
        and not getattr(check, "is_site_local", False)
    )


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """Resolver pinned strictly to pre-validated public IP addresses."""

    def __init__(self):
        self._pinned: Dict[tuple, list] = {}

    def pin(self, host: str, port: int, entries: list) -> None:
        self._pinned[(host.lower().rstrip("."), port)] = entries

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC):
        key = (host.lower().rstrip("."), port)
        entries = self._pinned.get(key)
        if not entries:
            raise OSError(f"Unvalidated host: {host}")
        if family != socket.AF_UNSPEC:
            filtered = [e for e in entries if e["family"] == family]
            if filtered:
                return filtered
        return entries

    async def close(self) -> None:
        pass


async def _check_public(url: str):
    parsed, host, port = _validate_public_url(url)
    try:
        literal = ipaddress.ip_address(host)
        family = socket.AF_INET6 if literal.version == 6 else socket.AF_INET
        resolved = [(family, socket.IPPROTO_TCP, str(literal))]
    except ValueError:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        resolved = [(info[0], info[2], info[4][0].split("%")[0]) for info in infos]
    if not resolved:
        raise ValueError("Hostname did not resolve")
    entries = []
    for family, proto, addr in resolved:
        ip = ipaddress.ip_address(addr)
        if not _is_public_ip(ip):
            raise ValueError("Private or reserved addresses are not allowed")
        entries.append({
            "hostname": host,
            "host": str(ip),
            "port": port,
            "family": family,
            "proto": proto,
            "flags": socket.AI_NUMERICHOST,
        })
    return host, port, entries


_MAX_FETCH_BYTES = 512 * 1024


async def _read_bounded(stream, max_bytes: int = _MAX_FETCH_BYTES):
    chunks = []
    total = 0
    while total <= max_bytes:
        chunk = await stream.read(min(65536, max_bytes + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    raw = b"".join(chunks)
    if len(raw) > max_bytes:
        return raw[:max_bytes], True
    return raw, False


async def fetch_public_url(url: str, max_chars: int = 4000) -> Dict[str, Any]:
    try:
        limit = max(1, min(8000, int(max_chars)))
    except (TypeError, ValueError):
        limit = 4000
    try:
        current = url
        host, port, entries = await _check_public(current)
        resolver = _PinnedResolver()
        resolver.pin(host, port, entries)
        connector = aiohttp.TCPConnector(resolver=resolver)
        async with aiohttp.ClientSession(timeout=_TIMEOUT, connector=connector) as session:
            for _ in range(6):
                async with session.get(current, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        if not response.headers.get("Location"):
                            return {"success": False, "error": "Redirect missing Location", "url": current}
                        current = urljoin(current, response.headers["Location"])
                        host, port, entries = await _check_public(current)
                        resolver.pin(host, port, entries)
                        continue
                    if response.status != 200:
                        return {"success": False, "error": f"HTTP {response.status}", "url": current}
                    ctype = response.headers.get("Content-Type", "").lower()
                    if ctype and not (ctype.startswith("text/") or any(x in ctype for x in ("application/json", "application/yaml", "application/xml", "application/xhtml+xml")) or "charset" in ctype):
                        return {"success": False, "error": "Non-text response", "url": current}
                    raw, byte_truncated = await _read_bounded(response.content)
                    text = raw.decode("utf-8", errors="replace")
                    if "text/html" in ctype or "application/xhtml+xml" in ctype:
                        parser = _TextParser()
                        parser.feed(text)
                        text = re.sub(r"[ \t]+\n", "\n", "".join(parser.parts))
                        text = re.sub(r"[ \t\f\v]+", " ", text)
                        text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
                    char_truncated = len(text) > limit
                    truncated = byte_truncated or char_truncated
                    if char_truncated:
                        text = text[:limit] + f"\n[truncated — {len(text)} total chars]"
                    elif byte_truncated:
                        text = text + "\n[truncated — response exceeded 512 KB limit]"
                    return {"success": True, "content": text, "url": current, "truncated": truncated}
            return {"success": False, "error": "Too many redirects", "url": current}
    except (ValueError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        return {"success": False, "error": str(e), "url": url}
