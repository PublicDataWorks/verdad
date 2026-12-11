import os
import tempfile
import time

import boto3

from processing_pipeline.feed_downloader.tasks import process_feed_item
from processing_pipeline.supabase_utils import SupabaseClient
from utils import optional_flow

SWEEP_EVERY_SECONDS = 3600
BUSY_SLEEP_SECONDS = 2
IDLE_SLEEP_SECONDS = 60
# After "Sign in to confirm you're not a bot" every download fails for a while; hammering makes it worse
BOT_CHECK_SLEEP_SECONDS = 600


@optional_flow(name="Feed Downloader", log_prints=True)
def feed_downloader(repeat):
    """Claim new feed items one at a time and turn each into audio_files rows for Stage 1 (VER-522)."""
    supabase_client = SupabaseClient(supabase_url=os.getenv("SUPABASE_URL"), supabase_key=os.getenv("SUPABASE_KEY"))
    s3_client = boto3.client(
        "s3",
        endpoint_url=os.getenv("R2_ENDPOINT_URL"),
        aws_access_key_id=os.getenv("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("R2_SECRET_ACCESS_KEY"),
    )
    bucket = os.getenv("R2_BUCKET_NAME")

    last_sweep = None
    sources_at_cap = None
    while True:
        if last_sweep is None or time.monotonic() - last_sweep >= SWEEP_EVERY_SECONDS:
            sweep_stuck_items(supabase_client)
            last_sweep = time.monotonic()

        claimed = supabase_client.get_a_new_feed_item_and_reserve_it()
        outcome = None
        if claimed:
            with tempfile.TemporaryDirectory(prefix="feed_") as workdir:
                outcome = process_feed_item(supabase_client, s3_client, bucket, claimed, workdir)
        else:
            sources_at_cap = log_sources_at_cap(supabase_client, sources_at_cap)

        if not repeat:
            break
        if outcome == "bot_check":
            sleep_time = BOT_CHECK_SLEEP_SECONDS
        elif claimed:
            sleep_time = BUSY_SLEEP_SECONDS
        else:
            sleep_time = IDLE_SLEEP_SECONDS
        time.sleep(sleep_time)


def sweep_stuck_items(supabase_client):
    try:
        result = supabase_client.sweep_stuck_feed_items()
        if result and (result.get("requeued") or result.get("failed")):
            print(f"Stuck feed items: {result}")
    except Exception as e:
        print(f"sweep_stuck_feed_items failed: {e}")


def log_sources_at_cap(supabase_client, previous):
    """Print the sources held back by their daily cap, only when that list changes."""
    try:
        rows = supabase_client.get_feed_sources_at_daily_cap()
    except Exception as e:
        print(f"feed_sources_at_daily_cap failed: {e}")
        return previous
    names = tuple(row["display_name"] for row in rows)
    if names != previous:
        for row in rows:
            print(
                f"Daily cap reached for {row['display_name']}: {row['downloaded_seconds'] / 3600:.1f} h of "
                f"{row['max_hours_per_day']} h in the last 24 h; its new items wait"
            )
        if previous and not names:
            print("No source is at its daily cap")
    return names
