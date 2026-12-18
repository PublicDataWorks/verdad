"""Stage 3 executor: the explicit tool-calling loop must survive hallucinated tool names.

With the SDK's automatic function calling, a request for a tool that does not exist
(``search``, ``run``, ``call``...) escaped as a bare ``KeyError`` and failed the analysis.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from google.genai import errors
from google.genai.types import (
    Candidate,
    Content,
    FunctionCall,
    FunctionCallingConfigMode,
    GenerateContentResponse,
    GenerateContentResponseUsageMetadata,
    Part,
    ServiceTier,
)

from processing_pipeline.constants import GeminiModel
from processing_pipeline.gemini_retry import FLEX_HTTP_OPTIONS, GEMINI_HTTP_OPTIONS
from processing_pipeline.model_config import Stage3FlexOptions
from processing_pipeline.stage_3 import executors
from processing_pipeline.stage_3.executors import Stage3Executor
from processing_pipeline.stage_3.models import cited_url_keys

analyze = Stage3Executor._Stage3Executor__analyze_with_web_search


def model_turn(*parts):
    return GenerateContentResponse(candidates=[Candidate(content=Content(role="model", parts=list(parts)))])


def tool_call(name, **args):
    return Part(function_call=FunctionCall(name=name, args=args))


def uploaded_file():
    return SimpleNamespace(uri="https://files.example/abc", mime_type="audio/mpeg", name="files/abc")


def fake_client(*turns):
    client = Mock()
    client.aio.models.generate_content = AsyncMock(side_effect=list(turns))
    return client


def run(client, **kwargs):
    return asyncio.run(
        analyze(
            gemini_client=client,
            model_name=GeminiModel.GEMINI_2_5_PRO,
            uploaded_audio_file=uploaded_file(),
            user_prompt="analyze this",
            system_instruction="be careful",
            **kwargs,
        )
    )


def function_responses(call):
    """The function-response parts the executor sent back in ``call`` (the SDK call after a tool round)."""
    return [p.function_response for p in call.kwargs["contents"][-1].parts]


def test_unknown_tool_name_is_reported_to_the_model_instead_of_raising():
    client = fake_client(
        model_turn(tool_call("run", cmd="ls")),
        model_turn(Part.from_text(text='{"final": true}')),
    )

    text, thoughts, usage, _ = run(client)

    assert text == '{"final": true}'
    assert client.aio.models.generate_content.await_count == 2
    second = client.aio.models.generate_content.await_args_list[1]
    (response,) = function_responses(second)
    assert response.name == "run"
    assert "Unknown tool 'run'" in response.response["error"]
    assert "searxng_web_search, web_url_read" in response.response["error"]
    # The model's own turn is echoed back before the tool responses, as the API requires.
    assert second.kwargs["contents"][-2].parts[0].function_call.name == "run"


@pytest.mark.parametrize(
    ("name", "args", "target"),
    [
        ("call", {"query": "who said it"}, "searxng_web_search"),
        ("search", {"query": "who said it", "pageno": 2.0}, "searxng_web_search"),
        ("searxxng_web_search", {"query": "who said it"}, "searxng_web_search"),
        ("run", {"url": "https://reuters.com/a"}, "web_url_read"),
    ],
)
def test_unknown_tool_name_with_known_arguments_runs_the_matching_tool(monkeypatch, name, args, target):
    seen = {}

    async def fake_tool(**kwargs) -> dict:
        seen.update(kwargs)
        return {"results": [{"url": "https://apnews.com/a"}]} if "query" in kwargs else {"url": kwargs["url"]}

    monkeypatch.setitem(executors.WEB_TOOLS, target, fake_tool)
    client = fake_client(model_turn(tool_call(name, **args)), model_turn(Part.from_text(text="done")))

    _, _, _, observed = run(client)

    assert seen == {key: int(value) if isinstance(value, float) else value for key, value in args.items()}
    (response,) = function_responses(client.aio.models.generate_content.await_args_list[1])
    assert response.name == name
    assert "result" in response.response
    assert observed.urls == ({"apnews.com/a"} if target == "searxng_web_search" else {"reuters.com/a"})


def test_known_tool_is_invoked_with_integer_coerced_args(monkeypatch):
    seen = {}

    async def fake_search(query: str, pageno: int = 1) -> dict:
        seen.update(query=query, pageno=pageno)
        return {"query": query, "results": []}

    monkeypatch.setitem(executors.WEB_TOOLS, "searxng_web_search", fake_search)
    client = fake_client(
        model_turn(tool_call("searxng_web_search", query="q", pageno=2.0)),
        model_turn(Part.from_text(text="done")),
    )

    text, _, _, _ = run(client)

    assert text == "done"
    assert seen == {"query": "q", "pageno": 2}
    (response,) = function_responses(client.aio.models.generate_content.await_args_list[1])
    assert response.response == {"result": {"query": "q", "results": []}}


def test_every_tool_call_is_logged_with_its_outcome(monkeypatch, capsys):
    async def fake_search(query: str) -> dict:
        return {"query": query, "results": [{"url": "https://a.com"}, {"url": "https://b.com"}]}

    async def fake_read(url: str) -> dict:
        if "down" in url:
            return {"url": url, "failed": True, "error": "404", "content": ""}
        return {"url": url, "content": "hello"}

    monkeypatch.setitem(executors.WEB_TOOLS, "searxng_web_search", fake_search)
    monkeypatch.setitem(executors.WEB_TOOLS, "web_url_read", fake_read)
    client = fake_client(
        model_turn(
            tool_call("searxng_web_search", query="q"),
            tool_call("web_url_read", url="https://up.com"),
            tool_call("web_url_read", url="https://down.com"),
            tool_call("web_url_read", nope=1),
            tool_call("run", cmd="ls"),
        ),
        model_turn(Part.from_text(text="done")),
    )

    run(client)

    out = capsys.readouterr().out
    assert "Tool call searxng_web_search {'query': 'q'}: 2 results" in out
    assert "Tool call web_url_read {'url': 'https://up.com'}: 5 chars" in out
    assert "Tool call web_url_read {'url': 'https://down.com'}: failed 404" in out
    assert "Tool call web_url_read {'nope': 1}: error TypeError" in out
    assert "Tool call 'run' {'cmd': 'ls'}: error Unknown tool 'run'" in out


def test_tool_exception_becomes_a_function_response_error(monkeypatch):
    async def broken(url: str) -> dict:
        raise RuntimeError("SEARXNG_URL environment variable is not set")

    monkeypatch.setitem(executors.WEB_TOOLS, "web_url_read", broken)
    client = fake_client(
        model_turn(tool_call("web_url_read", url="https://x")),
        model_turn(Part.from_text(text="done")),
    )

    run(client)

    (response,) = function_responses(client.aio.models.generate_content.await_args_list[1])
    assert response.response == {"error": "RuntimeError: SEARXNG_URL environment variable is not set"}


def test_endless_tool_calls_stop_at_the_turn_budget():
    client = fake_client(*[model_turn(tool_call("run", cmd="x"))] * executors.MAX_MODEL_TURNS)

    with pytest.raises(ValueError, match="no final answer"):
        run(client)

    assert client.aio.models.generate_content.await_count == executors.MAX_MODEL_TURNS


def tool_modes(client):
    return [
        call.kwargs["config"].tool_config and call.kwargs["config"].tool_config.function_calling_config.mode
        for call in client.aio.models.generate_content.await_args_list
    ]


def test_last_turn_switches_tools_off_and_asks_for_the_answer(monkeypatch):
    monkeypatch.setattr(executors, "MAX_MODEL_TURNS", 3)
    client = fake_client(
        model_turn(tool_call("run", cmd="a")),
        model_turn(tool_call("run", cmd="b")),
        model_turn(Part.from_text(text="done")),
    )

    text, *_ = run(client)

    assert text == "done"
    assert tool_modes(client) == [None, None, FunctionCallingConfigMode.NONE]
    last_call = client.aio.models.generate_content.await_args_list[-1]
    assert last_call.kwargs["contents"][-1].parts[-1].text == executors.FINAL_TURN_NOTICE


def test_forced_final_answer_is_logged(monkeypatch, capsys):
    monkeypatch.setattr(executors, "MAX_MODEL_TURNS", 2)

    run(fake_client(model_turn(tool_call("run", cmd="a")), model_turn(Part.from_text(text="done"))))

    assert "Turn budget of 2 reached; asking for the final answer with tools off" in capsys.readouterr().out


def test_usage_is_summed_over_every_turn():
    first = model_turn(tool_call("run", cmd="q"))
    first.usage_metadata = GenerateContentResponseUsageMetadata(prompt_token_count=100, total_token_count=120)
    second = model_turn(Part.from_text(text="done"))
    second.usage_metadata = GenerateContentResponseUsageMetadata(
        prompt_token_count=150, cached_content_token_count=90, total_token_count=200
    )

    _, _, usage, _ = run(fake_client(first, second))

    assert usage["prompt_token_count"] == 250
    assert usage["cached_content_token_count"] == 90
    assert usage["total_token_count"] == 320
    assert usage["thoughts_token_count"] == 0
    assert "flex_turns" not in usage


def test_usage_keeps_the_counts_of_each_turn():
    first = model_turn(tool_call("run", cmd="q"))
    first.usage_metadata = GenerateContentResponseUsageMetadata(prompt_token_count=100, total_token_count=120)
    second = model_turn(Part.from_text(text="done"))
    second.usage_metadata = GenerateContentResponseUsageMetadata(
        prompt_token_count=150, cached_content_token_count=90, total_token_count=200
    )

    _, _, usage, _ = run(fake_client(first, second))

    assert [turn["prompt_token_count"] for turn in usage["turns"]] == [100, 150]
    assert [turn["cached_content_token_count"] for turn in usage["turns"]] == [0, 90]
    assert [turn["flex"] for turn in usage["turns"]] == [False, False]
    assert [turn["flex_tries"] for turn in usage["turns"]] == [0, 0]


def run_flex(client, **kwargs):
    return asyncio.run(
        analyze(
            gemini_client=client,
            model_name=GeminiModel.GEMINI_3_8_FLASH,
            uploaded_audio_file=uploaded_file(),
            user_prompt="analyze this",
            system_instruction="be careful",
            service_tier=ServiceTier.FLEX,
            **kwargs,
        )
    )


def tiers(client):
    return [call.kwargs["config"].service_tier for call in client.aio.models.generate_content.await_args_list]


def timeouts(client):
    return [
        (call.kwargs["config"].http_options or SimpleNamespace(timeout=None)).timeout
        for call in client.aio.models.generate_content.await_args_list
    ]


@pytest.fixture(autouse=True)
def fresh_flex_breaker(monkeypatch):
    monkeypatch.setattr(executors, "FLEX_BREAKER", executors.FlexBreaker())


def test_standard_tier_by_default():
    client = fake_client(model_turn(Part.from_text(text="done")))

    run(client)

    assert tiers(client) == [None]
    assert timeouts(client) == [None]


def test_flex_tier_is_sent_on_every_turn():
    client = fake_client(model_turn(tool_call("run", cmd="q")), model_turn(Part.from_text(text="done")))

    _, _, usage, _ = run_flex(client)

    assert tiers(client) == [ServiceTier.FLEX, ServiceTier.FLEX]
    assert usage["flex_turns"] == 2
    assert usage["flex_drops"] == 0


def test_flex_calls_get_a_longer_timeout_than_the_client_default():
    client = fake_client(
        model_turn(tool_call("run", cmd="q")),
        TimeoutError(),
        model_turn(Part.from_text(text="done")),
    )

    run_flex(client)

    assert timeouts(client) == [FLEX_HTTP_OPTIONS.timeout, FLEX_HTTP_OPTIONS.timeout, None]
    assert FLEX_HTTP_OPTIONS.timeout > GEMINI_HTTP_OPTIONS.timeout


def test_breaker_opens_after_drops_in_a_row_and_closes_after_the_pause(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(executors.time, "monotonic", lambda: now[0])
    breaker = executors.FlexBreaker()

    for _ in range(executors.FlexBreaker.MAX_DROPS - 1):
        breaker.record(dropped=True)
    assert breaker.allows()
    breaker.record(dropped=True)
    assert not breaker.allows()

    now[0] += Stage3FlexOptions().pause_s
    assert breaker.allows()


def test_breaker_pause_can_be_shortened(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(executors.time, "monotonic", lambda: now[0])
    for _ in range(executors.FlexBreaker.MAX_DROPS):
        run_flex(
            fake_client(TimeoutError(), model_turn(Part.from_text(text="done"))),
            flex=Stage3FlexOptions(pause_s=300),
        )
    assert not executors.FLEX_BREAKER.allows()

    now[0] += 300
    assert executors.FLEX_BREAKER.allows()


def test_breaker_success_resets_the_drop_count():
    breaker = executors.FlexBreaker()

    for _ in range(executors.FlexBreaker.MAX_DROPS - 1):
        breaker.record(dropped=True)
    breaker.record(dropped=False)
    breaker.record(dropped=True)

    assert breaker.allows()


def test_open_breaker_sends_the_analysis_on_standard():
    for _ in range(executors.FlexBreaker.MAX_DROPS):
        executors.FLEX_BREAKER.record(dropped=True)
    client = fake_client(model_turn(Part.from_text(text="done")))

    _, _, usage, _ = run_flex(client)

    assert tiers(client) == [None]
    assert usage["flex_turns"] == 0
    assert usage["flex_drops"] == 0
    assert [turn["flex"] for turn in usage["turns"]] == [False]


def test_drops_across_analyses_open_the_breaker():
    overloaded = errors.ServerError(503, {"error": {"message": "busy", "status": "UNAVAILABLE"}})
    for _ in range(executors.FlexBreaker.MAX_DROPS):
        run_flex(fake_client(overloaded, model_turn(Part.from_text(text="done"))))

    assert not executors.FLEX_BREAKER.allows()


@pytest.mark.parametrize(
    "drop",
    [
        errors.ServerError(503, {"error": {"message": "busy", "status": "UNAVAILABLE"}}),
        errors.ClientError(429, {"error": {"message": "busy", "status": "RESOURCE_EXHAUSTED"}}),
        TimeoutError(),
    ],
    ids=["503", "429", "timeout"],
)
def test_flex_drop_redoes_the_turn_on_standard_and_stays_there(drop):
    client = fake_client(
        model_turn(tool_call("run", cmd="q")),
        drop,
        model_turn(tool_call("run", cmd="q2")),
        model_turn(Part.from_text(text="done")),
    )

    text, _, usage, _ = run_flex(client)

    assert text == "done"
    assert tiers(client) == [ServiceTier.FLEX, ServiceTier.FLEX, None, None]
    assert usage["flex_turns"] == 1
    assert usage["flex_drops"] == 1
    assert [turn["flex"] for turn in usage["turns"]] == [True, False, False]
    assert [turn["flex_tries"] for turn in usage["turns"]] == [1, 1, 0]


def at_capacity():
    return errors.ServerError(503, {"error": {"message": "busy", "status": "UNAVAILABLE"}})


@pytest.fixture
def flex_sleep(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(executors.asyncio, "sleep", sleep)
    return sleep


def waits(sleep):
    return [call.args[0] for call in sleep.await_args_list]


def test_flex_503_is_retried_on_flex(flex_sleep):
    client = fake_client(at_capacity(), model_turn(Part.from_text(text="done")))

    text, _, usage, _ = run_flex(client, flex=Stage3FlexOptions(retries=2))

    assert text == "done"
    assert tiers(client) == [ServiceTier.FLEX, ServiceTier.FLEX]
    assert (usage["flex_turns"], usage["flex_drops"]) == (1, 0)
    assert [(turn["flex"], turn["flex_tries"]) for turn in usage["turns"]] == [(True, 2)]
    assert waits(flex_sleep) == [15]
    assert executors.FLEX_BREAKER.drops == 0


def test_flex_retries_used_up_redo_the_turn_on_standard(flex_sleep):
    client = fake_client(at_capacity(), at_capacity(), at_capacity(), model_turn(Part.from_text(text="done")))

    text, _, usage, _ = run_flex(client, flex=Stage3FlexOptions(retries=2))

    assert text == "done"
    assert tiers(client) == [ServiceTier.FLEX, ServiceTier.FLEX, ServiceTier.FLEX, None]
    assert (usage["flex_turns"], usage["flex_drops"]) == (0, 1)
    assert [(turn["flex"], turn["flex_tries"]) for turn in usage["turns"]] == [(False, 3)]
    assert waits(flex_sleep) == [15, 30]
    assert executors.FLEX_BREAKER.drops == 1  # one give-up, not one per try


def test_flex_retries_are_one_budget_per_analysis(flex_sleep):
    client = fake_client(
        at_capacity(),
        model_turn(tool_call("run", cmd="q")),
        at_capacity(),
        at_capacity(),
        model_turn(Part.from_text(text="done")),
    )

    _, _, usage, _ = run_flex(client, flex=Stage3FlexOptions(retries=2))

    assert tiers(client) == [ServiceTier.FLEX] * 4 + [None]
    assert [(turn["flex"], turn["flex_tries"]) for turn in usage["turns"]] == [(True, 2), (False, 2)]
    assert waits(flex_sleep) == [15, 15]


def test_flex_retry_waits_double_up_to_a_cap(flex_sleep):
    client = fake_client(*[at_capacity() for _ in range(5)], model_turn(Part.from_text(text="done")))

    run_flex(client, flex=Stage3FlexOptions(retries=5))

    assert waits(flex_sleep) == [15, 30, 60, 120, 120]


@pytest.mark.parametrize(
    "drop",
    [errors.ClientError(429, {"error": {"message": "busy", "status": "RESOURCE_EXHAUSTED"}}), TimeoutError()],
    ids=["429", "timeout"],
)
def test_flex_drop_other_than_503_is_not_retried_on_flex(drop, flex_sleep):
    client = fake_client(drop, model_turn(Part.from_text(text="done")))

    _, _, usage, _ = run_flex(client, flex=Stage3FlexOptions(retries=2))

    assert tiers(client) == [ServiceTier.FLEX, None]
    assert usage["flex_drops"] == 1
    flex_sleep.assert_not_awaited()


def test_flex_drop_on_the_last_turn_keeps_tools_off(monkeypatch):
    monkeypatch.setattr(executors, "MAX_MODEL_TURNS", 2)
    client = fake_client(
        model_turn(tool_call("run", cmd="a")),
        TimeoutError(),
        model_turn(Part.from_text(text="done")),
    )

    text, _, usage, _ = run_flex(client)

    assert text == "done"
    assert tiers(client) == [ServiceTier.FLEX, ServiceTier.FLEX, None]
    assert [turn["flex"] for turn in usage["turns"]] == [True, False]
    assert tool_modes(client) == [None, FunctionCallingConfigMode.NONE, FunctionCallingConfigMode.NONE]


@pytest.mark.parametrize(
    "error",
    [
        errors.ClientError(400, {"error": {"message": "invalid", "status": "INVALID_ARGUMENT"}}),
        ValueError("bad config"),
    ],
    ids=["400", "value_error"],
)
def test_flex_error_that_is_not_a_drop_is_raised(error):
    client = fake_client(error, model_turn(Part.from_text(text="done")))

    with pytest.raises(type(error)):
        run_flex(client)

    assert client.aio.models.generate_content.await_count == 1
    assert executors.FLEX_BREAKER.drops == 0


def test_standard_tier_error_is_raised():
    overloaded = errors.ServerError(503, {"error": {"message": "busy", "status": "UNAVAILABLE"}})

    with pytest.raises(errors.ServerError):
        run(fake_client(overloaded))


@pytest.fixture(autouse=True)
def fresh_flex_gate(monkeypatch):
    monkeypatch.setattr(executors, "FLEX_GATE", executors.FlexGate())


WAITING = executors.HoldState(arm=True, age_h=3.0, capped=False, wait=True)
NOT_WAITING = executors.HoldState(arm=False, age_h=3.0, capped=False, wait=False)


def test_waiting_clip_is_thrown_back_when_flex_refuses_its_first_call(flex_sleep):
    client = fake_client(at_capacity(), at_capacity(), at_capacity(), model_turn(Part.from_text(text="done")))

    with pytest.raises(executors.FlexHold):
        run_flex(client, flex=Stage3FlexOptions(retries=2), hold=WAITING)

    assert tiers(client) == [ServiceTier.FLEX] * 3  # no call on the standard tier
    assert executors.FLEX_GATE.closed()
    assert executors.FLEX_BREAKER.drops == 0


def test_refused_first_call_of_a_clip_that_may_not_wait_closes_the_gate_and_runs_on_standard():
    client = fake_client(at_capacity(), model_turn(Part.from_text(text="done")))

    text, _, usage, _ = run_flex(client, hold=NOT_WAITING)

    assert text == "done"
    assert tiers(client) == [ServiceTier.FLEX, None]
    assert usage["flex_drops"] == 1
    assert executors.FLEX_GATE.closed()


@pytest.mark.parametrize(
    "drop",
    [
        errors.ServerError(500, {"error": {"message": "internal", "status": "INTERNAL"}}),
        errors.ClientError(429, {"error": {"message": "busy", "status": "RESOURCE_EXHAUSTED"}}),
        TimeoutError(),
    ],
    ids=["500", "429", "timeout"],
)
def test_first_call_drop_other_than_a_refusal_never_holds(drop):
    # A clip that fails this way every time would stall the whole hold arm behind it
    client = fake_client(drop, model_turn(Part.from_text(text="done")))

    text, _, usage, _ = run_flex(client, hold=WAITING)

    assert text == "done"
    assert tiers(client) == [ServiceTier.FLEX, None]
    assert usage["flex_drops"] == 1
    assert not executors.FLEX_GATE.closed()


def test_refusal_after_the_first_call_never_holds():
    client = fake_client(
        model_turn(tool_call("run", cmd="q")), at_capacity(), model_turn(Part.from_text(text="done"))
    )

    text, _, _, _ = run_flex(client, hold=WAITING)

    assert text == "done"
    assert tiers(client) == [ServiceTier.FLEX, ServiceTier.FLEX, None]
    assert not executors.FLEX_GATE.closed()


def test_paused_breaker_throws_a_waiting_clip_back_before_any_call():
    for _ in range(executors.FlexBreaker.MAX_DROPS):
        executors.FLEX_BREAKER.record(dropped=True)
    client = fake_client(model_turn(Part.from_text(text="done")))

    with pytest.raises(executors.FlexHold):
        run_flex(client, hold=WAITING)

    client.aio.models.generate_content.assert_not_awaited()


def test_refused_first_call_leaves_the_gate_open_without_a_hold():
    client = fake_client(at_capacity(), model_turn(Part.from_text(text="done")))

    run_flex(client)

    assert not executors.FLEX_GATE.closed()


def test_gate_reopens_after_its_period_and_stays_closed_while_the_breaker_pauses(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(executors.time, "monotonic", lambda: now[0])
    gate = executors.FlexGate()
    assert not gate.closed()

    gate.close()
    assert gate.closed()
    now[0] += executors.FLEX_GATE_S
    assert not gate.closed()

    for _ in range(executors.FlexBreaker.MAX_DROPS):
        executors.FLEX_BREAKER.record(dropped=True)
    assert gate.closed()


def declared_tools(client):
    config = client.aio.models.generate_content.await_args.kwargs["config"]
    return [d.name for tool in config.tools for d in tool.function_declarations]


def test_automatic_function_calling_is_disabled_and_tools_are_declared(monkeypatch):
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    client = fake_client(model_turn(Part.from_text(text="done")))

    run(client)

    config = client.aio.models.generate_content.await_args.kwargs["config"]
    assert config.automatic_function_calling.disable is True
    assert declared_tools(client) == ["searxng_web_search", "web_url_read"]


def test_jina_is_declared_only_when_its_key_is_set(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "test-key")
    client = fake_client(model_turn(Part.from_text(text="done")))

    run(client)

    assert declared_tools(client) == ["searxng_web_search", "web_url_read", "jina_web_search"]


def fake_search_and_jina(monkeypatch):
    calls = []

    async def fake_search(query: str) -> dict:
        calls.append(("searxng", query))
        return {"query": query, "results": []}

    async def fake_jina(query: str) -> dict:
        calls.append(("jina", query))
        return {"query": query, "failed": True, "error": "402", "results": []}

    monkeypatch.setenv("JINA_API_KEY", "test-key")
    monkeypatch.setitem(executors.WEB_TOOLS, "searxng_web_search", fake_search)
    monkeypatch.setitem(executors.WEB_TOOLS, "jina_web_search", fake_jina)
    return calls


def test_jina_runs_once_per_analysis_even_when_its_first_call_fails(monkeypatch):
    calls = fake_search_and_jina(monkeypatch)
    client = fake_client(
        model_turn(tool_call("searxng_web_search", query="q")),
        model_turn(tool_call("jina_web_search", query="first")),
        model_turn(tool_call("jina_web_search", query="second")),
        model_turn(Part.from_text(text="done")),
    )

    text, _, _, _ = run(client)

    assert text == "done"
    assert calls == [("searxng", "q"), ("jina", "first")]
    (response,) = function_responses(client.aio.models.generate_content.await_args_list[3])
    assert "only once per analysis" in response.response["error"]


def test_jina_waits_for_a_searxng_search_in_an_earlier_turn(monkeypatch):
    calls = fake_search_and_jina(monkeypatch)
    client = fake_client(
        model_turn(tool_call("jina_web_search", query="too early")),
        model_turn(tool_call("searxng_web_search", query="q"), tool_call("jina_web_search", query="same turn")),
        model_turn(tool_call("jina_web_search", query="fallback")),
        model_turn(Part.from_text(text="done")),
    )

    run(client)

    assert calls == [("searxng", "q"), ("jina", "fallback")]
    # One shared contents list: [prompt, model turn 1, responses 1, model turn 2, responses 2, ...]
    contents = client.aio.models.generate_content.await_args.kwargs["contents"]
    (early,) = [p.function_response for p in contents[2].parts]
    _, same_turn = [p.function_response for p in contents[4].parts]
    assert "search with searxng_web_search first" in early.response["error"]
    assert "search with searxng_web_search first" in same_turn.response["error"]


def test_urls_returned_by_the_tools_are_collected_for_the_evidence_gate(monkeypatch):
    async def fake_search(query: str, pageno: int = 1) -> dict:
        return {
            "query": query,
            "results": [
                {"url": "https://www.apnews.com/article/x/", "publishedDate": "2026-09-15T10:12:00+00:00"},
                {"url": ""},
            ],
        }

    async def fake_read(url: str) -> dict:
        return {"url": url, "content": "..."}

    async def failed_read(url: str) -> dict:
        return {"url": url, "failed": True, "error": "404", "content": ""}

    monkeypatch.setitem(executors.WEB_TOOLS, "searxng_web_search", fake_search)
    monkeypatch.setitem(executors.WEB_TOOLS, "web_url_read", fake_read)
    client = fake_client(
        model_turn(
            tool_call("searxng_web_search", query="q"),
            tool_call("web_url_read", url="http://Reuters.com/a#top"),
        ),
        model_turn(tool_call("run", cmd="hallucinated tool")),
        model_turn(Part.from_text(text="done")),
    )

    _, _, _, observed = run(client)

    assert observed.urls == {"apnews.com/article/x", "reuters.com/a"}
    assert observed.dates == {"apnews.com/article/x": "2026-09-15"}

    monkeypatch.setitem(executors.WEB_TOOLS, "web_url_read", failed_read)
    client = fake_client(
        model_turn(tool_call("web_url_read", url="https://reuters.com/never-existed")),
        model_turn(Part.from_text(text="done")),
    )

    _, _, _, observed = run(client)

    assert observed.urls == set()
    assert observed.dates == {}


PREFETCHED = [
    {"title": "AP story", "url": "https://www.apnews.com/article/x/", "excerpts": ["first", "second"]},
    {"title": "", "url": "https://example.org/bare", "excerpts": []},
]


def test_prefetched_sources_follow_the_audio_in_the_first_request(monkeypatch):
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    client = fake_client(model_turn(Part.from_text(text="done")))

    run(client, prefetched_sources=PREFETCHED)

    _, audio, sources = client.aio.models.generate_content.await_args.kwargs["contents"][0].parts
    assert audio.file_data.file_uri == "https://files.example/abc"
    assert sources.text.startswith("## Pre-fetched search results\n\n")
    assert sources.text.endswith(
        "\n\n[1] AP story\nURL: https://www.apnews.com/article/x/\nExcerpt: first\nExcerpt: second\n"
        "\n[2] \nURL: https://example.org/bare\n"
    )
    assert declared_tools(client) == ["searxng_web_search", "web_url_read"]


def test_prefetched_source_urls_count_as_returned_by_a_tool():
    client = fake_client(model_turn(Part.from_text(text="done")))

    _, _, _, observed = run(client, prefetched_sources=PREFETCHED)

    assert observed.urls == {"apnews.com/article/x", "example.org/bare"}
    assert observed.calls == {}


def test_an_empty_prefetch_adds_nothing_to_the_request():
    client = fake_client(model_turn(Part.from_text(text="done")))

    run(client, prefetched_sources=[])

    assert len(client.aio.models.generate_content.await_args.kwargs["contents"][0].parts) == 2


def cited(url, relevance="supports_claim"):
    return {"url": url, "relevance_to_claim": relevance}


def test_tool_usage_counts_runs_and_the_cited_sources_each_search_tool_returned(monkeypatch):
    async def fake_search(query: str) -> dict:
        return {"query": query, "results": [{"url": "https://a.org/1"}, {"url": "https://both.org/x"}]}

    async def fake_jina(query: str) -> dict:
        return {"query": query, "results": [{"url": "https://both.org/x"}, {"url": "https://jina.org/2"}]}

    async def fake_read(url: str) -> dict:
        return {"url": url, "content": "..."}

    monkeypatch.setenv("JINA_API_KEY", "test-key")
    monkeypatch.setitem(executors.WEB_TOOLS, "searxng_web_search", fake_search)
    monkeypatch.setitem(executors.WEB_TOOLS, "jina_web_search", fake_jina)
    monkeypatch.setitem(executors.WEB_TOOLS, "web_url_read", fake_read)
    client = fake_client(
        model_turn(tool_call("jina_web_search", query="too early"), tool_call("searxng_web_search", query="q")),
        model_turn(tool_call("jina_web_search", query="fallback"), tool_call("web_url_read", url="https://jina.org/2")),
        model_turn(Part.from_text(text="done")),
    )
    evidence = {
        "searches_performed": [
            {"results": [cited("https://a.org/1"), cited("https://both.org/x", "contradicts_claim")]},
            {"results": [cited("https://jina.org/2"), cited("https://made-up.org/3")]},
            {"results": [cited("https://a.org/context", "provides_context"), cited("not a url")]},
        ]
    }
    assert cited_url_keys(evidence) == {"a.org/1", "both.org/x", "jina.org/2", "made-up.org/3"}

    _, _, _, observed = run(client)

    assert observed.tool_usage(evidence) == {
        "calls": {"searxng_web_search": 1, "jina_web_search": 1, "web_url_read": 1},
        "sources_by_tool": {"searxng_web_search": 2, "jina_web_search": 2},
    }
    assert executors.ObservedToolOutput().tool_usage(evidence) == {"calls": {}, "sources_by_tool": {}}


FIXED = "the fixed prompt"
DATA = "\n\n## Snippet Data\n\n- clip 1"


@pytest.fixture(autouse=True)
def no_known_prompt_cache(monkeypatch):
    monkeypatch.setattr(executors.prompt_cache, "_CACHES", {})


def cached_client(*turns):
    client = fake_client(*turns)
    client.caches.list.return_value = []
    client.caches.create.return_value = SimpleNamespace(name="cachedContents/abc")
    return client


def run_cached(client, **kwargs):
    return asyncio.run(
        analyze(
            gemini_client=client,
            model_name=GeminiModel.GEMINI_3_8_FLASH,
            uploaded_audio_file=uploaded_file(),
            user_prompt=FIXED + DATA,
            system_instruction="be careful",
            fixed_prompt=FIXED,
            **kwargs,
        )
    )


def sent(client, call=0):
    kwargs = client.aio.models.generate_content.await_args_list[call].kwargs
    return kwargs["contents"], kwargs["config"]


def caches_sent(client):
    return [call.kwargs["config"].cached_content for call in client.aio.models.generate_content.await_args_list]


def refused_cache():
    return errors.ClientError(403, {"error": {"message": "CachedContent not found", "status": "PERMISSION_DENIED"}})


def test_no_explicit_cache_by_default():
    client = fake_client(model_turn(Part.from_text(text="done")))

    run(client)

    contents, config = sent(client)
    assert config.cached_content is None
    assert [part.text for content in contents for part in content.parts if part.text] == ["analyze this"]
    client.caches.list.assert_not_called()


def test_first_call_reads_tools_system_instruction_and_fixed_prompt_from_the_cache():
    client = cached_client(model_turn(Part.from_text(text="done")))

    text, _, _, _ = run_cached(client)

    assert text == "done"
    contents, config = sent(client)
    assert (config.cached_content, config.system_instruction, config.tools) == ("cachedContents/abc", None, None)
    (message,) = contents
    data, audio = message.parts
    assert data.text == DATA
    assert audio.file_data.file_uri == "https://files.example/abc"


def test_later_calls_send_the_fixed_prompt_inline_as_its_own_message():
    client = cached_client(model_turn(tool_call("run", cmd="q")), model_turn(Part.from_text(text="done")))

    run_cached(client)

    contents, config = sent(client, 1)
    assert config.cached_content is None
    assert config.system_instruction == "be careful"
    assert [part.text for part in contents[0].parts] == [FIXED]
    assert contents[1].parts[0].text == DATA
    assert contents[1].parts[1].file_data.file_uri == "https://files.example/abc"
    assert contents[2].parts[0].function_call.name == "run"


def test_the_cache_holds_what_later_calls_send_inline():
    client = cached_client(model_turn(tool_call("run", cmd="q")), model_turn(Part.from_text(text="done")))

    run_cached(client)

    cache = client.caches.create.call_args.kwargs["config"]
    contents, config = sent(client, 1)
    assert client.caches.create.call_args.kwargs["model"] == GeminiModel.GEMINI_3_8_FLASH
    assert (cache.system_instruction, cache.tools) == (config.system_instruction, config.tools)
    assert cache.contents == [contents[0]]


def test_prefetched_sources_follow_the_audio_in_the_cached_request():
    client = cached_client(model_turn(Part.from_text(text="done")))

    run_cached(client, prefetched_sources=PREFETCHED)

    ((message,), _) = sent(client)
    data, audio, sources = message.parts
    assert data.text == DATA
    assert audio.file_data.file_uri == "https://files.example/abc"
    assert sources.text.startswith("## Pre-fetched search results\n\n")


def test_unavailable_cache_sends_the_first_call_inline():
    client = cached_client(model_turn(Part.from_text(text="done")))
    client.caches.list.side_effect = RuntimeError("boom")

    text, _, _, _ = run_cached(client)

    assert text == "done"
    contents, config = sent(client)
    assert (config.cached_content, config.system_instruction) == (None, "be careful")
    assert [content.parts[0].text for content in contents] == [FIXED, DATA]


def test_refused_cache_redoes_the_first_call_inline_and_is_not_sent_again():
    client = cached_client(refused_cache(), model_turn(Part.from_text(text="done")), model_turn(Part.from_text(text="done")))

    text, _, usage, _ = run_cached(client)
    run_cached(client)

    assert text == "done"
    assert caches_sent(client) == ["cachedContents/abc", None, None]
    assert [content.parts[0].text for content in sent(client, 1)[0]] == [FIXED, DATA]
    assert len(usage["turns"]) == 1
    assert client.caches.list.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        errors.ClientError(429, {"error": {"message": "slow down", "status": "RESOURCE_EXHAUSTED"}}),
        errors.ServerError(500, {"error": {"message": "oops", "status": "INTERNAL"}}),
    ],
)
def test_transient_error_on_the_cached_call_is_raised_and_keeps_the_cache(error):
    client = cached_client(error, model_turn(Part.from_text(text="done")))

    with pytest.raises(errors.APIError):
        run_cached(client)
    run_cached(client)

    assert caches_sent(client) == ["cachedContents/abc", "cachedContents/abc"]


def test_flex_retry_and_drop_keep_the_cache(flex_sleep):
    rate_limited = errors.ClientError(429, {"error": {"message": "slow down", "status": "RESOURCE_EXHAUSTED"}})
    client = cached_client(at_capacity(), rate_limited, model_turn(Part.from_text(text="done")))

    run_cached(client, service_tier=ServiceTier.FLEX, flex=Stage3FlexOptions(retries=1))

    assert tiers(client) == [ServiceTier.FLEX, ServiceTier.FLEX, None]
    assert caches_sent(client) == ["cachedContents/abc"] * 3
