-- VER-527: recordings, audio hours and clips per station and feed over the last 7 and 30 days, for the feed admin
-- page (VER-529), the coverage dashboard, the weekly station and feed review, and the feed shadow run (VER-525).
--
-- snippet_reaches_public_feed() is the feed rule of get_snippets (VER-466), as one function for code that does not
-- need an index match. get_snippets, get_topic_details and get_trending_topics keep their inline copies on purpose:
-- the planner only uses the idx_snippets_feed* partial indexes when the predicate is written out. A test
-- (tests/test_source_stats_sql.py) fails if the function and the get_snippets text drift apart.
--
-- Matching recordings to sources: audio_files.source_id when set (feed pieces, VER-522), else the radio source
-- whose external_id equals audio_files.radio_station_code (every radio row today).
-- Audio hours are estimated from file size: every recorder and the feed downloader write 64 kbps MP3.
--
-- Apply in one transaction; only creates functions. Rollback: DROP both functions.

CREATE OR REPLACE FUNCTION public.snippet_reaches_public_feed(
    p_status public.processing_status,
    p_confidence_scores jsonb,
    p_analyzed_by text,
    p_reviewed_at timestamptz
)
 RETURNS boolean
 LANGUAGE sql
 IMMUTABLE
 SET search_path = ''
AS $function$
    SELECT p_status = 'Processed' AND (p_confidence_scores->>'overall')::INTEGER >= 90
          AND ((p_confidence_scores->>'overall')::INTEGER >= 95
               OR (p_analyzed_by LIKE 'gemini-3.%' AND p_reviewed_at IS NOT NULL));
$function$;

CREATE OR REPLACE FUNCTION public.get_source_stats()
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    result jsonb;
BEGIN
    -- Admins (the feed admin page) and service_role (routines, scripts) only
    IF coalesce(auth.role(), '') <> 'service_role' THEN
        IF auth.uid() IS NULL THEN
            RAISE EXCEPTION 'Only logged-in users can call this function';
        END IF;
        IF NOT coalesce('admin' = ANY(get_roles()), false) THEN
            RAISE EXCEPTION 'Only admin users can see source stats';
        END IF;
    END IF;

    WITH recordings AS (
        SELECT COALESCE(af.source_id, r.id) AS source_id,
               af.recorded_at,
               af.file_size
        FROM public.audio_files af
        LEFT JOIN public.sources r
          ON af.source_id IS NULL AND r.type = 'radio' AND r.external_id = af.radio_station_code
        WHERE af.recorded_at >= now() - interval '30 days'
    ),
    recording_stats AS (
        SELECT source_id,
               count(*) FILTER (WHERE recorded_at >= now() - interval '7 days') AS recordings_7d,
               count(*) AS recordings_30d,
               sum(file_size) FILTER (WHERE recorded_at >= now() - interval '7 days') * 8 / 64000.0 / 3600
                   AS audio_hours_7d,
               sum(file_size) * 8 / 64000.0 / 3600 AS audio_hours_30d,
               max(recorded_at) AS last_recording_at
        FROM recordings
        WHERE source_id IS NOT NULL
        GROUP BY source_id
    ),
    clips AS (
        SELECT COALESCE(af.source_id, r.id) AS source_id,
               sn.recorded_at,
               public.snippet_reaches_public_feed(sn.status, sn.confidence_scores, sn.analyzed_by, sn.reviewed_at)
                   AND NOT EXISTS (SELECT 1 FROM public.user_hide_snippets uhs WHERE uhs.snippet = sn.id)
                   AS is_public
        FROM public.snippets sn
        JOIN public.audio_files af ON af.id = sn.audio_file
        LEFT JOIN public.sources r
          ON af.source_id IS NULL AND r.type = 'radio' AND r.external_id = af.radio_station_code
        WHERE sn.recorded_at >= now() - interval '30 days'
    ),
    clip_stats AS (
        SELECT source_id,
               count(*) FILTER (WHERE recorded_at >= now() - interval '7 days') AS clips_7d,
               count(*) AS clips_30d,
               count(*) FILTER (WHERE is_public AND recorded_at >= now() - interval '7 days') AS public_clips_7d,
               count(*) FILTER (WHERE is_public) AS public_clips_30d
        FROM clips
        WHERE source_id IS NOT NULL
        GROUP BY source_id
    )
    SELECT COALESCE(jsonb_agg(
        jsonb_build_object(
            'source', to_jsonb(s.*) - 'metadata',
            'max_hours_per_day', s.metadata->'max_hours_per_day',
            'recordings_7d', COALESCE(rs.recordings_7d, 0),
            'recordings_30d', COALESCE(rs.recordings_30d, 0),
            'audio_hours_7d', round(COALESCE(rs.audio_hours_7d, 0), 1),
            'audio_hours_30d', round(COALESCE(rs.audio_hours_30d, 0), 1),
            'clips_7d', COALESCE(cs.clips_7d, 0),
            'clips_30d', COALESCE(cs.clips_30d, 0),
            'public_clips_7d', COALESCE(cs.public_clips_7d, 0),
            'public_clips_30d', COALESCE(cs.public_clips_30d, 0),
            -- within the 30-day window; null means nothing recorded in 30 days
            'last_recording_at', rs.last_recording_at,
            -- feeds only: last successful poll and failures in a row (radio recorders do not record these)
            'last_success_at', s.last_success_at,
            'consecutive_failures', s.consecutive_failures,
            -- an enabled radio station with no recording in 24 hours (feeds can be quiet for days; see failures)
            'stopped', s.type = 'radio' AND s.enabled
                AND (rs.last_recording_at IS NULL OR rs.last_recording_at < now() - interval '24 hours')
        )
        ORDER BY s.type, s.display_name
    ), '[]'::jsonb)
    INTO result
    FROM public.sources s
    LEFT JOIN recording_stats rs ON rs.source_id = s.id
    LEFT JOIN clip_stats cs ON cs.source_id = s.id;

    RETURN result;
END;
$function$;

REVOKE EXECUTE ON FUNCTION public.get_source_stats() FROM public, anon;
GRANT EXECUTE ON FUNCTION public.get_source_stats() TO authenticated, service_role;
