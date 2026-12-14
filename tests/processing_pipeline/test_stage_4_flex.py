import asyncio
from unittest.mock import AsyncMock, call

import pytest
from google.adk.agents import LlmAgent
from google.adk.apps.app import App
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import errors, types

from processing_pipeline.gemini_retry import FLEX_HTTP_OPTIONS
from processing_pipeline.stage_4.executor import TokenUsagePlugin
from processing_pipeline.stage_4.flex_model import FLEX_USAGE_KEY, FlexGemini

USAGE = types.GenerateContentResponseUsageMetadata(prompt_token_count=100, candidates_token_count=5)
FLEX_ASK = (types.ServiceTier.FLEX, 1, FLEX_HTTP_OPTIONS.timeout)
STANDARD_ASK = (None, None, None)


@pytest.fixture
def parent(monkeypatch):
    """Fakes Gemini.generate_content_async. ``script``: one outcome per parent call, an error to raise or None."""
    seen, script = [], []

    async def fake(self, llm_request, stream=False):
        options = llm_request.config.http_options or types.HttpOptions()
        attempts = options.retry_options and options.retry_options.attempts
        seen.append((llm_request.config.service_tier, attempts, options.timeout))
        error = script.pop(0) if script else None
        if error:
            raise error
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="ok")]), usage_metadata=USAGE)

    monkeypatch.setattr(Gemini, "generate_content_async", fake)
    return seen, script


@pytest.fixture
def sleep(monkeypatch):
    mock_sleep = AsyncMock()
    monkeypatch.setattr("processing_pipeline.stage_4.flex_model.asyncio.sleep", mock_sleep)
    return mock_sleep


def ask(model, config=None):
    async def run():
        request = LlmRequest(model=model.model, contents=[], config=config or types.GenerateContentConfig())
        return [response async for response in model.generate_content_async(request)]

    return asyncio.run(run())


def flex_usage(responses):
    (response,) = responses
    return response.custom_metadata[FLEX_USAGE_KEY]


def server_error(code):
    return errors.ServerError(code, {"error": {"message": "x"}}, None)


def client_error(code):
    return errors.ClientError(code, {"error": {"message": "x"}}, None)


def test_accepted_call_asks_flex_once_with_the_flex_timeout(parent, sleep):
    seen, _ = parent

    responses = ask(FlexGemini(model="m"))

    assert seen == [FLEX_ASK]
    assert flex_usage(responses) == {"flex_turns": 1, "flex_drops": 0, "flex_tries": 1}
    sleep.assert_not_awaited()


def test_refused_call_is_answered_on_standard_with_the_request_own_http_options(parent, sleep):
    seen, script = parent
    script.append(server_error(503))

    responses = ask(FlexGemini(model="m"), types.GenerateContentConfig(http_options=types.HttpOptions(timeout=7)))

    assert seen == [FLEX_ASK, (None, None, 7)]
    assert flex_usage(responses) == {"flex_turns": 0, "flex_drops": 1, "flex_tries": 1}
    sleep.assert_not_awaited()


def test_a_503_is_retried_on_flex_while_retries_last(parent, sleep):
    seen, script = parent
    script.extend([server_error(503), server_error(503)])

    responses = ask(FlexGemini(model="m", flex_retries=2))

    assert seen == [FLEX_ASK] * 3
    assert sleep.await_args_list == [call(15), call(30)]
    assert flex_usage(responses) == {"flex_turns": 1, "flex_drops": 0, "flex_tries": 3}


def test_spent_retries_end_on_standard(parent, sleep):
    seen, script = parent
    script.extend([server_error(503), server_error(503)])

    responses = ask(FlexGemini(model="m", flex_retries=1))

    assert seen == [FLEX_ASK, FLEX_ASK, STANDARD_ASK]
    assert flex_usage(responses) == {"flex_turns": 0, "flex_drops": 1, "flex_tries": 2}


def test_the_retry_wait_stops_growing_at_two_minutes(parent, sleep):
    _, script = parent
    script.extend([server_error(503)] * 5)

    ask(FlexGemini(model="m", flex_retries=5))

    assert sleep.await_args_list == [call(15), call(30), call(60), call(120), call(120)]


@pytest.mark.parametrize("error", [client_error(429), TimeoutError()], ids=["429", "timeout"])
def test_only_a_503_earns_a_flex_retry(parent, sleep, error):
    seen, script = parent
    script.append(error)

    ask(FlexGemini(model="m", flex_retries=5))

    assert seen == [FLEX_ASK, STANDARD_ASK]
    sleep.assert_not_awaited()


def test_bad_request_on_flex_is_raised_without_a_standard_call(parent, sleep):
    seen, script = parent
    script.append(client_error(400))

    with pytest.raises(errors.ClientError):
        ask(FlexGemini(model="m", flex_retries=5))

    assert seen == [FLEX_ASK]


def test_standard_failure_after_a_refusal_is_raised(parent, sleep):
    seen, script = parent
    script.extend([server_error(503), server_error(500)])

    with pytest.raises(errors.ServerError):
        ask(FlexGemini(model="m"))

    assert seen == [FLEX_ASK, STANDARD_ASK]


def test_the_call_after_a_refusal_asks_flex_again(parent, sleep):
    seen, script = parent
    script.append(server_error(503))
    model = FlexGemini(model="m")

    ask(model)
    ask(model)

    assert seen == [FLEX_ASK, STANDARD_ASK, FLEX_ASK]


def test_inside_an_adk_agent_the_token_usage_carries_the_flex_counts(parent, sleep):
    _, script = parent
    script.append(server_error(503))
    token_usage = TokenUsagePlugin()

    async def run():
        sessions = InMemorySessionService()
        await sessions.create_session(app_name="t", user_id="u", session_id="s")
        agent = LlmAgent(name="analysis_reviewer", instruction="x", model=FlexGemini(model="m", flex_retries=1))
        runner = Runner(app=App(name="t", root_agent=agent, plugins=[token_usage]), session_service=sessions)
        message = types.Content(role="user", parts=[types.Part(text="go")])
        return [event async for event in runner.run_async(user_id="u", session_id="s", new_message=message)]

    assert asyncio.run(run())
    counts = token_usage.usage["by_agent"]["analysis_reviewer"]
    assert (counts["flex_turns"], counts["flex_drops"], counts["flex_tries"]) == (1, 0, 2)
    assert counts["prompt_token_count"] == 100
    assert token_usage.usage["total"] == counts
