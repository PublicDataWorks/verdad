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


def test_insert_audio_file_adds_feed_columns_only_when_set(client, mock_supabase):
    insert = mock_supabase.table.return_value.insert
    insert.return_value.execute.return_value.data = [{"id": "af"}]
    base = dict(
        radio_station_name="VOZ Media",
        radio_station_code="VOZMEDIA",
        location_state="Texas",
        recorded_at="2026-12-10T10:00:00+00:00",
        recording_day_of_week="Wednesday",
        file_path="feeds/youtube/VOZMEDIA/x_00000.mp3",
        file_size=10,
    )
    client.insert_audio_file(**base)
    assert insert.call_args.args[0] == base
    client.insert_audio_file(**base, source_id="s", feed_item_id="f", source_offset_seconds=0)
    assert insert.call_args.args[0] == base | {"source_id": "s", "feed_item_id": "f", "source_offset_seconds": 0}


def test_get_a_new_feed_item_and_reserve_it(client, mock_supabase):
    mock_supabase.rpc.return_value.execute.return_value.data = {"item": {"id": "i"}, "source": {"id": "s"}}
    assert client.get_a_new_feed_item_and_reserve_it() == {"item": {"id": "i"}, "source": {"id": "s"}}
    mock_supabase.rpc.assert_called_with("fetch_a_new_feed_item_and_reserve_it")


def test_feed_item_rpcs_and_updates(client, mock_supabase):
    mock_supabase.rpc.return_value.execute.return_value.data = None
    assert client.get_feed_sources_at_daily_cap() == []
    client.sweep_stuck_feed_items()
    mock_supabase.rpc.assert_called_with("sweep_stuck_feed_items")
    client.update_feed_item("i", {"status": "downloaded"})
    mock_supabase.table.assert_called_with("feed_items")
    query = mock_supabase.table.return_value.select.return_value.eq.return_value
    query.execute.return_value.data = [{"id": "af", "source_offset_seconds": 0}]
    assert client.get_audio_files_for_feed_item("i") == [{"id": "af", "source_offset_seconds": 0}]
    mock_supabase.table.return_value.select.assert_called_with("id, source_offset_seconds")


def test_get_source(client, mock_supabase):
    query = mock_supabase.table.return_value.select.return_value.eq.return_value
    query.execute.return_value.data = []
    assert client.get_source("s") is None
    query.execute.return_value.data = [{"id": "s"}]
    assert client.get_source("s") == {"id": "s"}


def test_get_feed_item_statuses_chunks_ids(client, mock_supabase):
    query = mock_supabase.table.return_value.select.return_value.eq.return_value.in_.return_value
    query.execute.side_effect = [
        MagicMock(data=[{"external_item_id": "a", "status": "new"}]),
        MagicMock(data=[{"external_item_id": "c", "status": "skipped"}]),
    ]
    assert client.get_feed_item_statuses("s", ["a", "b", "c"], chunk_size=2) == {"a": "new", "c": "skipped"}
    in_ = mock_supabase.table.return_value.select.return_value.eq.return_value.in_
    assert [c.args for c in in_.call_args_list] == [("external_item_id", ["a", "b"]), ("external_item_id", ["c"])]


def test_requeue_skipped_feed_items(client, mock_supabase):
    update = mock_supabase.table.return_value.update
    update.return_value.eq.return_value.eq.return_value.in_.return_value.execute.return_value.data = [{"id": 1}]
    assert client.requeue_skipped_feed_items("s", ["a"]) == [{"id": 1}]
    update.assert_called_with({"status": "new", "last_error": None})
    update.return_value.eq.return_value.eq.assert_called_with("status", "skipped")
