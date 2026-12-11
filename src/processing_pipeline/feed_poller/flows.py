import os
import time
from datetime import datetime, timezone

from processing_pipeline.feed_poller.backfill import DEFAULT_DAYS, backfill_source
from processing_pipeline.feed_poller.tasks import fetch_feed_sources, is_due, poll_source
from processing_pipeline.supabase_utils import SupabaseClient
from utils import optional_flow

CYCLE_SLEEP_SECONDS = 60


@optional_flow(name="Feed Poller", log_prints=True)
def feed_poller(repeat):
    """List new videos and episodes of every enabled YouTube and podcast source as feed_items (status new).

    Downloading is the feed downloader's job, so a slow download never delays polling (VER-333).
    """
    supabase_client = SupabaseClient(supabase_url=os.getenv("SUPABASE_URL"), supabase_key=os.getenv("SUPABASE_KEY"))
    # ETag / Last-Modified per feed URL for this run. Kept in memory: YouTube sends neither, and writing it to
    # sources.metadata would race with admins editing the same column.
    cache = {}

    while True:
        now = datetime.now(timezone.utc)
        sources = fetch_feed_sources(supabase_client)
        due = [source for source in sources if is_due(source, now)]
        inserted = sum(poll_source(supabase_client, source, cache, now) for source in due)
        print(f"Polled {len(due)} of {len(sources)} enabled feed sources, {inserted} new items")

        if not repeat:
            break
        time.sleep(CYCLE_SLEEP_SECONDS)


@optional_flow(name="Feed Backfill", log_prints=True)
def feed_backfill(source_id, days=DEFAULT_DAYS, apply=False, cost_per_audio_hour=None):
    """One-time history for one source (VER-524). Dry run unless apply=True; see backfill.py."""
    supabase_client = SupabaseClient(supabase_url=os.getenv("SUPABASE_URL"), supabase_key=os.getenv("SUPABASE_KEY"))
    result = backfill_source(supabase_client, source_id, days, apply, cost_per_audio_hour)
    return result.__dict__
