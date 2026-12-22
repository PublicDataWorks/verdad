-- VER-522: the feed downloader looks up the pieces already inserted for a feed item before inserting, so a retried
-- item does not get duplicate audio_files rows. Partial: radio rows (feed_item_id NULL) stay out of the index.
-- Build after 20261211110000.
--
-- *** Run OUTSIDE a transaction: CONCURRENTLY cannot run in a transaction block or through the Management API
-- *** (use a one-shot pg_cron job).
-- Verify: SELECT indisvalid FROM pg_index WHERE indexrelid = 'public.idx_audio_files_feed_item_id'::regclass;
-- Rollback: DROP INDEX CONCURRENTLY IF EXISTS public.idx_audio_files_feed_item_id;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_audio_files_feed_item_id
    ON public.audio_files (feed_item_id)
    WHERE feed_item_id IS NOT NULL;
