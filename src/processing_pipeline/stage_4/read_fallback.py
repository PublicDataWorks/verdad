from processing_pipeline.stage_3.web_tools import READ_MAX_CHARS, jina_read, jina_search_available

# startChar, section, paragraphRange and readHeadings address the markdown of mcp-searxng's own read
_PLAIN_READ_ARGS = {"url", "maxLength"}


async def jina_read_result(args: dict) -> dict | None:
    """The page as an MCP text result through Jina's reader; None when it does not apply or Jina fails too."""
    url = args.get("url")
    if not url or not jina_search_available() or any(v for k, v in args.items() if k not in _PLAIN_READ_ARGS):
        return None
    try:
        text = await jina_read(url)
    except Exception as e:
        print(f"  [read_fallback] Jina reader failed for {url!r}: {type(e).__name__}: {e}")
        return None
    print(f"  [read_fallback] web_url_read used the Jina reader for {url!r}")
    max_length = args.get("maxLength")  # a JSON number: can arrive as a float
    limit = int(max_length) if isinstance(max_length, (int, float)) and max_length >= 1 else READ_MAX_CHARS
    shown = text[:limit]
    if len(text) > limit:
        shown += f"\n\n[Cut: the first {limit:,} of {len(text):,} characters of this page]"
    return {"content": [{"type": "text", "text": shown}], "isError": False}
