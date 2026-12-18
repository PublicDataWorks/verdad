import asyncio
from collections.abc import AsyncGenerator

from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from processing_pipeline.gemini_retry import (
    FLEX_HTTP_OPTIONS,
    FLEX_RETRY_DELAY_S,
    FLEX_RETRY_MAX_DELAY_S,
    flex_at_capacity,
    is_transient,
)

# One SDK attempt: the model's retry_options would redo a refused Flex call before the fallback sees it.
FLEX_REQUEST_OPTIONS = types.HttpOptions(
    timeout=FLEX_HTTP_OPTIONS.timeout, retry_options=types.HttpRetryOptions(attempts=1)
)
# LlmResponse.custom_metadata key whose counts TokenUsagePlugin sums.
FLEX_USAGE_KEY = "flex_usage"


class FlexGemini(Gemini):
    """Asks the Flex tier first. A 503 is retried on Flex ``flex_retries`` times; any other transient error, or a
    503 with the retries spent, redoes the call on the standard tier."""

    flex_retries: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        config = llm_request.config
        standard_options = config.http_options
        config.service_tier = types.ServiceTier.FLEX
        tries = 0
        while config.service_tier:
            tries += 1
            # A copy: the parent call writes its tracking headers into the options.
            config.http_options = FLEX_REQUEST_OPTIONS.model_copy(deep=True)
            answered = False
            try:
                async for response in super().generate_content_async(llm_request, stream):
                    answered = True
                    yield _with_flex_usage(response, on_flex=True, tries=tries)
                return
            except Exception as e:
                # is_transient also counts ValueError, which here is our bug or the SDK's, not a Flex drop.
                if answered or isinstance(e, ValueError) or not is_transient(e):
                    raise
                if tries <= self.flex_retries and flex_at_capacity(e):
                    delay = min(FLEX_RETRY_DELAY_S * 2 ** (tries - 1), FLEX_RETRY_MAX_DELAY_S)
                    print(f"Flex at capacity; retrying in {delay} s ({self.flex_retries - tries} retries left)")
                    await asyncio.sleep(delay)
                    continue
                print(f"Flex call dropped ({type(e).__name__}: {e}); continuing on the standard tier")
                config.service_tier = None
                config.http_options = standard_options
        async for response in super().generate_content_async(llm_request, stream):
            yield _with_flex_usage(response, on_flex=False, tries=tries)


def _with_flex_usage(response: LlmResponse, on_flex: bool, tries: int) -> LlmResponse:
    counts = {"flex_turns": int(on_flex), "flex_drops": int(not on_flex), "flex_tries": tries}
    response.custom_metadata = (response.custom_metadata or {}) | {FLEX_USAGE_KEY: counts}
    return response
