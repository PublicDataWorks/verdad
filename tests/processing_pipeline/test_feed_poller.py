import runpy
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

from processing_pipeline.feed_poller import feed_backfill, feed_poller
from processing_pipeline.feed_poller import flows, tasks
from processing_pipeline.feed_poller.parsing import FeedEntry, is_livestreams_feed, parse_feed, parse_youtube_feed

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
UPLOADS = "https://www.youtube.com/feeds/videos.xml?playlist_id=UULFm8RLxPfpn7r6Nuu8lKnerQ"
LIVESTREAMS = "https://www.youtube.com/feeds/videos.xml?playlist_id=UULVm8RLxPfpn7r6Nuu8lKnerQ"


def youtube_feed(*videos):
    entries = "".join(
        f"""<entry>
  <id>yt:video:{video_id}</id>
  <yt:videoId>{video_id}</yt:videoId>
  <yt:channelId>UCm8RLxPfpn7r6Nuu8lKnerQ</yt:channelId>
  <title>{title}</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v={video_id}"/>
  <published>{published}</published>
</entry>"""
        for video_id, title, published in videos
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
  <title>VOZ Media</title>
  {entries}
</feed>""".encode()


RECENT = ("vid1", "Noticias de hoy", "2026-12-11T03:17:08+00:00")
OLDER = ("vid2", "Entrevista", "2026-12-09T20:00:00+00:00")
YEARS_OLD = ("vid0", "Archivo", "2022-05-01T10:00:00+00:00")


def source(**overrides):
    return {
        "id": "src-1",
        "type": "youtube",
        "display_name": "VOZ Media",
        "feed_urls": [UPLOADS, LIVESTREAMS],
        "poll_interval_seconds": 900,
        "last_polled_at": None,
        "consecutive_failures": 0,
        "metadata": {},
    } | overrides


def response(status=200, content=b"", headers=None):
    r = Mock()
    r.status_code = status
    r.content = content
    r.headers = headers or {}
    if status >= 400:
        r.raise_for_status.side_effect = requests.HTTPError(f"{status} error")
    return r


class TestParsing:
    def test_youtube_feed_entries(self):
        entries = parse_youtube_feed(youtube_feed(RECENT, OLDER))
        assert entries[0] == FeedEntry(
            external_item_id="vid1",
            title="Noticias de hoy",
            item_url="https://www.youtube.com/watch?v=vid1",
            published_at=datetime(2026, 12, 11, 3, 17, 8, tzinfo=timezone.utc),
            is_live_recording=False,
        )
        assert [e.external_item_id for e in entries] == ["vid1", "vid2"]

    def test_livestreams_feed_marks_live_recordings(self):
        assert is_livestreams_feed(LIVESTREAMS) and not is_livestreams_feed(UPLOADS)
        entries = parse_feed("youtube", LIVESTREAMS, youtube_feed(RECENT))
        assert entries[0].is_live_recording is True

    def test_empty_feed_is_not_an_error(self):
        assert parse_youtube_feed(youtube_feed()) == []

    def test_garbage_raises(self):
        with pytest.raises(ValueError):
            parse_youtube_feed(b"<html>not a feed")

    def test_unknown_type_raises(self):
        with pytest.raises(ValueError):
            parse_feed("radio", "x", b"")


class TestScheduling:
    def test_never_polled_is_due(self):
        assert tasks.is_due(source(), NOW)

    def test_due_after_the_interval(self):
        assert not tasks.is_due(source(last_polled_at=(NOW - timedelta(seconds=899)).isoformat()), NOW)
        assert tasks.is_due(source(last_polled_at=(NOW - timedelta(seconds=900)).isoformat()), NOW)

    def test_failures_back_off_up_to_six_hours(self):
        assert tasks.poll_interval_seconds(source(consecutive_failures=2)) == 3600
        assert tasks.poll_interval_seconds(source(consecutive_failures=50)) == 6 * 3600
        failing = source(consecutive_failures=2, last_polled_at=(NOW - timedelta(minutes=30)).isoformat())
        assert not tasks.is_due(failing, NOW)


class TestFetch:
    def test_sends_cached_validators_and_treats_304_as_no_work(self):
        cache = {UPLOADS: {"etag": '"abc"', "last_modified": "Wed, 10 Dec 2026 00:00:00 GMT"}}
        with patch.object(tasks.requests, "get", return_value=response(304)) as get:
            assert tasks.fetch_feed(UPLOADS, cache) is None
        headers = get.call_args.kwargs["headers"]
        assert headers["If-None-Match"] == '"abc"'
        assert headers["If-Modified-Since"] == "Wed, 10 Dec 2026 00:00:00 GMT"

    def test_stores_validators(self):
        cache = {}
        with patch.object(tasks.requests, "get", return_value=response(200, b"x", {"ETag": '"e1"'})):
            assert tasks.fetch_feed(UPLOADS, cache) == b"x"
        assert cache[UPLOADS] == {"etag": '"e1"', "last_modified": None}

    def test_http_errors_raise(self):
        with patch.object(tasks.requests, "get", return_value=response(404)):
            with pytest.raises(requests.HTTPError):
                tasks.fetch_feed(UPLOADS, {})


class TestPollSource:
    def feeds(self, mapping):
        return lambda url, **kwargs: mapping[url]

    def test_inserts_items_and_records_success(self):
        client = MagicMock()
        client.insert_feed_items.side_effect = lambda rows: [r for r in rows if r["status"] == "new"]
        mapping = {
            UPLOADS: response(200, youtube_feed(RECENT, YEARS_OLD)),
            LIVESTREAMS: response(200, youtube_feed(OLDER)),
        }
        with patch.object(tasks.requests, "get", side_effect=self.feeds(mapping)):
            inserted = tasks.poll_source(client, source(consecutive_failures=3), {}, NOW)

        assert inserted == 2
        rows = {r["external_item_id"]: r for r in client.insert_feed_items.call_args.args[0]}
        assert rows["vid1"]["status"] == "new" and rows["vid1"]["is_live_recording"] is False
        assert rows["vid2"]["is_live_recording"] is True
        assert rows["vid2"]["published_at"] == "2026-12-09T20:00:00+00:00"
        assert rows["vid0"]["status"] == "skipped"
        assert "7 days" in rows["vid0"]["last_error"]
        client.update_source.assert_called_once_with(
            "src-1",
            {
                "last_polled_at": NOW.isoformat(),
                "last_success_at": NOW.isoformat(),
                "consecutive_failures": 0,
                "last_error": None,
            },
        )

    def test_a_video_in_both_feeds_is_one_row(self):
        client = MagicMock()
        mapping = {UPLOADS: response(200, youtube_feed(RECENT)), LIVESTREAMS: response(200, youtube_feed(RECENT))}
        with patch.object(tasks.requests, "get", side_effect=self.feeds(mapping)):
            tasks.poll_source(client, source(), {}, NOW)
        assert len(client.insert_feed_items.call_args.args[0]) == 1

    def test_age_cutoff_comes_from_metadata(self):
        client = MagicMock()
        mapping = {UPLOADS: response(200, youtube_feed(YEARS_OLD))}
        with patch.object(tasks.requests, "get", side_effect=self.feeds(mapping)):
            tasks.poll_source(client, source(feed_urls=[UPLOADS], metadata={"poll_max_age_days": 3650}), {}, NOW)
        assert client.insert_feed_items.call_args.args[0][0]["status"] == "new"

    def test_one_bad_feed_counts_a_failure_but_keeps_the_other_feeds_items(self):
        client = MagicMock()
        client.insert_feed_items.return_value = [{"id": "x"}]
        mapping = {UPLOADS: response(404), LIVESTREAMS: response(200, youtube_feed(RECENT))}
        with patch.object(tasks.requests, "get", side_effect=self.feeds(mapping)):
            assert tasks.poll_source(client, source(consecutive_failures=1), {}, NOW) == 1

        health = client.update_source.call_args.args[1]
        assert health["consecutive_failures"] == 2
        assert "404" in health["last_error"]
        assert "last_success_at" not in health

    def test_not_modified_is_success_without_items(self):
        client = MagicMock()
        with patch.object(tasks.requests, "get", return_value=response(304)):
            assert tasks.poll_source(client, source(), {}, NOW) == 0
        client.insert_feed_items.assert_not_called()
        assert client.update_source.call_args.args[1]["consecutive_failures"] == 0

    def test_source_without_feed_urls_fails(self):
        client = MagicMock()
        tasks.poll_source(client, source(feed_urls=[]), {}, NOW)
        assert client.update_source.call_args.args[1]["last_error"] == "no feed_urls"

    def test_database_errors_never_escape(self):
        client = MagicMock()
        client.insert_feed_items.side_effect = RuntimeError("db down")
        client.update_source.side_effect = RuntimeError("db down")
        with patch.object(tasks.requests, "get", return_value=response(200, youtube_feed(RECENT))):
            assert tasks.poll_source(client, source(feed_urls=[UPLOADS]), {}, NOW) == 0


class TestFlow:
    def test_polls_only_due_sources_once_without_repeat(self):
        client = MagicMock()
        due = source(id="a")
        not_due = source(id="b", last_polled_at=datetime.now(timezone.utc).isoformat())
        client.get_enabled_feed_sources.return_value = [due, not_due]
        with (
            patch.object(flows, "SupabaseClient", return_value=client),
            patch.object(flows, "poll_source", return_value=3) as poll,
            patch.object(flows.time, "sleep") as sleep,
        ):
            feed_poller(repeat=False)
        assert [c.args[1]["id"] for c in poll.call_args_list] == ["a"]
        client.get_enabled_feed_sources.assert_called_once_with(("youtube", "podcast"))
        sleep.assert_not_called()

    def test_repeat_sleeps_between_cycles(self):
        client = MagicMock()
        client.get_enabled_feed_sources.return_value = []
        with (
            patch.object(flows, "SupabaseClient", return_value=client),
            patch.object(flows.time, "sleep", side_effect=[None, StopIteration]) as sleep,
        ):
            with pytest.raises(StopIteration):
                feed_poller(repeat=True)
        assert sleep.call_count == 2
        sleep.assert_called_with(flows.CYCLE_SLEEP_SECONDS)


def test_main_serves_the_feed_poller(monkeypatch):
    monkeypatch.setenv("FLY_PROCESS_GROUP", "feed_poller")
    with (
        patch.dict("sys.modules", {"sentry_sdk": Mock()}),
        patch("prefect.serve") as serve,
        patch.object(feed_poller, "to_deployment", create=True) as to_deployment,
        patch.object(feed_backfill, "to_deployment", create=True) as backfill_deployment,
    ):
        runpy.run_module("processing_pipeline.main", run_name="__main__")
    assert to_deployment.call_args.kwargs["name"] == "Feed Poller"
    assert to_deployment.call_args.kwargs["parameters"] == {"repeat": True}
    assert backfill_deployment.call_args.kwargs["name"] == "Feed Backfill"
    assert backfill_deployment.call_args.kwargs["parameters"]["apply"] is False
    serve.assert_called_once_with(to_deployment.return_value, backfill_deployment.return_value, limit=2)
