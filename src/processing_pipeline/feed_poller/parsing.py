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
    # Audio file to download (podcast enclosure). None for YouTube: yt-dlp resolves it from item_url
    media_url: str | None = None


def is_livestreams_feed(url):
    # backfill_sources.youtube_feed_urls: UULF = uploads, UULV = livestream recordings
    return "playlist_id=UULV" in url


def parse_feed(source_type, url, content):
    if source_type == "youtube":
        return parse_youtube_feed(content, is_livestreams_feed(url))
    if source_type == "podcast":
        return parse_podcast_feed(content)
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


def parse_podcast_feed(content):
    """RSS 2.0 or Atom with one audio enclosure per episode (VER-523). Episodes without audio are skipped."""
    parsed = feedparser.parse(content)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"Unreadable podcast feed: {parsed.bozo_exception}")
    entries = []
    for entry in parsed.entries:
        media_url = audio_enclosure(entry)
        title = entry.get("title")
        if not media_url:
            print(f"Skipping podcast episode without an audio file: {title!r}")
            continue
        entries.append(
            FeedEntry(
                # guid when the feed has one; the enclosure URL is the next most stable key
                external_item_id=(entry.get("id") or media_url)[:1000],
                title=title,
                item_url=entry.get("link") or media_url,
                published_at=to_datetime(entry.get("published_parsed") or entry.get("updated_parsed")),
                duration_seconds=parse_duration(entry.get("itunes_duration")),
                media_url=media_url,
            )
        )
    return entries


AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav")


def audio_enclosure(entry):
    candidates = list(entry.get("enclosures") or []) + [
        link for link in entry.get("links") or [] if link.get("rel") == "enclosure"
    ]
    for enclosure in candidates:
        href = enclosure.get("href") or enclosure.get("url")
        if not href:
            continue
        media_type = (enclosure.get("type") or "").lower()
        if media_type.startswith("audio/"):
            return href
        if not media_type and href.lower().split("?", 1)[0].endswith(AUDIO_EXTENSIONS):
            return href
    return None


def parse_duration(value):
    """itunes:duration is seconds ("3723") or clock time ("1:02:03", "62:03"). Returns None when unreadable."""
    if value in (None, ""):
        return None
    try:
        parts = [float(p) for p in str(value).strip().split(":")]
    except ValueError:
        return None
    if not parts or len(parts) > 3 or any(p < 0 for p in parts):
        return None
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return int(seconds)
