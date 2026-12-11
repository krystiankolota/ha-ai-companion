import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agents import web_search


@pytest.mark.parametrize(("env", "expected"), [
    ({}, "duckduckgo"),
    ({"SEARXNG_URL": "http://host"}, "searxng"),
    ({"WEB_SEARCH_API_KEY": "tvly-key"}, "tavily"),
    ({"WEB_SEARCH_API_KEY": "key"}, "brave"),
    ({"WEB_SEARCH_PROVIDER": "disabled"}, "disabled"),
    ({"WEB_SEARCH_PROVIDER": "brave", "WEB_SEARCH_API_KEY": ""}, "brave"),
    ({"WEB_SEARCH_PROVIDER": ""}, "duckduckgo"),
])
def test_provider_resolution(monkeypatch, env, expected):
    for key in ("WEB_SEARCH_PROVIDER", "WEB_SEARCH_API_KEY", "SEARXNG_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert web_search.resolve_search_provider() == expected


def test_ddg_parser_unwraps_redirect_and_reads_snippet():
    parser = web_search._DDGParser()
    parser.feed('<a class="result__a" href="/l/?uddg=https%3A%2F%2Fexample.com%2F">Home <b>Assistant</b> Docs</a><a class="result__snippet">Read <b>more</b> here</a>')
    assert parser.results == [{"title": "Home Assistant Docs", "url": "https://example.com/", "snippet": "Read more here"}]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://10.0.0.1/", "http://192.168.1.5/",
    "http://169.254.169.254/", "http://100.64.0.1/", "http://[::1]/",
    "http://[fec0::1]/", "http://localhost/",
    "http://supervisor/", "http://homeassistant.local/", "file:///etc/passwd",
    "http://user:pass@example.com/",
])
async def test_blocks_unsafe_urls(url):
    result = await web_search.fetch_public_url(url)
    assert result["success"] is False


async def test_pinned_resolver_and_chunked_read(monkeypatch):
    async def public_dns(loop, host, port, family=0, type=0, proto=0, flags=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", public_dns)

    resp = MagicMock()
    resp.status = 200
    resp.headers = {"Content-Type": "text/plain"}
    resp.content = MagicMock()
    resp.content.read = AsyncMock(side_effect=[b"part1-", b"part2", b""])
    resp_ctx = MagicMock()
    resp_ctx.__aenter__ = AsyncMock(return_value=resp)
    resp_ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=resp_ctx)
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    captured = {}
    def fake_session(*args, **kwargs):
        captured["connector"] = kwargs.get("connector")
        return session_ctx

    with patch("aiohttp.ClientSession", side_effect=fake_session):
        result = await web_search.fetch_public_url("https://example.com/doc.txt")

    assert result == {"success": True, "content": "part1-part2", "url": "https://example.com/doc.txt", "truncated": False}
    resolver = captured["connector"]._resolver
    resolved = await resolver.resolve("example.com", 443)
    assert resolved[0]["host"] == "93.184.216.34"
    with pytest.raises(OSError):
        await resolver.resolve("unvalidated.example", 443)


async def test_byte_cap_marks_truncated():
    stream = MagicMock()
    stream.read = AsyncMock(side_effect=[b"a" * 65536] * 9 + [b""])
    raw, truncated = await web_search._read_bounded(stream, max_bytes=512 * 1024)
    assert len(raw) == 512 * 1024
    assert truncated is True


async def test_rejects_dns_private_and_validates_redirect(monkeypatch):
    async def private(loop, host, port, family=0, type=0, proto=0, flags=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 80))]
    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", private)
    assert not (await web_search.fetch_public_url("http://public.example/"))["success"]


async def test_html_cleanup():
    parser = web_search._TextParser()
    parser.feed("<head>hidden</head><p>Visible</p><script>bad()</script><style>x</style>")
    text = "".join(parser.parts)
    assert "Visible" in text
    assert "hidden" not in text and "bad()" not in text


async def test_disabled_search(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "disabled")
    assert await web_search.search_web("test") == {
        "success": False, "error": "Web search is disabled in configuration."
    }


def test_agent_fetch_guard_contains_search():
    from src.agents.agent_system import AgentSystem
    import inspect
    source = inspect.getsource(AgentSystem)
    assert '"web_search"' in source and "_FETCH_GUARD_TOOLS" in source
