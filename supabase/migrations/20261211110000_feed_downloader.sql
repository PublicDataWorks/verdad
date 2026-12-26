-- VER-522: feed downloader. Claim, retry and daily-cap state on feed_items, and the link from each audio piece
-- back to its video or episode (feed_item_id + source_offset_seconds; VER-526 builds the "&t=" link from them).
-- Apply in one request (one transaction) before deploying the feed_downloader process group. Every column is
-- nullable with no default, so no table rewrite; audio_files only takes a brief ACCESS EXCLUSIVE lock.
-- Then build the index in 20261211110100 (CONCURRENTLY, outside a transaction).
-- Rollback: DROP the three functions, then the added columns.

SET lock_timeout = '3s';

ALTER TABLE public.feed_items
    ADD COLUMN IF NOT EXISTS claimed_at timestamptz,
    ADD COLUMN IF NOT EXISTS next_attempt_at timestamptz,
    ADD COLUMN IF NOT EXISTS downloaded_at timestamptz;

COMMENT ON COLUMN public.feed_items.claimed_at IS 'When the feed downloader last set status = downloading (VER-522).';
COMMENT ON COLUMN public.feed_items.next_attempt_at IS
    'A new item is not claimed before this time: retry backoff, or a livestream that has not ended yet.';
COMMENT ON COLUMN public.feed_items.downloaded_at IS
    'When the item became audio_files rows; the daily cap counts duration_seconds over the last 24 hours of it.';

ALTER TABLE public.audio_files
    ADD COLUMN IF NOT EXISTS feed_item_id uuid REFERENCES public.feed_items(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS source_offset_seconds integer;

COMMENT ON COLUMN public.audio_files.feed_item_id IS 'Video or episode this piece was cut from; NULL for radio.';
COMMENT ON COLUMN public.audio_files.source_offset_seconds IS
    'Start of this piece within the video or episode, in seconds (pieces are 30 min or less).';

-- Daily cap lookups: downloaded items of one source in the last 24 hours
CREATE INDEX IF NOT EXISTS idx_feed_items_source_downloaded_at
    ON public.feed_items (source_id, downloaded_at)
    WHERE status = 'downloaded';

-- Claim the newest claimable item of an enabled source under its daily cap
-- (sources.metadata.max_hours_per_day, default 4 hours of audio downloaded in the last 24 hours).
-- One statement with FOR UPDATE SKIP LOCKED, like the other reserve functions, so two runs never claim one item.
CREATE OR REPLACE FUNCTION public.fetch_a_new_feed_item_and_reserve_it()
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path = ''
AS $function$
DECLARE
    claimed jsonb;
BEGIN
    UPDATE public.feed_items fi
    SET status = 'downloading', attempts = fi.attempts + 1, claimed_at = now()
    WHERE fi.id = (
        SELECT c.id
        FROM public.feed_items c
        JOIN public.sources s ON s.id = c.source_id
        WHERE c.status = 'new'
          AND s.enabled
          AND (c.next_attempt_at IS NULL OR c.next_attempt_at <= now())
          AND COALESCE((
                SELECT sum(d.duration_seconds)
                FROM public.feed_items d
                WHERE d.source_id = c.source_id
                  AND d.status = 'downloaded'
                  AND d.downloaded_at > now() - interval '24 hours'
              ), 0) < COALESCE((s.metadata->>'max_hours_per_day')::numeric, 4) * 3600
        ORDER BY c.published_at DESC NULLS LAST
        LIMIT 1
        FOR UPDATE OF c SKIP LOCKED
    )
    RETURNING jsonb_build_object(
        'item', to_jsonb(fi.*),
        'source', (SELECT to_jsonb(s2.*) FROM public.sources s2 WHERE s2.id = fi.source_id)
    ) INTO claimed;
    RETURN claimed;
END;
$function$;

-- A run cancelled by restart_all.sh leaves its item in downloading. Requeue items stuck for p_stuck; the claim
-- already counted the attempt, so an item at p_max_attempts goes to failed instead.
CREATE OR REPLACE FUNCTION public.sweep_stuck_feed_items(
    p_stuck interval DEFAULT interval '2 hours',
    p_max_attempts integer DEFAULT 3
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path = ''
AS $function$
DECLARE
    requeued integer;
    failed integer;
BEGIN
    UPDATE public.feed_items
    SET status = 'failed', last_error = 'Stuck in downloading ' || attempts || ' times'
    WHERE status = 'downloading'
      AND claimed_at < now() - p_stuck
      AND attempts >= p_max_attempts;
    GET DIAGNOSTICS failed = ROW_COUNT;

    UPDATE public.feed_items
    SET status = 'new'
    WHERE status = 'downloading'
      AND claimed_at < now() - p_stuck;
    GET DIAGNOSTICS requeued = ROW_COUNT;

    RETURN jsonb_build_object('requeued', requeued, 'failed', failed);
END;
$function$;

-- Enabled sources that reached their daily cap, for the downloader's log
CREATE OR REPLACE FUNCTION public.feed_sources_at_daily_cap()
 RETURNS jsonb
 LANGUAGE sql
 STABLE
 SET search_path = ''
AS $function$
    SELECT COALESCE(jsonb_agg(jsonb_build_object(
        'source_id', s.id,
        'display_name', s.display_name,
        'downloaded_seconds', u.seconds,
        'max_hours_per_day', COALESCE((s.metadata->>'max_hours_per_day')::numeric, 4)
    ) ORDER BY s.display_name), '[]'::jsonb)
    FROM public.sources s
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(d.duration_seconds), 0) AS seconds
        FROM public.feed_items d
        WHERE d.source_id = s.id
          AND d.status = 'downloaded'
          AND d.downloaded_at > now() - interval '24 hours'
    ) u
    WHERE s.enabled
      AND s.type IN ('youtube', 'podcast')
      AND u.seconds >= COALESCE((s.metadata->>'max_hours_per_day')::numeric, 4) * 3600;
$function$;

-- Not RPCs for clients: only the feed downloader (service_role) calls them
REVOKE EXECUTE ON FUNCTION public.fetch_a_new_feed_item_and_reserve_it() FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.sweep_stuck_feed_items(interval, integer) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.feed_sources_at_daily_cap() FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.fetch_a_new_feed_item_and_reserve_it() TO service_role;
GRANT EXECUTE ON FUNCTION public.sweep_stuck_feed_items(interval, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.feed_sources_at_daily_cap() TO service_role;
