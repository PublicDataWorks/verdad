import asyncio
from unittest.mock import patch

from processing_pipeline.stage_3 import web_tools

PAGE = "https://en.wikipedia.org/wiki/Reuters"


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


def test_url_read_sends_a_descriptive_user_agent():
    calls = []
    result = read({PAGE: "<p>Reuters is a news agency.</p>"}, calls)

    assert calls == [(PAGE, {"User-Agent": web_tools.READ_USER_AGENT})]
    assert "aiohttp" not in web_tools.READ_USER_AGENT.lower()
    assert result == {"url": PAGE, "content": "Reuters is a news agency.\n"}
