-- VER-523: a podcast episode has two URLs. item_url keeps the page a reader opens (the episode page, or the
-- YouTube watch URL); media_url holds the audio file the feed downloader fetches (the RSS enclosure).
-- NULL for YouTube, where yt-dlp resolves the audio from item_url.

ALTER TABLE public.feed_items
    ADD COLUMN IF NOT EXISTS media_url text;
