import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from google.adk.tools.mcp_tool.mcp_tool import McpTool
from mcp.types import Tool

from processing_pipeline.stage_3.web_tools import READ_MAX_CHARS
from processing_pipeline.stage_4 import read_fallback
from processing_pipeline.stage_4.gemini_mcp_toolset import GeminiSafeMcpTool
from processing_pipeline.stage_4.tool_record import READ_TOOL, SEARCH_TOOL, Stage4ToolRecord

URL = "https://apnews.com/article/x"


def _mcp(text, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


REFUSED = _mcp("🚫 Access Error: 403 Forbidden", is_error=True)
EMPTY = _mcp(f"📄 Content Warning: Page fetched but appears empty after conversion ({URL}).")
RESET = ConnectionError("connection reset")


@pytest.fixture(autouse=True)
def jina_key(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "test-key")


def call(mcp_answer, args=None, jina_answer="AP text", tool_name=READ_TOOL):
    """Run the tool once; an exception given as an answer is raised by that reader."""
    tool = GeminiSafeMcpTool(
        mcp_tool=Tool(name=tool_name, description="d", inputSchema={"type": "object"}),
        mcp_session_manager=Mock(),
        int_enum_paths={},
    )
    jina_read = AsyncMock(side_effect=[jina_answer])
    with (
        patch.object(McpTool, "run_async", AsyncMock(side_effect=[mcp_answer])),
        patch.object(read_fallback, "jina_read", jina_read),
    ):
        result = asyncio.run(tool.run_async(args=args or {"url": URL}, tool_context=Mock()))
    return result, jina_read


@pytest.mark.parametrize("mcp_answer", [REFUSED, EMPTY, RESET], ids=["refused", "empty page", "raised"])
def test_failed_read_returns_the_jina_text_and_counts_as_read(mcp_answer):
    result, jina_read = call(mcp_answer)

    assert result == _mcp("AP text")
    jina_read.assert_awaited_once_with(URL)
    record = Stage4ToolRecord()
    record.record(READ_TOOL, {"url": URL}, result)
    assert record.fetches == [{"url": URL, "status": "ok"}]


def test_working_read_does_not_call_jina():
    page = _mcp("# Article\n\nBody")
    result, jina_read = call(page)

    assert result == page
    jina_read.assert_not_awaited()


def test_without_a_jina_key_the_failure_stands(monkeypatch):
    monkeypatch.delenv("JINA_API_KEY")

    result, jina_read = call(REFUSED)
    assert result == REFUSED
    jina_read.assert_not_awaited()
    with pytest.raises(ConnectionError):
        call(RESET)


def test_when_jina_fails_too_the_site_failure_stands():
    result, _ = call(REFUSED, jina_answer=ValueError("Jina reader returned no text"))
    assert result == REFUSED
    with pytest.raises(ConnectionError):
        call(RESET, jina_answer=ValueError("Jina reader returned no text"))


@pytest.mark.parametrize(
    "extra", [{"startChar": 5000}, {"section": "History"}, {"paragraphRange": "3-5"}, {"readHeadings": True}]
)
def test_no_fallback_for_a_continuation_or_filtered_read(extra):
    result, jina_read = call(REFUSED, args={"url": URL, **extra})

    assert result == REFUSED
    jina_read.assert_not_awaited()


def test_a_filter_left_at_its_default_still_falls_back():
    result, _ = call(REFUSED, args={"url": URL, "startChar": 0, "readHeadings": False})

    assert result == _mcp("AP text")


@pytest.mark.parametrize("max_length, length", [(5, 5), (5.0, 5), (None, READ_MAX_CHARS), (-3, READ_MAX_CHARS)])
def test_jina_text_is_cut_at_max_length_or_the_stage_3_default_with_a_notice(max_length, length):
    long_text = "a" * (READ_MAX_CHARS + 10)

    result, _ = call(REFUSED, args={"url": URL, "maxLength": max_length}, jina_answer=long_text)

    notice = f"\n\n[Cut: the first {length:,} of 100,010 characters of this page]"
    assert result["content"][0]["text"] == "a" * length + notice


def test_jina_text_at_the_cap_has_no_notice():
    result, _ = call(REFUSED, args={"url": URL, "maxLength": len("AP text")})

    assert result == _mcp("AP text")


def test_failed_search_does_not_call_jina():
    result, jina_read = call(REFUSED, args={"query": "q"}, tool_name=SEARCH_TOOL)

    assert result == REFUSED
    jina_read.assert_not_awaited()
