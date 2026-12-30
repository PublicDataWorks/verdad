from enum import StrEnum

import httpx
from postgrest.exceptions import APIError
from supabase import create_client
from datetime import datetime, timezone
from processing_pipeline.constants import ProcessingStatus, PromptStage

# SQLSTATEs that clear on their own (statement/lock timeouts, deadlocks, serialization, server shutdown or
# restart, dropped connections), the PostgREST codes for "cannot reach Postgres" / "schema cache reloading"
# (returned with a JSON body, so `code` is the string, not the HTTP status), plus the gateway statuses
# PostgREST reports as `code` when the body is not JSON. Class 08 (connection exceptions) is matched by prefix.
TRANSIENT_CODES = {
    "57014",
    "57P01",
    "57P02",
    "57P03",
    "55P03",
    "40001",
    "40P01",
    "53300",
    "PGRST000",
    "PGRST001",
    "PGRST002",
    "502",
    "503",
    "504",
    "520",
    "522",
    "524",
    # Cloudflare could not connect to the origin, so the call never ran. 527 is out: Cloudflare no longer lists it.
    "521",
    "523",
    "525",
    "526",
    "530",
}
TRANSIENT_CODE_PREFIXES = ("08",)
TRANSIENT_HTTP_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


def is_transient_db_error(e: Exception) -> bool:
    if isinstance(e, APIError):
        code = str(e.code)
        return code in TRANSIENT_CODES or code.startswith(TRANSIENT_CODE_PREFIXES)
    return isinstance(e, TRANSIENT_HTTP_ERRORS)


def strip_nul(value):
    """Postgres text and jsonb cannot hold NUL: one in any field fails the whole write with 22P05."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {strip_nul(key): strip_nul(item) for key, item in value.items()}
    if isinstance(value, list):
        return [strip_nul(item) for item in value]
    return value


class SupabaseClient:
    def __init__(self, supabase_url, supabase_key):
        self.client = create_client(
            supabase_url,
            supabase_key,
        )

    def _reserve_work(self, rpc_name, params=None):
        # VER-378: a transient DB error here used to fail the whole stage loop until the next 6-hourly
        # restart. Report "no work" instead; the loop sleeps 60 s and asks again.
        try:
            request = self.client.rpc(rpc_name, params) if params else self.client.rpc(rpc_name)
            response = request.execute()
        except (APIError, httpx.TransportError) as e:
            if not is_transient_db_error(e):
                raise
            print(f"{rpc_name} failed with {type(e).__name__}: {e}. Treating as no work")
            return None
        return response.data or None

    def get_a_new_audio_file_and_reserve_it(self, flow_run_id=None):
        params = {"p_flow_run_id": str(flow_run_id)} if flow_run_id else None
        return self._reserve_work("fetch_a_new_audio_file_and_reserve_it", params)

    def release_flow_run_audio_files(self, flow_run_id, count_attempt):
        params = {"p_flow_run_id": str(flow_run_id), "p_count_attempt": count_attempt}
        return self.client.rpc("release_flow_run_audio_files", params).execute().data

    def get_a_new_stage_1_llm_response_and_reserve_it(self):
        return self._reserve_work("fetch_a_new_stage_1_llm_response_and_reserve_it")

    def get_a_new_snippet_and_reserve_it(self, flow_run_id=None, flex_hold=None, gate_closed=False):
        params = {"p_flow_run_id": str(flow_run_id)} if flow_run_id else {}
        if flex_hold:
            # Only with the Flex hold on: the function before migration 20261208100000 rejects these (VER-499)
            params |= {"p_hold_mode": flex_hold.mode, "p_hold_max_h": flex_hold.max_h, "p_gate_closed": gate_closed}
        return self._reserve_work("fetch_a_new_snippet_and_reserve_it", params)

    def release_flow_run_snippets(self, flow_run_id, count_attempt):
        params = {"p_flow_run_id": str(flow_run_id), "p_count_attempt": count_attempt}
        return self.client.rpc("release_flow_run_snippets", params).execute().data

    def claim_snippet_by_id(self, id):
        # Drops the last loop run's claim, or that run's cancel hook would requeue the clip under a by-id run
        update = {"status": ProcessingStatus.PROCESSING, "claimed_by_flow_run": None}
        return self.client.table("snippets").update(update).eq("id", id).execute().data

    def get_a_ready_for_review_snippet_and_reserve_it(self):
        return self._reserve_work("fetch_a_ready_for_review_snippet_and_reserve_it")

    def get_snippet_by_id(self, id, select="*"):
        response = self.client.table("snippets").select(select).eq("id", id).execute()
        return response.data[0] if response.data else None

    def get_snippets_by_ids(self, ids, select="*"):
        response = self.client.table("snippets").select(select).in_("id", ids).execute()
        return response.data

    def get_audio_file_by_id(self, id, select="*"):
        response = self.client.table("audio_files").select(select).eq("id", id).execute()
        return response.data[0] if response.data else None

    def get_stage_1_llm_response_by_id(self, id, select="*"):
        response = self.client.table("stage_1_llm_responses").select(select).eq("id", id).execute()
        return response.data[0] if response.data else None

    def set_audio_file_status(self, id, status, error_message=None):
        if error_message:
            response = (
                self.client.table("audio_files")
                .update({"status": status, "error_message": error_message})
                .eq("id", id)
                .execute()
            )
        else:
            response = self.client.table("audio_files").update({"status": status}).eq("id", id).execute()
        return response.data

    def set_stage_1_llm_response_status(self, id, status, error_message=None):
        if error_message:
            response = (
                self.client.table("stage_1_llm_responses")
                .update({"status": status, "error_message": error_message})
                .eq("id", id)
                .execute()
            )
        else:
            response = self.client.table("stage_1_llm_responses").update({"status": status}).eq("id", id).execute()
        return response.data

    def set_snippet_status(self, id, status, error_message=None):
        if error_message:
            response = (
                self.client.table("snippets")
                .update({"status": status, "error_message": error_message})
                .eq("id", id)
                .execute()
            )
        else:
            response = self.client.table("snippets").update({"status": status}).eq("id", id).execute()
        return response.data

    def insert_audio_file(
        self,
        radio_station_name,
        radio_station_code,
        location_state,
        recorded_at,
        recording_day_of_week,
        file_path,
        file_size,
        source_id=None,
        feed_item_id=None,
        source_offset_seconds=None,
    ):
        row = {
            "radio_station_name": radio_station_name,
            "radio_station_code": radio_station_code,
            "location_state": location_state,
            "recorded_at": recorded_at,
            "recording_day_of_week": recording_day_of_week,
            "file_path": file_path,
            "file_size": file_size,
        }
        # Feed pieces only (VER-522): radio inserts stay unchanged, so they work before and after the migration
        extra = {"source_id": source_id, "feed_item_id": feed_item_id, "source_offset_seconds": source_offset_seconds}
        row |= {key: value for key, value in extra.items() if value is not None}
        response = self.client.table("audio_files").insert(row).execute()
        return response.data[0]

    def get_enabled_feed_sources(self, types):
        # Like _reserve_work: a transient DB error means "nothing to poll this cycle", not a failed run
        try:
            response = self.client.table("sources").select("*").eq("enabled", True).in_("type", list(types)).execute()
        except (APIError, httpx.TransportError) as e:
            if not is_transient_db_error(e):
                raise
            print(f"Reading feed sources failed with {type(e).__name__}: {e}. Treating as no sources")
            return []
        return response.data or []

    def insert_feed_items(self, rows):
        """INSERT ... ON CONFLICT (source_id, external_item_id) DO NOTHING; returns only the rows inserted."""
        response = (
            self.client.table("feed_items")
            .upsert(rows, on_conflict="source_id,external_item_id", ignore_duplicates=True)
            .execute()
        )
        return response.data or []

    def update_source(self, id, fields):
        return self.client.table("sources").update(fields).eq("id", id).execute().data

    def get_source(self, id):
        response = self.client.table("sources").select("*").eq("id", id).execute()
        return response.data[0] if response.data else None

    def get_feed_item_statuses(self, source_id, external_item_ids, chunk_size=200):
        """{external_item_id: status} for the given ids of one source (chunked: the ids go in the URL)."""
        statuses = {}
        for start in range(0, len(external_item_ids), chunk_size):
            chunk = external_item_ids[start : start + chunk_size]
            response = (
                self.client.table("feed_items")
                .select("external_item_id, status")
                .eq("source_id", source_id)
                .in_("external_item_id", chunk)
                .execute()
            )
            statuses |= {row["external_item_id"]: row["status"] for row in response.data or []}
        return statuses

    def requeue_skipped_feed_items(self, source_id, external_item_ids):
        response = (
            self.client.table("feed_items")
            .update({"status": "new", "last_error": None})
            .eq("source_id", source_id)
            .eq("status", "skipped")
            .in_("external_item_id", external_item_ids)
            .execute()
        )
        return response.data or []

    def get_a_new_feed_item_and_reserve_it(self):
        """{"item": feed_items row, "source": sources row}, or None when nothing is claimable (VER-522)."""
        return self._reserve_work("fetch_a_new_feed_item_and_reserve_it")

    def update_feed_item(self, id, fields):
        return self.client.table("feed_items").update(fields).eq("id", id).execute().data

    def sweep_stuck_feed_items(self):
        return self.client.rpc("sweep_stuck_feed_items").execute().data

    def get_feed_sources_at_daily_cap(self):
        return self.client.rpc("feed_sources_at_daily_cap").execute().data or []

    def get_audio_files_for_feed_item(self, feed_item_id):
        response = (
            self.client.table("audio_files")
            .select("id, source_offset_seconds")
            .eq("feed_item_id", feed_item_id)
            .execute()
        )
        return response.data or []

    def get_active_prompt(self, stage: PromptStage, sub_stage: StrEnum | None = None):
        query = (
            self.client.table("prompt_versions")
            .select("*")
            .eq("stage", stage.value)
            .eq("is_active", True)
        )
        if sub_stage is not None:
            query = query.eq("sub_stage", sub_stage.value)
        else:
            query = query.is_("sub_stage", "null")
        response = query.limit(1).execute()
        if not response.data:
            raise ValueError(f"No active prompt version found for stage: {stage}, sub_stage: {sub_stage}")
        return response.data[0]

    def get_prompt_by_id(self, prompt_version_id: str):
        response = (
            self.client.table("prompt_versions")
            .select("*")
            .eq("id", prompt_version_id)
            .execute()
        )
        if not response.data:
            raise ValueError(f"Prompt version not found: {prompt_version_id}")
        return response.data[0]

    def insert_stage_1_llm_response(
        self,
        id,
        audio_file_id,
        initial_transcription,
        initial_detection_result,
        transcriptor,
        timestamped_transcription,
        detection_result,
        status,
        detection_prompt_version_id=None,
        transcription_prompt_version_id=None,
    ):
        # ignore_duplicates: a retry of an insert that already landed writes nothing (VER-505)
        response = (
            self.client.table("stage_1_llm_responses")
            .upsert(
                {
                    "id": id,
                    "audio_file": audio_file_id,
                    "initial_transcription": initial_transcription,
                    "initial_detection_result": initial_detection_result,
                    "transcriptor": transcriptor,
                    "timestamped_transcription": timestamped_transcription,
                    "detection_result": detection_result,
                    "status": status,
                    "detection_prompt_version_id": detection_prompt_version_id,
                    "transcription_prompt_version_id": transcription_prompt_version_id,
                },
                on_conflict="id",
                ignore_duplicates=True,
            )
            .execute()
        )
        return response.data[0] if response.data else None

    def insert_snippet(
        self,
        uuid,
        audio_file_id,
        stage_1_llm_response_id,
        file_path,
        file_size,
        recorded_at,
        duration,
        start_time,
        end_time,
    ):
        duration = self.ensure_time_format(duration)
        start_time = self.ensure_time_format(start_time)
        end_time = self.ensure_time_format(end_time)

        response = (
            self.client.table("snippets")
            .upsert(
                {
                    "id": uuid,
                    "audio_file": audio_file_id,
                    "stage_1_llm_response": stage_1_llm_response_id,
                    "file_path": file_path,
                    "file_size": file_size,
                    "recorded_at": recorded_at,
                    "duration": duration,
                    "start_time": start_time,
                    "end_time": end_time,
                },
                on_conflict="id",
                ignore_duplicates=True,
            )
            .execute()
        )
        return response.data

    def ensure_time_format(self, time_str):
        if not time_str:
            raise ValueError("Invalid time format. Expected format: 'HH:MM:SS'")

        # Ensure time_str is in the format "HH:MM:SS", in other words, it should have 2 colons
        match time_str.count(":"):
            case 0:
                return "00:00:" + time_str
            case 1:
                return "00:" + time_str
            case 2:
                return time_str
            case _:
                raise ValueError("Invalid time format. Expected format: 'HH:MM:SS'")

    def update_snippet(
        self,
        id,
        transcription,
        translation,
        title,
        summary,
        explanation,
        disinformation_categories,
        keywords_detected,
        language,
        confidence_scores,
        emotional_tone,
        context,
        political_leaning,
        grounding_metadata,
        thought_summaries,
        analyzed_by,
        status,
        error_message,
        stage_3_prompt_version_id=None,
        reviewed_at=None,
        reviewed_by=None,
        repeat_of=None,
    ):
        response = (
            self.client.table("snippets")
            .update(strip_nul(
                {
                    "transcription": transcription,
                    "translation": translation,
                    "title": title,
                    "summary": summary,
                    "explanation": explanation,
                    "disinformation_categories": disinformation_categories,
                    "keywords_detected": keywords_detected,
                    "language": language,
                    "confidence_scores": confidence_scores,
                    "emotional_tone": emotional_tone,
                    "context": context,
                    "political_leaning": political_leaning,
                    "grounding_metadata": grounding_metadata,
                    "thought_summaries": thought_summaries,
                    "analyzed_by": analyzed_by,
                    "previous_analysis": None,
                    "reviewed_at": reviewed_at,
                    "reviewed_by": reviewed_by,
                    "status": status,
                    "error_message": error_message,
                    "stage_3_prompt_version_id": stage_3_prompt_version_id,
                    "repeat_of": repeat_of,
                }
            ))
            .eq("id", id)
            .execute()
        )
        return response.data

    def find_stage3_repeat_source(self, station, recorded_at, excerpt, prompt_version_id):
        params = {
            "p_station": station,
            "p_recorded_at": recorded_at,
            "p_excerpt": excerpt,
            "p_prompt_version_id": prompt_version_id,
        }
        return self.client.rpc("find_stage3_repeat_source", params).execute().data or None

    def update_snippet_previous_analysis(self, id, previous_analysis):
        response = (
            self.client.table("snippets")
            .update({"previous_analysis": previous_analysis})
            .eq("id", id)
            .execute()
        )
        return response.data

    def submit_snippet_review(
        self,
        id,
        translation,
        title,
        summary,
        explanation,
        disinformation_categories,
        keywords_detected,
        language,
        confidence_scores,
        political_leaning,
        grounding_metadata,
        reviewed_by,
        thought_summaries=None
    ):
        response = (
            self.client.table("snippets")
            .update(strip_nul({
                "translation": translation,
                "title": title,
                "summary": summary,
                "explanation": explanation,
                "disinformation_categories": disinformation_categories,
                "keywords_detected": keywords_detected,
                "language": language,
                "confidence_scores": confidence_scores,
                "political_leaning": political_leaning,
                "grounding_metadata": grounding_metadata,
                "thought_summaries": thought_summaries,
                "status": "Processed",
                "error_message": None,
                "reviewed_at": datetime.now(timezone.utc).isoformat(),
                "reviewed_by": reviewed_by,
                "repeat_of": None,
            }))
            .eq("id", id)
            .execute()
        )
        return response.data

    def reset_snippet(self, id):
        response = (
            self.client.table("snippets")
            .update(
                {
                    "transcription": None,
                    "translation": None,
                    "title": None,
                    "summary": None,
                    "explanation": None,
                    "disinformation_categories": None,
                    "keywords_detected": None,
                    "language": None,
                    "confidence_scores": None,
                    "emotional_tone": None,
                    "context": None,
                    "political_leaning": None,
                    "status": "New",
                    "error_message": None,
                }
            )
            .eq("id", id)
            .execute()
        )
        return response.data

    def delete_snippet(self, id):
        response = self.client.table("snippets").delete().eq("id", id).execute()
        return response.data

    def update_stage_1_llm_response_detection_result(self, id, detection_result):
        response = (
            self.client.table("stage_1_llm_responses")
            .update({"detection_result": detection_result})
            .eq("id", id)
            .execute()
        )
        return response.data

    def update_stage_1_llm_response_timestamped_transcription(self, id, timestamped_transcription, transcriptor):
        response = (
            self.client.table("stage_1_llm_responses")
            .update({
                "timestamped_transcription": timestamped_transcription,
                "transcriptor": transcriptor
            })
            .eq("id", id)
            .execute()
        )
        return response.data

    def reset_stage_1_llm_response_status(self, id):
        response = (
            self.client.table("stage_1_llm_responses")
            .update({"status": "New", "error_message": None})
            .eq("id", id)
            .execute()
        )
        return response.data

    def create_new_label(self, text, text_spanish):
        # Check if the label with the same text already exists
        existing_label = (
            self.client.table("labels")
            .select("*")
            .eq("text", text)
            .execute()
        )

        if existing_label.data:
            print(f"Label '{text}' already exists")
            return existing_label.data[0]
        else:
            response = self.client.table("labels").insert({
                "text": text,
                "text_spanish": text_spanish,
                "is_ai_suggested": True,
            }).execute()
            return response.data[0]

    def assign_label_to_snippet(self, label_id, snippet_id):
        # Check if the label is already assigned to the snippet
        existing_snippet_label = self.client.table("snippet_labels").select("*").eq("label", label_id).eq("snippet", snippet_id).execute()
        if existing_snippet_label.data:
            print(f"Label {label_id} already assigned to snippet {snippet_id}")
            return existing_snippet_label.data[0]
        else:
            response = (
                self.client.table("snippet_labels")
                .insert({
                    "label": label_id,
                    "snippet": snippet_id,
                })
                .execute()
            )
            return response.data[0]

    def get_snippet_labels(self, snippet_id):
        """All snippet_labels rows for a snippet with their label text and who applied them."""
        response = (
            self.client.table("snippet_labels")
            .select("id, applied_by, upvote_count, label(id, text, text_spanish, is_ai_suggested)")
            .eq("snippet", snippet_id)
            .execute()
        )
        return response.data if response.data else []

    def delete_snippet_label(self, snippet_label_id):
        response = self.client.table("snippet_labels").delete().eq("id", snippet_label_id).execute()
        return response.data

    def reset_audio_file_status(self, ids):
        response = self.client.table("audio_files").update({"status": "New", "error_message": None}).in_("id", ids).execute()
        return response.data

    def delete_stage_1_llm_responses(self, audio_file_ids):
        response = self.client.table("stage_1_llm_responses").delete().in_("audio_file", audio_file_ids).execute()
        return response.data

    def get_a_snippet_that_has_no_embedding(self):
        return self._reserve_work("fetch_a_snippet_that_has_no_embedding")

    def upsert_snippet_embedding(self, snippet_id, snippet_document, document_token_count, embedding, model_name, status, error_message):
        # Check if the embedding of the snippet already exists
        existing_embedding = self.client.table("snippet_embeddings").select("id").eq("snippet", snippet_id).execute()
        if existing_embedding.data:
            # If it exists, update the embedding
            response = self.client.table("snippet_embeddings").update({
                "snippet_document": snippet_document,
                "document_token_count": document_token_count,
                "embedding": embedding,
                "model_name": model_name,
                "status": status,
                "error_message": error_message,
            }).eq("snippet", snippet_id).execute()
            return response.data[0]
        else:
            # If not, insert the new embedding
            response = self.client.table("snippet_embeddings").insert({
                "snippet": snippet_id,
                "snippet_document": snippet_document,
                "document_token_count": document_token_count,
                "embedding": embedding,
                "model_name": model_name,
                "status": status,
                "error_message": error_message,
            }).execute()
            return response.data[0]

    def delete_vector_embedding_of_snippet(self, snippet_id):
        response = self.client.table("snippet_embeddings").delete().eq("snippet", snippet_id).execute()
        return response.data

    # Knowledge Base methods

    def search_kb_entries(
        self,
        query_embedding: list[float],
        match_threshold=0.75,
        match_count=10,
        candidate_multiplier=8,
        filter_categories: list[str] | None = None,
        reference_date: str | None = None,
        min_confidence: int = 0,
    ):
        params = {
            "query_embedding": query_embedding,
            "match_threshold": match_threshold,
            "match_count": match_count,
            "candidate_multiplier": candidate_multiplier,
        }
        if min_confidence:
            params["min_confidence"] = min_confidence
        if filter_categories:
            params["filter_categories"] = filter_categories
        if reference_date:
            params["reference_date"] = reference_date
        try:
            response = self.client.rpc("search_kb_entries", params).execute()
        except APIError as e:
            # min_confidence only exists once the updated search_kb_entries.sql is deployed; until then PostgREST
            # cannot resolve the function (PGRST202). Retry without it: callers re-check confidence client-side.
            if getattr(e, "code", None) != "PGRST202" or "min_confidence" not in params:
                raise
            print("[KB Search] search_kb_entries has no min_confidence parameter yet; retrying without it")
            legacy_params = {key: value for key, value in params.items() if key != "min_confidence"}
            response = self.client.rpc("search_kb_entries", legacy_params).execute()
        return response.data if response.data else []

    def find_duplicate_kb_entries(self, query_embedding, similarity_threshold=0.92, max_results=5):
        response = self.client.rpc("find_duplicate_kb_entries", {
            "query_embedding": query_embedding,
            "similarity_threshold": similarity_threshold,
            "max_results": max_results,
        }).execute()
        return response.data if response.data else []

    def insert_kb_entry(self, fact, confidence_score, disinformation_categories=None, keywords=None, related_claim=None, valid_from=None, valid_until=None, is_time_sensitive=False, created_by_snippet=None, created_by_model=None):
        data = {
            "fact": fact,
            "confidence_score": confidence_score,
            "disinformation_categories": disinformation_categories or [],
            "keywords": keywords or [],
            "is_time_sensitive": is_time_sensitive,
        }
        if related_claim is not None:
            data["related_claim"] = related_claim
        if valid_from is not None:
            data["valid_from"] = valid_from
        if valid_until is not None:
            data["valid_until"] = valid_until
        if created_by_snippet is not None:
            data["created_by_snippet"] = created_by_snippet
        if created_by_model is not None:
            data["created_by_model"] = created_by_model
        response = self.client.table("kb_entries").insert(data).execute()
        return response.data[0]

    def supersede_kb_entry(self, old_entry_id, new_entry_data):
        """Create a new version of a KB entry. Deactivates old, inserts new."""
        # Get old entry to determine new version number
        old_entry = self.get_kb_entry_by_id(old_entry_id)
        if not old_entry:
            raise ValueError(f"KB entry not found: {old_entry_id}")

        new_entry_data["version"] = old_entry["version"] + 1
        new_entry_data["previous_version"] = old_entry_id

        # Insert new entry
        new_response = self.client.table("kb_entries").insert(new_entry_data).execute()
        new_entry = new_response.data[0]

        # Copy sources from old entry to new entry
        old_sources = self.get_kb_entry_sources(old_entry_id)
        for source in old_sources:
            self.insert_kb_entry_source(
                kb_entry_id=new_entry["id"],
                url=source["url"],
                source_name=source["source_name"],
                source_type=source["source_type"],
                title=source.get("title"),
                relevant_excerpt=source.get("relevant_excerpt"),
                publication_date=source.get("publication_date"),
                relevance_to_claim=source.get("relevance_to_claim", "provides_context"),
            )

        # Update old entry: superseded
        self.client.table("kb_entries").update({
            "status": "superseded",
            "superseded_by": new_entry["id"],
        }).eq("id", old_entry_id).execute()

        # Delete old embedding
        self.delete_kb_entry_embedding(old_entry_id)

        return new_entry

    def deactivate_kb_entry(self, entry_id, reason):
        response = self.client.table("kb_entries").update({
            "status": "deactivated",
            "deactivation_reason": reason,
        }).eq("id", entry_id).execute()
        # Delete embedding so it no longer appears in RAG queries
        self.delete_kb_entry_embedding(entry_id)
        return response.data[0] if response.data else None

    def get_kb_entry_by_id(self, entry_id):
        response = self.client.table("kb_entries").select("*").eq("id", entry_id).execute()
        return response.data[0] if response.data else None

    def get_kb_entry_sources(self, kb_entry_id):
        response = self.client.table("kb_entry_sources").select("*").eq("kb_entry", kb_entry_id).execute()
        return response.data if response.data else []

    def insert_kb_entry_source(self, kb_entry_id, url, source_name, source_type, title=None, relevant_excerpt=None, publication_date=None, relevance_to_claim="provides_context"):
        data = {
            "kb_entry": kb_entry_id,
            "url": url,
            "source_name": source_name,
            "source_type": source_type,
            "relevance_to_claim": relevance_to_claim,
        }
        if title is not None:
            data["title"] = title
        if relevant_excerpt is not None:
            data["relevant_excerpt"] = relevant_excerpt
        if publication_date is not None:
            data["publication_date"] = publication_date
        response = self.client.table("kb_entry_sources").insert(data).execute()
        return response.data[0]

    def upsert_kb_entry_embedding(self, kb_entry_id, embedded_document, document_token_count, embedding, model_name):
        existing = self.client.table("kb_entry_embeddings").select("id").eq("kb_entry", kb_entry_id).execute()
        data = {
            "embedded_document": embedded_document,
            "document_token_count": document_token_count,
            "embedding": embedding,
            "model_name": model_name,
            "status": "Processed",
            "error_message": None,
        }
        if existing.data:
            response = self.client.table("kb_entry_embeddings").update(data).eq("kb_entry", kb_entry_id).execute()
        else:
            data["kb_entry"] = kb_entry_id
            response = self.client.table("kb_entry_embeddings").insert(data).execute()
        return response.data[0]

    def delete_kb_entry_embedding(self, kb_entry_id):
        response = self.client.table("kb_entry_embeddings").delete().eq("kb_entry", kb_entry_id).execute()
        return response.data

    def record_kb_usage(self, kb_entry_id, snippet_id, usage_type, similarity_score=None):
        data = {
            "kb_entry": kb_entry_id,
            "snippet": snippet_id,
            "usage_type": usage_type,
        }
        if similarity_score is not None:
            data["similarity_score"] = similarity_score
        # Upsert to handle unique constraint
        existing = (
            self.client.table("kb_entry_snippet_usage")
            .select("id")
            .eq("kb_entry", kb_entry_id)
            .eq("snippet", snippet_id)
            .eq("usage_type", usage_type)
            .execute()
        )
        if existing.data:
            response = self.client.table("kb_entry_snippet_usage").update(data).eq("id", existing.data[0]["id"]).execute()
        else:
            response = self.client.table("kb_entry_snippet_usage").insert(data).execute()
        return response.data[0]
