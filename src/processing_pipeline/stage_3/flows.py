import asyncio
import os

import boto3
from google import genai
from prefect.flows import Flow
from prefect.client.schemas import FlowRun, State
from prefect.task_runners import ConcurrentTaskRunner

from processing_pipeline.constants import ProcessingStatus, PromptStage
from processing_pipeline.gemini_retry import GEMINI_HTTP_OPTIONS
from processing_pipeline.model_config import stage3_flex_hold, stage3_repeat_dedup
from processing_pipeline.stage_3 import executors, rozio
from processing_pipeline.stage_3.tasks import (
    copy_repeat_analysis,
    download_audio_file_from_s3,
    fetch_a_new_snippet_from_supabase,
    fetch_a_specific_snippet_from_supabase,
    find_repeat_source,
    hold_state,
    process_snippet,
)
from processing_pipeline.supabase_utils import SupabaseClient
from utils import optional_flow


def reset_snippet_status_hook(flow: Flow, flow_run: FlowRun, state: State):
    # Prefect may call this from the serve process after killing the run, so claims come from the DB (VER-479)
    supabase_client = SupabaseClient(supabase_url=os.getenv("SUPABASE_URL"), supabase_key=os.getenv("SUPABASE_KEY"))
    snippet_ids = flow_run.parameters.get("snippet_ids", None)

    if not snippet_ids:
        released = supabase_client.release_flow_run_snippets(flow_run.id, count_attempt=state.is_crashed())
        print(f"Released snippets claimed by flow run {flow_run.id}: {released}")
        return

    for snippet_id in snippet_ids:
        snippet = fetch_a_specific_snippet_from_supabase(supabase_client, snippet_id)
        if snippet and snippet["status"] == ProcessingStatus.PROCESSING:
            supabase_client.set_snippet_status(snippet_id, ProcessingStatus.NEW)


@optional_flow(
    name="Stage 3: In-depth Analysis",
    log_prints=True,
    task_runner=ConcurrentTaskRunner,
    on_crashed=[reset_snippet_status_hook],
    on_cancellation=[reset_snippet_status_hook],
)
async def in_depth_analysis(snippet_ids, skip_review, repeat):
    rozio.api_key()  # Validate the selected provider before claiming a snippet.

    # Setup S3 Client
    R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME")
    s3_client = boto3.client(
        "s3",
        endpoint_url=os.getenv("R2_ENDPOINT_URL"),
        aws_access_key_id=os.getenv("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("R2_SECRET_ACCESS_KEY"),
    )

    # Setup Gemini client
    GEMINI_KEY = os.getenv("GOOGLE_GEMINI_KEY")
    if not GEMINI_KEY:
        raise ValueError("No Gemini API key set (GOOGLE_GEMINI_KEY)")
    gemini_client = genai.Client(api_key=GEMINI_KEY, http_options=GEMINI_HTTP_OPTIONS)

    # Setup Supabase client
    supabase_client = SupabaseClient(supabase_url=os.getenv("SUPABASE_URL"), supabase_key=os.getenv("SUPABASE_KEY"))

    # Load prompt version
    prompt_version = supabase_client.get_active_prompt(PromptStage.STAGE_3)

    if snippet_ids:
        for id in snippet_ids:
            snippet = fetch_a_specific_snippet_from_supabase(supabase_client, id)
            if snippet:
                supabase_client.claim_snippet_by_id(snippet["id"])
                print(f"Found the snippet: {snippet['id']}")
                local_file = download_audio_file_from_s3(s3_client, R2_BUCKET_NAME, snippet["file_path"])

                # Process the snippet
                await process_snippet(
                    supabase_client=supabase_client,
                    gemini_client=gemini_client,
                    snippet=snippet,
                    local_file=local_file,
                    skip_review=skip_review,
                    prompt_version=prompt_version,
                )

                print(f"Delete the downloaded snippet clip: {local_file}")
                os.remove(local_file)
    else:
        repeat_dedup = stage3_repeat_dedup()
        flex_hold = stage3_flex_hold()
        while True:
            # Closed gate: the claim skips clips that may wait for Flex (VER-499)
            gate_closed = bool(flex_hold) and executors.FLEX_GATE.closed()
            # TODO: Retry failed snippets (status: Error)
            snippet = fetch_a_new_snippet_from_supabase(supabase_client, flex_hold, gate_closed)

            copied = False
            if snippet and repeat_dedup:
                source = find_repeat_source(supabase_client, snippet, prompt_version["id"])
                copied = bool(source) and copy_repeat_analysis(supabase_client, snippet, source)

            if snippet and not copied:
                hold = hold_state(snippet, flex_hold, gate_closed) if flex_hold else None
                if hold and hold.capped:
                    print(f"Hold cap passed: {snippet['id']} {hold.age_h:.1f} h, running as today")
                local_file = download_audio_file_from_s3(s3_client, R2_BUCKET_NAME, snippet["file_path"])

                # Process the snippet
                await process_snippet(
                    supabase_client=supabase_client,
                    gemini_client=gemini_client,
                    snippet=snippet,
                    local_file=local_file,
                    skip_review=skip_review,
                    prompt_version=prompt_version,
                    hold=hold,
                )

                print(f"Delete the downloaded snippet clip: {local_file}")
                os.remove(local_file)

            # Stop the flow if we're not meant to repeat the process
            if not repeat:
                break

            if snippet:
                sleep_time = 2
            else:
                sleep_time = 60

            print(f"Sleep for {sleep_time} seconds before the next iteration")
            await asyncio.sleep(sleep_time)
