import asyncio
from unittest.mock import patch

import pytest

from processing_pipeline.stage_3 import web_tools

PAGE = "https://en.wikipedia.org/wiki/Reuters"
JINA_PAGE = web_tools.JINA_READER_URL + PAGE


def read_session(pages, calls):
    """An aiohttp.ClientSession stand-in: ``pages`` maps a URL to its body, or to the exception its status raises."""

    class Response:
        def __init__(self, body):
            self.body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def raise_for_status(self):
            if isinstance(self.body, Exception):
                raise self.body

        async def text(self):
            return self.body

        async def json(self):
            return self.body

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None):
            calls.append((url, headers))
            return Response(pages[url])

    return Session


def read(pages, calls, **kwargs):
    with patch.object(web_tools.aiohttp, "ClientSession", read_session(pages, calls)):
        return asyncio.run(web_tools.web_url_read(PAGE, **kwargs))


def test_url_read_sends_a_descriptive_user_agent(monkeypatch):
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    calls = []
    result = read({PAGE: "<p>Reuters is a news agency.</p>"}, calls)

    assert calls == [(PAGE, {"User-Agent": web_tools.READ_USER_AGENT})]
    assert "aiohttp" not in web_tools.READ_USER_AGENT.lower()
    assert result == {"url": PAGE, "content": "Reuters is a news agency.\n"}


def test_url_read_falls_back_to_the_jina_reader_when_the_site_refuses(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "test-key")
    calls = []
    pages = {
        PAGE: PermissionError("403"),
        JINA_PAGE: {"data": {"httpStatus": 200, "text": "Reuters is a news agency."}},
    }
    result = read(pages, calls)

    assert result == {"url": PAGE, "content": "Reuters is a news agency."}
    (_, (jina_url, headers)) = calls
    assert jina_url == JINA_PAGE
    assert headers == {"Authorization": "Bearer test-key", "Accept": "application/json", "X-Return-Format": "text"}


def test_url_read_does_not_call_jina_when_the_site_answers(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "test-key")
    calls = []
    read({PAGE: "<p>ok</p>"}, calls)
    assert [url for url, _ in calls] == [PAGE]


def test_url_read_without_a_jina_key_reports_the_site_error(monkeypatch):
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    calls = []
    result = read({PAGE: PermissionError("403")}, calls)

    assert result == {"url": PAGE, "failed": True, "error": "PermissionError: 403", "content": ""}
    assert [url for url, _ in calls] == [PAGE]


def test_url_read_fails_with_the_site_error_when_jina_is_refused_too(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "test-key")
    blocked = {
        "data": {"httpStatus": 403, "warning": "Target URL returned error 403: Forbidden", "text": "Just a moment..."}
    }
    result = read({PAGE: PermissionError("403"), JINA_PAGE: blocked}, [])
    assert result == {"url": PAGE, "failed": True, "error": "PermissionError: 403", "content": ""}


@pytest.mark.parametrize("text", ["", "          "], ids=["empty", "blank, as for msn.com"])
def test_url_read_fails_with_the_site_error_when_jina_returns_no_text(monkeypatch, text):
    monkeypatch.setenv("JINA_API_KEY", "test-key")
    result = read({PAGE: PermissionError("403"), JINA_PAGE: {"data": {"httpStatus": 200, "text": text}}}, [])
    assert result["failed"] is True and result["error"] == "PermissionError: 403"


def test_url_read_fails_with_the_site_error_when_jina_itself_fails(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "test-key")
    result = read({PAGE: PermissionError("403"), JINA_PAGE: TimeoutError("jina timeout")}, [])
    assert result["failed"] is True and result["error"] == "PermissionError: 403"


def read_long_page(monkeypatch, extra, **kwargs):
    async def fetch(url):
        return "a" * (web_tools.READ_MAX_CHARS + extra)

    monkeypatch.setattr(web_tools, "_fetch_markdown", fetch)
    return asyncio.run(web_tools.web_url_read(PAGE, **kwargs))


def test_url_read_cuts_a_long_page_and_says_so(monkeypatch):
    result = read_long_page(monkeypatch, 500)

    assert len(result["content"]) == web_tools.READ_MAX_CHARS
    assert result["truncated"] is True and result["total_chars"] == web_tools.READ_MAX_CHARS + 500
    assert f"{web_tools.READ_MAX_CHARS:,}" in web_tools.web_url_read.__doc__


def test_url_read_reads_on_from_start_char(monkeypatch):
    result = read_long_page(monkeypatch, 500, start_char=web_tools.READ_MAX_CHARS)

    assert result == {"url": PAGE, "content": "a" * 500}


def test_url_read_keeps_an_explicit_max_length_above_the_default(monkeypatch):
    result = read_long_page(monkeypatch, 500, max_length=web_tools.READ_MAX_CHARS + 100)

    assert len(result["content"]) == web_tools.READ_MAX_CHARS + 100
    assert result["truncated"] is True


def test_url_read_does_not_fall_back_to_jina_on_a_continuation(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "test-key")
    calls = []
    pages = {PAGE: PermissionError("403"), JINA_PAGE: {"data": {"httpStatus": 200, "text": "short text"}}}
    result = read(pages, calls, start_char=100)

    assert result == {"url": PAGE, "failed": True, "error": "PermissionError: 403", "content": ""}
    assert [url for url, _ in calls] == [PAGE]
