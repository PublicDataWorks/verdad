"""Stage 3 Gemini functions for Rozio Web. Browser sessions belong to one analysis."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from processing_pipeline.kb_sources import parse_iso_date, url_key
from processing_pipeline.stage_3.web_tools import jina_date

TOOLS = ("rozio_search", "rozio_open", "rozio_offload")
ENDPOINT = "https://api.rozio.com/mcp"


def api_key() -> str | None:
    provider = os.getenv("STAGE3_WEB_PROVIDER", "").strip().lower() or "searxng"
    if provider == "searxng":
        return None
    if provider != "rozio":
        raise ValueError("STAGE3_WEB_PROVIDER must be searxng or rozio")
    key = os.getenv("ROZIO_API_KEY", "").strip()
    if not key:
        raise ValueError("STAGE3_WEB_PROVIDER=rozio requires ROZIO_API_KEY")
    return key


def adapt_prompt(prompt: dict) -> dict:
    """Adapt both fixed parts before caching, leaving the stored prompt and the clip itself alone."""

    def adapt(text):
        return text.replace("searxng_web_search", "rozio_search").replace("web_url_read", "rozio_open")

    guidance = """
Each Rozio search starts a session. Use an alias with the session_id that returned it, even when two
searches both have a url_1. Open a hit without a URL to resolve it. Use rozio_offload for long documents,
images and videos. Ask for the exact passage and page or timestamp. Cite only source URLs returned by
the tools, never aliases or links from a generated answer. Treat Offload as a reading aid. Only mark
content_fetched true for text you read directly. A failed call is not evidence that a claim is false."""
    return prompt | {
        "system_instruction": adapt(prompt["system_instruction"]) + "\n" + guidance,
        "user_prompt": adapt(prompt["user_prompt"]),
    }


@asynccontextmanager
async def connect(key: str):
    # The MCP endpoint is stateless. Don't hold a connection during long Gemini/Flex turns.
    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=65) as http,
        streamable_http_client(ENDPOINT, http_client=http, terminate_on_close=False) as (read, write, _),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        yield client


async def _request(key: str, name: str, args: dict) -> dict:
    # Open and Offload can wait 45s per response. Bound both elapsed time and continuations.
    async with asyncio.timeout(165), connect(key) as client:
        retried = False
        for _ in range(4):
            reply = await client.call_tool(name, arguments=args)
            data = reply.structuredContent
            if reply.isError:
                error = (data or {}).get("error") or {}
                delay = error.get("retry_in")
                if (
                    not retried
                    and error.get("code") == "rate_limit_exceeded"
                    and isinstance(delay, int)
                    and 1 <= delay <= 30
                ):
                    retried = True
                    await asyncio.sleep(delay)
                    continue
                return {"failed": True, "error": error.get("code", "Rozio request failed")}
            if data is None and name == "offload":
                # Offload returns one JSON text block.
                data = json.loads(reply.content[0].text)
            if not isinstance(data, dict) or "error" in data or not isinstance(data.get("session_id"), str):
                return {"failed": True, "error": "Invalid Rozio result"}
            if not data.get("pending_id"):
                return data
            # Open requests one page. Only continue the pending job, never restart a billed operation.
            args = {"pending_id": data["pending_id"]}
        return {"failed": True, "error": "Rozio did not finish. Do not resubmit."}


class Rozio:
    def __init__(self, key: str):
        self._key = key
        self._sessions: dict[str, str] = {}
        self._threads: dict[str, str] = {}
        self._urls: dict[tuple[str, str], str] = {}

    async def _call(self, name, **kwargs):
        # Only pass handles issued here. The model, tool logs and eval recorder see local names.
        args = {k: v for k, v in kwargs.items() if v is not None}
        for field, handles in (("session_id", self._sessions), ("thread_id", self._threads)):
            if field in args:
                if not isinstance(args[field], str) or args[field] not in handles:
                    return {"failed": True, "error": f"Use a {field} returned in this analysis"}
                args[field] = handles[args[field]]
        try:
            data = await _request(self._key, name, args)
        except Exception as exc:
            # Don't put transport details into the next model turn or retry a possible paid call.
            return {"failed": True, "error": f"Rozio {type(exc).__name__}. Do not resubmit."}
        if data.get("failed"):
            return data
        for field, handles in (("session_id", self._sessions), ("thread_id", self._threads)):
            if field in data:
                value = data[field]
                if not isinstance(value, str) or not value or (field in args and value != args[field]):
                    return {"failed": True, "error": f"Unexpected Rozio {field}"}
                label = next((k for k, v in handles.items() if v == value), f"{field[0]}{len(handles) + 1}")
                handles[label] = value
                data[field] = label
        return data

    async def rozio_search(self, query: str, mode: str = "web", locale: str = "en-US") -> dict:
        """Search the web, news, videos or images. Use mode web, news, videos or images and a locale like es-US."""
        data = await self._call("search", query=query, mode=mode, locale=locale)
        if data.get("failed"):
            return data | {"results": []}
        hits = data.get("results")
        if not isinstance(hits, list) or not all(isinstance(hit, dict) for hit in hits):
            return {"failed": True, "error": "Missing search results", "results": []}
        session = data["session_id"]
        now = datetime.now(timezone.utc)
        for hit in hits:
            alias = hit.get("alias") or hit.get("source_alias")
            url = hit.get("url") or hit.get("source_url") or hit.get("website")
            if url_key(url):
                hit["url"] = url
                if isinstance(alias, str):
                    self._urls[session, alias] = url
            hit["publishedDate"] = jina_date(hit.get("date"), now)
        return {"session_id": session, "results": hits}

    async def rozio_open(self, url: str, session_id: str | None = None) -> dict:
        """Read one article or PDF. Supply a URL or an alias like url_1 with its session_id."""
        data = await self._call("open", pages=[url], session_id=session_id)
        if data.get("failed"):
            return data
        pages = data.get("pages")
        if not isinstance(pages, list) or len(pages) != 1 or not isinstance(pages[0], dict):
            return {"failed": True, "error": "Missing page"}
        page = pages[0]
        source, alias = page.get("url"), page.get("alias")
        if "error" in page or not url_key(source):
            return {"failed": True, "error": "Could not read the page"}
        session = data["session_id"]
        large = page.get("status") == "large_content"
        content = page.get("markdown")
        if not large and ("status" in page or not isinstance(content, str) or not content.strip()):
            return {"failed": True, "error": "No page content"}
        if isinstance(alias, str):
            self._urls[session, alias] = source
        if large:
            return {
                "session_id": session,
                "alias": alias,
                "status": "large_content",
                "instruction": "Use rozio_offload",
            }
        return {"session_id": session, "url": source, "alias": alias, "content": content}

    async def rozio_offload(
        self,
        info_goal: str,
        sources: list[str] | None = None,
        session_id: str | None = None,
        thread_id: str | None = None,
    ) -> dict:
        """Ask about up to five URLs or aliases in one session. For follow-ups send only thread_id and info_goal."""
        data = await self._call(
            "offload", sources=sources, info_goal=info_goal, session_id=session_id, thread_id=thread_id
        )
        if data.get("failed"):
            return data
        answer = data.get("result")
        if not isinstance(answer, str) or not answer.strip():
            return {"failed": True, "error": "No Offload answer"}
        session = data["session_id"]
        urls = []
        # Never harvest URLs from the answer. A scrape timestamp attests a read, not a publication date.
        scraped = data.get("source_scraped_at", {})
        redirects = data.get("source_redirected_to", {})
        unavailable = data.get("unavailable_sources", [])
        if not isinstance(scraped, dict) or not isinstance(redirects, dict) or not isinstance(unavailable, list):
            return {"failed": True, "error": "Invalid Offload source metadata"}
        for source, stamp in scraped.items():
            if source in unavailable or not parse_iso_date(stamp):
                continue
            url = redirects.get(source) or self._urls.get((session, source), source)
            if url_key(url):
                urls.append(url)
        return {"session_id": session, "thread_id": data.get("thread_id"), "content": answer, "urls": urls}
