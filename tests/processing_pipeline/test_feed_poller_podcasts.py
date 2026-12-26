from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock, patch

import pytest

from processing_pipeline.feed_poller import tasks
from processing_pipeline.feed_poller.parsing import parse_duration, parse_feed, parse_podcast_feed

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
FEED_URL = "https://feeds.example.com/show.xml"

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel>
  <title>La Hora Latina</title>
  <item>
    <title>Episodio 12</title>
    <guid isPermaLink="false">ep-12-guid</guid>
    <link>https://example.com/episodios/12</link>
    <pubDate>Wed, 10 Dec 2026 10:00:00 GMT</pubDate>
    <itunes:duration>1:02:03</itunes:duration>
    <enclosure url="https://cdn.example.com/ep12.mp3" length="123" type="audio/mpeg"/>
  </item>
  <item>
    <title>Episodio 11 (sin guid ni link)</title>
    <pubDate>Tue, 09 Dec 2026 10:00:00 GMT</pubDate>
    <itunes:duration>3600</itunes:duration>
    <enclosure url="https://cdn.example.com/ep11.m4a?x=1" length="1" type=""/>
  </item>
  <item>
    <title>Solo video</title>
    <guid>ep-video</guid>
    <enclosure url="https://cdn.example.com/ep.mp4" length="1" type="video/mp4"/>
  </item>
  <item>
    <title>Sin archivo</title>
    <guid>ep-text</guid>
  </item>
</channel>
</rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom show</title>
  <entry>
    <id>urn:uuid:atom-1</id>
    <title>Atom episode</title>
    <updated>2026-12-08T08:00:00Z</updated>
    <link rel="alternate" href="https://example.com/a1"/>
    <link rel="enclosure" type="audio/mpeg" href="https://cdn.example.com/a1.mp3"/>
  </entry>
</feed>"""


def test_rss_episodes():
    entries = parse_podcast_feed(RSS)
    assert [e.external_item_id for e in entries] == ["ep-12-guid", "https://cdn.example.com/ep11.m4a?x=1"]
    first = entries[0]
    assert first.title == "Episodio 12"
    assert first.item_url == "https://example.com/episodios/12"
    assert first.media_url == "https://cdn.example.com/ep12.mp3"
    assert first.duration_seconds == 3723
    assert first.published_at == datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    assert first.is_live_recording is False
    # No page link: readers get the audio file
    assert entries[1].item_url == "https://cdn.example.com/ep11.m4a?x=1"
    assert entries[1].duration_seconds == 3600


def test_episodes_without_audio_are_skipped_and_logged(capsys):
    parse_podcast_feed(RSS)
    out = capsys.readouterr().out
    assert "'Solo video'" in out and "'Sin archivo'" in out


def test_atom_enclosure_link():
    (entry,) = parse_feed("podcast", FEED_URL, ATOM)
    assert entry.external_item_id == "urn:uuid:atom-1"
    assert entry.media_url == "https://cdn.example.com/a1.mp3"
    assert entry.item_url == "https://example.com/a1"
    assert entry.published_at == datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)


def test_unreadable_feed_raises():
    with pytest.raises(ValueError):
        parse_podcast_feed(b"<html>nope")


@pytest.mark.parametrize(
    "value, expected",
    [("3723", 3723), ("1:02:03", 3723), ("62:03", 3723), ("45.5", 45), (None, None), ("", None), ("abc", None)],
)
def test_parse_duration(value, expected):
    assert parse_duration(value) == expected


def test_parse_duration_rejects_odd_shapes():
    assert parse_duration("1:2:3:4") is None
    assert parse_duration("-5") is None


def test_poll_source_inserts_podcast_rows_with_media_url():
    client = MagicMock()
    client.insert_feed_items.side_effect = lambda rows: rows
    response = Mock(status_code=200, content=RSS, headers={})
    source = {
        "id": "pod-1",
        "type": "podcast",
        "display_name": "La Hora Latina",
        "feed_urls": [FEED_URL],
        "consecutive_failures": 0,
        "metadata": {},
    }
    with patch.object(tasks.requests, "get", return_value=response):
        assert tasks.poll_source(client, source, {}, NOW) == 2

    row = client.insert_feed_items.call_args.args[0][0]
    assert row["media_url"] == "https://cdn.example.com/ep12.mp3"
    assert row["item_url"] == "https://example.com/episodios/12"
    assert row["duration_seconds"] == 3723
    assert row["status"] == "new"
