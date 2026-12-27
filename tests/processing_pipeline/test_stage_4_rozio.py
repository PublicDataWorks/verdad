import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from processing_pipeline.constants import GeminiModel
from processing_pipeline.stage_4.agents import build_review_pipeline, force_first_search
from processing_pipeline.stage_4.citation_check import check_stage_4_citations
from processing_pipeline.stage_4.constants import OBSERVED_URLS_STATE_KEY, Stage4SubStage
from processing_pipeline.stage_4.evidence import stage_4_evidence
from processing_pipeline.stage_4.flows import analysis_review
from processing_pipeline.stage_4.gemini_mcp_toolset import GeminiSafeMcpToolset
from processing_pipeline.stage_4.rozio import RozioToolset
from processing_pipeline.stage_4.tool_record import Stage4ToolRecord, ToolRecordPlugin

PROMPT = "Use `searxng_web_search` and `web_url_read`. Return an evidence block. {analysis_json}"
PROMPTS = {stage.value: {"system_instruction": PROMPT} for stage in Stage4SubStage}
ARTICLE = "https://news.example/2026/report"
PDF = "https://court.example/docs/transcript.pdf"
INVENTED = "https://fake.example/bogus/source"
SESSION = "0123456789"
PENDING = "p_0123456789abc"
THREAD = "t_0123456789abcdef0123456789abcdef"
WHEN = "2026-03-24T10:00:00Z"


@pytest.mark.parametrize("provider", [None, "", "searxng"])
def test_default_keeps_existing_tools_and_prompt_even_with_a_key(monkeypatch, provider):
    if provider is not None:
        monkeypatch.setenv("STAGE4_WEB_PROVIDER", provider)
    monkeypatch.setenv("ROZIO_API_KEY", "unused")
    pipeline, toolset = build_review_pipeline(PROMPTS, GeminiModel.GEMINI_3_8_FLASH)
    web = pipeline.sub_agents[0].sub_agents[1]
    assert isinstance(toolset, GeminiSafeMcpToolset)
    assert web.tools == [toolset]
    assert web.instruction == PROMPT
    assert web.before_model_callback is force_first_search


@pytest.mark.parametrize("provider, missing", [("unknown", "STAGE4_WEB_PROVIDER"), ("rozio", "ROZIO_API_KEY")])
def test_bad_configuration_fails_before_claiming_work(monkeypatch, provider, missing):
    monkeypatch.setenv("STAGE4_WEB_PROVIDER", provider)
    monkeypatch.setenv("ROZIO_API_KEY", "  ")
    with patch("processing_pipeline.stage_4.flows.SupabaseClient") as db:
        with pytest.raises(ValueError, match=missing):
            asyncio.run(analysis_review(snippet_ids=None, repeat=False))
        db.assert_not_called()


def test_only_the_web_agent_switches_and_its_first_turn_must_search(monkeypatch):
    monkeypatch.setenv("STAGE4_WEB_PROVIDER", "rozio")
    monkeypatch.setenv("ROZIO_API_KEY", "fixture-key")
    pipeline, toolset = build_review_pipeline(PROMPTS, GeminiModel.GEMINI_3_8_FLASH)
    research, reviewer = pipeline.sub_agents
    kb, web = research.sub_agents
    assert isinstance(toolset, RozioToolset)
    assert toolset._connection_params.url == "https://api.rozio.com/mcp"
    assert toolset._connection_params.headers == {"Authorization": "Bearer fixture-key"}
    assert web.tools == [toolset]
    assert kb.instruction == reviewer.instruction == PROMPTS["web_researcher"]["system_instruction"] == PROMPT
    assert "searxng_web_search" not in web.instruction and "web_url_read" not in web.instruction
    assert all(word in web.instruction for word in ("search", "open", "offload", "{analysis_json}", "pending_id"))
    request = LlmRequest(contents=[])
    web.before_model_callback(callback_context=None, llm_request=request)
    config = request.config.tool_config.function_calling_config
    assert config.mode == types.FunctionCallingConfigMode.ANY
    assert config.allowed_function_names == ["search"]
    response = types.Part.from_function_response(name="search", response={"results": []})
    later = LlmRequest(contents=[types.Content(parts=[response])])
    web.before_model_callback(callback_context=None, llm_request=later)
    assert later.config.tool_config is None


def _toolset():
    tools = [
        Tool(name=name, inputSchema={"type": "object", "properties": {arg: {"type": "string"} for arg in args}})
        for name, args in [("search", ["query"]), ("open", ["pages", "images"]), ("offload", ["sources"]), ("nav", [])]
    ]
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(tools=tools)
    toolset = RozioToolset("fixture-key")
    toolset._mcp_session_manager = AsyncMock()
    toolset._mcp_session_manager.create_session.return_value = session
    return toolset, session


def _structured(**payload):
    return CallToolResult(content=[], structuredContent={"session_id": SESSION, **payload})


def _text(**payload):
    block = TextContent(type="text", text=json.dumps({"session_id": SESSION, **payload}))
    return CallToolResult(content=[block])


def test_mcp_results_reach_the_evidence_gate_and_only_original_urls_count():
    toolset, session = _toolset()
    session.call_tool.side_effect = [
        _structured(results=[{"alias": "url_1", "url": ARTICLE}, {"alias": "url_2"}]),
        _structured(pages=[{"alias": "url_2", "url": PDF, "status": "large_content"}]),
        _text(pending_id=PENDING),
        _text(thread_id=THREAD, result=f"See {INVENTED}", source_scraped_at={"url_2": WHEN}),
    ]
    plugin = ToolRecordPlugin()
    context = Mock(state={})

    async def research():
        tools = {tool.name: tool for tool in await toolset.get_tools()}
        assert set(tools) == {"search", "open", "offload"}
        assert "images" not in tools["open"].raw_mcp_tool.inputSchema["properties"]
        await toolset.get_tools()
        session.list_tools.assert_awaited_once()

        async def call(name, **args):
            tool = tools[name]
            result = await tool.run_async(args=args, tool_context=context)
            await plugin.after_tool_callback(tool=tool, tool_args=args, tool_context=context, result=result)
            return result

        hits = await call("search", query="ruling")
        page = await call("open", pages=["url_2"], session_id=hits["session_id"])
        job = await call("offload", sources=["url_2"], info_goal="Which page?", session_id=page["session_id"])
        assert context.state[OBSERVED_URLS_STATE_KEY] == ["news.example/2026/report"]
        await call("offload", pending_id=job["pending_id"])
        session.call_tool.assert_awaited_with("offload", arguments={"pending_id": PENDING})

    asyncio.run(research())
    record = plugin.record.to_dict()
    assert (
        record["observed_urls"]
        == context.state[OBSERVED_URLS_STATE_KEY]
        == ["court.example/docs/transcript.pdf", "news.example/2026/report"]
    )
    assert [f["status"] for f in record["fetches"]] == ["large_content", "pending", "ok"]
    evidence = {"results": [{"url": url, "relevance_to_claim": "contradicts_claim"} for url in (PDF, INVENTED)]}
    metadata = json.dumps(
        {"stage_4_tool_record": record, "web_research": "```evidence\n" + json.dumps(evidence) + "\n```"}
    )
    _, stored = stage_4_evidence(metadata, None)
    assert [r["url_observed_in_tools"] for r in stored["results"]] == [True, False]
    assert stored["admissible_contradicting"]
    _, check = check_stage_4_citations({"summary": {"english": f"{PDF} and {INVENTED}"}}, metadata, None)
    assert check["unobserved"] == [INVENTED]
    assert check["retrieval"]["pages_read"] == 1


def test_partial_open_only_counts_pages_delivered_with_content():
    record = Stage4ToolRecord()
    record.record(
        "open",
        {"pages": [INVENTED]},
        {
            "session_id": SESSION,
            "pending_id": PENDING,
            "pages": [
                {"url": PDF, "markdown": f"See {INVENTED}", "redirected_from": INVENTED},
                {"url": INVENTED, "error": {"code": "target_unreachable"}},
                {"url": INVENTED, "markdown": " "},
                {"url": INVENTED, "status": "in_progress"},
            ],
        },
    )
    assert record.observed == {"court.example/docs/transcript.pdf"}
    assert [f["status"] for f in record.fetches] == ["ok", "failed", "failed", "pending"]


def test_offload_resolves_only_attested_sources_in_their_own_session():
    record = Stage4ToolRecord()
    for session, url in [(SESSION, PDF), ("abcdefghjk", INVENTED)]:
        record.record(
            "open", {}, {"session_id": session, "pages": [{"alias": "url_1", "url": url, "status": "large_content"}]}
        )
    record.record(
        "offload",
        {},
        {
            "session_id": SESSION,
            "thread_id": THREAD,
            "result": "passage",
            "source_scraped_at": {"url_1": WHEN, "url_2": WHEN, "url_3": WHEN},
            "source_redirected_to": {"url_2": ARTICLE},
            "unavailable_sources": [INVENTED],
        },
    )
    assert record.observed == {"court.example/docs/transcript.pdf", "news.example/2026/report"}


def test_failed_empty_and_unverifiable_results_cannot_establish_a_citation():
    record = Stage4ToolRecord()
    record.record("search", {}, {"session_id": SESSION, "results": []})
    record.record("search", {}, {"error": "quota"})
    record.record("open", {"pages": [INVENTED]}, None, failed=True)
    record.record("offload", {"sources": [INVENTED]}, {"session_id": SESSION, "result": INVENTED})
    record.record(
        "offload", {}, {"session_id": SESSION, "error": {"code": "timeout"}, "source_scraped_at": {INVENTED: WHEN}}
    )
    assert [s["status"] for s in record.searches] == ["no_results", "failed"]
    assert record.observed == set()
    assert not any(f["status"] == "ok" for f in record.fetches)


def test_does_not_send_handles_from_another_review():
    toolset, session = _toolset()
    for args in ({"session_id": SESSION}, {"pending_id": PENDING}, {"thread_id": THREAD}):
        assert "error" in asyncio.run(toolset.call("offload", args))
    session.call_tool.assert_not_awaited()


def test_rate_limit_retries_once_but_timeout_does_not_replay_the_call():
    toolset, session = _toolset()
    limited = CallToolResult(
        content=[], isError=True, structuredContent={"error": {"code": "rate_limit_exceeded", "retry_in": 3}}
    )
    session.call_tool.side_effect = [limited, limited, TimeoutError("sensitive details")]
    with patch("processing_pipeline.stage_4.rozio.asyncio.sleep", new=AsyncMock()) as sleep:
        assert "error" in asyncio.run(toolset.call("search", {"query": "q"}))
        sleep.assert_awaited_once_with(3)
    with pytest.raises(RuntimeError, match="TimeoutError") as error:
        asyncio.run(toolset.call("open", {"pages": [ARTICLE]}))
    assert "sensitive details" not in str(error.value)
    assert session.call_tool.await_count == 3


def test_calls_are_serial_within_one_review_and_followups_use_its_thread():
    toolset, session = _toolset()
    active = 0

    async def execute(name, arguments):
        nonlocal active
        active += 1
        await asyncio.sleep(0)
        assert active == 1
        active -= 1
        if name == "offload":
            return _text(thread_id=THREAD, result="Passage")
        return _structured(results=[])

    async def research():
        session.call_tool.side_effect = execute
        await asyncio.gather(*(toolset.call("search", {"query": q}) for q in ["one", "two", "three"]))
        answer = await toolset.call("offload", {"sources": [PDF], "info_goal": "Where?"})
        follow_up = {"thread_id": answer["thread_id"], "info_goal": "When?"}
        await toolset.call("offload", follow_up)
        session.call_tool.assert_awaited_with("offload", arguments=follow_up)
        assert "error" in await toolset.call("open", {"images": ["img_1"]})
        assert session.call_tool.await_count == 5

    asyncio.run(research())


def test_no_fallback_when_discovery_fails_or_a_required_tool_is_missing():
    toolset, session = _toolset()
    session.list_tools.return_value = ListToolsResult(tools=[])
    with pytest.raises(RuntimeError, match="search, open and offload"):
        asyncio.run(toolset.get_tools())
    session.list_tools.side_effect = ConnectionError("credential details")
    with pytest.raises(ConnectionError, match="ROZIO_API_KEY") as error:
        asyncio.run(toolset.get_tools())
    assert "credential details" not in str(error.value)


def test_errors_and_malformed_mcp_responses_do_not_supply_evidence():
    toolset, session = _toolset()
    session.call_tool.side_effect = [
        CallToolResult(content=[TextContent(type="text", text="rate_limit_exceeded: try later")], isError=True),
        CallToolResult(content=[TextContent(type="text", text="invalid JSON")]),
        CallToolResult(content=[]),
    ]
    assert "error" in asyncio.run(toolset.call("offload", {"sources": [PDF], "info_goal": "Where?"}))
    with pytest.raises(RuntimeError, match="JSONDecodeError"):
        asyncio.run(toolset.call("offload", {}))
    with pytest.raises(RuntimeError, match="ValueError"):
        asyncio.run(toolset.call("search", {}))
    assert session.call_tool.await_count == 3


def test_structured_search_sources_exclude_generated_text_and_aliases_without_urls():
    record = Stage4ToolRecord()
    record.record(
        "search",
        {"query": "q"},
        {
            "session_id": SESSION,
            "results": [
                {"source_url": ARTICLE, "source_alias": "vid_1", "snippet": INVENTED},
                {"alias": "url_2", "title": INVENTED},
                {"alias": "url_3", "url": PDF, "sitelinks": [{"url": ARTICLE}]},
            ],
            "answer_box": {"text": INVENTED, "url": "https://wire.example/article"},
            "knowledge_graph": {"description": INVENTED, "website": "https://court.example/news"},
        },
    )
    assert record.searches[0]["urls"] == [ARTICLE, PDF, "https://wire.example/article", "https://court.example/news"]
    assert record.searches[0]["status"] == "results_found"


def test_offload_requires_a_successful_document_read_even_for_direct_urls():
    record = Stage4ToolRecord()
    result = {
        "session_id": SESSION,
        "thread_id": THREAD,
        "result": "Text from the first source only",
        "source_scraped_at": {ARTICLE: WHEN, PDF: "invalid", INVENTED: WHEN},
        "unavailable_sources": [INVENTED],
    }
    record.record("offload", {}, result)
    assert record.observed == {"news.example/2026/report"}
    record.record("offload", {}, {**result, "source_scraped_at": [PDF]})
    assert record.fetches[-1]["status"] == "failed"
