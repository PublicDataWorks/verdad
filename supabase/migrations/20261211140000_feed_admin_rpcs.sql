-- VER-529: what the feed admin page can change, as RPCs (the page never writes tables directly).
--
--   admin_add_feed_source       add a YouTube channel (by channel id) or a podcast (by feed URL). Live right away,
--                               with a daily cap of 4 hours of audio (Rajiv, Dec 11); only PDW can raise the cap.
--   admin_suggest_radio_station add a radio station as a candidate. It records nothing until PDW has tested the
--                               stream and given it a recorder.
--   admin_set_source_status     pause, resume or remove (retire) any source, with a reason.
--   get_source_changes          the change log for one source, newest first.
--
-- Every change is logged in source_changes with who made it and why. All four are SECURITY DEFINER and refuse
-- anyone without the admin role. Needs 20261211120000 (status, code, added_by).
-- Rollback: DROP the four functions, require_feed_admin() and the source_changes table.

CREATE TABLE IF NOT EXISTS public.source_changes (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_id uuid NOT NULL REFERENCES public.sources(id) ON DELETE CASCADE,
    changed_at timestamptz NOT NULL DEFAULT now(),
    changed_by uuid,
    action text NOT NULL CHECK (action IN ('added', 'suggested', 'status')),
    reason text NOT NULL,
    old_status text,
    new_status text
);

CREATE INDEX IF NOT EXISTS idx_source_changes_source_id ON public.source_changes (source_id, changed_at DESC);

-- no policies: read through get_source_changes only
ALTER TABLE public.source_changes ENABLE ROW LEVEL SECURITY;

CREATE OR REPLACE FUNCTION public.require_feed_admin()
 RETURNS uuid
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
BEGIN
    current_user_id := auth.uid();
    IF current_user_id IS NULL THEN
        RAISE EXCEPTION 'Only logged-in users can call this function';
    END IF;
    IF NOT coalesce('admin' = ANY(get_roles()), false) THEN
        RAISE EXCEPTION 'Only admin users can manage sources';
    END IF;
    RETURN current_user_id;
END;
$function$;

CREATE OR REPLACE FUNCTION public.admin_add_feed_source(
    p_type text,
    p_platform_id text,
    p_display_name text,
    p_reason text,
    p_location_state text DEFAULT NULL,
    p_languages text[] DEFAULT NULL,
    p_homepage_url text DEFAULT NULL,
    p_code text DEFAULT NULL
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_feed_urls jsonb;
    v_platform_id text := btrim(p_platform_id);
    new_source public.sources;
BEGIN
    current_user_id := require_feed_admin();

    IF coalesce(btrim(p_reason), '') = '' THEN
        RAISE EXCEPTION 'A reason is required';
    END IF;
    IF coalesce(btrim(p_display_name), '') = '' THEN
        RAISE EXCEPTION 'A name is required';
    END IF;

    IF p_type = 'youtube' THEN
        -- The page resolves a pasted link or @handle to the channel id server-side before calling this
        IF v_platform_id !~ '^UC[A-Za-z0-9_-]{22}$' THEN
            RAISE EXCEPTION 'Not a YouTube channel id: %', v_platform_id;
        END IF;
        -- UULF: uploads without Shorts; UULV: livestream recordings (same as src/scripts/backfill_sources.py)
        v_feed_urls := jsonb_build_array(
            'https://www.youtube.com/feeds/videos.xml?playlist_id=UULF' || substr(v_platform_id, 3),
            'https://www.youtube.com/feeds/videos.xml?playlist_id=UULV' || substr(v_platform_id, 3)
        );
    ELSIF p_type = 'podcast' THEN
        IF v_platform_id !~* '^https?://[^\s]+$' THEN
            RAISE EXCEPTION 'Not a feed URL: %', v_platform_id;
        END IF;
        v_feed_urls := jsonb_build_array(v_platform_id);
    ELSE
        RAISE EXCEPTION 'Only youtube and podcast sources can be added here; suggest radio stations instead';
    END IF;

    IF EXISTS (SELECT 1 FROM sources s WHERE s.type = p_type AND s.external_id = v_platform_id) THEN
        RAISE EXCEPTION 'This % source is already in VERDAD', p_type;
    END IF;

    INSERT INTO sources (
        type, external_id, platform_id, display_name, code, location_state, language, languages, homepage_url,
        feed_urls, status, metadata, added_by, added_reason
    ) VALUES (
        p_type, v_platform_id, v_platform_id, btrim(p_display_name), nullif(btrim(p_code), ''), p_location_state,
        p_languages[1], p_languages, p_homepage_url, v_feed_urls, 'active', jsonb_build_object('max_hours_per_day', 4),
        current_user_id::text, btrim(p_reason)
    )
    RETURNING * INTO new_source;

    INSERT INTO source_changes (source_id, changed_by, action, reason, new_status)
    VALUES (new_source.id, current_user_id, 'added', btrim(p_reason), new_source.status);

    RETURN to_jsonb(new_source);
END;
$function$;

CREATE OR REPLACE FUNCTION public.admin_suggest_radio_station(
    p_display_name text,
    p_reason text,
    p_stream_url text DEFAULT NULL,
    p_station_id text DEFAULT NULL,
    p_location_state text DEFAULT NULL,
    p_languages text[] DEFAULT NULL,
    p_homepage_url text DEFAULT NULL
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_external_id text := coalesce(nullif(btrim(p_station_id), ''), btrim(p_display_name));
    new_source public.sources;
BEGIN
    current_user_id := require_feed_admin();

    IF coalesce(btrim(p_reason), '') = '' THEN
        RAISE EXCEPTION 'A reason is required';
    END IF;
    IF coalesce(btrim(p_display_name), '') = '' THEN
        RAISE EXCEPTION 'A name is required';
    END IF;
    IF EXISTS (SELECT 1 FROM sources s WHERE s.type = 'radio' AND s.external_id = v_external_id) THEN
        RAISE EXCEPTION 'This station is already in VERDAD';
    END IF;

    -- p_station_id is the usual "KABA - 90.3 FM" form when known; default_source_code() parses the call sign
    INSERT INTO sources (
        type, external_id, display_name, stream_url, platform_id, location_state, language, languages, homepage_url,
        status, added_by, added_reason
    ) VALUES (
        'radio', v_external_id, btrim(p_display_name), p_stream_url, p_stream_url, p_location_state, p_languages[1], p_languages,
        p_homepage_url, 'candidate', current_user_id::text, btrim(p_reason)
    )
    RETURNING * INTO new_source;

    INSERT INTO source_changes (source_id, changed_by, action, reason, new_status)
    VALUES (new_source.id, current_user_id, 'suggested', btrim(p_reason), new_source.status);

    RETURN to_jsonb(new_source);
END;
$function$;

-- Admins can pause, resume and retire. Starting a radio candidate, or putting a source on probation, stays with
-- PDW (service_role): a station needs a tested stream and a recorder first.
CREATE OR REPLACE FUNCTION public.admin_set_source_status(p_source_id uuid, p_status text, p_reason text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    old_source public.sources;
    new_source public.sources;
BEGIN
    current_user_id := require_feed_admin();

    IF coalesce(btrim(p_reason), '') = '' THEN
        RAISE EXCEPTION 'A reason is required';
    END IF;
    IF p_status NOT IN ('active', 'paused', 'retired') THEN
        RAISE EXCEPTION 'Admins can set a source to active, paused or retired, not %', p_status;
    END IF;

    SELECT * INTO old_source FROM sources WHERE id = p_source_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'No such source';
    END IF;
    IF p_status = 'active' AND old_source.type = 'radio' AND old_source.status = 'candidate' THEN
        RAISE EXCEPTION 'A suggested station starts recording only after PDW tests its stream';
    END IF;
    IF old_source.status = p_status THEN
        RETURN to_jsonb(old_source);
    END IF;

    UPDATE sources SET status = p_status, status_reason = btrim(p_reason)
    WHERE id = p_source_id
    RETURNING * INTO new_source;

    INSERT INTO source_changes (source_id, changed_by, action, reason, old_status, new_status)
    VALUES (p_source_id, current_user_id, 'status', btrim(p_reason), old_source.status, new_source.status);

    RETURN to_jsonb(new_source);
END;
$function$;

CREATE OR REPLACE FUNCTION public.get_source_changes(p_source_id uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
BEGIN
    PERFORM require_feed_admin();
    RETURN COALESCE((
        SELECT jsonb_agg(to_jsonb(c.*) ORDER BY c.changed_at DESC)
        FROM source_changes c
        WHERE c.source_id = p_source_id
    ), '[]'::jsonb);
END;
$function$;

REVOKE EXECUTE ON FUNCTION public.require_feed_admin() FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.admin_add_feed_source(text, text, text, text, text, text[], text, text) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.admin_suggest_radio_station(text, text, text, text, text, text[], text)
    FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.admin_set_source_status(uuid, text, text) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.get_source_changes(uuid) FROM public, anon;
GRANT EXECUTE ON FUNCTION public.require_feed_admin() TO authenticated;
GRANT EXECUTE ON FUNCTION public.admin_add_feed_source(text, text, text, text, text, text[], text, text)
    TO authenticated;
GRANT EXECUTE ON FUNCTION public.admin_suggest_radio_station(text, text, text, text, text, text[], text)
    TO authenticated;
GRANT EXECUTE ON FUNCTION public.admin_set_source_status(uuid, text, text) TO authenticated;
GRANT EXECUTE ON FUNCTION public.get_source_changes(uuid) TO authenticated;
