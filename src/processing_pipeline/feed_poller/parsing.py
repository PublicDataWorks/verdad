"""Turn a fetched feed document into feed entries. No I/O here, so it is easy to test against saved feeds."""

import calendar
from dataclasses import dataclass
from datetime import datetime, timezone

import feedparser


@dataclass(frozen=True)
class FeedEntry:
    external_item_id: str
    title: str | None
    item_url: str | None
    published_at: datetime | None
    duration_seconds: int | None = None
    is_live_recording: bool = False


def is_livestreams_feed(url):
    # backfill_sources.youtube_feed_urls: UULF = uploads, UULV = livestream recordings
    return "playlist_id=UULV" in url


def parse_feed(source_type, url, content):
    if source_type == "youtube":
        return parse_youtube_feed(content, is_livestreams_feed(url))
    raise ValueError(f"Unsupported source type: {source_type}")


def parse_youtube_feed(content, is_live_recording=False):
    """The native feed lists at most 15 entries and is not date-ordered (VER-331), so callers dedupe by video id."""
    parsed = feedparser.parse(content)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"Unreadable YouTube feed: {parsed.bozo_exception}")
    entries = []
    for entry in parsed.entries:
        video_id = entry.get("yt_videoid")
        if not video_id:
            continue
        entries.append(
            FeedEntry(
                external_item_id=video_id,
                title=entry.get("title"),
                item_url=entry.get("link") or f"https://www.youtube.com/watch?v={video_id}",
                published_at=to_datetime(entry.get("published_parsed")),
                is_live_recording=is_live_recording,
            )
        )
    return entries


def to_datetime(struct_time):
    # feedparser normalizes dates to UTC struct_time
    if not struct_time:
        return None
    return datetime.fromtimestamp(calendar.timegm(struct_time), tz=timezone.utc)
