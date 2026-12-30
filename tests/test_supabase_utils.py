from unittest.mock import ANY, Mock, patch

import httpx
import pytest
from postgrest.exceptions import APIError
from processing_pipeline.supabase_utils import SupabaseClient
from processing_pipeline.constants import GeminiModel
from processing_pipeline.model_config import Stage3FlexHold


class TestSupabaseClient:
    @pytest.fixture
    def mock_supabase(self):
        """Setup mock Supabase client"""
        with patch("processing_pipeline.supabase_utils.create_client") as mock_create:
            mock_client = Mock()
            mock_create.return_value = mock_client
            yield mock_client

    @pytest.fixture
    def supabase_client(self, mock_supabase):
        """Create SupabaseClient instance with mocked Supabase"""
        return SupabaseClient("https://test.supabase.co", "test-key")

    def test_initialization(self, mock_supabase):
        """Test SupabaseClient initialization"""
        client = SupabaseClient("https://test.supabase.co", "test-key")
        assert client.client == mock_supabase

    def test_get_a_new_audio_file_and_reserve_it(self, supabase_client, mock_supabase):
        """Test fetching and reserving a new audio file"""
        expected_response = {"id": 1, "status": "New"}
        mock_supabase.rpc.return_value.execute.return_value.data = expected_response

        response = supabase_client.get_a_new_audio_file_and_reserve_it()

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_audio_file_and_reserve_it")
        assert response == expected_response

    def test_get_a_new_audio_file_and_reserve_it_stamps_the_flow_run(self, supabase_client, mock_supabase):
        supabase_client.get_a_new_audio_file_and_reserve_it("run-1")

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_audio_file_and_reserve_it", {"p_flow_run_id": "run-1"})

    def test_release_flow_run_audio_files(self, supabase_client, mock_supabase):
        mock_supabase.rpc.return_value.execute.return_value.data = {"processed": 1, "requeued": 2, "errored": 0}

        response = supabase_client.release_flow_run_audio_files("run-1", count_attempt=True)

        mock_supabase.rpc.assert_called_once_with(
            "release_flow_run_audio_files", {"p_flow_run_id": "run-1", "p_count_attempt": True}
        )
        assert response == {"processed": 1, "requeued": 2, "errored": 0}

    def test_get_a_new_stage_1_llm_response_and_reserve_it(self, supabase_client, mock_supabase):
        """Test fetching and reserving a new stage 1 LLM response"""
        expected_response = {"id": 1, "status": "New"}
        mock_supabase.rpc.return_value.execute.return_value.data = expected_response

        response = supabase_client.get_a_new_stage_1_llm_response_and_reserve_it()

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_stage_1_llm_response_and_reserve_it")
        assert response == expected_response

    def test_get_a_new_snippet_and_reserve_it(self, supabase_client, mock_supabase):
        """Test fetching and reserving a new snippet"""
        expected_response = {"id": 1, "status": "New"}
        mock_supabase.rpc.return_value.execute.return_value.data = expected_response

        response = supabase_client.get_a_new_snippet_and_reserve_it()

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_snippet_and_reserve_it")
        assert response == expected_response

    def test_get_a_new_snippet_and_reserve_it_stamps_the_flow_run(self, supabase_client, mock_supabase):
        supabase_client.get_a_new_snippet_and_reserve_it("run-1")

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_snippet_and_reserve_it", {"p_flow_run_id": "run-1"})

    @pytest.mark.parametrize("flow_run_id, run_params", [("run-1", {"p_flow_run_id": "run-1"}), (None, {})])
    def test_get_a_new_snippet_and_reserve_it_sends_the_flex_hold(
        self, supabase_client, mock_supabase, flow_run_id, run_params
    ):
        flex_hold = Stage3FlexHold(mode="half", max_h=16)

        supabase_client.get_a_new_snippet_and_reserve_it(flow_run_id, flex_hold=flex_hold, gate_closed=True)

        mock_supabase.rpc.assert_called_once_with(
            "fetch_a_new_snippet_and_reserve_it",
            run_params | {"p_hold_mode": "half", "p_hold_max_h": 16, "p_gate_closed": True},
        )

    def test_release_flow_run_snippets(self, supabase_client, mock_supabase):
        mock_supabase.rpc.return_value.execute.return_value.data = {"requeued": 2, "errored": 0}

        response = supabase_client.release_flow_run_snippets("run-1", count_attempt=True)

        mock_supabase.rpc.assert_called_once_with(
            "release_flow_run_snippets", {"p_flow_run_id": "run-1", "p_count_attempt": True}
        )
        assert response == {"requeued": 2, "errored": 0}

    def test_claim_snippet_by_id_clears_the_previous_flow_run_claim(self, supabase_client, mock_supabase):
        supabase_client.claim_snippet_by_id("test-id")

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.update.assert_called_once_with(
            {"status": "Processing", "claimed_by_flow_run": None}
        )
        mock_supabase.table.return_value.update.return_value.eq.assert_called_once_with("id", "test-id")

    def test_get_snippet_by_id(self, supabase_client, mock_supabase):
        """Test getting snippet by ID"""
        expected_response = [{"id": "test-id", "status": "New"}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.get_snippet_by_id("test-id")

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.eq.assert_called_once_with("id", "test-id")
        assert response == expected_response[0]

    def test_get_snippets_by_ids(self, supabase_client, mock_supabase):
        """Test getting snippets by IDs"""
        expected_response = [{"id": "test-id-1"}, {"id": "test-id-2"}]
        mock_supabase.table.return_value.select.return_value.in_.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.get_snippets_by_ids(["test-id-1", "test-id-2"])

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.in_.assert_called_once_with(
            "id", ["test-id-1", "test-id-2"]
        )
        assert response == expected_response

    def test_get_audio_file_by_id(self, supabase_client, mock_supabase):
        """Test getting audio file by ID"""
        expected_response = [{"id": 1, "status": "New"}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.get_audio_file_by_id(1)

        mock_supabase.table.assert_called_once_with("audio_files")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.eq.assert_called_once_with("id", 1)
        assert response == expected_response[0]

    def test_get_stage_1_llm_response_by_id(self, supabase_client, mock_supabase):
        """Test getting stage 1 LLM response by ID"""
        expected_response = [{"id": 1, "status": "New"}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.get_stage_1_llm_response_by_id(1)

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.eq.assert_called_once_with("id", 1)
        assert response == expected_response[0]

    def test_set_audio_file_status(self, supabase_client, mock_supabase):
        """Test setting audio file status"""
        expected_response = [{"id": 1, "status": "Processing"}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        # Test without error message
        response = supabase_client.set_audio_file_status(1, "Processing")
        mock_supabase.table.assert_called_with("audio_files")
        mock_supabase.table.return_value.update.assert_called_with({"status": "Processing"})
        assert response == expected_response

        # Test with error message
        response = supabase_client.set_audio_file_status(1, "Error", "Test error")
        mock_supabase.table.return_value.update.assert_called_with({"status": "Error", "error_message": "Test error"})

    def test_set_stage_1_llm_response_status(self, supabase_client, mock_supabase):
        """Test setting stage 1 LLM response status"""
        expected_response = [{"id": 1, "status": "Processing"}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        # Test without error message
        response = supabase_client.set_stage_1_llm_response_status(1, "Processing")
        mock_supabase.table.assert_called_with("stage_1_llm_responses")
        mock_supabase.table.return_value.update.assert_called_with({"status": "Processing"})
        assert response == expected_response

        # Test with error message
        response = supabase_client.set_stage_1_llm_response_status(1, "Error", "Test error")
        mock_supabase.table.return_value.update.assert_called_with({"status": "Error", "error_message": "Test error"})

    def test_set_snippet_status(self, supabase_client, mock_supabase):
        """Test setting snippet status"""
        expected_response = [{"id": "test-id", "status": "Processing"}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        # Test without error message
        response = supabase_client.set_snippet_status("test-id", "Processing")
        mock_supabase.table.assert_called_with("snippets")
        mock_supabase.table.return_value.update.assert_called_with({"status": "Processing"})
        assert response == expected_response

        # Test with error message
        response = supabase_client.set_snippet_status("test-id", "Error", "Test error")
        mock_supabase.table.return_value.update.assert_called_with({"status": "Error", "error_message": "Test error"})

    def test_insert_audio_file(self, supabase_client, mock_supabase):
        """Test inserting audio file"""
        expected_response = [{"id": 1}]
        mock_supabase.table.return_value.insert.return_value.execute.return_value.data = expected_response

        response = supabase_client.insert_audio_file(
            radio_station_name="Test Station",
            radio_station_code="TEST-FM",
            location_state="Test State",
            recorded_at="2024-01-01T00:00:00",
            recording_day_of_week="Monday",
            file_path="test/path.mp3",
            file_size=1000,
        )

        mock_supabase.table.assert_called_once_with("audio_files")
        mock_supabase.table.return_value.insert.assert_called_once_with(
            {
                "radio_station_name": "Test Station",
                "radio_station_code": "TEST-FM",
                "location_state": "Test State",
                "recorded_at": "2024-01-01T00:00:00",
                "recording_day_of_week": "Monday",
                "file_path": "test/path.mp3",
                "file_size": 1000,
            }
        )
        assert response == expected_response[0]

    def test_insert_stage_1_llm_response(self, supabase_client, mock_supabase):
        """Test inserting stage 1 LLM response"""
        expected_response = [{"id": "row-1"}]
        mock_supabase.table.return_value.upsert.return_value.execute.return_value.data = expected_response

        response = supabase_client.insert_stage_1_llm_response(
            id="row-1",
            audio_file_id=1,
            initial_transcription="Test transcription",
            initial_detection_result={"test": "result"},
            transcriptor="gemini-1206",
            timestamped_transcription={"test": "transcription"},
            detection_result={"test": "result"},
            status="New",
        )

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.upsert.assert_called_once_with(
            {
                "id": "row-1",
                "audio_file": 1,
                "initial_transcription": "Test transcription",
                "initial_detection_result": {"test": "result"},
                "transcriptor": "gemini-1206",
                "timestamped_transcription": {"test": "transcription"},
                "detection_result": {"test": "result"},
                "status": "New",
                "detection_prompt_version_id": None,
                "transcription_prompt_version_id": None,
            },
            on_conflict="id",
            ignore_duplicates=True,
        )
        assert response == expected_response[0]

    def test_insert_stage_1_llm_response_of_a_row_that_already_exists_returns_none(self, supabase_client, mock_supabase):
        mock_supabase.table.return_value.upsert.return_value.execute.return_value.data = []

        response = supabase_client.insert_stage_1_llm_response(
            id="row-1",
            audio_file_id=1,
            initial_transcription="Test transcription",
            initial_detection_result=None,
            transcriptor="gemini-1206",
            timestamped_transcription=None,
            detection_result=None,
            status="Processed",
        )

        assert response is None

    def test_insert_snippet(self, supabase_client, mock_supabase):
        """Test inserting snippet"""
        expected_response = [{"id": "test-id"}]
        mock_supabase.table.return_value.upsert.return_value.execute.return_value.data = expected_response

        response = supabase_client.insert_snippet(
            uuid="test-id",
            audio_file_id=1,
            stage_1_llm_response_id=1,
            file_path="test/path.mp3",
            file_size=1000,
            recorded_at="2024-01-01T00:00:00",
            duration="00:01:00",
            start_time="00:00:00",
            end_time="00:01:00",
        )

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.upsert.assert_called_once_with(
            {
                "id": "test-id",
                "audio_file": 1,
                "stage_1_llm_response": 1,
                "file_path": "test/path.mp3",
                "file_size": 1000,
                "recorded_at": "2024-01-01T00:00:00",
                "duration": "00:01:00",
                "start_time": "00:00:00",
                "end_time": "00:01:00",
            },
            on_conflict="id",
            ignore_duplicates=True,
        )
        assert response == expected_response

    def test_ensure_time_format(self, supabase_client):
        """Test time format ensuring"""
        assert supabase_client.ensure_time_format("30") == "00:00:30"
        assert supabase_client.ensure_time_format("01:30") == "00:01:30"
        assert supabase_client.ensure_time_format("01:01:30") == "01:01:30"

        with pytest.raises(ValueError, match="Invalid time format. Expected format: 'HH:MM:SS'"):
            supabase_client.ensure_time_format("01:01:01:01")

    def test_update_snippet(self, supabase_client, mock_supabase):
        """Test updating snippet"""
        expected_response = [{"id": "test-id"}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.update_snippet(
            id="test-id",
            transcription="Test transcription",
            translation="Test translation",
            title="Test title",
            summary="Test summary",
            explanation="Test explanation",
            disinformation_categories=["category1"],
            keywords_detected=["keyword1"],
            language="en",
            confidence_scores={"score": 0.9},
            emotional_tone="neutral",
            context="Test context",
            political_leaning="neutral",
            grounding_metadata=None,
            thought_summaries=None,
            analyzed_by="gemini-2.5-flash",
            status="Processed",
            error_message=None,
        )

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.update.assert_called_once()
        payload = mock_supabase.table.return_value.update.call_args.args[0]
        assert payload["previous_analysis"] is None
        assert payload["reviewed_at"] is None
        assert payload["reviewed_by"] is None
        assert payload["repeat_of"] is None
        assert response == expected_response

    def test_update_snippet_writes_copied_review_fields(self, supabase_client, mock_supabase):
        fields = dict.fromkeys(
            ["transcription", "translation", "title", "summary", "explanation", "disinformation_categories",
             "keywords_detected", "language", "confidence_scores", "emotional_tone", "context", "political_leaning",
             "grounding_metadata", "thought_summaries", "analyzed_by", "status", "error_message"]
        )

        supabase_client.update_snippet(
            id="copy-id", **fields, reviewed_at="2026-11-09T10:00:00+00:00", reviewed_by="gemini-3.8-flash",
            repeat_of="source-id",
        )

        payload = mock_supabase.table.return_value.update.call_args.args[0]
        assert payload["reviewed_at"] == "2026-11-09T10:00:00+00:00"
        assert payload["reviewed_by"] == "gemini-3.8-flash"
        assert payload["repeat_of"] == "source-id"

    def test_update_snippet_removes_nul_characters(self, supabase_client, mock_supabase):
        fields = dict.fromkeys(
            ["title", "summary", "explanation", "language", "emotional_tone", "context", "political_leaning",
             "grounding_metadata", "analyzed_by", "status", "error_message"]
        )

        supabase_client.update_snippet(
            id="test-id",
            **fields,
            transcription="Trans\x00cription",
            translation="Translation",
            disinformation_categories=["cate\x00gory"],
            keywords_detected=["keyword"],
            confidence_scores={"overall": 92, "categories": [{"category": "a\x00b", "score": 90}]},
            thought_summaries="thought\x00s",
        )

        payload = mock_supabase.table.return_value.update.call_args.args[0]
        assert payload["transcription"] == "Transcription"
        assert payload["disinformation_categories"] == ["category"]
        assert payload["confidence_scores"] == {"overall": 92, "categories": [{"category": "ab", "score": 90}]}
        assert payload["thought_summaries"] == "thoughts"

    def test_find_stage3_repeat_source(self, supabase_client, mock_supabase):
        mock_supabase.rpc.return_value.execute.return_value.data = "source-id"

        source_id = supabase_client.find_stage3_repeat_source(
            station="WAXY - 790 AM", recorded_at="2026-11-10T01:00:00+00:00", excerpt="texto", prompt_version_id="pv-3"
        )

        mock_supabase.rpc.assert_called_once_with(
            "find_stage3_repeat_source",
            {
                "p_station": "WAXY - 790 AM",
                "p_recorded_at": "2026-11-10T01:00:00+00:00",
                "p_excerpt": "texto",
                "p_prompt_version_id": "pv-3",
            },
        )
        assert source_id == "source-id"

    def test_find_stage3_repeat_source_none(self, supabase_client, mock_supabase):
        mock_supabase.rpc.return_value.execute.return_value.data = None

        assert supabase_client.find_stage3_repeat_source("WAXY - 790 AM", "2026-11-10T01:00:00+00:00", "x", "pv-3") is None

    def test_reset_snippet(self, supabase_client, mock_supabase):
        """Test resetting snippet"""
        expected_response = [{"id": "test-id"}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.reset_snippet("test-id")

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.update.assert_called_once()
        assert response == expected_response

    def test_delete_snippet(self, supabase_client, mock_supabase):
        """Test deleting snippet"""
        expected_response = [{"id": "test-id"}]
        mock_supabase.table.return_value.delete.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.delete_snippet("test-id")

        # Verify the method calls
        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.delete.assert_called_once()
        mock_supabase.table.return_value.delete.return_value.eq.assert_called_once_with("id", "test-id")
        mock_supabase.table.return_value.delete.return_value.eq.return_value.execute.assert_called_once()

        # Verify the response
        assert response == expected_response

    def test_update_stage_1_llm_response_detection_result(self, supabase_client, mock_supabase):
        """Test updating stage 1 LLM response detection result"""
        expected_response = [{"id": 1}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        detection_result = {"test": "result"}
        response = supabase_client.update_stage_1_llm_response_detection_result(1, detection_result)

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.update.assert_called_once_with({"detection_result": detection_result})
        assert response == expected_response

    def test_update_stage_1_llm_response_timestamped_transcription(self, supabase_client, mock_supabase):
        """Test updating stage 1 LLM response timestamped transcription"""
        expected_response = [{"id": 1}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        timestamped_transcription = {"test": "transcription"}
        response = supabase_client.update_stage_1_llm_response_timestamped_transcription(
            1, timestamped_transcription, "gemini-1206"
        )

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.update.assert_called_once_with(
            {"transcriptor": "gemini-1206", "timestamped_transcription": timestamped_transcription}
        )
        assert response == expected_response

    def test_reset_stage_1_llm_response_status(self, supabase_client, mock_supabase):
        """Test resetting stage 1 LLM response status"""
        expected_response = [{"id": 1}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.reset_stage_1_llm_response_status(1)

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.update.assert_called_once_with({"status": "New", "error_message": None})
        assert response == expected_response

    def test_get_snippet_by_id_not_found(self, supabase_client, mock_supabase):
        """Test getting snippet by ID when not found"""
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []

        response = supabase_client.get_snippet_by_id("test-id")

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.eq.assert_called_once_with("id", "test-id")
        assert response is None

    def test_get_audio_file_by_id_not_found(self, supabase_client, mock_supabase):
        """Test getting audio file by ID when not found"""
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []

        response = supabase_client.get_audio_file_by_id(1)

        mock_supabase.table.assert_called_once_with("audio_files")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.eq.assert_called_once_with("id", 1)
        assert response is None

    def test_get_stage_1_llm_response_by_id_not_found(self, supabase_client, mock_supabase):
        """Test getting stage 1 LLM response by ID when not found"""
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []

        response = supabase_client.get_stage_1_llm_response_by_id(1)

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.eq.assert_called_once_with("id", 1)
        assert response is None

    def test_get_stage_1_llm_response_by_id_with_custom_select(self, supabase_client, mock_supabase):
        """Test getting stage 1 LLM response by ID with custom select"""
        expected_response = [{"id": 1, "custom_field": "value"}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.get_stage_1_llm_response_by_id(1, select="id,custom_field")

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.select.assert_called_once_with("id,custom_field")
        assert response == expected_response[0]

    def test_ensure_time_format_edge_cases(self, supabase_client):
        """Test time format ensuring with edge cases"""
        # Test single digit seconds
        assert supabase_client.ensure_time_format("05") == "00:00:05"

        # Test single digit minutes and seconds
        assert supabase_client.ensure_time_format("01:05") == "00:01:05"

        # Test leading zeros
        assert supabase_client.ensure_time_format("01:02:03") == "01:02:03"

        # Test invalid formats
        with pytest.raises(ValueError):
            supabase_client.ensure_time_format(None)

        with pytest.raises(ValueError):
            supabase_client.ensure_time_format("")

        with pytest.raises(ValueError):
            supabase_client.ensure_time_format("1:2:3:4")

    def test_get_a_new_audio_file_and_reserve_it_not_found(self, supabase_client, mock_supabase):
        """Test fetching new audio file when none available"""
        mock_supabase.rpc.return_value.execute.return_value.data = None

        response = supabase_client.get_a_new_audio_file_and_reserve_it()

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_audio_file_and_reserve_it")
        assert response is None

    def test_get_a_new_stage_1_llm_response_and_reserve_it_not_found(self, supabase_client, mock_supabase):
        """Test fetching new stage 1 LLM response when none available"""
        mock_supabase.rpc.return_value.execute.return_value.data = None

        response = supabase_client.get_a_new_stage_1_llm_response_and_reserve_it()

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_stage_1_llm_response_and_reserve_it")
        assert response is None

    def test_get_a_new_snippet_and_reserve_it_not_found(self, supabase_client, mock_supabase):
        """Test fetching new snippet when none available"""
        mock_supabase.rpc.return_value.execute.return_value.data = None

        response = supabase_client.get_a_new_snippet_and_reserve_it()

        mock_supabase.rpc.assert_called_once_with("fetch_a_new_snippet_and_reserve_it")
        assert response is None

    def test_update_snippet_with_null_fields(self, supabase_client, mock_supabase):
        """Test updating snippet with null fields"""
        expected_response = [{"id": "test-id"}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.update_snippet(
            id="test-id",
            transcription=None,
            translation=None,
            title=None,
            summary=None,
            explanation=None,
            disinformation_categories=None,
            keywords_detected=None,
            language=None,
            confidence_scores=None,
            emotional_tone=None,
            context=None,
            political_leaning=None,
            grounding_metadata=None,
            thought_summaries=None,
            analyzed_by=None,
            status="New",
            error_message=None,
        )

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.update.assert_called_once()
        assert response == expected_response

    def test_create_new_label_with_special_characters(self, supabase_client, mock_supabase):
        """Test creating new label with special characters"""
        new_label = [{"id": 1, "text": "Test Label & Special Chars"}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
        mock_supabase.table.return_value.insert.return_value.execute.return_value.data = new_label

        response = supabase_client.create_new_label(
            "Test Label & Special Chars", "Etiqueta de Prueba & Caracteres Especiales"
        )

        mock_supabase.table.return_value.insert.assert_called_once_with(
            {
                "text": "Test Label & Special Chars",
                "text_spanish": "Etiqueta de Prueba & Caracteres Especiales",
                "is_ai_suggested": True,
            }
        )
        assert response == new_label[0]

    def test_assign_label_to_snippet_duplicate_handling(self, supabase_client, mock_supabase):
        """Test assigning same label to snippet multiple times"""
        existing_assignment = [{"label": 1, "snippet": "test-id"}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = (
            existing_assignment
        )

        # First assignment
        response1 = supabase_client.assign_label_to_snippet(1, "test-id")
        # Second assignment of same label
        response2 = supabase_client.assign_label_to_snippet(1, "test-id")

        assert response1 == existing_assignment[0]
        assert response2 == existing_assignment[0]
        # Verify insert was not called for duplicate assignment
        mock_supabase.table.return_value.insert.assert_not_called()

    def test_get_snippets_by_ids_empty_list(self, supabase_client, mock_supabase):
        """Test getting snippets with empty ID list"""
        supabase_client.get_snippets_by_ids([])

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.select.assert_called_once_with("*")
        mock_supabase.table.return_value.select.return_value.in_.assert_called_once_with("id", [])

    def test_reset_audio_file_status_empty_list(self, supabase_client, mock_supabase):
        """Test resetting audio file status with empty ID list"""
        supabase_client.reset_audio_file_status([])

        mock_supabase.table.assert_called_once_with("audio_files")
        mock_supabase.table.return_value.update.assert_called_once_with({"status": "New", "error_message": None})
        mock_supabase.table.return_value.update.return_value.in_.assert_called_once_with("id", [])

    def test_get_a_snippet_that_has_no_embedding(self, supabase_client, mock_supabase):
        """Test fetching a snippet that has no embedding"""
        # Test successful case
        expected_response = {"id": "test-id", "status": "New"}
        mock_supabase.rpc.return_value.execute.return_value.data = expected_response

        response = supabase_client.get_a_snippet_that_has_no_embedding()

        mock_supabase.rpc.assert_called_with("fetch_a_snippet_that_has_no_embedding")
        assert response == expected_response

        # Test case where no snippet is found
        mock_supabase.rpc.return_value.execute.return_value.data = None

        response = supabase_client.get_a_snippet_that_has_no_embedding()

        mock_supabase.rpc.assert_called_with("fetch_a_snippet_that_has_no_embedding")
        assert response is None

    def test_upsert_snippet_embedding(self, supabase_client, mock_supabase):
        """Test upserting snippet embedding"""
        # Test data
        snippet_id = "test-id"
        snippet_document = "Test document content"
        document_token_count = 100
        embedding = [0.1, 0.2, 0.3]
        model_name = "text-embedding-3-large"
        status = "Processed"
        error_message = None

        # Test case 1: Insert new embedding (no existing embedding)
        expected_insert_response = [{"id": 1, "snippet": snippet_id}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
        mock_supabase.table.return_value.insert.return_value.execute.return_value.data = expected_insert_response

        response = supabase_client.upsert_snippet_embedding(
            snippet_id=snippet_id,
            snippet_document=snippet_document,
            document_token_count=document_token_count,
            embedding=embedding,
            model_name=model_name,
            status=status,
            error_message=error_message,
        )

        # Verify insert was called with correct parameters
        mock_supabase.table.return_value.insert.assert_called_once_with(
            {
                "snippet": snippet_id,
                "snippet_document": snippet_document,
                "document_token_count": document_token_count,
                "embedding": embedding,
                "model_name": model_name,
                "status": status,
                "error_message": error_message,
            }
        )
        assert response == expected_insert_response[0]

        # Test case 2: Update existing embedding
        expected_update_response = [{"id": 1, "snippet": snippet_id}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [{"id": 1}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_update_response
        )

        response = supabase_client.upsert_snippet_embedding(
            snippet_id=snippet_id,
            snippet_document=snippet_document,
            document_token_count=document_token_count,
            embedding=embedding,
            model_name=model_name,
            status=status,
            error_message=error_message,
        )

        # Verify update was called with correct parameters
        mock_supabase.table.return_value.update.assert_called_once_with(
            {
                "snippet_document": snippet_document,
                "document_token_count": document_token_count,
                "embedding": embedding,
                "model_name": model_name,
                "status": status,
                "error_message": error_message,
            }
        )
        mock_supabase.table.return_value.update.return_value.eq.assert_called_once_with("snippet", snippet_id)
        assert response == expected_update_response[0]

    def test_upsert_snippet_embedding_with_error(self, supabase_client, mock_supabase):
        """Test upserting snippet embedding with error status"""
        # Test data
        snippet_id = "test-id"
        snippet_document = None
        document_token_count = None
        embedding = None
        model_name = "text-embedding-3-large"
        status = "Error"
        error_message = "Failed to generate embedding"

        # Mock responses
        expected_response = [{"id": 1, "snippet": snippet_id}]
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
        mock_supabase.table.return_value.insert.return_value.execute.return_value.data = expected_response

        response = supabase_client.upsert_snippet_embedding(
            snippet_id=snippet_id,
            snippet_document=snippet_document,
            document_token_count=document_token_count,
            embedding=embedding,
            model_name=model_name,
            status=status,
            error_message=error_message,
        )

        # Verify insert was called with correct parameters
        mock_supabase.table.return_value.insert.assert_called_once_with(
            {
                "snippet": snippet_id,
                "snippet_document": snippet_document,
                "document_token_count": document_token_count,
                "embedding": embedding,
                "model_name": model_name,
                "status": status,
                "error_message": error_message,
            }
        )
        assert response == expected_response[0]

    def test_submit_snippet_review(self, supabase_client, mock_supabase):
        """Test submitting snippet review"""
        expected_response = [{"id": "test-id"}]
        mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.submit_snippet_review(
            id="test-id",
            translation="Test translation",
            title="Test title",
            summary="Test summary",
            explanation="Test explanation",
            disinformation_categories=["category1"],
            keywords_detected=["keyword1"],
            language="en",
            confidence_scores={"score": 0.9},
            political_leaning="neutral",
            grounding_metadata={"source": "test"},
            reviewed_by=GeminiModel.GEMINI_2_5_PRO.value,
        )

        mock_supabase.table.assert_called_once_with("snippets")
        mock_supabase.table.return_value.update.assert_called_once_with(
            {
                "translation": "Test translation",
                "title": "Test title",
                "summary": "Test summary",
                "explanation": "Test explanation",
                "disinformation_categories": ["category1"],
                "keywords_detected": ["keyword1"],
                "language": "en",
                "confidence_scores": {"score": 0.9},
                "political_leaning": "neutral",
                "grounding_metadata": {"source": "test"},
                "thought_summaries": None,
                "status": "Processed",
                "error_message": None,
                "reviewed_at": ANY,
                "reviewed_by": GeminiModel.GEMINI_2_5_PRO.value,
                "repeat_of": None,
            }
        )
        assert response == expected_response

    def test_submit_snippet_review_removes_nul_characters(self, supabase_client, mock_supabase):
        supabase_client.submit_snippet_review(
            id="test-id",
            translation="Trans\x00lation",
            title="Title",
            summary="Summary",
            explanation="Explanation",
            disinformation_categories=["cate\x00gory"],
            keywords_detected=["keyword"],
            language={"primary_language": "es"},
            confidence_scores={"overall": 92, "categories": [{"category": "a\x00b", "score": 90}], "k\x00ey": "v"},
            political_leaning={"score": 0.5},
            grounding_metadata="{}",
            reviewed_by="gemini-3.8-flash",
            thought_summaries="thought\x00s",
        )

        payload = mock_supabase.table.return_value.update.call_args.args[0]
        assert payload["translation"] == "Translation"
        assert payload["disinformation_categories"] == ["category"]
        assert payload["confidence_scores"] == {
            "overall": 92,
            "categories": [{"category": "ab", "score": 90}],
            "key": "v",
        }
        assert payload["thought_summaries"] == "thoughts"

    def test_delete_stage_1_llm_responses(self, supabase_client, mock_supabase):
        """Test deleting stage 1 LLM responses"""
        expected_response = [{"id": 1}, {"id": 2}]
        mock_supabase.table.return_value.delete.return_value.in_.return_value.execute.return_value.data = (
            expected_response
        )

        audio_file_ids = [1, 2]
        response = supabase_client.delete_stage_1_llm_responses(audio_file_ids)

        mock_supabase.table.assert_called_once_with("stage_1_llm_responses")
        mock_supabase.table.return_value.delete.assert_called_once()
        mock_supabase.table.return_value.delete.return_value.in_.assert_called_once_with("audio_file", audio_file_ids)
        assert response == expected_response

    def test_delete_vector_embedding_of_snippet(self, supabase_client, mock_supabase):
        """Test deleting vector embedding of snippet"""
        expected_response = [{"id": 1, "snippet": "test-id"}]
        mock_supabase.table.return_value.delete.return_value.eq.return_value.execute.return_value.data = (
            expected_response
        )

        response = supabase_client.delete_vector_embedding_of_snippet("test-id")

        mock_supabase.table.assert_called_once_with("snippet_embeddings")
        mock_supabase.table.return_value.delete.assert_called_once()
        mock_supabase.table.return_value.delete.return_value.eq.assert_called_once_with("snippet", "test-id")
        assert response == expected_response

    def test_get_a_ready_for_review_snippet_and_reserve_it(self, supabase_client, mock_supabase):
        """Test getting a ready for review snippet"""
        # Test successful case
        expected_response = {"id": "test-id", "status": "ReadyForReview"}
        mock_supabase.rpc.return_value.execute.return_value.data = expected_response

        response = supabase_client.get_a_ready_for_review_snippet_and_reserve_it()

        mock_supabase.rpc.assert_called_with("fetch_a_ready_for_review_snippet_and_reserve_it")
        assert response == expected_response

        # Test case where no snippet is found
        mock_supabase.rpc.return_value.execute.return_value.data = None

        response = supabase_client.get_a_ready_for_review_snippet_and_reserve_it()

        mock_supabase.rpc.assert_called_with("fetch_a_ready_for_review_snippet_and_reserve_it")
        assert response is None

    def test_create_new_label_existing(self, supabase_client, mock_supabase):
        """Test creating new label when label already exists"""
        existing_label = {"id": 1, "text": "Test Label"}
        mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
            existing_label
        ]

        response = supabase_client.create_new_label("Test Label", "Etiqueta de Prueba")

        mock_supabase.table.return_value.select.assert_called_once()
        mock_supabase.table.return_value.insert.assert_not_called()
        assert response == existing_label

    def test_update_snippet_previous_analysis(self, supabase_client, mock_supabase):
        """Test updating snippet's previous analysis"""
        test_cases = [
            # Basic case with simple analysis
            {
                "snippet_id": "test-id-1",
                "previous_analysis": {
                    "transcription": "Test transcription",
                    "translation": "Test translation",
                    "status": "Processed",
                },
                "expected_response": [{"id": "test-id-1"}],
            },
            # Case with complex nested analysis
            {
                "snippet_id": "test-id-2",
                "previous_analysis": {
                    "transcription": "Test transcription",
                    "translation": "Test translation",
                    "title": {"english": "Test title", "spanish": "Título de prueba"},
                    "summary": {"english": "Test summary", "spanish": "Resumen de prueba"},
                    "disinformation_categories": [{"english": "Category 1", "spanish": "Categoría 1"}],
                    "confidence_scores": {"overall": 0.9, "categories": [{"name": "accuracy", "score": 0.95}]},
                    "status": "Processed",
                },
                "expected_response": [{"id": "test-id-2"}],
            },
            # Case with null values
            {
                "snippet_id": "test-id-3",
                "previous_analysis": {"transcription": None, "translation": None, "title": None, "status": "New"},
                "expected_response": [{"id": "test-id-3"}],
            },
        ]

        for case in test_cases:
            # Reset mock for each test case
            mock_supabase.reset_mock()
            mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = case[
                "expected_response"
            ]

            # Execute the update
            response = supabase_client.update_snippet_previous_analysis(case["snippet_id"], case["previous_analysis"])

            # Verify the calls and response
            mock_supabase.table.assert_called_once_with("snippets")
            mock_supabase.table.return_value.update.assert_called_once_with(
                {"previous_analysis": case["previous_analysis"]}
            )
            mock_supabase.table.return_value.update.return_value.eq.assert_called_once_with("id", case["snippet_id"])
            assert response == case["expected_response"]


RESERVE_METHODS = [
    ("get_a_new_audio_file_and_reserve_it", "fetch_a_new_audio_file_and_reserve_it"),
    ("get_a_new_stage_1_llm_response_and_reserve_it", "fetch_a_new_stage_1_llm_response_and_reserve_it"),
    ("get_a_new_snippet_and_reserve_it", "fetch_a_new_snippet_and_reserve_it"),
    ("get_a_ready_for_review_snippet_and_reserve_it", "fetch_a_ready_for_review_snippet_and_reserve_it"),
    ("get_a_snippet_that_has_no_embedding", "fetch_a_snippet_that_has_no_embedding"),
]


class TestReserveWorkTransientErrors:
    @pytest.fixture
    def supabase_client(self):
        with patch("processing_pipeline.supabase_utils.create_client") as mock_create:
            mock_create.return_value = Mock()
            yield SupabaseClient("https://test.supabase.co", "test-key")

    @pytest.mark.parametrize("method, rpc", RESERVE_METHODS)
    def test_statement_timeout_reads_as_no_work(self, supabase_client, method, rpc, capsys):
        supabase_client.client.rpc.return_value.execute.side_effect = APIError(
            {"code": "57014", "message": "canceling statement due to statement timeout"}
        )

        assert getattr(supabase_client, method)() is None

        supabase_client.client.rpc.assert_called_once_with(rpc)
        assert f"{rpc} failed with APIError" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "error",
        [
            # PostgREST reports a non-JSON gateway body with the int status as the code.
            APIError({"code": 502, "message": "JSON could not be generated"}),
            # Postgres restarting under us (what a Supabase compute change or crash looks like).
            APIError({"code": "57P01", "message": "terminating connection due to administrator command"}),
            APIError({"code": "57P03", "message": "the database system is starting up"}),
            # PostgREST reloading its schema cache after DDL: JSON body, string code, HTTP 503.
            APIError({"code": "PGRST002", "message": "Could not query the database for the schema cache. Retrying."}),
            APIError({"code": "PGRST001", "message": "Could not open a connection to the database"}),
            # Any class-08 connection exception, not only the three listed by hand before.
            APIError({"code": "08001", "message": "could not connect to server"}),
            APIError({"code": "08P01", "message": "protocol violation"}),
            httpx.ConnectError("Connection reset by peer"),
            httpx.ReadTimeout("timed out"),
        ],
    )
    def test_gateway_and_network_errors_read_as_no_work(self, supabase_client, error):
        supabase_client.client.rpc.return_value.execute.side_effect = error

        assert supabase_client.get_a_new_snippet_and_reserve_it() is None

    @pytest.mark.parametrize("status", ["521", "523", "525", "526", "530"])
    def test_cloudflare_origin_unreachable_reads_as_no_work(self, supabase_client, status):
        # postgrest 2.34 reports the gateway status as a string code.
        supabase_client.client.rpc.return_value.execute.side_effect = APIError(
            {"code": status, "message": f"Request failed with status {status}"}
        )

        assert supabase_client.get_a_ready_for_review_snippet_and_reserve_it() is None

    @pytest.mark.parametrize(
        "error",
        [
            APIError({"code": "42883", "message": "function fetch_a_new_snippet_and_reserve_it() does not exist"}),
            httpx.UnsupportedProtocol("Request URL is missing an 'http://' or 'https://' protocol."),
        ],
    )
    def test_other_errors_still_raise(self, supabase_client, error):
        supabase_client.client.rpc.return_value.execute.side_effect = error

        with pytest.raises(type(error)):
            supabase_client.get_a_new_snippet_and_reserve_it()
