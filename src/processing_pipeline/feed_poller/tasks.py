from datetime import datetime, timedelta, timezone

import requests

from processing_pipeline.feed_poller.parsing import parse_feed
from utils import optional_task

FEED_TYPES = ("youtube", "podcast")
MAX_BACKOFF_SECONDS = 6 * 3600
# Older entries are left to the backfill (VER-524); a YouTube feed can carry a years-old video among new ones
DEFAULT_POLL_MAX_AGE_DAYS = 7
FETCH_TIMEOUT_SECONDS = 30
USER_AGENT = "verdad-feed-poller/1.0"


def poll_interval_seconds(source):
    """The source's interval, doubled per consecutive failure, capped at 6 hours."""
    base = source.get("poll_interval_seconds") or 900
    failures = min(source.get("consecutive_failures") or 0, 16)
    return min(base * (2**failures), max(base, MAX_BACKOFF_SECONDS))


def is_due(source, now):
    last_polled_at = source.get("last_polled_at")
    if not last_polled_at:
        return True
    elapsed = now - datetime.fromisoformat(last_polled_at)
    return elapsed.total_seconds() >= poll_interval_seconds(source)


@optional_task(log_prints=True)
def fetch_feed_sources(supabase_client):
    return supabase_client.get_enabled_feed_sources(FEED_TYPES)


def fetch_feed(url, cache):
    """GET a feed with conditional headers. Returns the body, or None on 304. Raises on any other non-2xx."""
    headers = {"User-Agent": USER_AGENT}
    cached = cache.get(url) or {}
    if cached.get("etag"):
        headers["If-None-Match"] = cached["etag"]
    if cached.get("last_modified"):
        headers["If-Modified-Since"] = cached["last_modified"]

    response = requests.get(url, headers=headers, timeout=FETCH_TIMEOUT_SECONDS)
    if response.status_code == 304:
        return None
    response.raise_for_status()
    cache[url] = {"etag": response.headers.get("ETag"), "last_modified": response.headers.get("Last-Modified")}
    return response.content


def feed_item_rows(source, entries, now):
    max_age_days = (source.get("metadata") or {}).get("poll_max_age_days", DEFAULT_POLL_MAX_AGE_DAYS)
    cutoff = now - timedelta(days=max_age_days)
    rows = {}
    for entry in entries:
        too_old = entry.published_at is not None and entry.published_at < cutoff
        rows[entry.external_item_id] = {
            "source_id": source["id"],
            "external_item_id": entry.external_item_id,
            "title": entry.title,
            "item_url": entry.item_url,
            "media_url": entry.media_url,
            "published_at": entry.published_at.isoformat() if entry.published_at else None,
            "duration_seconds": entry.duration_seconds,
            "is_live_recording": entry.is_live_recording,
            "status": "skipped" if too_old else "new",
            "last_error": f"published more than {max_age_days} days before it was first polled" if too_old else None,
        }
    # One video can sit in both the uploads and the livestreams feed; one row each, keyed on the id
    return list(rows.values())


@optional_task(log_prints=True)
def poll_source(supabase_client, source, cache, now=None):
    """Poll every feed URL of one source and record its health. Never raises, so one bad source can't stop the loop.

    Returns the number of new feed items inserted.
    """
    now = now or datetime.now(timezone.utc)
    label = f"{source['display_name']} ({source['type']})"
    entries, errors = [], []
    feed_urls = source.get("feed_urls") or []
    if not feed_urls:
        errors.append("no feed_urls")
    for url in feed_urls:
        try:
            content = fetch_feed(url, cache)
            if content is None:
                print(f"{label}: {url} not modified")
                continue
            entries.extend(parse_feed(source["type"], url, content))
        except Exception as e:
            errors.append(f"{url}: {type(e).__name__}: {e}"[:500])

    inserted = 0
    try:
        rows = feed_item_rows(source, entries, now)
        if rows:
            inserted = len(supabase_client.insert_feed_items(rows))
    except Exception as e:
        errors.append(f"insert: {type(e).__name__}: {e}"[:500])

    health = {"last_polled_at": now.isoformat()}
    if errors:
        failures = (source.get("consecutive_failures") or 0) + 1
        health |= {"consecutive_failures": failures, "last_error": "; ".join(errors)[:2000]}
        print(f"{label}: poll failed ({failures} in a row): {health['last_error']}")
    else:
        health |= {"last_success_at": now.isoformat(), "consecutive_failures": 0, "last_error": None}
    print(f"{label}: {len(entries)} entries, {inserted} new")

    try:
        supabase_client.update_source(source["id"], health)
    except Exception as e:
        print(f"{label}: failed to record poll health: {e}")
    return inserted
