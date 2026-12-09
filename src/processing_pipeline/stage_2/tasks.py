from datetime import datetime, timedelta
import os
from pydub import AudioSegment
from processing_pipeline.model_config import stage2_clip_options
from utils import optional_task


@optional_task(log_prints=True, retries=3)
def fetch_a_new_stage_1_llm_response_from_supabase(supabase_client):
    response = supabase_client.get_a_new_stage_1_llm_response_and_reserve_it()
    if response:
        print(f"Found a new stage-1 LLM response: {response['id']}")
        return response
    else:
        print("No new stage-1 LLM responses found")
        return None


@optional_task(log_prints=True, retries=3)
def download_audio_file_from_s3(s3_client, r2_bucket_name, file_path):
    return __download_audio_file_from_s3(s3_client, r2_bucket_name, file_path)


def __download_audio_file_from_s3(s3_client, r2_bucket_name, file_path):
    file_name = os.path.basename(file_path)
    s3_client.download_file(r2_bucket_name, file_path, file_name)
    return file_name


def mark_llm_response_as_error(supabase_client, llm_response_id, error):
    try:
        supabase_client.set_stage_1_llm_response_status(llm_response_id, "Error", str(error))
    except Exception as status_error:
        # Raising would end the loop; the row stays Processing until the stuck sweep requeues it.
        print(f"Could not mark llm response {llm_response_id} as Error: {type(status_error).__name__}: {status_error}")


@optional_task(log_prints=True, retries=3)
def upload_to_r2_and_clean_up(s3_client, r2_bucket_name, folder_name, file_path):
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"File {file_path} does not exist.")

    file_name = os.path.basename(file_path)
    destination_path = f"{folder_name}/snippets/{file_name}"
    s3_client.upload_file(file_path, r2_bucket_name, destination_path)
    print(f"File {file_path} uploaded to R2 as {destination_path}")
    os.remove(file_path)
    return destination_path


# Supports "HH:MM:SS", "H:MM:SS", "MM:SS", "M:SS", etc.
def convert_formatted_time_str_to_seconds(time_str):
    parts = time_str.strip().split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
        total_seconds = float(hours) * 3600 + float(minutes) * 60 + float(seconds)
    elif len(parts) == 2:
        minutes, seconds = parts
        total_seconds = float(minutes) * 60 + float(seconds)
    elif len(parts) == 1:
        total_seconds = float(parts[0])
    else:
        raise ValueError("Invalid time format. Expected formats like 'HH:MM:SS', 'MM:SS', or 'SS'.")

    return int(round(total_seconds))


def clamp_to_audio(start_time, end_time, duration):
    """``(start, end)`` in whole seconds clamped to ``[0, duration]``.

    Word timestamps (and the model) can put an end a little past the audio, e.g. 1800 s on a recording that decodes
    to 1799.9 s or was trimmed to 1799 s for Transcribe; that is clamped with a warning instead of failing the whole
    response. A snippet that ends before it starts, or starts past the end of the audio, still raises.
    """
    if start_time > end_time:
        raise ValueError("start_time must be less than or equal to end_time.")

    clamped_start = max(0, start_time)
    clamped_end = min(duration, end_time)
    if clamped_start > clamped_end:
        raise ValueError(
            f"start_time ({start_time} s) must be within the audio duration of {duration} seconds."
        )
    if (clamped_start, clamped_end) != (start_time, end_time):
        print(
            f"Warning: snippet {start_time}-{end_time} s is outside the audio (0-{duration} s); "
            f"clamped to {clamped_start}-{clamped_end} s"
        )
    return clamped_start, clamped_end


@optional_task(log_prints=True)
def extract_snippet_clip(
    audio,
    output_file,
    formatted_start_time,
    formatted_end_time,
    context_before_seconds,
    context_after_seconds,
    formatted_recorded_at,
):
    # Convert formatted time strings (HH:MM:SS) to seconds
    start_time = convert_formatted_time_str_to_seconds(formatted_start_time)
    end_time = convert_formatted_time_str_to_seconds(formatted_end_time)

    # Clamp start_time and end_time to the audio duration
    duration = int(len(audio) / 1000)  # Duration in seconds
    start_time, end_time = clamp_to_audio(start_time, end_time, duration)

    # Include surrounding context to the snippet
    new_start_time = max(0, start_time - context_before_seconds)
    new_end_time = min(duration, end_time + context_after_seconds)

    # Slice the audio segment
    subclip = audio[(new_start_time * 1000) : (new_end_time * 1000)]

    # Export the subclip
    subclip.export(output_file, format="mp3")
    print(f"Snippet clip is extracted successfully: {output_file}")

    # Calculate the duration of the snippet clip (in seconds)
    snippet_duration = new_end_time - new_start_time

    # Calculate the start and end time of the snippet within the snippet clip
    snippet_start_time = start_time - new_start_time
    snippet_end_time = snippet_start_time + (end_time - start_time)

    # Calculate the snippet recorded_at
    # snippet_recorded_at = full length audio_file's recorded_at + snippet clip's start_time (in seconds) OR
    # snippet_recorded_at = formatted_recorded_at + new_start_time
    snippet_recorded_at = datetime.fromisoformat(formatted_recorded_at.replace("Z", "+00:00")) + timedelta(
        seconds=new_start_time
    )

    # Format snippet duration, recorded_at, start and end times
    formatted_snippet_duration = f"{(snippet_duration // 60):02}:{(snippet_duration % 60):02}"
    formatted_snippet_start_time = f"{(snippet_start_time // 60):02}:{(snippet_start_time % 60):02}"
    formatted_snippet_end_time = f"{(snippet_end_time // 60):02}:{(snippet_end_time % 60):02}"
    formatted_snippet_recorded_at = snippet_recorded_at.isoformat()
    print(
        f"Snippet clip duration: {formatted_snippet_duration}\n"
        f"Snippet clip start_time: {formatted_snippet_start_time}\n"
        f"Snippet clip end_time: {formatted_snippet_end_time}\n"
        f"Snippet recorded_at: {formatted_snippet_recorded_at}\n"
    )

    return (
        formatted_snippet_duration,
        formatted_snippet_start_time,
        formatted_snippet_end_time,
        formatted_snippet_recorded_at,
    )


def has_word_times(snippet):
    """True when Stage 1 anchored the snippet to word timestamps (``start_s``/``end_s`` set, see stage_1/anchor.py)."""
    return snippet.get("start_s") is not None and snippet.get("end_s") is not None


def _format_mm_ss(seconds):
    """Whole seconds -> ``MM:SS``, minutes not wrapped into hours (the format ``extract_snippet_clip`` writes)."""
    return f"{(seconds // 60):02}:{(seconds % 60):02}"


@optional_task(log_prints=True)
def extract_snippet_clip_at_word_times(
    audio,
    output_file,
    start_s,
    end_s,
    context_before_s,
    context_after_s,
    formatted_recorded_at,
):
    """``extract_snippet_clip`` for a snippet with word times (STAGE2_USE_WORD_TIMES=true).

    The clip runs from ``start_s - context_before_s`` to ``end_s + context_after_s`` (float seconds, cut at
    millisecond precision), clamped to the audio. The returned values keep the columns' meaning: ``start_time`` and
    ``end_time`` are positions inside the clip as whole-second ``MM:SS`` (start rounded down so the frontend's seek
    lands just before the first word, end rounded up but never past the clip), ``duration`` is the clip length rounded
    to the nearest second, and ``recorded_at`` is the recording's start plus the clip's offset.
    """
    audio_ms = len(audio)
    start_s, end_s = clamp_to_audio(float(start_s), float(end_s), audio_ms / 1000)
    start_ms = round(start_s * 1000)
    end_ms = round(end_s * 1000)

    clip_start_ms = max(0, start_ms - round(context_before_s * 1000))
    clip_end_ms = min(audio_ms, end_ms + round(context_after_s * 1000))

    subclip = audio[clip_start_ms:clip_end_ms]
    subclip.export(output_file, format="mp3")
    print(f"Snippet clip is extracted successfully (word times): {output_file}")

    clip_ms = clip_end_ms - clip_start_ms
    snippet_duration = (clip_ms + 500) // 1000
    snippet_start_time = (start_ms - clip_start_ms) // 1000
    snippet_end_time = min(-(-(end_ms - clip_start_ms) // 1000), snippet_duration)

    snippet_recorded_at = datetime.fromisoformat(formatted_recorded_at.replace("Z", "+00:00")) + timedelta(
        milliseconds=clip_start_ms
    )

    formatted_snippet_duration = _format_mm_ss(snippet_duration)
    formatted_snippet_start_time = _format_mm_ss(snippet_start_time)
    formatted_snippet_end_time = _format_mm_ss(snippet_end_time)
    formatted_snippet_recorded_at = snippet_recorded_at.isoformat()
    print(
        f"Snippet word times: {start_s:.3f}-{end_s:.3f} s; clip {clip_start_ms / 1000:.3f}-{clip_end_ms / 1000:.3f} s\n"
        f"Snippet clip duration: {formatted_snippet_duration}\n"
        f"Snippet clip start_time: {formatted_snippet_start_time}\n"
        f"Snippet clip end_time: {formatted_snippet_end_time}\n"
        f"Snippet recorded_at: {formatted_snippet_recorded_at}\n"
    )

    return (
        formatted_snippet_duration,
        formatted_snippet_start_time,
        formatted_snippet_end_time,
        formatted_snippet_recorded_at,
    )


@optional_task(log_prints=True, retries=3)
def insert_new_snippet_to_snippets_table_in_supabase(
    supabase_client,
    snippet_uuid,
    audio_file_id,
    stage_1_llm_response_id,
    file_path,
    file_size,
    recorded_at,
    duration,
    start_time,
    end_time,
):
    supabase_client.insert_snippet(
        uuid=snippet_uuid,
        audio_file_id=audio_file_id,
        stage_1_llm_response_id=stage_1_llm_response_id,
        file_path=file_path,
        file_size=file_size,
        recorded_at=recorded_at,
        duration=duration,
        start_time=start_time,
        end_time=end_time,
    )


@optional_task(log_prints=True)
def ensure_correct_timestamps(audio, snippets, use_word_times=False):
    duration = int(len(audio) / 1000)  # Duration in seconds

    for snippet in snippets:
        if use_word_times and has_word_times(snippet):
            # The word times are what will be cut; check them against the exact audio length
            clamp_to_audio(float(snippet["start_s"]), float(snippet["end_s"]), len(audio) / 1000)
            continue

        start_time = snippet["start_time"]
        end_time = snippet["end_time"]

        # Convert formatted time strings (HH:MM:SS) to seconds
        start_time = convert_formatted_time_str_to_seconds(start_time)
        end_time = convert_formatted_time_str_to_seconds(end_time)

        # Raises on start > end or a start past the end of the audio; an end past it is clamped when clipping
        clamp_to_audio(start_time, end_time, duration)


@optional_task(log_prints=True)
def process_llm_response(
    supabase_client,
    llm_response,
    local_file,
    s3_client,
    r2_bucket_name,
    context_before_seconds,
    context_after_seconds,
):
    try:
        print(f"Processing llm response {llm_response['id']}")
        if not os.path.isfile(local_file):
            raise FileNotFoundError(f"Audio file {local_file} does not exist.")

        # STAGE2_USE_WORD_TIMES and its padding; unset = today's whole-second cut with the flow's padding
        clip_options = stage2_clip_options(context_before_seconds, context_after_seconds)

        print("Loading the audio file into the memory")
        audio = AudioSegment.from_mp3(local_file)
        flagged_snippets = (llm_response["detection_result"] or {}).get("flagged_snippets", [])

        # A requeued row may be partly clipped already, and the segment uuid is the primary key of its snippet
        if flagged_snippets:
            snippet_ids = [snippet["uuid"] for snippet in flagged_snippets]
            clipped_ids = {row["id"] for row in fetch_snippets_from_supabase(supabase_client, snippet_ids)}
            if clipped_ids:
                print(f"Skipping {len(clipped_ids)} snippet(s) that already exist")
            flagged_snippets = [snippet for snippet in flagged_snippets if snippet["uuid"] not in clipped_ids]
        ensure_correct_timestamps(audio, flagged_snippets, clip_options.use_word_times)

        for snippet in flagged_snippets:
            uuid = snippet["uuid"]
            start_time = snippet["start_time"]
            end_time = snippet["end_time"]
            output_file = f"snippet_{uuid}.mp3"
            parts = local_file.split("_")
            folder_name = f"{parts[0]}_{parts[1]}"

            if clip_options.use_word_times and has_word_times(snippet):
                snippet_duration, snippet_start_time, snippet_end_time, snippet_recorded_at = (
                    extract_snippet_clip_at_word_times(
                        audio,
                        output_file,
                        snippet["start_s"],
                        snippet["end_s"],
                        clip_options.context_before_s,
                        clip_options.context_after_s,
                        llm_response["audio_file"]["recorded_at"],
                    )
                )
            else:
                snippet_duration, snippet_start_time, snippet_end_time, snippet_recorded_at = extract_snippet_clip(
                    audio,
                    output_file,
                    start_time,
                    end_time,
                    context_before_seconds,
                    context_after_seconds,
                    llm_response["audio_file"]["recorded_at"],
                )
            file_size = os.path.getsize(output_file)

            uploaded_path = upload_to_r2_and_clean_up(s3_client, r2_bucket_name, folder_name, output_file)
            insert_new_snippet_to_snippets_table_in_supabase(
                supabase_client=supabase_client,
                snippet_uuid=uuid,
                audio_file_id=llm_response["audio_file"]["id"],
                stage_1_llm_response_id=llm_response["id"],
                file_path=uploaded_path,
                file_size=file_size,
                recorded_at=snippet_recorded_at,
                duration=snippet_duration,
                start_time=snippet_start_time,
                end_time=snippet_end_time,
            )

        # Release the memory of the audio file
        del audio

        print(f"Processing completed for llm response {llm_response['id']}")
        supabase_client.set_stage_1_llm_response_status(llm_response["id"], "Processed")

    except Exception as e:
        print(f"Failed to process llm response {llm_response['id']}: {e}")
        mark_llm_response_as_error(supabase_client, llm_response["id"], e)


@optional_task(log_prints=True, retries=3)
def fetch_stage_1_llm_response_from_supabase(supabase_client, stage_1_llm_response_id):
    response = supabase_client.get_stage_1_llm_response_by_id(
        id=stage_1_llm_response_id,
        select="id, detection_result",
    )
    if response:
        return response
    else:
        print(f"Stage-1 LLM response with id {stage_1_llm_response_id} not found")
        return None


@optional_task(log_prints=True, retries=3)
def fetch_snippets_from_supabase(supabase_client, snippet_ids):
    return supabase_client.get_snippets_by_ids(
        ids=snippet_ids,
        select="id, file_path",
    )


@optional_task(log_prints=True, retries=3)
def delete_snippet_from_r2(s3_client, r2_bucket_name, file_path):
    s3_client.delete_object(Bucket=r2_bucket_name, Key=file_path)


@optional_task(log_prints=True, retries=3)
def delete_snippet_from_supabase(supabase_client, snippet_id):
    supabase_client.delete_snippet(snippet_id)


@optional_task(log_prints=True, retries=3)
def reset_status_of_stage_1_llm_response(supabase_client, stage_1_llm_response_id):
    supabase_client.reset_stage_1_llm_response_status(stage_1_llm_response_id)
