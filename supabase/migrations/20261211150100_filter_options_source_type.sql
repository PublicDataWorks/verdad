-- Source filter by type (VER-526): get_filtering_options returns each source with its type (radio, youtube or
-- podcast), so the frontend can offer "Radio / YouTube / Podcasts" and map a choice to the source codes it already
-- sends in p_filter.sources. get_snippets is unchanged.
--
-- Changes:
--   * filter_options_cache gets a source_type column: 'radio' | 'youtube' | 'podcast' on 'sources' rows, NULL on
--     'states' and 'languages' rows. A recording's type comes from audio_files.source_id -> sources.type (feed
--     pieces, VER-522); rows without a source_id are radio, as every radio recording is today. Adding a column to
--     a materialized view needs DROP + CREATE; the 'states', 'sources' and 'languages' rows are the same as before.
--   * get_filtering_options adds 'type' to each item of 'sources'; every existing key keeps its value:
--       "sources": [{"label": "Radio Mambí - WAQI", "value": "WAQI", "type": "radio"},
--                   {"label": "Voz Libre TV - VOZLIBRETV", "value": "VOZLIBRETV", "type": "youtube"}, ...]
--
-- Uses only columns on main (sources.type, audio_files.source_id from 20260917034500), so it applies before or
-- after the feed PRs. The view is a snapshot: run `select refresh_filter_options_cache();` after a new feed's first
-- pieces are recorded (and after enabling a station), or its source is missing from the filter.
--
-- Apply in one transaction. CREATE MATERIALIZED VIEW populates the view with the same scan of audio_files that
-- refresh_filter_options_cache() runs; get_filtering_options calls wait for the transaction (a few seconds).
-- Rollback: re-run the filter_options_cache, idx_filter_options_cache_type and get_filtering_options definitions
-- of 20260915000000 (then the search_path ALTER of 20260918053000) after DROP MATERIALIZED VIEW.

SET lock_timeout = '3s';

DROP MATERIALIZED VIEW IF EXISTS public.filter_options_cache;

CREATE MATERIALIZED VIEW public.filter_options_cache AS
SELECT 'states'::text AS option_type,
    states.location_state AS value,
    states.location_state AS label,
    NULL::text AS secondary_value,
    NULL::text AS source_type
   FROM ( SELECT DISTINCT audio_files.location_state
           FROM public.audio_files
          WHERE audio_files.location_state IS NOT NULL) states
UNION ALL
 SELECT 'sources'::text AS option_type,
    sources.radio_station_code AS value,
        CASE
            WHEN sources.radio_station_name IS NOT NULL THEN (sources.radio_station_name || ' - '::text) || sources.radio_station_code
            ELSE sources.radio_station_code
        END AS label,
    sources.radio_station_name AS secondary_value,
    sources.source_type
   FROM ( SELECT af.radio_station_code,
            af.radio_station_name,
            -- one row per (code, name) as before, and a code is only ever written by one source
            COALESCE(max(src.type), 'radio'::text) AS source_type
           FROM public.audio_files af
             LEFT JOIN public.sources src ON src.id = af.source_id
          WHERE af.radio_station_code IS NOT NULL
          GROUP BY af.radio_station_code, af.radio_station_name) sources
UNION ALL
 SELECT 'languages'::text AS option_type,
    languages.primary_language AS value,
    languages.primary_language AS label,
    NULL::text AS secondary_value,
    NULL::text AS source_type
   FROM ( SELECT DISTINCT snippets.language ->> 'primary_language'::text AS primary_language
           FROM public.snippets
          WHERE snippets.language IS NOT NULL) languages;

CREATE INDEX IF NOT EXISTS idx_filter_options_cache_type ON public.filter_options_cache USING btree (option_type);

-- get_filtering_options is SECURITY DEFINER, so clients never read the view directly; SELECT is enough
GRANT SELECT ON TABLE public.filter_options_cache TO anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.get_filtering_options(p_language text DEFAULT 'english'::text, p_label_page integer DEFAULT 0, p_label_page_size integer DEFAULT 5)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id UUID;
    result jsonb;
    labels jsonb;
    states jsonb;
    sources jsonb;
    languages jsonb;
    total_labels INT;
    total_pages INT;
BEGIN
    -- Check if the user is authenticated
    current_user_id := auth.uid();
    IF current_user_id IS NULL THEN
        RAISE EXCEPTION 'Only logged-in users can call this function';
    END IF;

    -- Fetch total number of labels
    SELECT COUNT(*) INTO total_labels
    FROM public.labels;

    -- Calculate total pages
    total_pages := CEIL(total_labels::FLOAT / p_label_page_size);

    -- Fetch paginated labels based on the language
    SELECT jsonb_agg(
        jsonb_build_object(
            'value', id,
            'label', CASE
                WHEN p_language = 'spanish' THEN text_spanish
                ELSE text
            END
        )
    ) INTO labels
    FROM (
        SELECT id, text, text_spanish
        FROM public.labels
        ORDER BY created_at
        LIMIT p_label_page_size OFFSET p_label_page * p_label_page_size
    ) AS paginated_labels;

    -- Add pagination info to labels
    labels := jsonb_build_object(
        'current_page', p_label_page,
        'page_size', p_label_page_size,
        'total_pages', total_pages,
        'items', labels
    );

    -- Fetch states from cached view (fast!)
    SELECT jsonb_agg(
        jsonb_build_object(
            'label', label,
            'value', value
        )
    ) INTO states
    FROM filter_options_cache
    WHERE option_type = 'states';

    -- Fetch sources from cached view (fast!). 'type' (radio | youtube | podcast, VER-526) lets the frontend turn a
    -- source-type choice into the list of source codes it already sends as p_filter.sources.
    SELECT jsonb_agg(
        jsonb_build_object(
            'label', label,
            'value', value,
            'type', source_type
        )
    ) INTO sources
    FROM filter_options_cache
    WHERE option_type = 'sources';

    -- Fetch languages from cached view (fast!)
    SELECT jsonb_agg(
        jsonb_build_object(
            'label', label,
            'value', value
        )
    ) INTO languages
    FROM filter_options_cache
    WHERE option_type = 'languages';

    RETURN jsonb_build_object(
        'languages', languages,
        'states', states,
        'sources', sources,
        'labeledBy', jsonb_build_array(
            jsonb_build_object('label', 'by Me', 'value', 'by_me'),
            jsonb_build_object('label', 'by Others', 'value', 'by_others')
        ),
        'starredBy', jsonb_build_array(
            jsonb_build_object('label', 'by Me', 'value', 'by_me'),
            jsonb_build_object('label', 'by Others', 'value', 'by_others')
        ),
        'labels', labels
    );
END;
$function$;

NOTIFY pgrst, 'reload schema';
