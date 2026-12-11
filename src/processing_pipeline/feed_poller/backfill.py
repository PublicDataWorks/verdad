"""One-time backfill of a feed source's last N days (VER-524).

The native YouTube feed lists only the latest 15 uploads, so history comes from a flat playlist listing
(`yt-dlp --flat-playlist`, no player requests). A podcast's RSS usually holds its older episodes already.

The backfill only inserts `feed_items` with status new. The feed downloader then fetches them like any other item:
newest first and under the same daily cap, so new uploads keep priority over history.

Dry run by default: prints the estimate (items, hours of audio, cost, days the cap needs to drain it). Writing needs
`apply=True`. Rule (Rajiv, Sept 14): 90 days first, 14 days if 90 costs too much.

    python -m processing_pipeline.feed_poller.backfill --source-id <uuid> --days 90 [--cost-per-hour 0.35] [--apply]
"""

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from processing_pipeline.feed_downloader.tasks import max_hours_per_day
from processing_pipeline.feed_poller.parsing import FeedEntry, parse_podcast_feed
from processing_pipeline.feed_poller.tasks import feed_item_rows, fetch_feed

DEFAULT_DAYS = 90
FALLBACK_DAYS = 14
PLAYLIST_LIMIT = 3000  # stop listing a playlist after this many entries, whatever their dates
LIST_TIMEOUT_SECONDS = 900
BREAK_FILTER_EXIT_CODE = 101


@dataclass
class Estimate:
    items: int
    known_hours: float
    unknown_duration: int
    already_known: int
    cost: float | None
    daily_new_hours: float  # average new audio per day in the window: the cap serves this first
    days_to_drain: float  # inf when new uploads alone fill the cap

    def summary(self, source, days):
        cost = f"${self.cost:,.2f}" if self.cost is not None else "unknown (pass --cost-per-hour)"
        lines = [
            f"{source['display_name']}: last {days} days",
            f"  {self.items} items ({self.already_known} already queued or downloaded), {self.known_hours:.1f} h of audio"
            + (f", plus {self.unknown_duration} items of unknown length" if self.unknown_duration else ""),
            f"  estimated cost: {cost}",
            f"  new uploads average {self.daily_new_hours:.1f} h/day; "
            + (
                f"at the {max_hours_per_day(source):g} h/day cap the backfill takes about {self.days_to_drain:.0f} days"
                if self.days_to_drain != float("inf")
                else f"the {max_hours_per_day(source):g} h/day cap leaves no room for the backfill"
            ),
        ]
        if days > FALLBACK_DAYS and self.days_to_drain > FALLBACK_DAYS:
            lines.append(f"  consider --days {FALLBACK_DAYS} (Rajiv, Sept 14: 14 days if 90 costs too much)")
        return "\n".join(lines)


def playlist_url(feed_url):
    # https://www.youtube.com/feeds/videos.xml?playlist_id=UULF... -> https://www.youtube.com/playlist?list=UULF...
    playlist_id = feed_url.split("playlist_id=", 1)[1].split("&", 1)[0]
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def list_youtube_playlist(feed_url, cutoff):
    """Entries of one playlist newer than cutoff. Uploads playlists are newest first, so listing stops at the first
    older entry. `approximate_date` makes yt-dlp give a timestamp without a request per video."""
    # -j prints one line per entry as it goes; -J would print nothing once the break filter stops the listing
    command = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "-j", "--quiet", "--no-warnings"]
    command += ["--extractor-args", "youtubetab:approximate_date", "--playlist-end", str(PLAYLIST_LIMIT)]
    command += ["--break-match-filters", f"timestamp>=?{int(cutoff.timestamp())}", playlist_url(feed_url)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=LIST_TIMEOUT_SECONDS)
    # 101 = stopped by the break filter, i.e. reached the cutoff
    if result.returncode not in (0, BREAK_FILTER_EXIT_CODE):
        raise RuntimeError(f"yt-dlp listing failed for {feed_url}: {result.stderr.strip()[-500:]}")
    listing = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    is_live_recording = "playlist_id=UULV" in feed_url
    entries = []
    for entry in listing:
        if not entry or not entry.get("id"):
            continue
        published_at = datetime.fromtimestamp(entry["timestamp"], tz=timezone.utc) if entry.get("timestamp") else None
        if published_at and published_at < cutoff:
            continue
        entries.append(
            FeedEntry(
                external_item_id=entry["id"],
                title=entry.get("title"),
                item_url=entry.get("url") or f"https://www.youtube.com/watch?v={entry['id']}",
                published_at=published_at,
                duration_seconds=int(entry["duration"]) if entry.get("duration") else None,
                is_live_recording=is_live_recording,
            )
        )
    return entries


def list_entries(source, cutoff):
    entries = []
    for url in source.get("feed_urls") or []:
        if source["type"] == "youtube":
            entries.extend(list_youtube_playlist(url, cutoff))
        elif source["type"] == "podcast":
            content = fetch_feed(url, {})
            entries.extend(e for e in parse_podcast_feed(content) if e.published_at is None or e.published_at >= cutoff)
        else:
            raise ValueError(f"Backfill is for youtube and podcast sources, not {source['type']}")
    # A video in both playlists counts once
    return list({e.external_item_id: e for e in entries}.values())


def estimate(source, entries, known_ids, cost_per_audio_hour, days):
    hours = sum(e.duration_seconds or 0 for e in entries) / 3600
    new_hours = sum(e.duration_seconds or 0 for e in entries if e.external_item_id not in known_ids) / 3600
    daily_new_hours = hours / days if days else 0.0
    spare = max_hours_per_day(source) - daily_new_hours
    return Estimate(
        items=len(entries),
        known_hours=hours,
        unknown_duration=sum(1 for e in entries if not e.duration_seconds),
        already_known=sum(1 for e in entries if e.external_item_id in known_ids),
        cost=new_hours * cost_per_audio_hour if cost_per_audio_hour is not None else None,
        daily_new_hours=daily_new_hours,
        days_to_drain=new_hours / spare if spare > 0 else float("inf"),
    )


def backfill_source(supabase_client, source_id, days=DEFAULT_DAYS, apply=False, cost_per_audio_hour=None, now=None):
    """List, estimate, and (with apply) insert a source's last `days` days. Returns the Estimate."""
    now = now or datetime.now(timezone.utc)
    source = supabase_client.get_source(source_id)
    if not source:
        raise ValueError(f"No source {source_id}")
    cutoff = now - timedelta(days=days)
    entries = list_entries(source, cutoff)
    known = supabase_client.get_feed_item_statuses(source_id, [e.external_item_id for e in entries])
    # Items stored as skipped are requeued by --apply below, so they count as audio still to download
    result = estimate(source, entries, {i for i, status in known.items() if status != "skipped"}, cost_per_audio_hour,
                      days)
    print(result.summary(source, days))

    if not apply:
        print("  dry run: nothing written (pass --apply)")
        return result

    # Everything inside the window is wanted, so no age cutoff here
    rows = feed_item_rows({**source, "metadata": {"poll_max_age_days": days + 1}}, entries, now)
    inserted = supabase_client.insert_feed_items(rows) if rows else []
    # Items the poller stored as skipped for their age become new again
    skipped_ids = [e.external_item_id for e in entries if known.get(e.external_item_id) == "skipped"]
    requeued = supabase_client.requeue_skipped_feed_items(source_id, skipped_ids) if skipped_ids else []
    print(f"  inserted {len(inserted)} new items, requeued {len(requeued)} skipped items")
    return result


def main(argv=None):
    from processing_pipeline.supabase_utils import SupabaseClient

    parser = argparse.ArgumentParser(description="Backfill a YouTube or podcast source (VER-524)")
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument(
        "--cost-per-hour",
        type=float,
        default=float(os.environ["FEED_COST_PER_AUDIO_HOUR"]) if os.getenv("FEED_COST_PER_AUDIO_HOUR") else None,
        help="pipeline cost in USD per hour of audio (default: $FEED_COST_PER_AUDIO_HOUR)",
    )
    parser.add_argument("--apply", action="store_true", help="insert the items; without it, only print the estimate")
    args = parser.parse_args(argv)
    client = SupabaseClient(supabase_url=os.getenv("SUPABASE_URL"), supabase_key=os.getenv("SUPABASE_KEY"))
    backfill_source(client, args.source_id, args.days, args.apply, args.cost_per_hour)
    return 0


if __name__ == "__main__":
    sys.exit(main())
