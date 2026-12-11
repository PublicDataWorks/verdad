import json
import subprocess
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock, patch

import pytest

from processing_pipeline.feed_poller import backfill, feed_backfill, flows
from processing_pipeline.feed_poller.parsing import FeedEntry

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
UPLOADS = "https://www.youtube.com/feeds/videos.xml?playlist_id=UULFm8RLxPfpn7r6Nuu8lKnerQ"
LIVESTREAMS = "https://www.youtube.com/feeds/videos.xml?playlist_id=UULVm8RLxPfpn7r6Nuu8lKnerQ"
SOURCE = {
    "id": "src-1",
    "type": "youtube",
    "display_name": "VOZ Media",
    "feed_urls": [UPLOADS, LIVESTREAMS],
    "metadata": {},
}


def ts(day):
    return int(datetime(2026, 12, day, tzinfo=timezone.utc).timestamp())


def listing(*entries, returncode=101):
    lines = "\n".join(json.dumps(e) for e in entries)
    return subprocess.CompletedProcess([], returncode, stdout=lines + "\n", stderr="")


def entry(video_id, day, duration=1800):
    return {"id": video_id, "title": video_id.upper(), "timestamp": ts(day), "duration": duration, "url": None}


def test_playlist_url():
    assert backfill.playlist_url(UPLOADS) == "https://www.youtube.com/playlist?list=UULFm8RLxPfpn7r6Nuu8lKnerQ"


def test_list_youtube_playlist_filters_and_stops_at_the_cutoff():
    cutoff = datetime(2026, 12, 5, tzinfo=timezone.utc)
    result = listing(entry("a", 10), entry("b", 6, None), {"id": None}, entry("old", 1), {"id": "nodate"})
    with patch.object(backfill.subprocess, "run", return_value=result) as run:
        entries = backfill.list_youtube_playlist(LIVESTREAMS, cutoff)

    assert [e.external_item_id for e in entries] == ["a", "b", "nodate"]
    assert entries[0].duration_seconds == 1800 and entries[0].is_live_recording is True
    assert entries[0].item_url == "https://www.youtube.com/watch?v=a"
    assert entries[1].duration_seconds is None
    command = run.call_args.args[0]
    assert "--flat-playlist" in command
    assert command[command.index("--break-match-filters") + 1] == f"timestamp>=?{int(cutoff.timestamp())}"
    assert command[-1].endswith("list=UULVm8RLxPfpn7r6Nuu8lKnerQ")


def test_list_youtube_playlist_raises_on_errors():
    failed = subprocess.CompletedProcess([], 1, stdout="", stderr="ERROR: boom")
    with patch.object(backfill.subprocess, "run", return_value=failed):
        with pytest.raises(RuntimeError, match="boom"):
            backfill.list_youtube_playlist(UPLOADS, NOW)


def test_list_entries_dedupes_across_playlists():
    with patch.object(
        backfill.subprocess, "run", side_effect=[listing(entry("a", 10), returncode=0), listing(entry("a", 10))]
    ):
        assert len(backfill.list_entries(SOURCE, datetime(2026, 12, 1, tzinfo=timezone.utc))) == 1


def test_list_entries_for_podcasts_filters_by_date():
    episodes = [
        FeedEntry("new", "N", "u", datetime(2026, 12, 10, tzinfo=timezone.utc), 600, media_url="m"),
        FeedEntry("old", "O", "u", datetime(2026, 1, 1, tzinfo=timezone.utc), 600, media_url="m"),
    ]
    podcast = {**SOURCE, "type": "podcast", "feed_urls": ["https://feeds.example.com/x.xml"]}
    with (
        patch.object(backfill, "fetch_feed", return_value=b"x"),
        patch.object(backfill, "parse_podcast_feed", return_value=episodes),
    ):
        entries = backfill.list_entries(podcast, datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert [e.external_item_id for e in entries] == ["new"]


def test_list_entries_rejects_radio():
    with pytest.raises(ValueError):
        backfill.list_entries({**SOURCE, "type": "radio"}, NOW)


def test_estimate_and_summary():
    entries = [
        FeedEntry("a", "A", "u", NOW, 3600 * 10),
        FeedEntry("b", "B", "u", NOW, 3600 * 50),
        FeedEntry("c", "C", "u", NOW, None),
    ]
    result = backfill.estimate(SOURCE, entries, {"a"}, cost_per_audio_hour=0.5, days=30)
    assert result.items == 3 and result.already_known == 1 and result.unknown_duration == 1
    assert result.known_hours == 60
    assert result.cost == 25.0  # only the 50 h not yet known
    assert result.daily_new_hours == 2.0
    assert result.days_to_drain == 25.0  # 50 h at the 2 h/day the 4 h cap leaves over
    text = result.summary(SOURCE, 30)
    assert "$25.00" in text and "about 25 days" in text and "consider --days 14" in text


def test_estimate_when_new_uploads_fill_the_cap():
    busy = backfill.estimate(SOURCE, [FeedEntry("x", "X", "u", NOW, 3600 * 360)], set(), None, days=90)
    assert busy.days_to_drain == float("inf")
    text = busy.summary(SOURCE, 90)
    assert "unknown (pass --cost-per-hour)" in text
    assert "leaves no room for the backfill" in text and "consider --days 14" in text


class TestBackfillSource:
    def client(self, known=None):
        client = MagicMock()
        client.get_source.return_value = SOURCE
        client.get_feed_item_statuses.return_value = known or {}
        client.insert_feed_items.side_effect = lambda rows: rows
        client.requeue_skipped_feed_items.side_effect = lambda source_id, ids: [{"id": i} for i in ids]
        return client

    def entries(self):
        return [FeedEntry("a", "A", "u", datetime(2026, 11, 1, tzinfo=timezone.utc), 600)]

    def test_dry_run_writes_nothing(self, capsys):
        client = self.client()
        with patch.object(backfill, "list_entries", return_value=self.entries()):
            backfill.backfill_source(client, "src-1", days=90, now=NOW)
        client.insert_feed_items.assert_not_called()
        assert "dry run" in capsys.readouterr().out

    def test_apply_inserts_old_items_as_new_and_requeues_skipped_ones(self, capsys):
        client = self.client(known={"a": "skipped"})
        with patch.object(backfill, "list_entries", return_value=self.entries()) as list_entries:
            backfill.backfill_source(client, "src-1", days=90, apply=True, now=NOW)
        assert list_entries.call_args.args[1] == datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)
        row = client.insert_feed_items.call_args.args[0][0]
        assert row["status"] == "new" and row["external_item_id"] == "a"
        client.requeue_skipped_feed_items.assert_called_once_with("src-1", ["a"])
        assert "inserted 1 new items, requeued 1 skipped items" in capsys.readouterr().out

    def test_estimate_counts_skipped_items_the_backfill_will_requeue(self):
        # The poller stores old feed entries as skipped; the backfill makes them new, so they cost money too
        client = self.client(known={"a": "skipped"})
        with patch.object(backfill, "list_entries", return_value=self.entries()):
            result = backfill.backfill_source(client, "src-1", days=90, cost_per_audio_hour=6.0, now=NOW)
        assert result.cost == pytest.approx(1.0)  # 600 s at $6 per hour

    def test_unknown_source(self):
        client = MagicMock()
        client.get_source.return_value = None
        with pytest.raises(ValueError):
            backfill.backfill_source(client, "nope")


def test_flow_and_cli_call_backfill_source(monkeypatch):
    result = backfill.Estimate(1, 1.0, 0, 0, None, 0.1, 0.25)
    with patch.object(flows, "SupabaseClient"), patch.object(flows, "backfill_source", return_value=result) as run:
        assert feed_backfill("src-1", days=14)["items"] == 1
    assert run.call_args.args[1:] == ("src-1", 14, False, None)

    monkeypatch.setenv("FEED_COST_PER_AUDIO_HOUR", "0.4")
    with (
        patch("processing_pipeline.supabase_utils.SupabaseClient"),
        patch.object(backfill, "backfill_source", Mock()) as run,
    ):
        assert backfill.main(["--source-id", "src-1", "--apply"]) == 0
    assert run.call_args.args[1:] == ("src-1", 90, True, 0.4)
