-- get_snippet_sources(p_snippet_ids uuid[]): where each snippet came from, for the snippet card's source line and its
-- "open the original" link. One call per page of snippets (at most 200 ids), so get_snippets stays as it is.
--
-- APPLY AFTER 20261211110000_feed_downloader.sql (PR #218), which adds audio_files.feed_item_id and
-- audio_files.source_offset_seconds. sources, feed_items and audio_files.source_id are on main (20260917034500).
-- The functions are plpgsql, so this file also applies cleanly before #218; get_snippet_sources then raises
-- "column af.feed_item_id does not exist" on its first call until #218 is applied.
--
-- Result: an object keyed by snippet id. Ids that do not exist or that the caller may not see are left out.
--   {
--     "<snippet id>": {
--       "source_type": "radio" | "youtube" | "podcast",
--       "source_name": text,              -- sources.display_name, else audio_files.radio_station_name
--       "source_code": text,              -- audio_files.radio_station_code: the Source filter value
--       "original_url": text | null,      -- YouTube watch URL with t=<seconds>s; podcast episode page; radio null
--       "original_offset_seconds": int | null, -- where the flagged speech starts in the video or episode; radio null
--       "item_title": text | null,        -- video or episode title; radio null
--       "published_at": timestamptz | null
--     }
--   }
--
-- original_offset_seconds = audio_files.source_offset_seconds (where the 30-minute piece starts in the video)
--   + (snippets.recorded_at - audio_files.recorded_at)  (where Stage 2 cut the clip in the piece; Stage 2 sets the
--     snippet's recorded_at to the piece's recorded_at plus the clip offset)
--   + snippets.start_time                             (where the flagged speech starts inside the clip, MM:SS)
--
-- Who sees what (SECURITY DEFINER bypasses RLS, so the function checks):
--   anon           only snippets that reach the public feed: the VER-466 line of get_snippets, and not hidden
--   authenticated  Processed snippets, hidden ones for admins only (the rule of get_snippet)
--   service_role   everything
--
-- Apply in one transaction; only creates functions. Rollback: DROP FUNCTION public.get_snippet_sources(uuid[]);
-- DROP FUNCTION public.youtube_url_at(text, integer);

-- The YouTube link that starts playback at p_seconds. Keeps the URL's other parameters, replaces an existing t=,
-- and uses ? or & as the URL needs (youtu.be/<id> and /live/<id> have no query string; /watch?v=<id> has one).
CREATE OR REPLACE FUNCTION public.youtube_url_at(p_url text, p_seconds integer)
 RETURNS text
 LANGUAGE sql
 IMMUTABLE
 SET search_path = ''
AS $function$
    SELECT CASE
        WHEN p_url IS NULL OR p_url = '' THEN NULL
        WHEN p_seconds IS NULL OR p_seconds <= 0 THEN p_url
        ELSE (
            SELECT base || CASE WHEN strpos(base, '?') > 0 THEN '&' ELSE '?' END || 't=' || p_seconds || 's'
            FROM (
                -- drop the #fragment, any existing t= parameter, and a dangling ? or &
                SELECT regexp_replace(
                           regexp_replace(split_part(p_url, '#', 1), '([?&])t=[^&]*(&|$)', '\1', 'g'),
                           '[?&]$', ''
                       ) AS base
            ) cleaned
        )
    END;
$function$;

CREATE OR REPLACE FUNCTION public.get_snippet_sources(p_snippet_ids uuid[])
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid := auth.uid();
    is_service boolean := coalesce(auth.role(), '') = 'service_role';
    user_is_admin boolean := false;
    result jsonb;
BEGIN
    IF p_snippet_ids IS NULL OR cardinality(p_snippet_ids) = 0 THEN
        RETURN '{}'::jsonb;
    END IF;
    IF cardinality(p_snippet_ids) > 200 THEN
        RAISE EXCEPTION 'At most 200 snippet ids per call, got %', cardinality(p_snippet_ids);
    END IF;

    IF current_user_id IS NOT NULL THEN
        user_is_admin := coalesce('admin' = ANY(get_roles()), false);
    END IF;

    SELECT coalesce(jsonb_object_agg(r.id, r.info), '{}'::jsonb)
    INTO result
    FROM (
        SELECT
            s.id,
            jsonb_build_object(
                'source_type', coalesce(src.type, 'radio'),
                'source_name', coalesce(src.display_name, af.radio_station_name),
                'source_code', af.radio_station_code,
                'original_url', CASE
                    WHEN src.type = 'youtube' THEN public.youtube_url_at(fi.item_url, o.offset_seconds)
                    WHEN src.type = 'podcast' THEN coalesce(fi.item_url, fi.media_url)
                END,
                'original_offset_seconds', CASE WHEN src.type IN ('youtube', 'podcast') THEN o.offset_seconds END,
                'item_title', fi.title,
                'published_at', fi.published_at
            ) AS info
        FROM snippets s
        JOIN audio_files af ON af.id = s.audio_file
        LEFT JOIN sources src ON src.id = af.source_id
        LEFT JOIN feed_items fi ON fi.id = af.feed_item_id
        CROSS JOIN LATERAL (
            SELECT CASE WHEN af.source_offset_seconds IS NOT NULL THEN
                af.source_offset_seconds
                + greatest(0, floor(extract(epoch FROM coalesce(s.recorded_at - af.recorded_at, interval '0'))))::integer
                + coalesce(floor(extract(epoch FROM s.start_time))::integer, 0)
            END AS offset_seconds
        ) o
        WHERE s.id = ANY(p_snippet_ids)
          AND (
              is_service
              OR (
                  current_user_id IS NOT NULL
                  AND s.status = 'Processed'
                  AND (user_is_admin OR NOT EXISTS (SELECT 1 FROM user_hide_snippets uhs WHERE uhs.snippet = s.id))
              )
              OR (
                  -- anon: the public feed line of get_snippets (VER-466), and not hidden
                  current_user_id IS NULL
                  AND s.status = 'Processed' AND (s.confidence_scores->>'overall')::INTEGER >= 90
                  AND ((s.confidence_scores->>'overall')::INTEGER >= 95
                       OR (s.analyzed_by LIKE 'gemini-3.%' AND s.reviewed_at IS NOT NULL))
                  AND NOT EXISTS (SELECT 1 FROM user_hide_snippets uhs WHERE uhs.snippet = s.id)
              )
          )
    ) r;

    RETURN result;
END;
$function$;

REVOKE EXECUTE ON FUNCTION public.get_snippet_sources(uuid[]) FROM public;
GRANT EXECUTE ON FUNCTION public.get_snippet_sources(uuid[]) TO anon, authenticated, service_role;

NOTIFY pgrst, 'reload schema';
