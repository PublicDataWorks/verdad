"""Stage 3 with local Gemini turns and MCP responses. No external services."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from google.genai.types import Candidate, Content, FunctionCall, GenerateContentResponse, Part
from mcp.types import CallToolResult, TextContent

from processing_pipeline.constants import GeminiModel
from processing_pipeline.stage_3 import executors, flows, rozio
from processing_pipeline.stage_3.executors import ObservedToolOutput, Stage3Executor
from src.scripts import evaluate_prompt

ARTICLE = "https://news.example/2026/article"
PDF = "https://court.example/docs/transcript.pdf"
INVENTED = "https://fabricated.example/article"
WHEN = "2026-03-24T10:00:00Z"


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("STAGE3_WEB_PROVIDER", "rozio")
    monkeypatch.setenv("ROZIO_API_KEY", "fixture-key")
    monkeypatch.setenv("JINA_API_KEY", "unused")
    monkeypatch.delenv("SEARXNG_URL", raising=False)


@pytest.fixture
def mcp(monkeypatch):
    session = AsyncMock()
    connect = MagicMock()
    connect.return_value.__aenter__.return_value = session
    monkeypatch.setattr(rozio, "connect", connect)
    return session


def structured(**fields):
    return CallToolResult(content=[], structuredContent={"session_id": "browser123", **fields})


def offload(**fields):
    payload = {"session_id": "browser123", "thread_id": "real-thread", **fields}
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])


@pytest.mark.parametrize("provider", [None, "", "searxng"])
def test_keys_alone_leave_existing_tools_available(monkeypatch, provider):
    if provider is not None:
        monkeypatch.setenv("STAGE3_WEB_PROVIDER", provider)
    monkeypatch.setenv("ROZIO_API_KEY", "unused")
    monkeypatch.setenv("JINA_API_KEY", "configured")
    assert set(executors.offered_tools()) == {"searxng_web_search", "web_url_read", "jina_web_search"}


@pytest.mark.parametrize("provider,field", [("other", "STAGE3_WEB_PROVIDER"), ("rozio", "ROZIO_API_KEY")])
def test_bad_configuration_stops_before_claim_or_evaluation(monkeypatch, provider, field, capsys):
    monkeypatch.setenv("STAGE3_WEB_PROVIDER", provider)
    monkeypatch.setenv("ROZIO_API_KEY", "  ")
    with patch.object(flows.boto3, "client") as storage, pytest.raises(ValueError, match=field):
        asyncio.run(flows.in_depth_analysis(None, True, False))
    storage.assert_not_called()
    assert evaluate_prompt.main(["--snippet-ids", "one"]) == evaluate_prompt.MISSING_ENV_EXIT_CODE
    assert field in capsys.readouterr().err


def test_eval_requires_only_the_selected_provider(enabled):
    evaluate_prompt.check_env(("SEARXNG_URL",))
    with pytest.raises(ValueError, match="PARALLEL_API_KEY"):
        with patch.dict("os.environ", {"PARALLEL_API_KEY": ""}):
            evaluate_prompt.check_env(("SEARXNG_URL", "PARALLEL_API_KEY"))


def turn(part):
    return GenerateContentResponse(candidates=[Candidate(content=Content(role="model", parts=[part]))])


def tool(name, **args):
    return turn(Part(function_call=FunctionCall(name=name, args=args)))


def test_executor_scopes_tools_cache_dates_and_evidence_to_the_analysis(enabled, mcp, capsys):
    mcp.call_tool.side_effect = [
        structured(results=[{"alias": "url_1", "url": ARTICLE, "date": "2026-03-23"}, {"alias": "url_2"}]),
        structured(pages=[{"alias": "url_2", "url": PDF, "status": "large_content"}]),
        offload(pending_id="pending-a"),
        offload(pending_id="pending-b"),
        offload(result=f"Page 92. See {INVENTED}", source_scraped_at={"url_2": WHEN}),
    ]
    client = MagicMock()
    client.files.upload.return_value = SimpleNamespace(
        name="clip", state=SimpleNamespace(name="ACTIVE"), uri="https://files.example/clip", mime_type="audio/mpeg"
    )
    client.aio.models.generate_content = AsyncMock(
        side_effect=[
            tool("search", query="court"),
            tool("web_url_read", url="url_2", session_id="s1"),
            tool("rozio_offload", sources=["url_2"], info_goal="Who said it?", session_id="s1"),
            turn(Part.from_text(text="answer")),
        ]
    )
    results = [{"url": url, "relevance_to_claim": "contradicts_claim"} for url in (ARTICLE, PDF, INVENTED)]
    output = {
        "confidence_scores": {"overall": 97, "verification_status": "verified_false"},
        "verification_evidence": {"searches_performed": [{"results": results}]},
    }
    prompt = {"system_instruction": "Use searxng_web_search.", "user_prompt": "Check with web_url_read."}
    with (
        patch.object(Stage3Executor, "_Stage3Executor__validate_with_pydantic", return_value=output),
        patch.object(executors.prompt_cache, "shared_cache", return_value="cachedContents/1") as cache,
    ):
        result = asyncio.run(
            Stage3Executor.run_async(
                client, GeminiModel.GEMINI_3_8_FLASH, "clip.mp3", {"note": "web_url_read"}, prompt, cache_prompt=True
            )
        )
    _, _, system, fixed, tools = cache.call_args.args
    assert "rozio_search" in system and "rozio_offload" in system and "searxng" not in system
    assert fixed == "Check with rozio_open." and prompt["user_prompt"] == "Check with web_url_read."
    assert [d.name for d in tools[0].function_declarations] == list(rozio.TOOLS)
    first, *_, last = client.aio.models.generate_content.await_args_list
    assert first.kwargs["config"].cached_content == "cachedContents/1"
    assert "web_url_read" in first.kwargs["contents"][0].parts[0].text
    assert mcp.call_tool.await_args_list == [
        call("search", arguments={"query": "court", "mode": "web", "locale": "en-US"}),
        call("open", arguments={"pages": ["url_2"], "session_id": "browser123"}),
        call("offload", arguments={"sources": ["url_2"], "info_goal": "Who said it?", "session_id": "browser123"}),
        call("offload", arguments={"pending_id": "pending-a"}),
        call("offload", arguments={"pending_id": "pending-b"}),
    ]
    metadata = json.loads(result["grounding_metadata"])
    article, pdf, fake = metadata["searches_performed"][0]["results"]
    assert article["publication_date"] == "2026-03-23" and article["publication_date_source"] == "tool"
    assert pdf["url_observed_in_tools"] and not pdf.get("publication_date")
    assert not fake["url_observed_in_tools"]
    assert metadata["tool_usage"] == {
        "calls": {"rozio_search": 1, "rozio_open": 1, "rozio_offload": 1},
        "sources_by_tool": {"rozio_search": 1},
    }
    client.files.delete.assert_called_once_with(name="clip")
    emitted = str(last.kwargs) + capsys.readouterr().out + result["grounding_metadata"]
    assert not any(token in emitted for token in ("fixture-key", "browser123", "pending-a", "real-thread"))


def test_aliases_do_not_cross_searches_or_analyses(enabled, mcp):
    mcp.call_tool.side_effect = [
        structured(results=[{"alias": "url_1", "url": PDF}]),
        structured(session_id="browser456", results=[{"alias": "url_1", "url": ARTICLE}]),
        offload(
            result="Source text",
            source_scraped_at={"url_1": WHEN, "url_2": WHEN, INVENTED: WHEN},
            source_redirected_to={"url_2": ARTICLE},
            unavailable_sources=[INVENTED],
        ),
        offload(result="Follow-up"),
    ]
    tools = executors.offered_tools()
    first = asyncio.run(tools["rozio_search"]("first"))
    second = asyncio.run(tools["rozio_search"]("second"))
    assert first["session_id"] != second["session_id"]
    result = asyncio.run(tools["rozio_offload"]("question", ["url_1", "url_2", INVENTED], first["session_id"]))
    assert result["urls"] == [PDF, ARTICLE]
    followup = asyncio.run(tools["rozio_offload"]("again", thread_id=result["thread_id"]))
    assert followup["urls"] == []
    mcp.call_tool.assert_awaited_with("offload", arguments={"info_goal": "again", "thread_id": "real-thread"})
    other = executors.offered_tools()
    assert asyncio.run(other["rozio_open"]("url_1", first["session_id"]))["failed"]
    assert asyncio.run(other["rozio_offload"]("again", thread_id=result["thread_id"]))["failed"]
    assert mcp.call_tool.await_count == 4


def test_failed_pending_and_large_pages_never_count_as_read(mcp):
    reader = rozio.Rozio("key")
    mcp.call_tool.side_effect = [
        structured(pages=[{"url": ARTICLE, "error": {"code": "target_blocked"}}]),
        structured(pages=[{"url": ARTICLE, "markdown": "   "}]),
        structured(pages=[{"url": ARTICLE, "status": "large_content", "alias": "url_1"}]),
        structured(pending_id="job"),
        structured(pages=[{"url": PDF, "alias": "url_2", "markdown": f"See {INVENTED}"}]),
    ]
    seen = ObservedToolOutput()
    for _ in range(4):
        seen.record("rozio_open", asyncio.run(reader.rozio_open(ARTICLE)))
    assert seen.urls == {"court.example/docs/transcript.pdf"}
    assert not seen.dates
    mcp.call_tool.assert_awaited_with("open", arguments={"pending_id": "job"})


def test_only_explicit_short_rate_limit_retries_once(mcp):
    limited = CallToolResult(
        content=[], isError=True, structuredContent={"error": {"code": "rate_limit_exceeded", "retry_in": 2}}
    )
    mcp.call_tool.side_effect = [limited, limited, TimeoutError("sensitive"), structured(results=[])]
    reader = rozio.Rozio("key")
    with patch.object(rozio.asyncio, "sleep", new_callable=AsyncMock) as sleep:
        failure = asyncio.run(reader.rozio_search("query"))
        sleep.assert_awaited_once_with(2)
    assert failure["failed"] and not failure["results"]
    timed_out = asyncio.run(reader.rozio_open(ARTICLE))
    assert timed_out["failed"] and "sensitive" not in str(timed_out)
    assert "failed" not in asyncio.run(reader.rozio_search("empty"))
    assert mcp.call_tool.await_count == 4


def test_bad_results_and_mismatched_sessions_cannot_add_evidence(mcp):
    reader = rozio.Rozio("key")
    mcp.call_tool.side_effect = [
        structured(results=[]),
        structured(session_id="different", pages=[{"url": INVENTED, "markdown": "wrong browser"}]),
        structured(results=[None]),
        structured(pages=[]),
        offload(result="  ", source_scraped_at={INVENTED: WHEN}),
        offload(result="claim", source_scraped_at=[INVENTED]),
        offload(error={"code": "content_unavailable"}),
    ]
    session = asyncio.run(reader.rozio_search("query"))["session_id"]
    assert asyncio.run(reader.rozio_open("url_1", session))["failed"]
    assert asyncio.run(reader.rozio_search("query"))["failed"]
    assert asyncio.run(reader.rozio_open(ARTICLE))["failed"]
    for _ in range(3):
        response = asyncio.run(reader.rozio_offload("question", [PDF]))
        assert response["failed"] and not response.get("urls")


def test_pending_work_is_bounded_even_when_it_never_completes(mcp):
    mcp.call_tool.return_value = structured(pending_id="still-pending")
    result = asyncio.run(rozio.Rozio("key").rozio_open(PDF))
    assert result["failed"] and "url" not in result
    assert mcp.call_tool.await_count == 4
    assert all(c.kwargs["arguments"] == {"pending_id": "still-pending"} for c in mcp.call_tool.await_args_list[1:])


def test_real_mcp_client_authenticates_and_closes_without_network():
    import httpx

    methods = []

    def respond(request):
        assert request.url == rozio.ENDPOINT and request.headers["authorization"] == "Bearer fixture-key"
        body = json.loads(request.content)
        methods.append(body["method"])
        if body["method"] == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "local", "version": "1"},
            }
        elif body["method"] == "notifications/initialized":
            return httpx.Response(202)
        elif body["method"] == "tools/list":
            result = {"tools": [{"name": "search", "inputSchema": {"type": "object"}}]}
        else:
            assert body["method"] == "tools/call" and body["params"]["name"] == "search"
            result = {"content": [], "structuredContent": {"session_id": "real", "results": [{"url": ARTICLE}]}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    transport = httpx.MockTransport(respond)
    original = httpx.AsyncClient
    clients = []

    def create(**kwargs):
        clients.append(original(transport=transport, **kwargs))
        return clients[-1]

    with patch.object(httpx, "AsyncClient", create):
        result = asyncio.run(rozio.Rozio("fixture-key").rozio_search("query"))
    assert result["results"][0]["url"] == ARTICLE and result["session_id"] != "real"
    assert methods.count("tools/call") == 1
    assert clients[0].is_closed
