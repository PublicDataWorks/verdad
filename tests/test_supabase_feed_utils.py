"""SupabaseClient methods behind the feed poller and downloader (VER-333, VER-522)."""

from unittest.mock import MagicMock, patch

import httpx
import pytest
from postgrest.exceptions import APIError

from processing_pipeline.supabase_utils import SupabaseClient


@pytest.fixture
def mock_supabase():
    with patch("processing_pipeline.supabase_utils.create_client") as create:
        create.return_value = MagicMock()
        yield create.return_value


@pytest.fixture
def client(mock_supabase):
    return SupabaseClient("https://test.supabase.co", "test-key")


def test_get_enabled_feed_sources(client, mock_supabase):
    query = mock_supabase.table.return_value.select.return_value.eq.return_value.in_.return_value
    query.execute.return_value.data = [{"id": "a"}]
    assert client.get_enabled_feed_sources(("youtube", "podcast")) == [{"id": "a"}]
    mock_supabase.table.assert_called_with("sources")
    mock_supabase.table.return_value.select.return_value.eq.assert_called_with("enabled", True)
    mock_supabase.table.return_value.select.return_value.eq.return_value.in_.assert_called_with(
        "type", ["youtube", "podcast"]
    )


def test_get_enabled_feed_sources_treats_transient_errors_as_none(client, mock_supabase):
    query = mock_supabase.table.return_value.select.return_value.eq.return_value.in_.return_value
    query.execute.side_effect = httpx.ReadTimeout("slow")
    assert client.get_enabled_feed_sources(("youtube",)) == []


def test_get_enabled_feed_sources_raises_real_errors(client, mock_supabase):
    query = mock_supabase.table.return_value.select.return_value.eq.return_value.in_.return_value
    query.execute.side_effect = APIError({"code": "42P01", "message": "relation does not exist"})
    with pytest.raises(APIError):
        client.get_enabled_feed_sources(("youtube",))


def test_insert_feed_items_ignores_duplicates(client, mock_supabase):
    upsert = mock_supabase.table.return_value.upsert
    upsert.return_value.execute.return_value.data = [{"id": "new"}]
    assert client.insert_feed_items([{"external_item_id": "v"}]) == [{"id": "new"}]
    mock_supabase.table.assert_called_with("feed_items")
    upsert.assert_called_once_with(
        [{"external_item_id": "v"}], on_conflict="source_id,external_item_id", ignore_duplicates=True
    )


def test_update_source(client, mock_supabase):
    client.update_source("s1", {"consecutive_failures": 0})
    mock_supabase.table.return_value.update.assert_called_with({"consecutive_failures": 0})
    mock_supabase.table.return_value.update.return_value.eq.assert_called_with("id", "s1")
