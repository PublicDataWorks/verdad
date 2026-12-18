from dataclasses import replace
from datetime import datetime, timezone
from http import HTTPStatus
import json
import os
import uuid

from google import genai
from google.genai import errors
from prefect.runtime import flow_run

from processing_pipeline.constants import (
    ProcessingStatus,
    review_threshold,
)
from processing_pipeline.gemini_retry import with_retries
from processing_pipeline.processing_utils import postprocess_snippet
from processing_pipeline.model_config import (
    STAGE3_FLEX_DEFAULTS,
    Stage3FlexHold,
    stage3_fallback_model,
    stage3_flex_options,
    stage3_main_model,
    stage3_prefetch_sources,
    stage3_prompt_cache,
    stage3_service_tier,
)
from processing_pipeline.stage_3.executors import FlexHold, HoldState, Stage3Executor
from processing_pipeline.stage_3.web_tools import parallel_sources
from processing_pipeline.supabase_utils import SupabaseClient
from utils import optional_task


@optional_task(log_prints=True, retries=3)
def fetch_a_specific_snippet_from_supabase(supabase_client, snippet_id):
    response = supabase_client.get_snippet_by_id(
        id=snippet_id,
        select='*, audio_file(radio_station_name, radio_station_code, location_state, location_city, recorded_at, recording_day_of_week), stage_1_llm_response("detection_result")',
    )
    if response:
        return response
    else:
        print(f"Snippet with id {snippet_id} not found")
        return None


@optional_task(log_prints=True, retries=3)
def fetch_a_new_snippet_from_supabase(supabase_client, flex_hold=None, gate_closed=False):
    return __fetch_a_new_snippet_from_supabase(supabase_client, flex_hold, gate_closed)


def __fetch_a_new_snippet_from_supabase(supabase_client, flex_hold, gate_closed):
    response = supabase_client.get_a_new_snippet_and_reserve_it(
        flow_run.id, flex_hold=flex_hold, gate_closed=gate_closed
    )
    if response:
        print(f"Found a new snippet: {response['id']}")
        return response
    else:
        print("No new snippets found")
        return None


@optional_task(log_prints=True, retries=3)
def download_audio_file_from_s3(s3_client, r2_bucket_name, file_path):
    return __download_audio_file_from_s3(s3_client, r2_bucket_name, file_path)


def __download_audio_file_from_s3(s3_client, r2_bucket_name, file_path):
    file_name = os.path.basename(file_path)
    s3_client.download_file(r2_bucket_name, file_path, file_name)
    return file_name


@optional_task(log_prints=True, retries=3)
def update_snippet_in_supabase(
    supabase_client,
    snippet_id,
    gemini_response,
    grounding_metadata,
    thought_summaries,
    analyzed_by,
    status,
    error_message,
    stage_3_prompt_version_id=None,
):
    supabase_client.update_snippet(
        id=snippet_id,
        transcription=gemini_response["transcription"],
        translation=gemini_response["translation"],
        title=gemini_response["title"],
        summary=gemini_response["summary"],
        explanation=gemini_response["explanation"],
        disinformation_categories=gemini_response["disinformation_categories"],
        keywords_detected=gemini_response["keywords_detected"],
        language=gemini_response["language"],
        confidence_scores=gemini_response["confidence_scores"],
        emotional_tone=gemini_response.get("emotional_tone"),
        context=gemini_response["context"],
        political_leaning=gemini_response["political_leaning"],
        grounding_metadata=grounding_metadata,
        thought_summaries=thought_summaries,
        analyzed_by=analyzed_by,
        status=status,
        error_message=error_message,
        stage_3_prompt_version_id=stage_3_prompt_version_id,
    )


@optional_task(log_prints=True)
def get_metadata(snippet):
    return __get_metadata(snippet)


def __get_metadata(snippet):
    snippet_uuid = snippet["id"]
    flagged_snippets = snippet["stage_1_llm_response"]["detection_result"]["flagged_snippets"]
    metadata = {}
    for flagged_snippet in flagged_snippets:
        if flagged_snippet["uuid"] == snippet_uuid:
            metadata = flagged_snippet
            try:
                # Handle escaped unicode characters in the transcription
                metadata["transcription"] = flagged_snippet["transcription"].encode("latin-1").decode("unicode-escape")
            except (UnicodeError, AttributeError) as e:
                # Fallback to original transcription if decoding fails
                print(f"Warning: Failed to decode transcription: {e}")
                metadata["transcription"] = flagged_snippet["transcription"]

    audio_file = snippet["audio_file"]
    recorded_at = datetime.fromisoformat(snippet["recorded_at"]).astimezone(timezone.utc)
    audio_file["recorded_at"] = recorded_at.strftime("%B %-d, %Y %-I:%M %p")
    audio_file["recorded_at_iso"] = recorded_at.isoformat()
    audio_file["recording_day_of_week"] = recorded_at.strftime("%A")
    audio_file["time_zone"] = "UTC"
    metadata["additional_info"] = audio_file

    del metadata["start_time"]
    del metadata["end_time"]

    # TODO: Add these fields back once we've fixed the pipeline
    del metadata["explanation"]
    del metadata["keywords_detected"]

    metadata["start_time"] = snippet["start_time"].split(":", 1)[1]
    metadata["end_time"] = snippet["end_time"].split(":", 1)[1]
    metadata["duration"] = snippet["duration"].split(":", 1)[1]

    return metadata


def hold_state(snippet, flex_hold: Stage3FlexHold, gate_closed: bool) -> HoldState | None:
    """The clip's place under STAGE3_FLEX_HOLD (VER-499); None without a recording time."""
    if not snippet.get("recorded_at"):
        return None
    recorded_at = datetime.fromisoformat(snippet["recorded_at"]).astimezone(timezone.utc)
    age_h = (datetime.now(timezone.utc) - recorded_at).total_seconds() / 3600
    # Same arm rule as the reserve RPC (migration 20261208100000).
    arm = flex_hold.mode == "all" or uuid.UUID(snippet["id"]).bytes[15] % 2 == 0
    capped = arm and age_h >= flex_hold.max_h
    return HoldState(arm=arm, age_h=age_h, capped=capped, wait=arm and not capped and not gate_closed)


def stage_1_flagged(snippet) -> dict:
    detection_result = (snippet.get("stage_1_llm_response") or {}).get("detection_result") or {}
    for flagged_snippet in detection_result.get("flagged_snippets") or []:
        if flagged_snippet.get("uuid") == snippet["id"]:
            return flagged_snippet
    return {}


def stage_1_excerpt(snippet):
    return stage_1_flagged(snippet).get("transcription")


async def prefetch_sources(snippet) -> list[dict] | None:
    """Parallel's web sources for the clip (VER-481); None when off, on any failure or with no Stage 1 explanation."""
    if not stage3_prefetch_sources():
        return None
    try:
        explanation = stage_1_flagged(snippet).get("explanation")
        if not explanation:
            return None
        sources = await parallel_sources(explanation)
    except Exception as e:
        print(f"Source pre-fetch failed for snippet {snippet['id']}, analyzing without: {type(e).__name__}: {e}")
        return None
    print(f"Pre-fetched {len(sources)} sources for snippet {snippet['id']}")
    return sources


@optional_task(log_prints=True)
def find_repeat_source(supabase_client, snippet, prompt_version_id):
    # Only the Stage 1 excerpt exists before Stage 3; any failure means no repeat.
    try:
        excerpt = stage_1_excerpt(snippet)
        if not excerpt or not snippet.get("radio_station_code"):
            return None
        source_id = supabase_client.find_stage3_repeat_source(
            station=snippet["radio_station_code"],
            recorded_at=snippet["recorded_at"],
            excerpt=excerpt,
            prompt_version_id=prompt_version_id,
        )
        source = supabase_client.get_snippet_by_id(id=source_id, select="*") if source_id else None
    except Exception as e:
        print(f"Repeat lookup failed for snippet {snippet['id']}, running Stage 3: {type(e).__name__}: {e}")
        return None
    if source:
        print(f"Snippet {snippet['id']} repeats {source['id']}")
    return source


@optional_task(log_prints=True)
def copy_repeat_analysis(supabase_client, snippet, source):
    """Copy the source's final (post-review) analysis onto the snippet. False when nothing was written."""
    try:
        supabase_client.update_snippet(
            id=snippet["id"],
            transcription=source["transcription"],
            translation=source["translation"],
            title=source["title"],
            summary=source["summary"],
            explanation=source["explanation"],
            disinformation_categories=source["disinformation_categories"],
            keywords_detected=source["keywords_detected"],
            language=source["language"],
            confidence_scores=source["confidence_scores"],
            emotional_tone=source["emotional_tone"],
            context=source["context"],
            political_leaning=source["political_leaning"],
            grounding_metadata=source["grounding_metadata"],
            thought_summaries=None,
            analyzed_by=source["analyzed_by"],
            status=ProcessingStatus.PROCESSED,
            error_message=None,
            stage_3_prompt_version_id=source["stage_3_prompt_version_id"],
            reviewed_at=source["reviewed_at"],
            reviewed_by=source["reviewed_by"],
            repeat_of=source["id"],
        )
    except Exception as e:
        print(f"Copying {source['id']} onto {snippet['id']} failed, running Stage 3: {type(e).__name__}: {e}")
        return False

    try:
        postprocess_snippet(supabase_client, snippet["id"], source["disinformation_categories"] or [])
    except Exception as e:
        error_message = f"[Stage 3 repeat] {type(e).__name__}: {e}"
        print(f"Snippet {snippet['id']}: {error_message}")
        try:
            supabase_client.set_snippet_status(snippet["id"], ProcessingStatus.ERROR, error_message)
        except Exception as status_error:
            print(f"Could not mark snippet {snippet['id']} as Error: {type(status_error).__name__}: {status_error}")
    return True


@optional_task(log_prints=True)
async def analyze_snippet(
    gemini_client, audio_file, metadata, prompt_version: dict, prefetched_sources=None, hold: HoldState | None = None
):
    """None when the clip is held for Flex: caught here, so a hold does not leave a Failed task run (VER-499)."""
    # Read outside with_retries: a bad value raises ValueError, which it would retry as transient.
    service_tier = stage3_service_tier()
    flex = stage3_flex_options()
    cache_prompt = stage3_prompt_cache()

    async def attempt():
        nonlocal hold
        # Only the first attempt may throw the clip back: a retry follows a paid call.
        attempt_hold, hold = hold, hold and replace(hold, wait=False)
        return await analyze_with_fallback(
            gemini_client, audio_file, metadata, prompt_version, service_tier, prefetched_sources, flex, cache_prompt,
            hold=attempt_hold,
        )

    try:
        return await with_retries(attempt)
    except FlexHold:
        return None


async def analyze_with_fallback(
    gemini_client,
    audio_file,
    metadata,
    prompt_version: dict,
    service_tier=None,
    prefetched_sources=None,
    flex=STAGE3_FLEX_DEFAULTS,
    cache_prompt=False,
    hold: HoldState | None = None,
):
    model = stage3_main_model()

    try:
        print(f"Attempting analysis with {model}")
        analyzing_response = await Stage3Executor.run_async(
            gemini_client=gemini_client,
            model_name=model,
            audio_file=audio_file,
            metadata=metadata,
            prompt_version=prompt_version,
            service_tier=service_tier,
            prefetched_sources=prefetched_sources,
            flex=flex,
            cache_prompt=cache_prompt,
            hold=hold,
        )
    except (errors.ServerError, errors.ClientError) as e:
        if e.code in [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN]:
            print(f"Auth error with {model} (code {e.code}): {e.message}")
            raise

        fallback_model = stage3_fallback_model()
        print(
            f"{e.__class__.__name__} with {model} (code {e.code}): {e.message} "
            f"Falling back to {fallback_model}"
        )

        model = fallback_model
        analyzing_response = await Stage3Executor.run_async(
            gemini_client=gemini_client,
            model_name=model,
            audio_file=audio_file,
            metadata=metadata,
            prompt_version=prompt_version,
            service_tier=None,
            prefetched_sources=prefetched_sources,
            hold=hold and replace(hold, wait=False),
        )

    return {
        **analyzing_response,
        "analyzed_by": model,
    }


@optional_task(log_prints=True)
async def process_snippet(
    supabase_client: SupabaseClient,
    gemini_client: genai.Client,
    snippet: dict,
    local_file: str,
    skip_review: bool,
    prompt_version: dict,
    hold: HoldState | None = None,
):
    print(f"Processing snippet: {local_file}")

    try:
        prefetched_sources = await prefetch_sources(snippet)  # before get_metadata drops the Stage 1 explanation
        metadata = get_metadata(snippet)
        print(f"Metadata:\n{json.dumps(metadata, indent=2, ensure_ascii=False)}")

        analyzing_response = await analyze_snippet(
            gemini_client=gemini_client,
            audio_file=local_file,
            metadata=metadata,
            prompt_version=prompt_version,
            prefetched_sources=prefetched_sources,
            hold=hold,
        )
        if analyzing_response is None:
            print(f"Flex hold: {snippet['id']} back to New, {hold.age_h:.1f} h old")
            try:
                supabase_client.set_snippet_status(snippet["id"], ProcessingStatus.NEW)
            except Exception as e:
                # Raising would end the loop; the clip stays Processing until the stuck sweep or the next restart.
                print(f"Could not put snippet {snippet['id']} back to New: {type(e).__name__}: {e}")
            return

        overall = analyzing_response["response"]["confidence_scores"]["overall"]
        needs_review = not skip_review and overall >= review_threshold(analyzing_response["analyzed_by"])
        status = ProcessingStatus.READY_FOR_REVIEW if needs_review else ProcessingStatus.PROCESSED

        update_snippet_in_supabase(
            supabase_client=supabase_client,
            snippet_id=snippet["id"],
            gemini_response=analyzing_response["response"],
            grounding_metadata=analyzing_response["grounding_metadata"],
            thought_summaries=analyzing_response["thought_summaries"],
            analyzed_by=analyzing_response["analyzed_by"],
            status=status,
            error_message=None,
            stage_3_prompt_version_id=prompt_version["id"],
        )

        if status == ProcessingStatus.PROCESSED:
            postprocess_snippet(
                supabase_client, snippet["id"], analyzing_response["response"]["disinformation_categories"]
            )

        print(f"Processing completed for audio file {local_file} - snippet ID: {snippet['id']}")

    except Exception as e:
        if isinstance(e, ExceptionGroup):
            error_message = "\n".join(f"- {type(exc).__name__}: {exc}" for exc in e.exceptions)
        else:
            error_message = f"{type(e).__name__}: {e}"
        print(f"Failed to process {local_file}:\n{error_message}")
        try:
            supabase_client.set_snippet_status(snippet["id"], ProcessingStatus.ERROR, error_message)
        except Exception as status_error:
            # Raising would end the loop; the clip stays Processing until the stuck sweep.
            print(f"Could not mark snippet {snippet['id']} as Error: {type(status_error).__name__}: {status_error}")
