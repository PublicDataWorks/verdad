import glob
import json
import os
import threading
import uuid
from unittest.mock import ANY, Mock, call, patch

import httpx
import pytest
from google.genai import errors
from google.genai.types import (
    BlockedReason,
    FinishReason,
    GenerateContentResponse,
    GenerateContentResponsePromptFeedback,
    GenerateContentResponseUsageMetadata,
    HarmBlockThreshold,
    HarmCategory,
    ServiceTier,
    ThinkingLevel,
)
from prefect.states import Cancelling, Crashed
from pydub import AudioSegment

from processing_pipeline.constants import GeminiModel, ProcessingStatus
from processing_pipeline.gemini_retry import FLEX_HTTP_OPTIONS, GEMINI_HTTP_OPTIONS
from processing_pipeline.model_config import TranscriptionMethod
from processing_pipeline.stage_1 import executors as stage_1_executors
from processing_pipeline.stage_1 import tasks as stage_1_tasks
from processing_pipeline.stage_1 import (
    GeminiTimestampTranscriptionGenerator,
    Stage1Executor,
    disinformation_detection_with_gemini,
    download_audio_file_from_s3,
    fetch_a_new_audio_file_from_supabase,
    fetch_audio_file_by_id,
    fetch_stage_1_llm_response_by_id,
    get_audio_file_metadata,
    initial_disinformation_detection,
    initial_disinformation_detection_with_gemini,
    initial_transcription_with_gemini,
    insert_stage_1_llm_response,
    process_audio_file,
    redo_main_detection,
    regenerate_timestamped_transcript,
    transcribe_audio_file_with_timestamp_with_gemini,
    undo_disinformation_detection,
)
from processing_pipeline.stage_1.flows import _create_gemini_client, reset_audio_file_status_hook

SELECT_WITH_AUDIO_FILE = (
    "*, audio_file(radio_station_name, radio_station_code, location_state, location_city, "
    "recorded_at, recording_day_of_week, file_path)"
)

# Prompt versions are loaded from the `prompt_versions` table at flow start; this is the minimal shape.
PROMPT_VERSION = {
    "id": "pv-1",
    "user_prompt": "prompt",
    "system_instruction": "system",
    "output_schema": {"type": "object"},
}

AUDIO_FILE = {
    "id": 1,
    "file_path": "test/path.mp3",
    "radio_station_name": "Test Station",
    "radio_station_code": "TEST-FM",
    "location_state": "Test State",
    "location_city": "Test City",
    "recorded_at": "2024-01-01T00:00:00+00:00",
    "recording_day_of_week": "Monday",
}


@pytest.fixture
def mock_environment(monkeypatch):
    """Provider keys the flows need to build their clients"""
    monkeypatch.setenv("GOOGLE_GEMINI_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("R2_BUCKET_NAME", "test-bucket")


@pytest.fixture
def mock_supabase_client():
    """Mock the SupabaseClient the flows construct"""
    with patch("processing_pipeline.stage_1.flows.SupabaseClient") as MockSupabaseClient:
        mock_client = Mock()
        mock_client.get_a_new_audio_file_and_reserve_it.return_value = None
        mock_client.get_audio_file_by_id.return_value = None
        mock_client.get_stage_1_llm_response_by_id.return_value = None
        mock_client.get_active_prompt.return_value = PROMPT_VERSION
        MockSupabaseClient.return_value = mock_client
        yield mock_client


@pytest.fixture
def mock_s3_client():
    with patch("boto3.client") as mock:
        s3_client = Mock()
        mock.return_value = s3_client
        yield s3_client


@pytest.fixture
def mock_gemini_client():
    """Mock the genai.Client the flows build from GOOGLE_GEMINI_KEY"""
    with patch("processing_pipeline.stage_1.flows.genai") as mock_genai:
        client = Mock()
        client.models.generate_content.return_value = Mock(parsed={"flagged_snippets": []}, usage_metadata=None)
        mock_genai.Client.return_value = client
        yield client


@pytest.fixture
def mock_openai_client():
    """Mock the OpenAI client the flows build from OPENAI_API_KEY"""
    with patch("processing_pipeline.stage_1.flows.OpenAI") as mock_openai:
        client = Mock()
        mock_openai.return_value = client
        yield client


@pytest.fixture
def sample_audio_file(test_data_dir):
    """A 45-second silent mp3, i.e. three 20-second segments"""
    audio_path = os.path.join(test_data_dir, "stage_1_test_audio.mp3")
    AudioSegment.silent(duration=45_000).export(audio_path, format="mp3")
    yield audio_path
    for path in glob.glob(f"{audio_path}*"):
        os.remove(path)


class TestFetchFunctions:
    def test_fetch_new_audio_file_success(self, mock_supabase_client):
        expected_response = {"id": 1, "status": "New"}
        mock_supabase_client.get_a_new_audio_file_and_reserve_it.return_value = expected_response

        assert fetch_a_new_audio_file_from_supabase(mock_supabase_client) == expected_response
        mock_supabase_client.get_a_new_audio_file_and_reserve_it.assert_called_once()

    def test_fetch_new_audio_file_claims_it_for_the_current_flow_run(self, mock_supabase_client):
        with patch("processing_pipeline.stage_1.tasks.flow_run") as current_run:
            current_run.id = "run-1"
            fetch_a_new_audio_file_from_supabase(mock_supabase_client)

        mock_supabase_client.get_a_new_audio_file_and_reserve_it.assert_called_once_with("run-1")

    def test_fetch_new_audio_file_none(self, mock_supabase_client):
        assert fetch_a_new_audio_file_from_supabase(mock_supabase_client) is None

    def test_fetch_audio_file_by_id_success(self, mock_supabase_client):
        expected_response = {"id": 1, "status": "New"}
        mock_supabase_client.get_audio_file_by_id.return_value = expected_response

        assert fetch_audio_file_by_id(mock_supabase_client, 1) == expected_response
        mock_supabase_client.get_audio_file_by_id.assert_called_once_with(1)

    def test_fetch_stage_1_llm_response_by_id_success(self, mock_supabase_client):
        expected_response = {"id": 1, "status": "New"}
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = expected_response

        assert fetch_stage_1_llm_response_by_id(mock_supabase_client, 1) == expected_response
        mock_supabase_client.get_stage_1_llm_response_by_id.assert_called_once_with(
            id=1, select=SELECT_WITH_AUDIO_FILE
        )

    def test_fetch_stage_1_llm_response_by_id_missing(self, mock_supabase_client):
        assert fetch_stage_1_llm_response_by_id(mock_supabase_client, 1) is None


class TestS3Operations:
    def test_download_audio_file_success(self, mock_s3_client, mock_environment):
        result = download_audio_file_from_s3(mock_s3_client, "test/path.mp3")

        assert result == "path.mp3"
        mock_s3_client.download_file.assert_called_once_with("test-bucket", "test/path.mp3", "path.mp3")


class TestMetadata:
    def test_get_audio_file_metadata(self):
        metadata = get_audio_file_metadata(AUDIO_FILE)

        # current_date_time/temporal_notice come from build_temporal_context (wall clock), covered elsewhere
        assert {"current_date_time", "temporal_notice"} < set(metadata)
        assert {k: v for k, v in metadata.items() if k not in ("current_date_time", "temporal_notice")} == {
            "radio_station_name": "Test Station",
            "radio_station_code": "TEST-FM",
            "location": {"state": "Test State", "city": "Test City"},
            "recorded_at": "January 1, 2024 12:00 AM",
            "recording_day_of_week": "Monday",
            "time_zone": "UTC",
        }


class TestTranscriptionFunctions:
    def test_transcribe_with_timestamp_with_gemini_success(self):
        gemini_client = Mock()
        with patch("processing_pipeline.stage_1.tasks.GeminiTimestampTranscriptionGenerator") as mock_generator:
            mock_generator.run.return_value = "Test timestamped transcription"

            result = transcribe_audio_file_with_timestamp_with_gemini(
                gemini_client, "test.mp3", PROMPT_VERSION, GeminiModel.GEMINI_2_5_FLASH
            )

        assert result == {"timestamped_transcription": "Test timestamped transcription"}
        mock_generator.run.assert_called_once_with(
            gemini_client=gemini_client,
            audio_file="test.mp3",
            model_name=GeminiModel.GEMINI_2_5_FLASH,
            prompt_version=PROMPT_VERSION,
            segment_length=20,
            batch_size=30,
        )

    def test_transcribe_with_timestamp_requires_client(self):
        with pytest.raises(ValueError, match="Gemini client is not provided"):
            transcribe_audio_file_with_timestamp_with_gemini(None, "test.mp3", PROMPT_VERSION, GeminiModel.GEMINI_2_5_FLASH)


class TestDetectionFunctions:
    def test_disinformation_detection_success(self):
        gemini_client = Mock()
        with patch("processing_pipeline.stage_1.tasks.Stage1Executor") as mock_executor:
            mock_executor.run.return_value = (
                {"flagged_snippets": [{"transcription": "Test snippet"}]},
                {"prompt_token_count": 10455},
            )

            result = disinformation_detection_with_gemini(
                gemini_client,
                "Test transcription",
                {"station": "test"},
                PROMPT_VERSION,
                GeminiModel.GEMINI_2_5_FLASH,
                kb_context="kb",
            )

        # Every flagged snippet gets a uuid that later stages key on
        assert len(result["flagged_snippets"]) == 1
        uuid.UUID(result["flagged_snippets"][0]["uuid"])
        assert result["token_usage"] == {"prompt_token_count": 10455}
        mock_executor.run.assert_called_once_with(
            gemini_client=gemini_client,
            model_name=GeminiModel.GEMINI_2_5_FLASH,
            timestamped_transcription="Test transcription",
            metadata={"station": "test"},
            prompt_version=PROMPT_VERSION,
            kb_context="kb",
            flex=True,
        )

    def test_a_prefect_retry_of_the_detection_task_skips_flex(self):
        with (
            patch("processing_pipeline.stage_1.tasks.Stage1Executor") as mock_executor,
            patch("processing_pipeline.stage_1.tasks.task_run", Mock(run_count=2)),
        ):
            mock_executor.run.return_value = ({"flagged_snippets": []}, {})

            disinformation_detection_with_gemini(Mock(), "T", {}, PROMPT_VERSION, GeminiModel.GEMINI_2_5_FLASH)

        assert mock_executor.run.call_args.kwargs["flex"] is False

    def test_disinformation_detection_requires_client(self):
        with pytest.raises(ValueError, match="Gemini client is not provided"):
            disinformation_detection_with_gemini(None, "T", {}, PROMPT_VERSION, GeminiModel.GEMINI_2_5_FLASH)

    def test_gemini_client_has_timeout(self):
        with (
            patch("processing_pipeline.stage_1.flows.genai") as mock_genai,
            patch.dict(os.environ, {"GOOGLE_GEMINI_KEY": "k"}),
        ):
            _create_gemini_client()
        mock_genai.Client.assert_called_once_with(api_key="k", http_options=GEMINI_HTTP_OPTIONS)


class TestStage1Executor:
    def _client(self, parsed=None, finish_reason=None):
        client = Mock()
        result = Mock()
        result.parsed = parsed
        result.candidates = [Mock(finish_reason=finish_reason)]
        client.models.generate_content.return_value = result
        return client

    def test_run_success(self):
        client = self._client(parsed={"flagged_snippets": []})

        result, _ = Stage1Executor.run(
            gemini_client=client,
            model_name=GeminiModel.GEMINI_2_5_FLASH,
            timestamped_transcription="Test transcription",
            metadata={"station": "test"},
            prompt_version=PROMPT_VERSION,
        )

        assert result == {"flagged_snippets": []}
        _, kwargs = client.models.generate_content.call_args
        assert kwargs["model"] == GeminiModel.GEMINI_2_5_FLASH
        assert kwargs["contents"] == ["prompt"]
        assert kwargs["config"].response_mime_type == "application/json"
        assert kwargs["config"].max_output_tokens == 16384
        assert kwargs["config"].thinking_config.thinking_budget == 4096

    def test_run_formats_user_prompt(self):
        client = self._client(parsed={"flagged_snippets": []})
        prompt_version = {**PROMPT_VERSION, "user_prompt": "{kb_context}|{metadata}|{timestamped_transcription}"}
        metadata = {"station": "test"}

        Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", metadata, prompt_version, kb_context="KB")

        _, kwargs = client.models.generate_content.call_args
        assert kwargs["contents"] == [f"KB|{json.dumps(metadata, indent=2)}|T"]

    def test_run_no_response(self):
        client = self._client(parsed=None, finish_reason=FinishReason.STOP)
        with pytest.raises(ValueError, match="No response from Gemini"):
            Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

    def test_run_max_tokens(self):
        client = self._client(parsed=None, finish_reason=FinishReason.MAX_TOKENS)
        with pytest.raises(ValueError, match="too long"):
            Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

    def test_run_blocked_prompt_names_block_reason(self):
        client = Mock()
        client.models.generate_content.return_value = GenerateContentResponse(
            prompt_feedback=GenerateContentResponsePromptFeedback(block_reason=BlockedReason.PROHIBITED_CONTENT)
        )
        with pytest.raises(ValueError, match="PROHIBITED_CONTENT"):
            Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

    def test_run_no_candidates_without_feedback(self):
        client = Mock()
        client.models.generate_content.return_value = GenerateContentResponse()
        with pytest.raises(ValueError, match="no candidates"):
            Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

    def test_safety_settings_configuration(self):
        client = self._client(parsed={"flagged_snippets": []})

        Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

        _, kwargs = client.models.generate_content.call_args
        safety_settings = kwargs["config"].safety_settings
        assert {setting.category for setting in safety_settings} == {
            HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
            HarmCategory.HARM_CATEGORY_HATE_SPEECH,
            HarmCategory.HARM_CATEGORY_HARASSMENT,
            HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
            HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY,
        }
        assert all(setting.threshold == HarmBlockThreshold.BLOCK_NONE for setting in safety_settings)

    def test_run_returns_the_token_usage_of_the_detection_call(self):
        client = self._client(parsed={"flagged_snippets": []})
        client.models.generate_content.return_value.usage_metadata = GenerateContentResponseUsageMetadata(
            prompt_token_count=10455, thoughts_token_count=210, candidates_token_count=85, total_token_count=10750
        )

        _, usage = Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

        assert usage == {
            "prompt_token_count": 10455,
            "cached_content_token_count": 0,
            "candidates_token_count": 85,
            "thoughts_token_count": 210,
            "tool_use_prompt_token_count": 0,
            "total_token_count": 10750,
            "model": GeminiModel.GEMINI_2_5_FLASH,
            "detection_cache": False,
            "attempts": 1,
        }

    def test_run_logs_prompt_and_cached_token_counts(self, capsys):
        client = self._client(parsed={"flagged_snippets": []})
        client.models.generate_content.return_value.usage_metadata = GenerateContentResponseUsageMetadata(
            prompt_token_count=10455, cached_content_token_count=5400
        )

        Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

        assert "Detection token usage: prompt=10455 cached=5400" in capsys.readouterr().out

    def test_run_logs_thinking_and_output_token_counts(self, capsys):
        client = self._client(parsed={"flagged_snippets": []})
        client.models.generate_content.return_value.usage_metadata = GenerateContentResponseUsageMetadata(
            prompt_token_count=10455, cached_content_token_count=5400, thoughts_token_count=210, candidates_token_count=85
        )

        Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

        assert (
            "Detection token usage: prompt=10455 cached=5400 thoughts=210 output=85" in capsys.readouterr().out
        )

    def test_run_logs_zero_cached_tokens_when_gemini_reports_none(self, capsys):
        client = self._client(parsed={"flagged_snippets": []})
        client.models.generate_content.return_value.usage_metadata = GenerateContentResponseUsageMetadata(
            prompt_token_count=9543
        )

        Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

        assert "Detection token usage: prompt=9543 cached=0" in capsys.readouterr().out

    def test_run_logs_token_counts_of_a_call_that_returns_no_candidates(self, capsys):
        client = Mock()
        client.models.generate_content.return_value = GenerateContentResponse(
            usage_metadata=GenerateContentResponseUsageMetadata(
                prompt_token_count=11237, cached_content_token_count=6100
            )
        )

        with pytest.raises(ValueError, match="no candidates"):
            Stage1Executor.run(client, GeminiModel.GEMINI_2_5_FLASH, "T", {}, PROMPT_VERSION)

        assert "Detection token usage: prompt=11237 cached=6100" in capsys.readouterr().out


CACHEABLE_PROMPT_VERSION = {
    **PROMPT_VERSION,
    "user_prompt": 'fixed {{"a": 1}}\n\n---\n\nKB: {kb_context}\n\n---\n\n{metadata}|{timestamped_transcription}',
}


class TestStage1DetectionCache:
    HEAD = 'fixed {"a": 1}\n'
    TAIL = "\n---\n\nKB: KB\n\n---\n\n{}|T"
    WHOLE = HEAD + TAIL

    @pytest.fixture(autouse=True)
    def _switch_on(self, monkeypatch):
        monkeypatch.setenv("STAGE1_DETECTION_CACHE", "true")
        stage_1_executors._DETECTION_CACHES.clear()

    @staticmethod
    def _client():
        client = Mock()
        client.models.generate_content.return_value = Mock(parsed={"flagged_snippets": []}, candidates=[Mock()])
        client.caches.create.return_value.name = "cachedContents/abc"
        return client

    @staticmethod
    def _run(client):
        return Stage1Executor.run(client, GeminiModel.GEMINI_3_8_FLASH, "T", {}, CACHEABLE_PROMPT_VERSION, kb_context="KB")

    def test_switch_off_sends_the_whole_prompt_and_creates_no_cache(self, monkeypatch):
        monkeypatch.delenv("STAGE1_DETECTION_CACHE")
        client = self._client()

        self._run(client)

        client.caches.create.assert_not_called()
        _, kwargs = client.models.generate_content.call_args
        assert kwargs["contents"] == [self.WHOLE]
        assert kwargs["config"].system_instruction == "system"
        assert kwargs["config"].cached_content is None

    def test_switch_on_caches_the_fixed_part_and_sends_the_rest(self):
        client = self._client()

        assert self._run(client)[0] == {"flagged_snippets": []}

        _, cache_kwargs = client.caches.create.call_args
        assert cache_kwargs["model"] == GeminiModel.GEMINI_3_8_FLASH
        assert cache_kwargs["config"].system_instruction == "system"
        assert cache_kwargs["config"].contents[0].parts[0].text == self.HEAD
        _, kwargs = client.models.generate_content.call_args
        assert kwargs["contents"] == [self.TAIL]
        assert kwargs["config"].cached_content == "cachedContents/abc"
        assert kwargs["config"].system_instruction is None

    def test_cache_is_created_once_and_reused(self):
        client = self._client()

        self._run(client)
        self._run(client)

        assert client.caches.create.call_count == 1
        assert client.models.generate_content.call_count == 2

    def test_cache_is_rebuilt_before_it_expires(self):
        client = self._client()
        with patch.object(stage_1_executors.time, "monotonic", return_value=0):
            self._run(client)
        with patch.object(stage_1_executors.time, "monotonic", return_value=3400):
            self._run(client)

        assert client.caches.create.call_count == 2

    def test_cache_create_failure_runs_uncached_and_waits_before_the_next_try(self):
        client = self._client()
        client.caches.create.side_effect = errors.ClientError(400, {"error": {"message": "too small"}})

        assert self._run(client)[0] == {"flagged_snippets": []}
        self._run(client)

        assert client.caches.create.call_count == 1
        _, kwargs = client.models.generate_content.call_args
        assert kwargs["contents"] == [self.WHOLE]
        assert kwargs["config"].system_instruction == "system"
        assert kwargs["config"].cached_content is None

    @pytest.mark.parametrize(
        "error",
        [
            errors.ServerError(503, {"error": {"message": "The model is overloaded."}}),
            errors.ServerError(504, {"error": {"message": "Deadline expired."}}),
            errors.ClientError(429, {"error": {"message": "Resource exhausted."}}),
        ],
    )
    def test_transient_failure_of_a_cached_call_redoes_it_uncached_and_keeps_the_cache(self, error):
        client = self._client()
        ok = client.models.generate_content.return_value
        client.models.generate_content.side_effect = [error, ok, ok]

        self._run(client)
        self._run(client)

        assert client.caches.create.call_count == 1
        _, redo, next_call = client.models.generate_content.call_args_list
        assert redo.kwargs["contents"] == [self.WHOLE]
        assert redo.kwargs["config"].cached_content is None
        assert next_call.kwargs["config"].cached_content == "cachedContents/abc"

    def test_token_usage_says_the_call_ran_on_the_cache(self):
        _, usage = self._run(self._client())

        assert (usage["detection_cache"], usage["attempts"]) == (True, 1)

    def test_token_usage_counts_the_failed_cached_call_as_an_attempt(self):
        client = self._client()
        ok = client.models.generate_content.return_value
        client.models.generate_content.side_effect = [
            errors.ServerError(503, {"error": {"message": "The model is overloaded."}}),
            ok,
        ]

        _, usage = self._run(client)

        assert (usage["detection_cache"], usage["attempts"]) == (False, 2)

    def test_cache_refused_by_gemini_runs_uncached_and_waits_before_the_next_try(self):
        client = self._client()
        ok = client.models.generate_content.return_value
        client.models.generate_content.side_effect = [
            errors.ClientError(403, {"error": {"message": "CachedContent not found (or permission denied)"}}),
            ok,
            ok,
        ]

        assert self._run(client)[0] == {"flagged_snippets": []}
        self._run(client)

        assert client.caches.create.call_count == 1
        for _, kwargs in client.models.generate_content.call_args_list[1:]:
            assert kwargs["contents"] == [self.WHOLE]
            assert kwargs["config"].cached_content is None

    def test_prompt_with_no_fixed_part_before_the_placeholders_runs_uncached(self):
        client = self._client()

        Stage1Executor.run(client, GeminiModel.GEMINI_3_8_FLASH, "T", {}, PROMPT_VERSION)

        client.caches.create.assert_not_called()
        _, kwargs = client.models.generate_content.call_args
        assert kwargs["contents"] == ["prompt"]
        assert kwargs["config"].system_instruction == "system"


class TestStage1DetectionFlex:
    BUSY = errors.ServerError(503, {"error": {"message": "The model is overloaded."}})

    @pytest.fixture(autouse=True)
    def _flex_on_cache_on(self, monkeypatch):
        monkeypatch.setenv("STAGE1_SERVICE_TIER", "flex")
        monkeypatch.setenv("STAGE1_DETECTION_CACHE", "true")
        stage_1_executors._DETECTION_CACHES.clear()

    _client = staticmethod(TestStage1DetectionCache._client)
    _run = staticmethod(TestStage1DetectionCache._run)

    @staticmethod
    def _configs(client):
        return [kwargs["config"] for _, kwargs in client.models.generate_content.call_args_list]

    def test_standard_by_default(self, monkeypatch):
        monkeypatch.delenv("STAGE1_SERVICE_TIER")
        client = self._client()

        _, usage = self._run(client)

        (config,) = self._configs(client)
        assert (config.service_tier, config.http_options) == (None, None)
        assert "flex" not in usage

    def test_flex_call_reads_the_cache_and_gets_the_long_timeout(self):
        client = self._client()

        _, usage = self._run(client)

        (config,) = self._configs(client)
        assert (config.service_tier, config.http_options) == (ServiceTier.FLEX, FLEX_HTTP_OPTIONS)
        assert config.cached_content == "cachedContents/abc"
        assert (usage["flex"], usage["detection_cache"], usage["attempts"]) == (True, True, 1)

    @pytest.mark.parametrize(
        "error",
        [BUSY, errors.ClientError(429, {"error": {"message": "Resource exhausted."}}), httpx.ReadTimeout("slow")],
    )
    def test_a_refused_flex_call_is_redone_once_on_standard_and_stays_on_the_cache(self, error):
        client = self._client()
        client.models.generate_content.side_effect = [error, client.models.generate_content.return_value]

        _, usage = self._run(client)

        flex, standard = self._configs(client)
        assert flex.service_tier == ServiceTier.FLEX
        assert (standard.service_tier, standard.http_options) == (None, None)
        assert standard.cached_content == "cachedContents/abc"
        assert (usage["flex"], usage["detection_cache"], usage["attempts"]) == (False, True, 2)

    def test_flex_switched_off_by_the_caller_goes_straight_to_standard(self):
        client = self._client()

        _, usage = Stage1Executor.run(client, GeminiModel.GEMINI_3_8_FLASH, "T", {}, CACHEABLE_PROMPT_VERSION, flex=False)

        (config,) = self._configs(client)
        assert (config.service_tier, config.http_options) == (None, None)
        assert (usage["flex"], usage["attempts"]) == (False, 1)

    def test_flex_without_the_cache_sends_the_whole_prompt(self, monkeypatch):
        monkeypatch.delenv("STAGE1_DETECTION_CACHE")
        client = self._client()
        client.models.generate_content.side_effect = [self.BUSY, client.models.generate_content.return_value]

        _, usage = self._run(client)

        flex, standard = self._configs(client)
        assert (flex.service_tier, flex.system_instruction, flex.cached_content) == (ServiceTier.FLEX, "system", None)
        assert (standard.service_tier, standard.system_instruction) == (None, "system")
        assert (usage["flex"], usage["detection_cache"], usage["attempts"]) == (False, False, 2)

    def test_a_cache_refusal_on_flex_still_ends_uncached_on_standard(self):
        client = self._client()
        refused = errors.ClientError(403, {"error": {"message": "CachedContent not found (or permission denied)"}})
        client.models.generate_content.side_effect = [refused, refused, client.models.generate_content.return_value]

        _, usage = self._run(client)

        assert [c.cached_content for c in self._configs(client)] == ["cachedContents/abc", "cachedContents/abc", None]
        assert (usage["flex"], usage["detection_cache"], usage["attempts"]) == (False, False, 3)


class TestGeminiTimestampTranscriptionGenerator:
    @staticmethod
    def _segments_response(count):
        result = Mock()
        result.parsed = {
            "segments": [{"segment_number": i, "transcript": f"seg {i}"} for i in range(1, count + 1)],
        }
        return result

    def test_split_audio_into_segments(self, sample_audio_file):
        paths = GeminiTimestampTranscriptionGenerator.split_audio_into_segments(sample_audio_file, 20_000)

        assert len(paths) == 3
        assert all(os.path.exists(path) for path in paths)
        assert len(AudioSegment.from_mp3(paths[-1])) == pytest.approx(5_000, abs=200)

    def test_format_final_transcription(self):
        result = GeminiTimestampTranscriptionGenerator.format_final_transcription({2: "b", 1: "a", 3: "c"}, 20)

        assert result == "[00:00] a\n[00:20] b\n[00:40] c\n"

    def test_run_success(self, sample_audio_file):
        client = Mock()
        client.models.generate_content.return_value = self._segments_response(3)

        with patch("time.sleep"):
            result = GeminiTimestampTranscriptionGenerator.run(
                gemini_client=client,
                audio_file=sample_audio_file,
                model_name=GeminiModel.GEMINI_2_5_FLASH,
                prompt_version=PROMPT_VERSION,
            )

        assert result == "[00:00] seg 1\n[00:20] seg 2\n[00:40] seg 3\n"
        client.models.generate_content.assert_called_once()
        # Segment files are cleaned up
        assert glob.glob(f"{sample_audio_file}_segment_*.mp3") == []

    def test_run_in_batches(self, sample_audio_file):
        client = Mock()
        client.models.generate_content.side_effect = [self._segments_response(2), self._segments_response(1)]

        with patch("time.sleep"):
            result = GeminiTimestampTranscriptionGenerator.run(
                gemini_client=client,
                audio_file=sample_audio_file,
                model_name=GeminiModel.GEMINI_2_5_FLASH,
                prompt_version=PROMPT_VERSION,
                batch_size=2,
            )

        assert client.models.generate_content.call_count == 2
        # Segment numbers are relative to the batch and re-based to absolute positions
        assert result == "[00:00] seg 1\n[00:20] seg 2\n[00:40] seg 1\n"

    def test_run_segment_count_mismatch(self, sample_audio_file):
        client = Mock()
        client.models.generate_content.return_value = self._segments_response(1)

        with patch("time.sleep"), pytest.raises(ValueError, match="Segment count mismatch"):
            GeminiTimestampTranscriptionGenerator.run(client, sample_audio_file, GeminiModel.GEMINI_2_5_FLASH, PROMPT_VERSION)

        assert glob.glob(f"{sample_audio_file}_segment_*.mp3") == []

    def test_transcribe_batch_no_response(self, sample_audio_file):
        client = Mock()
        result = Mock()
        result.parsed = None
        result.candidates = [Mock(finish_reason=FinishReason.STOP)]
        client.models.generate_content.return_value = result

        with pytest.raises(ValueError, match="No response from Gemini"):
            GeminiTimestampTranscriptionGenerator.transcribe_batch(
                client, [sample_audio_file], GeminiModel.GEMINI_2_5_FLASH, PROMPT_VERSION
            )

    def test_transcribe_batch_max_tokens(self, sample_audio_file):
        client = Mock()
        result = Mock()
        result.parsed = None
        result.candidates = [Mock(finish_reason=FinishReason.MAX_TOKENS)]
        client.models.generate_content.return_value = result

        with pytest.raises(ValueError, match="too long"):
            GeminiTimestampTranscriptionGenerator.transcribe_batch(
                client, [sample_audio_file], GeminiModel.GEMINI_2_5_FLASH, PROMPT_VERSION
            )

    @pytest.mark.parametrize(
        "model_name, thinking_budget",
        [(GeminiModel.GEMINI_2_5_FLASH, 0), (GeminiModel.GEMINI_2_5_PRO, 128)],
    )
    def test_transcribe_batch_config(self, sample_audio_file, model_name, thinking_budget):
        client = Mock()
        client.models.generate_content.return_value = self._segments_response(1)

        GeminiTimestampTranscriptionGenerator.transcribe_batch(client, [sample_audio_file], model_name, PROMPT_VERSION)

        _, kwargs = client.models.generate_content.call_args
        assert kwargs["model"] == model_name
        assert kwargs["contents"][0] == "prompt"
        assert len(kwargs["contents"]) == 4  # prompt + (open tag, audio part, close tag)
        assert kwargs["config"].thinking_config.thinking_budget == thinking_budget
        assert kwargs["config"].max_output_tokens == 16384
        assert len(kwargs["config"].safety_settings) == 5


class TestProcessAudioFile:
    @pytest.fixture
    def mock_tasks(self):
        """Patch the sub-tasks process_audio_file orchestrates"""
        with patch("processing_pipeline.stage_1.tasks.initial_transcription_with_gemini") as initial_transcription, patch(
            "processing_pipeline.stage_1.tasks.fetch_kb_context"
        ) as kb_context, patch(
            "processing_pipeline.stage_1.tasks.initial_disinformation_detection_with_gemini"
        ) as initial_detection, patch(
            "processing_pipeline.stage_1.tasks.transcribe_audio_file_with_timestamp_with_gemini"
        ) as transcribe, patch(
            "processing_pipeline.stage_1.tasks.disinformation_detection_with_gemini"
        ) as detect:
            initial_transcription.return_value = "initial transcription"
            kb_context.return_value = "kb context"
            initial_detection.return_value = {"flagged_snippets": [{"transcription": "maybe"}]}
            transcribe.return_value = {"timestamped_transcription": "[00:00] text"}
            detect.return_value = {"flagged_snippets": [{"uuid": "u1"}]}
            yield {
                "initial_transcription": initial_transcription,
                "kb_context": kb_context,
                "initial_detection": initial_detection,
                "transcribe": transcribe,
                "detect": detect,
            }

    def _run(self, supabase_client, gemini_client=None, openai_client=None):
        process_audio_file(
            supabase_client=supabase_client,
            gemini_client=gemini_client or Mock(),
            openai_client=openai_client or Mock(),
            audio_file=AUDIO_FILE,
            local_file="test.mp3",
            initial_transcription_prompt_version={**PROMPT_VERSION, "id": "pv-it"},
            initial_detection_prompt_version={**PROMPT_VERSION, "id": "pv-id"},
            transcription_prompt_version={**PROMPT_VERSION, "id": "pv-tt"},
            detection_prompt_version={**PROMPT_VERSION, "id": "pv-dd"},
        )

    def test_flagged_snippets_are_stored_as_new(self, mock_supabase_client, mock_tasks):
        gemini_client, openai_client = Mock(), Mock()

        self._run(mock_supabase_client, gemini_client, openai_client)

        mock_tasks["kb_context"].assert_called_once_with(mock_supabase_client, openai_client, "initial transcription")
        mock_tasks["transcribe"].assert_called_once_with(
            gemini_client=gemini_client,
            audio_file="test.mp3",
            prompt_version={**PROMPT_VERSION, "id": "pv-tt"},
            model_name=GeminiModel.GEMINI_3_5_FLASH_LITE,
            method=TranscriptionMethod.SEGMENTS,
        )
        mock_tasks["detect"].assert_called_once_with(
            gemini_client=gemini_client,
            timestamped_transcription="[00:00] text",
            metadata=get_audio_file_metadata(AUDIO_FILE),
            prompt_version={**PROMPT_VERSION, "id": "pv-dd"},
            model_name=GeminiModel.GEMINI_3_8_FLASH,
            kb_context="kb context",
        )
        mock_supabase_client.insert_stage_1_llm_response.assert_called_once_with(
            id=ANY,
            audio_file_id=1,
            initial_transcription="initial transcription",
            initial_detection_result={"flagged_snippets": [{"transcription": "maybe"}]},
            transcriptor=GeminiModel.GEMINI_3_5_FLASH_LITE,
            timestamped_transcription={"timestamped_transcription": "[00:00] text"},
            detection_result={"flagged_snippets": [{"uuid": "u1"}]},
            status="New",
            detection_prompt_version_id="pv-dd",
            transcription_prompt_version_id="pv-tt",
        )
        mock_supabase_client.set_audio_file_status.assert_called_once_with(1, ProcessingStatus.PROCESSED, None)

    def test_transcribe_method_records_the_transcribe_model(self, mock_supabase_client, mock_tasks, monkeypatch):
        monkeypatch.setenv("STAGE1_TRANSCRIPTION_METHOD", "transcribe")
        monkeypatch.setenv("STAGE1_DETECTION_MODEL", "gemini-3.5-flash-lite")

        self._run(mock_supabase_client)

        transcribe_kwargs = mock_tasks["transcribe"].call_args.kwargs
        assert transcribe_kwargs["model_name"] is GeminiModel.GEMINI_3_5_TRANSCRIBE
        assert transcribe_kwargs["method"] is TranscriptionMethod.TRANSCRIBE
        assert mock_tasks["detect"].call_args.kwargs["model_name"] is GeminiModel.GEMINI_3_5_FLASH_LITE
        stored = mock_supabase_client.insert_stage_1_llm_response.call_args.kwargs
        assert stored["transcriptor"] == "gemini-3.5-transcribe"
        assert stored["timestamped_transcription"] == {"timestamped_transcription": "[00:00] text"}

    def test_unknown_timestamp_model_is_recorded_verbatim(self, mock_supabase_client, mock_tasks, monkeypatch):
        monkeypatch.setenv("STAGE1_TIMESTAMP_MODEL", "gemini-4.0-flash-exp")

        self._run(mock_supabase_client)

        assert mock_tasks["transcribe"].call_args.kwargs["method"] is TranscriptionMethod.SEGMENTS
        assert mock_supabase_client.insert_stage_1_llm_response.call_args.kwargs["transcriptor"] == "gemini-4.0-flash-exp"

    def test_invalid_method_marks_the_audio_file_as_error(self, mock_supabase_client, mock_tasks, monkeypatch):
        monkeypatch.setenv("STAGE1_TRANSCRIPTION_METHOD", "whisper")

        self._run(mock_supabase_client)

        mock_tasks["transcribe"].assert_not_called()
        status_args = mock_supabase_client.set_audio_file_status.call_args.args
        assert status_args[1] == ProcessingStatus.ERROR
        assert "STAGE1_TRANSCRIPTION_METHOD" in status_args[2]

    def test_no_initial_flags_skips_timestamped_transcription(self, mock_supabase_client, mock_tasks):
        mock_tasks["initial_detection"].return_value = {"flagged_snippets": []}

        self._run(mock_supabase_client)

        mock_tasks["transcribe"].assert_not_called()
        mock_tasks["detect"].assert_not_called()
        mock_supabase_client.insert_stage_1_llm_response.assert_called_once_with(
            id=ANY,
            audio_file_id=1,
            initial_transcription="initial transcription",
            initial_detection_result={"flagged_snippets": []},
            transcriptor=None,
            timestamped_transcription=None,
            detection_result=None,
            status="Processed",
            detection_prompt_version_id=None,
            transcription_prompt_version_id=None,
        )
        mock_supabase_client.set_audio_file_status.assert_called_once_with(1, ProcessingStatus.PROCESSED, None)

    def test_no_main_flags_is_processed(self, mock_supabase_client, mock_tasks):
        mock_tasks["detect"].return_value = {"flagged_snippets": []}

        self._run(mock_supabase_client)

        kwargs = mock_supabase_client.insert_stage_1_llm_response.call_args.kwargs
        assert kwargs["status"] == "Processed"
        assert kwargs["detection_result"] == {"flagged_snippets": []}
        assert kwargs["detection_prompt_version_id"] == "pv-dd"

    def test_error_marks_audio_file(self, mock_supabase_client, mock_tasks):
        mock_tasks["initial_transcription"].side_effect = Exception("Test error")

        self._run(mock_supabase_client)

        mock_supabase_client.insert_stage_1_llm_response.assert_not_called()
        mock_supabase_client.set_audio_file_status.assert_called_once_with(1, ProcessingStatus.ERROR, "Test error")

    def test_error_survives_a_failed_status_write(self, mock_supabase_client, mock_tasks, capsys):
        mock_tasks["initial_transcription"].side_effect = Exception("Test error")
        mock_supabase_client.set_audio_file_status.side_effect = RuntimeError("db down")

        self._run(mock_supabase_client)

        assert "Could not mark audio file 1 as Error: RuntimeError: db down" in capsys.readouterr().out

    def test_insert_stage_1_llm_response(self, mock_supabase_client):
        insert_stage_1_llm_response(
            supabase_client=mock_supabase_client,
            audio_file_id=1,
            initial_transcription="Test transcription",
            initial_detection_result={"test": "result"},
            transcriptor="gemini-2.5-flash",
            timestamped_transcription={"test": "transcription"},
            detection_result={"test": "result"},
            status="New",
        )

        mock_supabase_client.insert_stage_1_llm_response.assert_called_once_with(
            id=ANY,
            audio_file_id=1,
            initial_transcription="Test transcription",
            initial_detection_result={"test": "result"},
            transcriptor="gemini-2.5-flash",
            timestamped_transcription={"test": "transcription"},
            detection_result={"test": "result"},
            status="New",
            detection_prompt_version_id=None,
            transcription_prompt_version_id=None,
        )

    ROW = {
        "audio_file_id": 1,
        "initial_transcription": "Test transcription",
        "initial_detection_result": None,
        "transcriptor": "faster-whisper-large-v3",
        "timestamped_transcription": None,
        "detection_result": {"flagged_snippets": []},
        "status": "Processed",
    }

    def test_each_stage_1_row_gets_its_own_id(self, mock_supabase_client):
        insert_stage_1_llm_response(supabase_client=mock_supabase_client, **self.ROW)
        insert_stage_1_llm_response(supabase_client=mock_supabase_client, **self.ROW)

        first, second = (c.kwargs["id"] for c in mock_supabase_client.insert_stage_1_llm_response.call_args_list)
        uuid.UUID(first)
        uuid.UUID(second)
        assert first != second

    def test_a_retry_of_the_insert_sends_the_same_row_id(self):
        supabase_client = Mock()
        supabase_client.insert_stage_1_llm_response.side_effect = [httpx.RemoteProtocolError("Server disconnected"), None]
        retried_task = stage_1_tasks.insert_stage_1_llm_response_row

        def prefect_retry(*args, **kwargs):
            try:
                return retried_task(*args, **kwargs)
            except httpx.RemoteProtocolError:
                return retried_task(*args, **kwargs)

        with patch.object(stage_1_tasks, "insert_stage_1_llm_response_row", prefect_retry):
            insert_stage_1_llm_response(supabase_client=supabase_client, **self.ROW)

        first, second = (c.kwargs["id"] for c in supabase_client.insert_stage_1_llm_response.call_args_list)
        assert first == second


class TestInitialDisinformationDetectionFlow:
    def test_processes_next_new_audio_file(
        self, mock_environment, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        mock_supabase_client.get_a_new_audio_file_and_reserve_it.return_value = AUDIO_FILE

        with patch("os.remove") as mock_remove, patch("processing_pipeline.stage_1.flows.process_audio_file") as mock_process:
            initial_disinformation_detection(audio_file_id=None, limit=1)

        mock_supabase_client.get_a_new_audio_file_and_reserve_it.assert_called_once()
        assert mock_supabase_client.get_active_prompt.call_count == 4
        mock_s3_client.download_file.assert_called_once_with("test-bucket", "test/path.mp3", "path.mp3")
        mock_process.assert_called_once()
        kwargs = mock_process.call_args.kwargs
        assert kwargs["gemini_client"] is mock_gemini_client
        assert kwargs["openai_client"] is mock_openai_client
        assert kwargs["audio_file"] == AUDIO_FILE
        assert kwargs["local_file"] == "path.mp3"
        assert kwargs["detection_prompt_version"] == PROMPT_VERSION
        mock_remove.assert_called_once_with("path.mp3")

    def test_specific_audio_file(
        self, mock_environment, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        mock_supabase_client.get_audio_file_by_id.return_value = AUDIO_FILE

        with patch("os.remove"), patch("processing_pipeline.stage_1.flows.process_audio_file") as mock_process:
            initial_disinformation_detection(audio_file_id=1, limit=1000)

        mock_supabase_client.get_audio_file_by_id.assert_called_once_with(1)
        mock_supabase_client.get_a_new_audio_file_and_reserve_it.assert_not_called()
        mock_process.assert_called_once()

    def test_waits_when_idle(
        self, mock_environment, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        mock_supabase_client.get_a_new_audio_file_and_reserve_it.side_effect = [None, AUDIO_FILE]

        with patch("os.remove"), patch("time.sleep") as mock_sleep, patch(
            "processing_pipeline.stage_1.flows.process_audio_file"
        ) as mock_process:
            initial_disinformation_detection(audio_file_id=None, limit=1)

        mock_sleep.assert_called_once_with(60)
        mock_process.assert_called_once()

    def test_file_workers_keep_several_files_in_flight(
        self, mock_environment, monkeypatch, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        monkeypatch.setenv("STAGE1_FILE_WORKERS", "3")
        mock_supabase_client.get_a_new_audio_file_and_reserve_it.return_value = AUDIO_FILE
        all_three_in_flight = threading.Barrier(3, timeout=5)  # breaks, failing the run, if files go one at a time

        with patch("os.remove"), patch("time.sleep"), patch(
            "processing_pipeline.stage_1.flows.process_audio_file", side_effect=lambda **_: all_three_in_flight.wait()
        ) as mock_process:
            initial_disinformation_detection(audio_file_id=None, limit=6)

        assert mock_process.call_count == 6

    def test_file_workers_never_exceed_the_limit(
        self, mock_environment, monkeypatch, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        monkeypatch.setenv("STAGE1_FILE_WORKERS", "3")
        mock_supabase_client.get_a_new_audio_file_and_reserve_it.return_value = AUDIO_FILE

        with patch("os.remove"), patch("time.sleep"), patch("processing_pipeline.stage_1.flows.process_audio_file") as mock_process:
            initial_disinformation_detection(audio_file_id=None, limit=2)

        assert mock_process.call_count == 2

    def test_zero_limit_is_a_no_op_with_file_workers(
        self, mock_environment, monkeypatch, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        monkeypatch.setenv("STAGE1_FILE_WORKERS", "3")

        with patch("os.remove"), patch("time.sleep"), patch("processing_pipeline.stage_1.flows.process_audio_file") as mock_process:
            initial_disinformation_detection(audio_file_id=None, limit=0)

        mock_process.assert_not_called()

    def test_specific_audio_file_ignores_file_workers(
        self, mock_environment, monkeypatch, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        monkeypatch.setenv("STAGE1_FILE_WORKERS", "3")
        mock_supabase_client.get_audio_file_by_id.return_value = AUDIO_FILE

        with patch("os.remove"), patch("processing_pipeline.stage_1.flows.process_audio_file") as mock_process:
            initial_disinformation_detection(audio_file_id=1, limit=1000)

        mock_process.assert_called_once()

    def test_without_gemini_key(
        self, mock_environment, monkeypatch, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client
    ):
        """The flow still runs without GOOGLE_GEMINI_KEY; tasks get gemini_client=None and fail per file"""
        monkeypatch.delenv("GOOGLE_GEMINI_KEY")
        mock_supabase_client.get_audio_file_by_id.return_value = AUDIO_FILE

        with patch("os.remove"), patch("processing_pipeline.stage_1.flows.process_audio_file") as mock_process:
            initial_disinformation_detection(audio_file_id=1, limit=1)

        assert mock_process.call_args.kwargs["gemini_client"] is None

    def test_requires_openai_key(self, mock_environment, monkeypatch, mock_supabase_client, mock_s3_client, mock_gemini_client):
        monkeypatch.delenv("OPENAI_API_KEY")

        with pytest.raises(ValueError, match="OPENAI_API_KEY"):
            initial_disinformation_detection(audio_file_id=1, limit=1)


class TestResetAudioFileStatusHook:
    @staticmethod
    def run(parameters, state):
        reset_audio_file_status_hook(Mock(), Mock(id="run-1", parameters=parameters), state)

    def test_cancelled_loop_run_releases_its_claims_without_counting_an_attempt(self, mock_supabase_client):
        self.run({"audio_file_id": None, "limit": 1000}, Cancelling())

        mock_supabase_client.release_flow_run_audio_files.assert_called_once_with("run-1", count_attempt=False)
        mock_supabase_client.set_audio_file_status.assert_not_called()

    def test_crashed_loop_run_counts_an_attempt(self, mock_supabase_client):
        self.run({"audio_file_id": None, "limit": 1000}, Crashed())

        mock_supabase_client.release_flow_run_audio_files.assert_called_once_with("run-1", count_attempt=True)

    def test_by_id_run_resets_its_processing_file(self, mock_supabase_client):
        mock_supabase_client.get_audio_file_by_id.return_value = {"id": 7, "status": ProcessingStatus.PROCESSING}

        self.run({"audio_file_id": 7, "limit": 1}, Cancelling())

        mock_supabase_client.set_audio_file_status.assert_called_once_with(7, ProcessingStatus.NEW, None)
        mock_supabase_client.release_flow_run_audio_files.assert_not_called()


class TestMaintenanceFlows:
    def test_undo_disinformation_detection(self, mock_supabase_client):
        undo_disinformation_detection([1, 2])

        assert mock_supabase_client.mock_calls == [
            call.delete_stage_1_llm_responses([1, 2]),
            call.reset_audio_file_status([1, 2]),
        ]

    def test_undo_disinformation_detection_keeps_the_status_when_the_delete_fails(self, mock_supabase_client):
        mock_supabase_client.delete_stage_1_llm_responses.side_effect = RuntimeError("delete failed")

        with pytest.raises(RuntimeError, match="delete failed"):
            undo_disinformation_detection([1, 2])

        mock_supabase_client.reset_audio_file_status.assert_not_called()

    def test_undo_disinformation_detection_without_ids(self, mock_supabase_client):
        undo_disinformation_detection([])

        mock_supabase_client.reset_audio_file_status.assert_not_called()
        mock_supabase_client.delete_stage_1_llm_responses.assert_not_called()

    @pytest.fixture
    def stage_1_llm_response(self):
        return {
            "id": 1,
            "initial_transcription": "initial transcription",
            "timestamped_transcription": {"timestamped_transcription": "[00:00] Test transcription"},
            "initial_detection_result": {"flagged_snippets": [{"transcription": "Test snippet"}]},
            "audio_file": {**AUDIO_FILE, "file_path": "test.mp3"},
        }

    def test_redo_main_detection(
        self, mock_environment, mock_supabase_client, mock_gemini_client, mock_openai_client, stage_1_llm_response
    ):
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = stage_1_llm_response
        mock_gemini_client.models.generate_content.return_value.parsed = {
            "flagged_snippets": [{"transcription": "Updated snippet"}],
        }

        with patch("processing_pipeline.stage_1.flows.fetch_kb_context", return_value="kb") as mock_kb:
            redo_main_detection([1])

        mock_supabase_client.get_stage_1_llm_response_by_id.assert_called_once_with(id=1, select=SELECT_WITH_AUDIO_FILE)
        mock_kb.assert_called_once_with(mock_supabase_client, mock_openai_client, "initial transcription")
        mock_gemini_client.models.generate_content.assert_called_once()
        (response_id, detection_result), _ = mock_supabase_client.update_stage_1_llm_response_detection_result.call_args
        assert response_id == 1
        assert detection_result["flagged_snippets"][0]["transcription"] == "Updated snippet"
        uuid.UUID(detection_result["flagged_snippets"][0]["uuid"])
        mock_supabase_client.reset_stage_1_llm_response_status.assert_called_once_with(1)

    def test_redo_main_detection_without_initial_flags(
        self, mock_environment, mock_supabase_client, mock_gemini_client, mock_openai_client, stage_1_llm_response
    ):
        stage_1_llm_response["initial_detection_result"] = {"flagged_snippets": []}
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = stage_1_llm_response

        redo_main_detection([1])

        mock_gemini_client.models.generate_content.assert_not_called()
        mock_supabase_client.update_stage_1_llm_response_detection_result.assert_not_called()

    def test_redo_main_detection_without_ids(self, mock_supabase_client):
        redo_main_detection([])

        mock_supabase_client.get_stage_1_llm_response_by_id.assert_not_called()

    def test_regenerate_timestamped_transcript(
        self, mock_environment, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client, stage_1_llm_response
    ):
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = stage_1_llm_response
        mock_gemini_client.models.generate_content.return_value.parsed = {"flagged_snippets": [{"transcription": "x"}]}

        with patch("os.remove") as mock_remove, patch(
            "processing_pipeline.stage_1.flows.transcribe_audio_file_with_timestamp_with_gemini",
            return_value={"timestamped_transcription": "[00:00] regenerated"},
        ) as mock_transcribe, patch("processing_pipeline.stage_1.flows.fetch_kb_context", return_value=None):
            regenerate_timestamped_transcript([1])

        mock_s3_client.download_file.assert_called_once_with("test-bucket", "test.mp3", "test.mp3")
        mock_transcribe.assert_called_once_with(
            gemini_client=mock_gemini_client,
            audio_file="test.mp3",
            prompt_version=PROMPT_VERSION,
            model_name=GeminiModel.GEMINI_3_5_FLASH_LITE,
            method=TranscriptionMethod.SEGMENTS,
        )
        mock_supabase_client.update_stage_1_llm_response_timestamped_transcription.assert_called_once_with(
            1, {"timestamped_transcription": "[00:00] regenerated"}, GeminiModel.GEMINI_3_5_FLASH_LITE
        )
        mock_supabase_client.update_stage_1_llm_response_detection_result.assert_called_once()
        mock_supabase_client.reset_stage_1_llm_response_status.assert_called_once_with(1)
        mock_supabase_client.set_stage_1_llm_response_status.assert_not_called()
        mock_remove.assert_called_once_with("test.mp3")

    def test_regenerate_timestamped_transcript_no_flags_after_detection(
        self, mock_environment, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client, stage_1_llm_response
    ):
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = stage_1_llm_response
        mock_gemini_client.models.generate_content.return_value.parsed = {"flagged_snippets": []}

        with patch("os.remove"), patch(
            "processing_pipeline.stage_1.flows.transcribe_audio_file_with_timestamp_with_gemini",
            return_value={"timestamped_transcription": "[00:00] regenerated"},
        ), patch("processing_pipeline.stage_1.flows.fetch_kb_context", return_value=None):
            regenerate_timestamped_transcript([1])

        mock_supabase_client.set_stage_1_llm_response_status.assert_called_once_with(1, "Processed", None)
        mock_supabase_client.reset_stage_1_llm_response_status.assert_not_called()

    def test_regenerate_timestamped_transcript_download_error(
        self, mock_environment, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client, stage_1_llm_response
    ):
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = stage_1_llm_response
        mock_s3_client.download_file.side_effect = OSError("Download failed")

        with pytest.raises(OSError, match="Download failed"):
            regenerate_timestamped_transcript([1])

        mock_supabase_client.set_stage_1_llm_response_status.assert_not_called()
        mock_supabase_client.update_stage_1_llm_response_timestamped_transcription.assert_not_called()


class TestModelSelection:
    """Each Stage 1 call takes its model from model_config and sends the thinking config that model family accepts."""

    def _client(self, parsed):
        client = Mock()
        client.models.generate_content.return_value.parsed = parsed
        client.files.upload.return_value.state.name = "ACTIVE"
        return client

    def test_initial_transcription_default(self):
        client = self._client({"transcription": "hola"})

        assert initial_transcription_with_gemini(client, "a.mp3", PROMPT_VERSION) == "hola"

        kwargs = client.models.generate_content.call_args.kwargs
        assert kwargs["model"] is GeminiModel.GEMINI_3_5_FLASH_LITE
        assert kwargs["config"].thinking_config.thinking_level == ThinkingLevel.LOW
        assert kwargs["config"].thinking_config.thinking_budget is None
        client.files.delete.assert_called_once()

    def test_initial_transcription_on_gemini_2_5(self, monkeypatch):
        monkeypatch.setenv("STAGE1_TRANSCRIPTION_MODEL", "gemini-2.5-flash")
        client = self._client({"transcription": "hola"})

        initial_transcription_with_gemini(client, "a.mp3", PROMPT_VERSION)

        kwargs = client.models.generate_content.call_args.kwargs
        assert kwargs["model"] is GeminiModel.GEMINI_2_5_FLASH
        assert kwargs["config"].thinking_config.thinking_budget == 1024

    @pytest.mark.parametrize(
        "model, budget, level, has_config",
        [
            ("gemini-2.5-flash", 2048, None, True),
            ("gemini-3.8-flash", None, ThinkingLevel.MEDIUM, True),
            ("gemma-4-31b-it", None, None, False),
        ],
    )
    def test_initial_detection(self, monkeypatch, model, budget, level, has_config):
        monkeypatch.setenv("STAGE1_DETECTION_MODEL", model)
        client = self._client({"flagged_snippets": []})

        initial_disinformation_detection_with_gemini(client, "T", {}, PROMPT_VERSION, None)

        kwargs = client.models.generate_content.call_args.kwargs
        assert kwargs["model"] == model
        config = kwargs["config"].thinking_config
        if has_config:
            assert config.thinking_budget == budget
            assert config.thinking_level == level
        else:
            assert config is None
        assert kwargs["config"].system_instruction == "system"
        assert kwargs["config"].response_mime_type == "application/json"

    @pytest.mark.parametrize(
        "model, level",
        [
            (GeminiModel.GEMINI_3_8_FLASH, ThinkingLevel.LOW),
            (GeminiModel.GEMINI_3_5_FLASH_LITE, ThinkingLevel.LOW),
            (GeminiModel.GEMMA_4_26B_A4B_IT, None),
        ],
    )
    def test_main_detection_thinking(self, model, level):
        # VER-453 E6: low re-flagged 67% of Oct >=95 snippets vs 54% at medium, at half the cost.
        client = self._client({"flagged_snippets": []})

        Stage1Executor.run(client, model, "T", {}, PROMPT_VERSION)

        config = client.models.generate_content.call_args.kwargs["config"].thinking_config
        if level is None:
            assert config is None
        else:
            assert config.thinking_level == level
            assert config.thinking_budget is None

    def test_segments_batch_on_gemini_3_uses_minimal_thinking(self, sample_audio_file):
        client = Mock()
        client.models.generate_content.return_value.parsed = {"segments": [{"segment_number": 1, "transcript": "x"}]}

        GeminiTimestampTranscriptionGenerator.transcribe_batch(
            client, [sample_audio_file], GeminiModel.GEMINI_3_5_FLASH, PROMPT_VERSION
        )

        config = client.models.generate_content.call_args.kwargs["config"].thinking_config
        assert config.thinking_level == ThinkingLevel.MINIMAL
        assert config.thinking_budget is None

    def test_redo_main_detection_uses_the_detection_model(
        self, mock_environment, mock_supabase_client, mock_gemini_client, mock_openai_client, monkeypatch
    ):
        monkeypatch.setenv("STAGE1_DETECTION_MODEL", "gemini-3.6-flash")
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = {
            "id": 1,
            "initial_transcription": "t",
            "timestamped_transcription": {"timestamped_transcription": "[00:00] t"},
            "initial_detection_result": {"flagged_snippets": [{"transcription": "x"}]},
            "audio_file": {**AUDIO_FILE, "file_path": "test.mp3"},
        }

        with patch("processing_pipeline.stage_1.flows.fetch_kb_context", return_value=None):
            redo_main_detection([1])

        assert mock_gemini_client.models.generate_content.call_args.kwargs["model"] is GeminiModel.GEMINI_3_6_FLASH

    def test_regenerate_with_the_transcribe_method(
        self, mock_environment, mock_supabase_client, mock_s3_client, mock_gemini_client, mock_openai_client, monkeypatch
    ):
        monkeypatch.setenv("STAGE1_TRANSCRIPTION_METHOD", "transcribe")
        mock_supabase_client.get_stage_1_llm_response_by_id.return_value = {
            "id": 1,
            "initial_transcription": "t",
            "timestamped_transcription": None,
            "initial_detection_result": {"flagged_snippets": [{"transcription": "x"}]},
            "audio_file": {**AUDIO_FILE, "file_path": "test.mp3"},
        }

        with patch("os.remove"), patch(
            "processing_pipeline.stage_1.flows.transcribe_audio_file_with_timestamp_with_gemini",
            return_value={"timestamped_transcription": "[00:00] t"},
        ) as mock_transcribe, patch("processing_pipeline.stage_1.flows.fetch_kb_context", return_value=None):
            regenerate_timestamped_transcript([1])

        assert mock_transcribe.call_args.kwargs["method"] is TranscriptionMethod.TRANSCRIBE
        assert mock_transcribe.call_args.kwargs["model_name"] is GeminiModel.GEMINI_3_5_TRANSCRIBE
        mock_supabase_client.update_stage_1_llm_response_timestamped_transcription.assert_called_once_with(
            1, {"timestamped_transcription": "[00:00] t"}, GeminiModel.GEMINI_3_5_TRANSCRIBE
        )
