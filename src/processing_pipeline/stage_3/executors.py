import asyncio
import json
import time
from collections import Counter
from dataclasses import dataclass

from google import genai
from google.genai import errors
from google.genai.types import (
    AutomaticFunctionCallingConfig,
    Content,
    File,
    FinishReason,
    FunctionCall,
    FunctionCallingConfig,
    FunctionCallingConfigMode,
    FunctionDeclaration,
    GenerateContentConfig,
    Part,
    ServiceTier,
    Tool,
    ToolConfig,
)
from pydantic import ValidationError

from processing_pipeline.gemini_retry import (
    FLEX_HTTP_OPTIONS,
    FLEX_RETRY_DELAY_S,
    FLEX_RETRY_MAX_DELAY_S,
    flex_at_capacity,
    is_transient,
)
from processing_pipeline.model_config import (
    STAGE3_FLEX_DEFAULTS,
    ModelName,
    Stage3FlexOptions,
    stage3_restructure_model,
    thinking_config,
)
from processing_pipeline.processing_utils import USAGE_FIELDS, get_safety_settings, usage_metadata_to_dict
from processing_pipeline.kb_sources import parse_iso_date, url_key
from processing_pipeline.stage_3 import prompt_cache
from processing_pipeline.stage_3.models import (
    Stage3Output,
    apply_evidence_caps,
    apply_rhetoric_gate,
    cited_url_keys,
    fill_publication_dates,
    fill_text_from_context,
)
from processing_pipeline.stage_3.web_tools import (
    SEARCH_TOOLS,
    jina_search_available,
    jina_web_search,
    searxng_web_search,
    tool_result_dates,
    tool_result_urls,
    web_url_read,
)
from processing_pipeline.temporal_context import build_temporal_context


# The web tools the model may call during the analysis, keyed by the name Gemini must use.
WEB_TOOLS = {tool.__name__: tool for tool in (searxng_web_search, web_url_read, jina_web_search)}

# Jina tokens are prepaid (VER-415).
ONCE_PER_ANALYSIS = {jina_web_search.__name__}

# Upper bound on model turns per analysis; the last turn has tools switched off so it has to answer.
MAX_MODEL_TURNS = 20
FINAL_TURN_NOTICE = "Tool budget used up. Give your final analysis now with the evidence you have."
NO_TOOLS = ToolConfig(function_calling_config=FunctionCallingConfig(mode=FunctionCallingConfigMode.NONE))

# Wording as evaluated in VER-481.
PREFETCHED_SOURCES_HEADER = (
    "## Pre-fetched search results\n\n"
    "These web search results were fetched before this analysis for the claims flagged in this clip; treat them "
    "like results from your search tool, and still search when they do not settle a claim.\n"
)


class FlexBreaker:
    """Process-wide: after MAX_DROPS Flex drops in a row, send analyses on standard for pause_s."""

    MAX_DROPS = 3

    def __init__(self):
        self.drops = 0
        self.paused_until = 0.0

    def allows(self) -> bool:
        return time.monotonic() >= self.paused_until

    def record(self, dropped: bool, pause_s: float = STAGE3_FLEX_DEFAULTS.pause_s) -> None:
        if not dropped:
            self.drops = 0
            return
        self.drops += 1
        if self.drops >= self.MAX_DROPS:
            print(f"Flex dropped {self.drops} calls in a row; using the standard tier for {pause_s:g} s")
            self.paused_until = time.monotonic() + pause_s
            self.drops = 0


FLEX_BREAKER = FlexBreaker()
FLEX_GATE_S = 900


class FlexHold(Exception):
    """Flex refused the first call of a clip that may wait; the clip goes back to New unpaid (VER-499)."""


class FlexGate:
    """Process-wide: closed for FLEX_GATE_S after Flex refuses a first call and while FLEX_BREAKER pauses.
    While closed, the loop claims no clip that may wait (STAGE3_FLEX_HOLD)."""

    def __init__(self):
        self.closed_until = 0.0

    def close(self) -> None:
        print(f"Flex gate closed for {FLEX_GATE_S // 60} min")
        self.closed_until = time.monotonic() + FLEX_GATE_S

    def closed(self) -> bool:
        return time.monotonic() < self.closed_until or not FLEX_BREAKER.allows()


FLEX_GATE = FlexGate()


@dataclass(frozen=True)
class HoldState:
    """One clip under STAGE3_FLEX_HOLD. ``wait``: throw it back when Flex refuses its first call."""

    arm: bool
    age_h: float
    capped: bool
    wait: bool


def offered_tools() -> dict:
    """The web tools declared to the model: Jina only when its API key is set."""
    return {
        name: tool for name, tool in WEB_TOOLS.items() if name != jina_web_search.__name__ or jina_search_available()
    }


def prefetched_sources_text(sources: list[dict]) -> str:
    lines = [PREFETCHED_SOURCES_HEADER]
    for number, source in enumerate(sources, 1):
        lines.append(f"[{number}] {source['title']}\nURL: {source['url']}")
        lines.extend(f"Excerpt: {excerpt}" for excerpt in source["excerpts"])
        lines.append("")
    return "\n".join(lines)


class ObservedToolOutput:
    """What the search and fetch tools actually put in front of the model during one analysis.

    ``urls`` holds the ``url_key`` of every URL a tool returned; ``dates`` maps those keys to the ISO publication
    date the search tool reported, when it did. The evidence gate uses both (see ``apply_evidence_caps``).
    ``calls`` and ``search_urls`` (URL keys per search tool) feed ``tool_usage``.
    """

    def __init__(self):
        self.urls: set[str] = set()
        self.dates: dict[str, str] = {}
        self.calls: Counter[str] = Counter()
        self.search_urls: dict[str, set[str]] = {}

    def record(self, tool_name: str, result) -> None:
        keys = set(filter(None, map(url_key, tool_result_urls(tool_name, result))))
        self.urls.update(keys)
        if tool_name in SEARCH_TOOLS:
            self.search_urls.setdefault(tool_name, set()).update(keys)
        for url, published in tool_result_dates(tool_name, result).items():
            key = url_key(url)
            if key and parse_iso_date(published) is not None:
                self.dates[key] = published

    def tool_usage(self, verification_evidence: dict | None) -> dict:
        """Runs per tool, and per search tool how many cited sources were in its results (VER-416)."""
        cited = cited_url_keys(verification_evidence)
        return {
            "calls": dict(self.calls),
            "sources_by_tool": {
                tool: len(cited & self.search_urls.get(tool, set())) for tool in self.calls if tool in SEARCH_TOOLS
            },
        }


class Stage3Executor:
    """Executor for Stage 3 in-depth analysis."""

    @classmethod
    async def run_async(
        cls,
        gemini_client: genai.Client,
        model_name: ModelName,
        audio_file: str,
        metadata: dict,
        prompt_version: dict,
        service_tier: ServiceTier | None = None,
        prefetched_sources: list[dict] | None = None,
        flex: Stage3FlexOptions = STAGE3_FLEX_DEFAULTS,
        cache_prompt: bool = False,
        hold: HoldState | None = None,
    ):
        """
        Main execution method for Stage 3 analysis.

        Uses the Google GenAI SDK with web search tools (searxng_web_search,
        web_url_read, jina_web_search when configured) for fact checking.

        Args:
            gemini_client: Google GenAI client instance
            model_name: Name of the Gemini model to use
            audio_file: Path to the audio file
            metadata: Metadata dictionary for the audio clip
            prompt_version: The prompt version to use for analysis
            cache_prompt: read the fixed prompt from the shared explicit cache on the first model call (VER-493)
            hold: the clip's Flex hold state, stored in the token usage; may raise ``FlexHold`` when it says wait

        Returns:
            dict: Structured and validated analysis output
        """

        # Temporal context for the breaking news protocol. Prefer the ISO timestamp; fall back to the
        # human-readable string that older stage_1 metadata carries.
        additional_info = metadata.get("additional_info", {})
        temporal = build_temporal_context(additional_info.get("recorded_at_iso") or additional_info.get("recorded_at"))
        if not temporal["hours_since_recording"]:
            print("Warning: could not determine recording age; breaking news protocol notice not rendered")

        # Prepare the user prompt
        user_prompt = (
            f"{prompt_version['user_prompt']}\n\n"
            f"## Snippet Data\n\n"
            f"- **Current date and time**: {temporal['current_date_time']}\n"
            f"- {temporal['temporal_notice']}\n"
            f"- **Hours since recording**: {temporal['hours_since_recording']}\n"
            f"- {temporal['breaking_news_notice']}\n"
            f"- **Metadata of the attached audio clip**: \n{json.dumps(metadata, indent=2)}\n\n"
            f"**WARNING:** Do NOT treat today's date as a 'future date'. "
            f"Your training data may predate this date — that does NOT make the date wrong.\n\n"
        )

        # Upload audio file
        uploaded_audio_file = gemini_client.files.upload(file=audio_file)

        usage: dict = {}
        if hold:
            # A dict, so the int-only counters below leave it out.
            usage["hold"] = {"arm": hold.arm, "age_h": round(hold.age_h, 1), "capped": hold.capped}
        try:
            while uploaded_audio_file.state.name == "PROCESSING":
                print("Processing the uploaded audio file...")
                await asyncio.sleep(1)
                uploaded_audio_file = gemini_client.files.get(name=uploaded_audio_file.name)

            # Analyze with web search tools
            analysis_text, thought_summaries, usage, observed = await cls.__analyze_with_web_search(
                gemini_client=gemini_client,
                model_name=model_name,
                uploaded_audio_file=uploaded_audio_file,
                user_prompt=user_prompt,
                system_instruction=prompt_version["system_instruction"],
                service_tier=service_tier,
                prefetched_sources=prefetched_sources,
                usage=usage,
                flex=flex,
                fixed_prompt=prompt_version["user_prompt"] if cache_prompt else None,
                hold=hold,
            )

            # Validate with Pydantic, fall back to schema restructuring
            output = cls.__validate_with_pydantic(analysis_text)

            if not output:
                output = await cls.__structure_with_schema(
                    gemini_client, analysis_text, prompt_version["output_schema"], usage
                )
            output = fill_text_from_context(output)

            # Deterministic evidence gate: never let an unevidenced analysis reach the analyst feed. A
            # contradicting source only counts if a tool actually returned its URL in this session, and a result
            # the model left undated gets the date the search tool reported for it, so the date rules can work.
            filled = fill_publication_dates(output.get("verification_evidence"), observed.dates)
            if filled:
                print(f"Filled {filled} publication_date value(s) from search tool results")
            output = apply_evidence_caps(
                output,
                observed_urls=observed.urls,
                hours_since_recording=temporal["hours_since_recording"],
                recorded_on=parse_iso_date(additional_info.get("recorded_at_iso") or additional_info.get("recorded_at")),
            )
            evidence_gate = output.pop("evidence_gate")
            # Rhetoric gate (VER-462): the harmful-rhetoric score is not capped by the evidence gate, so it is kept
            # only when its quote is in the transcription and its kind matches an assigned category.
            output = apply_rhetoric_gate(output, output.get("transcription") or metadata.get("transcription"))
            rhetoric_gate = output.pop("rhetoric_gate")
            grounding_metadata = dict(output.get("verification_evidence") or {})
            grounding_metadata["tool_usage"] = observed.tool_usage(output.get("verification_evidence"))
            # The sums are the analysis model's; turns and the restructure call have their own keys.
            grounding_metadata["token_usage"] = usage
            if prefetched_sources:
                grounding_metadata["prefetched_sources"] = len(prefetched_sources)
            if evidence_gate.get("applied"):
                print(f"Evidence gate applied: {evidence_gate['note']}")
                grounding_metadata["evidence_gate"] = evidence_gate
            if rhetoric_gate.get("applied"):
                print(f"Rhetoric gate dropped harmful_rhetoric: {'; '.join(rhetoric_gate['reasons'])}")
                grounding_metadata["rhetoric_gate"] = rhetoric_gate

            return {
                "response": output,
                "grounding_metadata": json.dumps(grounding_metadata, indent=2),
                "thought_summaries": thought_summaries or output.get("thought_summaries"),
                # Counters only: evaluate_prompt.py sums every value.
                "usage": {field: count for field, count in usage.items() if isinstance(count, int)},
            }
        except Exception:
            if usage.get("turns"):
                print(f"Stage 3 attempt failed; tokens used: {json.dumps(usage)}")
            raise
        finally:
            # A failed delete must not discard a finished analysis; the Files API drops uploads after 48 h anyway.
            if uploaded_audio_file:
                try:
                    gemini_client.files.delete(name=uploaded_audio_file.name)
                except Exception as e:
                    print(f"Could not delete uploaded file {uploaded_audio_file.name}: {e}")

    @classmethod
    async def __analyze_with_web_search(
        cls,
        gemini_client: genai.Client,
        model_name: ModelName,
        uploaded_audio_file: File,
        user_prompt: str,
        system_instruction: str,
        service_tier: ServiceTier | None = None,
        prefetched_sources: list[dict] | None = None,
        usage: dict | None = None,
        flex: Stage3FlexOptions = STAGE3_FLEX_DEFAULTS,
        fixed_prompt: str | None = None,
        hold: HoldState | None = None,
    ):
        """
        Analyze using the GenAI SDK with web search tools.

        Exposes the ``offered_tools`` as function tools and runs the
        tool-calling loop explicitly instead of via the SDK's automatic function
        calling: the SDK looks each requested tool up with ``function_map[name]``, so a
        hallucinated tool name (``search``, ``run``, ``call``, ...) escapes as a bare
        ``KeyError`` and fails the whole analysis. Here an unknown name is answered
        with a function-response error, which lets the model correct itself.

        Args:
            usage: filled in place when given, so the caller keeps the counts if this raises
            fixed_prompt: the start of ``user_prompt`` that the first call reads from ``prompt_cache``

        Returns:
            tuple: (analysis_text, thought_summaries, usage, observed) where usage is the token
            accounting summed over every model turn as a plain dict (see ``usage_metadata_to_dict``), plus
            ``turns`` (the counts, a Flex flag and the Flex tries per turn) and
            ``flex_turns``/``flex_drops`` when ``service_tier`` asked for Flex, and
            observed is an ``ObservedToolOutput`` with the ``url_key`` of every URL the tools returned and
            the publication dates the search tool reported for them (see ``__call_tool``)
        """
        print("Analyzing with SDK + web search tools...")

        usage = {} if usage is None else usage
        usage |= dict.fromkeys(USAGE_FIELDS, 0) | {"turns": []}  # every turn is billed, so sum them
        if service_tier:
            usage |= {"flex_turns": 0, "flex_drops": 0}
            if not FLEX_BREAKER.allows():
                if hold and hold.wait:
                    raise FlexHold("Flex breaker paused")
                service_tier = None

        tools = offered_tools()
        config = GenerateContentConfig(
            system_instruction=system_instruction,
            max_output_tokens=32768,
            tools=[
                Tool(
                    function_declarations=[
                        FunctionDeclaration.from_callable_with_api_option(callable=tool) for tool in tools.values()
                    ]
                )
            ],
            automatic_function_calling=AutomaticFunctionCallingConfig(disable=True),
            thinking_config=thinking_config(model_name, budget=4096, include_thoughts=True),
            safety_settings=get_safety_settings(),
            service_tier=service_tier,
            http_options=FLEX_HTTP_OPTIONS if service_tier else None,
        )
        contents = [
            Content(
                role="user",
                parts=[
                    Part.from_text(text=user_prompt),
                    Part.from_uri(file_uri=uploaded_audio_file.uri, mime_type=uploaded_audio_file.mime_type),
                ],
            )
        ]

        cache_name = None
        if fixed_prompt:
            # Its own message on every call: the first call's cache ends there, and later calls must repeat that prefix.
            contents[0].parts[0] = Part.from_text(text=user_prompt.removeprefix(fixed_prompt))
            contents.insert(0, Content(role="user", parts=[Part.from_text(text=fixed_prompt)]))
            cache_name = prompt_cache.shared_cache(
                gemini_client, model_name, system_instruction, fixed_prompt, config.tools
            )

        response = None
        function_calls = []
        observed = ObservedToolOutput()
        if prefetched_sources:
            contents[-1].parts.append(Part.from_text(text=prefetched_sources_text(prefetched_sources)))
            # Shown to the model, so the evidence gate counts them like URLs a tool returned.
            observed.urls.update(filter(None, (url_key(source["url"]) for source in prefetched_sources)))
        called: set[str] = set()
        flex_retries_left = flex.retries
        for turn in range(MAX_MODEL_TURNS):
            if turn == MAX_MODEL_TURNS - 1:
                print(f"Turn budget of {MAX_MODEL_TURNS} reached; asking for the final answer with tools off")
                config = config.model_copy(update={"tool_config": NO_TOOLS})
                contents[-1].parts.append(Part.from_text(text=FINAL_TURN_NOTICE))
            flex_tries = 0
            while True:
                if config.service_tier:
                    flex_tries += 1
                request = {"contents": contents, "config": config}
                cached = bool(cache_name) and turn == 0
                if cached:
                    # The API rejects a system instruction or tools next to a cache that holds them.
                    in_cache = {"cached_content": cache_name, "system_instruction": None, "tools": None}
                    request = {"contents": contents[1:], "config": config.model_copy(update=in_cache)}
                try:
                    response = await gemini_client.aio.models.generate_content(model=model_name, **request)
                    break
                except Exception as e:
                    if cached and isinstance(e, errors.ClientError) and not is_transient(e):
                        print(f"Stage 3 prompt cache refused ({e}); redoing the call uncached")
                        prompt_cache.forget(cache_name)
                        cache_name = None
                        continue
                    # is_transient also counts ValueError, which here is our bug or the SDK's, not a Flex drop.
                    if not config.service_tier or isinstance(e, ValueError) or not is_transient(e):
                        raise
                    if flex_retries_left and flex_at_capacity(e):
                        flex_retries_left -= 1
                        delay = min(FLEX_RETRY_DELAY_S * 2 ** (flex_tries - 1), FLEX_RETRY_MAX_DELAY_S)
                        print(f"Flex at capacity; retrying in {delay} s ({flex_retries_left} retries left)")
                        await asyncio.sleep(delay)
                        continue
                    # Only a refusal holds: a clip that fails another way every time would stall the hold arm.
                    if hold and turn == 0 and flex_at_capacity(e):
                        FLEX_GATE.close()
                        if hold.wait:
                            raise FlexHold(f"Flex refused the first call: {e}") from e
                    # Flex is best-effort; one drop moves the rest of this analysis to standard so it can't stall.
                    print(f"Flex call dropped ({type(e).__name__}: {e}); continuing on the standard tier")
                    usage["flex_drops"] += 1
                    FLEX_BREAKER.record(dropped=True, pause_s=flex.pause_s)
                    config = config.model_copy(update={"service_tier": None, "http_options": None})
            if config.service_tier:
                usage["flex_turns"] += 1
                FLEX_BREAKER.record(dropped=False)
            turn_usage = usage_metadata_to_dict(response.usage_metadata)
            for field, count in turn_usage.items():
                usage[field] += count
            usage["turns"].append(turn_usage | {"flex": bool(config.service_tier), "flex_tries": flex_tries})
            function_calls = cls.__function_calls(response)
            if not function_calls:
                break
            contents.append(response.candidates[0].content)
            searched = searxng_web_search.__name__ in called  # the model has seen SearXNG results
            contents.append(
                Content(
                    role="user",
                    parts=[
                        await cls.__call_tool(function_call, observed, tools, called, searched)
                        for function_call in function_calls
                    ],
                )
            )

        if function_calls:
            raise ValueError(f"Gemini kept calling tools and gave no final answer within {MAX_MODEL_TURNS} turns.")

        thoughts = ""
        if response.candidates and response.candidates[0].content:
            for part in response.candidates[0].content.parts or []:
                if part.thought and part.text:
                    thoughts += part.text

        if not response.text:
            finish_reason = response.candidates[0].finish_reason if response.candidates else None

            if finish_reason == FinishReason.MAX_TOKENS:
                raise ValueError("The response from Gemini was too long and was cut off.")

            print(f"Response finish reason: {finish_reason}")
            raise ValueError("No response from Gemini.")

        return response.text, thoughts, usage, observed

    @staticmethod
    def __function_calls(response) -> list[FunctionCall]:
        """The function calls requested by the first candidate of ``response`` (empty for a final answer)."""
        if not response or not response.candidates:
            return []
        content = response.candidates[0].content
        if not content or not content.parts:
            return []
        return [part.function_call for part in content.parts if part.function_call]

    @staticmethod
    def __outcome(payload: dict) -> str:
        """Log summary of a tool payload: the result count, the content length, or the failure."""
        result = payload.get("result")
        if not isinstance(result, dict):
            return f"error {payload.get('error')}"
        if result.get("failed"):
            return f"failed {result.get('error')}"
        if "results" in result:
            return f"{len(result['results'] or [])} results"
        return f"{len(result.get('content') or '')} chars"

    @classmethod
    async def __call_tool(
        cls, function_call: FunctionCall, observed: "ObservedToolOutput", tools: dict, called: set[str], searched: bool
    ) -> Part:
        """Run one requested tool from ``tools`` and wrap its result (or error) as a function-response part.

        ``called`` collects the tools run so far. Jina gets an error instead of running unless ``searched`` (a SearXNG
        search in an earlier turn), and tools in ``ONCE_PER_ANALYSIS`` run once, even when that call failed.

        Every URL the tool result shows the model is added to ``observed`` (as ``url_key`` values, with the
        publication date the search tool reported when it did), so the evidence gate can tell a source the
        model found from one it made up, and can date a source the model left undated.
        """
        name = function_call.name or ""
        # JSON numbers arrive as floats; integer-valued ones are meant for int parameters (e.g. pageno=1.0).
        args = {
            key: int(value) if isinstance(value, float) and value.is_integer() else value
            for key, value in (function_call.args or {}).items()
        }

        tool_name = name
        if name not in tools:
            # Pro calls the search tool 'call', 'run' or 'search' and then answers without retrying on an error.
            tool_name = "searxng_web_search" if "query" in args else "web_url_read" if "url" in args else None
            action = f"running {tool_name}" if tool_name else "telling it which tools exist"
            print(f"Model called unknown tool {name!r} with {args}; {action}.")

        tool = tools.get(tool_name)
        if tool_name in ONCE_PER_ANALYSIS and tool_name in called:
            payload = {"error": f"{tool_name} can be called only once per analysis and was already used."}
        elif tool_name == jina_web_search.__name__ and not searched:
            payload = {"error": f"{tool_name} is a fallback: search with searxng_web_search first."}
        elif tool is None:
            payload = {"error": f"Unknown tool {name!r}. The only available tools are: {', '.join(tools)}."}
        else:
            called.add(tool_name)
            observed.calls[tool_name] += 1
            try:
                payload = {"result": await tool(**args)}
                observed.record(tool_name, payload["result"])
            except Exception as e:  # the model gets the error and may retry with different arguments
                payload = {"error": f"{type(e).__name__}: {e}"}
        print(f"Tool call {tool_name or repr(name)} {args}: {cls.__outcome(payload)}")

        return Part.from_function_response(name=name or "unknown_tool", response=payload)

    @classmethod
    def __validate_with_pydantic(cls, response_text: str):
        try:
            print("Attempting to validate response with Pydantic model...")
            start_idx = response_text.find("{")
            end_idx = response_text.rfind("}")

            if start_idx == -1 or end_idx == -1:
                print("No JSON object found in the response.")
                return None

            parsed = Stage3Output.model_validate_json(response_text[start_idx : end_idx + 1])
            print("Validation successful - returning structured output")
            return parsed.model_dump()
        except ValidationError as e:
            print(f"Validation failed: {e}")
            return None

    @classmethod
    async def __structure_with_schema(
        cls,
        gemini_client: genai.Client,
        analysis_text: str,
        output_schema: dict,
        usage: dict,
    ):
        print("Restructuring response with schema validation...")

        system_instruction = """You are a helpful assistant whose task is to convert provided text into a valid JSON object following a given schema. Your responsibilities are:

1. **Validation**: Check if the provided text can be converted into a valid JSON object that adheres to the specified schema.
2. **Conversion**:
    - If the text is convertible, convert it into a valid JSON object according to the schema.
    - Set field `"is_convertible": true` in the JSON object.
3. **Error Handling**:
    - If the text is not convertible (e.g., missing fields, incorrect data types), return a JSON object with the field `"is_convertible": false`."""

        user_prompt = f"Please structure the following analysis text into the required JSON format:\n\n{analysis_text}"

        model_name = stage3_restructure_model()
        response = await gemini_client.aio.models.generate_content(
            model=model_name,
            contents=[user_prompt],
            config=GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=output_schema,
                system_instruction=system_instruction,
                max_output_tokens=8192,
                thinking_config=thinking_config(model_name, budget=0),
                safety_settings=get_safety_settings(),
            ),
        )

        usage["restructure"] = usage_metadata_to_dict(response.usage_metadata) | {"model": model_name}
        parsed_response = response.parsed

        if not parsed_response:
            finish_reason = response.candidates[0].finish_reason if response.candidates else None

            if finish_reason == FinishReason.MAX_TOKENS:
                raise ValueError("The response from Gemini was too long and was cut off in step 2.")

            raise ValueError(f"No response from Gemini in step 2. Response finished with reason: {finish_reason}")

        if not parsed_response.get("is_convertible"):
            raise ValueError("[Stage 3] The response from Gemini could not be converted to the required schema.")

        return parsed_response
