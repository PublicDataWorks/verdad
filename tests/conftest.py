import os
import signal
import sys
import pytest

# Add src directory to Python path
project_root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, project_root)

# Set up environment variables before any imports
os.environ['GOOGLE_GEMINI_KEY'] = 'test-key'
os.environ['SUPABASE_URL'] = 'https://test.supabase.co'
os.environ['SUPABASE_KEY'] = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InRlc3QiLCJyb2xlIjoiYW5vbiIsImlhdCI6MTYxNjE1MzYwMCwiZXhwIjoxOTMxNzI5NjAwfQ.test-signature'
os.environ['R2_ENDPOINT_URL'] = 'https://test.r2.endpoint'
os.environ['R2_ACCESS_KEY_ID'] = 'test-access-key'
os.environ['R2_SECRET_ACCESS_KEY'] = 'test-secret-key'
os.environ['R2_BUCKET_NAME'] = 'test-bucket'
os.environ['SENTRY_DSN'] = 'https://test@test.ingest.sentry.io/123456'
os.environ['ENABLE_PREFECT_DECORATOR'] = 'false'

@pytest.fixture
def test_data_dir():
    """Returns the path to the test data directory."""
    dir_path = os.path.join(os.path.dirname(__file__), "test_data")
    os.makedirs(dir_path, exist_ok=True)
    yield dir_path
    # Cleanup
    for file in os.listdir(dir_path):
        os.remove(os.path.join(dir_path, file))
    os.rmdir(dir_path)


@pytest.fixture(autouse=True)
def production_default_models(monkeypatch):
    """Model choices come from env vars (model_config.py); clear them so a developer's shell or .env cannot change
    which model a test sees. A test that exercises an override sets the variable itself."""
    from processing_pipeline import model_config

    for setting in model_config.ALL_SETTINGS:
        monkeypatch.delenv(setting.env_var, raising=False)
    monkeypatch.delenv(model_config.STAGE1_TRANSCRIPTION_METHOD_ENV, raising=False)
    monkeypatch.delenv(model_config.STAGE1_SERVICE_TIER_ENV, raising=False)
    monkeypatch.delenv("STAGE3_WEB_PROVIDER", raising=False)
    monkeypatch.delenv(model_config.STAGE3_FLEX_RETRIES_ENV, raising=False)
    monkeypatch.delenv(model_config.STAGE3_FLEX_PAUSE_S_ENV, raising=False)
    monkeypatch.delenv(model_config.STAGE3_FLEX_HOLD_ENV, raising=False)
    monkeypatch.delenv(model_config.STAGE3_FLEX_HOLD_MAX_H_ENV, raising=False)
    monkeypatch.delenv(model_config.STAGE3_PROMPT_CACHE_ENV, raising=False)
    monkeypatch.delenv(model_config.STAGE4_REVIEWER_SERVICE_TIER_ENV, raising=False)
    monkeypatch.delenv(model_config.STAGE4_REVIEWER_FLEX_RETRIES_ENV, raising=False)


@pytest.fixture(autouse=True)
def prefetch_switch_off(monkeypatch):
    """A shell that sets the switch would send Stage 3 tests to the real Parallel API."""
    from processing_pipeline import model_config

    monkeypatch.delenv(model_config.STAGE3_PREFETCH_SOURCES_ENV, raising=False)


@pytest.fixture
def sigterm_guard():
    """The SIGTERMs no recorder handler took (they would end the test run); also resets ``utils.stop_requested``."""
    from utils import stop_requested

    untaken = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: untaken.append(signum))
    stop_requested.clear()
    yield untaken
    stop_requested.clear()
    signal.signal(signal.SIGTERM, previous)
