"""Rozio Web over Streamable HTTP MCP. One toolset per Stage 4 review."""

import asyncio
import json
import os

from google.adk.tools.mcp_tool.mcp_tool import McpTool
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset, StreamableHTTPConnectionParams
from mcp.types import CallToolResult

from processing_pipeline.kb_sources import parse_iso_date, url_key

ROZIO_TOOLS = frozenset({"search", "open", "offload"})


def rozio_api_key() -> str | None:
    """Validate Stage 4's selection. An API key alone never switches providers."""
    provider = os.getenv("STAGE4_WEB_PROVIDER", "").strip().lower() or "searxng"
    if provider == "searxng":
        return None
    if provider != "rozio":
        raise ValueError("STAGE4_WEB_PROVIDER must be searxng or rozio")
    key = os.getenv("ROZIO_API_KEY", "").strip()
    if not key:
        raise ValueError("STAGE4_WEB_PROVIDER=rozio requires ROZIO_API_KEY")
    return key


def rozio_instruction(instruction: str) -> str:
    """Adapt only the tool vocabulary of the active DB prompt, before ADK fills the snippet placeholders."""
    instruction = instruction.replace("searxng_web_search", "search").replace("web_url_read", "open")
    usage = """## Using Rozio Web
Start with search(query). Each new search creates a session_id. Keep each alias with its own session_id,
even when two searches both return url_1. Use open(pages, session_id) for articles and PDFs.
Use offload(sources, info_goal, session_id) for long documents, images and videos. Ask a focused question
and request the passage, page or timestamp. Use thread_id for follow-ups. Treat the answer as a reading aid.
When a call returns pending_id, continue with the same tool and only the newest pending_id.
A failed, pending or rate-limited call says nothing about the claim. Never resubmit a timed-out job.
For the evidence block, a page listed in source_scraped_at after a successful offload also counts as read.
Use its original source URL, following source_redirected_to if present. A scrape date is not a publication date.
Resolve hits without a URL with open. Never cite an alias, an unavailable source, or a link from generated prose."""
    return f"{usage}\n\n{instruction}"


def _payload(response: CallToolResult) -> dict:
    """Search and page Open return structuredContent. Offload returns one JSON text block."""
    if response.isError:
        if response.structuredContent and "error" in response.structuredContent:
            return {"error": response.structuredContent["error"]}
        message = next((part.text for part in response.content if part.type == "text"), "Rozio call failed")
        return {"error": message}
    payload = response.structuredContent
    if payload is None and len(response.content) == 1 and response.content[0].type == "text":
        payload = json.loads(response.content[0].text)
    if not isinstance(payload, dict):
        raise ValueError("Missing Rozio result")
    return payload


class _RozioTool(McpTool):
    def __init__(self, tool, toolset):
        super().__init__(mcp_tool=tool, mcp_session_manager=toolset._mcp_session_manager)
        self._toolset = toolset

    async def run_async(self, *, args, tool_context):
        return await self._toolset.call(self.name, args)


class RozioToolset(McpToolset):
    def __init__(self, api_key: str):
        super().__init__(
            connection_params=StreamableHTTPConnectionParams(
                url="https://api.rozio.com/mcp",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=15,
                sse_read_timeout=75,  # Open and Offload may wait 45s before returning a pending_id.
                terminate_on_close=False,  # Stateless MCP endpoint.
            ),
        )
        self._tools = []
        self._lock = asyncio.Lock()
        self._handles = {"session_id": set(), "pending_id": set(), "thread_id": set()}

    async def get_tools(self, readonly_context=None):
        # ADK asks on every turn. Discover once per review and require all three tools.
        if not self._tools:
            try:
                listing = await self._execute_with_session(
                    lambda session: session.list_tools(), "Rozio discovery failed", readonly_context
                )
            except ConnectionError:
                raise ConnectionError("Cannot connect to Rozio Web. Check ROZIO_API_KEY and connectivity.") from None
            tools = {t.name: t for t in listing.tools if t.name in ROZIO_TOOLS}
            if tools.keys() != ROZIO_TOOLS:
                raise RuntimeError("Rozio Web must offer search, open and offload")
            # ADK serializes MCP image blocks as base64 text. Route visual questions through Offload instead.
            page_open = tools["open"]
            page_open.inputSchema.get("properties", {}).pop("images", None)
            page_open.description = (
                "Read articles and PDFs with pages and the aliases' session_id. Use offload for large_content, "
                "images and videos. Continue unfinished work with pending_id alone."
            )
            self._tools = [_RozioTool(tool, self) for tool in tools.values()]
        return self._tools

    async def call(self, name: str, args: dict) -> dict:
        if name == "open" and "images" in args:
            return {"error": "Use offload for images"}
        # ADK schedules parallel tool calls. Serialize within this review and never replay a possibly billed
        # operation on a transport failure (McpTool's default retry retries every exception).
        async with self._lock:
            for field, issued in self._handles.items():
                if field in args and (not isinstance(args[field], str) or args[field] not in issued):
                    return {"error": f"Use a {field} returned in this review"}
            try:
                session = await self._mcp_session_manager.create_session()
                payload = _payload(await session.call_tool(name, arguments=args))
                error = payload.get("error")
                if isinstance(error, dict) and error.get("code") == "rate_limit_exceeded":
                    delay = error.get("retry_in")
                    if isinstance(delay, int) and 1 <= delay <= 30:
                        await asyncio.sleep(delay)
                        payload = _payload(await session.call_tool(name, arguments=args))
            except Exception as exc:
                # The existing error plugin logs exceptions and sends them to Gemini. Keep transport details private.
                raise RuntimeError(f"Rozio {name} failed ({type(exc).__name__}). Do not resubmit.") from None
            if "error" not in payload:
                for field, issued in self._handles.items():
                    if isinstance(payload.get(field), str):
                        issued.add(payload[field])
            return payload


class RozioSources:
    """Map structured tool output to citable sources within one review.

    An alias can repeat across searches. Only resolve it inside its original session. Never collect
    URLs from tool arguments, Markdown, search snippets or the generated text of an Offload answer.
    """

    def __init__(self):
        self._aliases: dict[tuple[str, str], str] = {}

    def _remember(self, session, alias, url):
        if isinstance(alias, str) and url_key(url):
            self._aliases[session, alias] = url

    def search_urls(self, result: dict) -> list[str]:
        if not isinstance(result.get("results"), list):
            return []
        urls = []
        for hit in result["results"]:
            if not isinstance(hit, dict):
                continue
            url = hit.get("url") or hit.get("source_url") or hit.get("website")
            self._remember(result["session_id"], hit.get("alias") or hit.get("source_alias"), url)
            urls.append(url)
            links = hit.get("sitelinks")
            if isinstance(links, list):
                urls.extend(link.get("url") for link in links if isinstance(link, dict))
        for block in (result.get("answer_box"), result.get("knowledge_graph")):
            if isinstance(block, dict):
                urls.extend(block.get(key) for key in ("url", "source_url", "website"))
        return list(dict.fromkeys(url for url in urls if url_key(url)))

    def open_pages(self, result: dict) -> list[tuple[str | None, str]]:
        """A batch may mix completed pages, failures and pages still in progress."""
        pages = result.get("pages")
        if not isinstance(pages, list) or not pages:
            return [(None, "failed")]
        reads = []
        for page in pages:
            if not isinstance(page, dict) or "error" in page:
                reads.append((None, "failed"))
                continue
            url = page.get("url")
            if page.get("status") == "in_progress":
                reads.append((None, "pending"))
            elif not url_key(url):
                reads.append((None, "failed"))
            elif page.get("status") == "large_content":
                # Offload can use this alias, but the model hasn't seen the document yet.
                self._remember(result["session_id"], page.get("alias"), url)
                reads.append((url, "large_content"))
            elif "status" not in page and isinstance(page.get("markdown"), str) and page["markdown"].strip():
                self._remember(result["session_id"], page.get("alias"), url)
                reads.append((url, "ok"))
            else:
                reads.append((url, "failed"))
        return reads

    def offload_pages(self, result: dict) -> list[tuple[str | None, str]]:
        """source_scraped_at names each page or document used in this turn, including on continuation."""
        if result.get("pending_id"):
            return [(None, "pending")]
        if not isinstance(result.get("result"), str) or not result["result"].strip():
            return [(None, "failed")]
        scraped = result.get("source_scraped_at", {})
        redirects = result.get("source_redirected_to", {})
        unavailable = result.get("unavailable_sources", [])
        if not isinstance(scraped, dict) or not isinstance(redirects, dict) or not isinstance(unavailable, list):
            return [(None, "failed")]
        reads = []
        for source, timestamp in scraped.items():
            if source in unavailable or not parse_iso_date(timestamp):
                continue
            url = redirects.get(source) or self._aliases.get((result["session_id"], source), source)
            if url_key(url):
                reads.append((url, "ok"))
        # Media and follow-ups may have no new URL. They can still use a source already observed by search.
        return reads or [(None, "no_new_url")]
