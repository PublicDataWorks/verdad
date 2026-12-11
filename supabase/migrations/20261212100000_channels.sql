-- Channels mode v1: a channel is a saved, named set of feed filters with people attached (design:
-- feed-frontend/channels-design.md, sections 3.1-3.6). Admin-only in v1; nothing is shown to logged-out visitors and
-- no email is sent (digest settings are stored for a later sender).
--
-- Tables (RLS on, no policies, no grants to anon/authenticated: every read and write goes through the RPCs below):
--   channels                  the saved query: name, description, owner, filters, search_term, order_by, published_at
--   channel_members           invited people (the owner is not a row here)
--   channel_visits            last_seen_at per person per channel ("new since last visit")
--   channel_digest_settings   per person per channel: off | daily | weekly; nothing reads it yet
--
-- Permission model, in three internal helpers (opening up later is a change in one place):
--   can_use_channels(user)     THE gate. v1: the user has the admin role. Later: any logged-in user.
--   require_channels_access()  auth.uid() or 'Only logged-in users can call this function', then can_use_channels or
--                              'Only admin users can use channels'. Every RPC starts with it (or the creator check).
--   require_channel_creator()  v1: same as require_channels_access(). Used by create and publish.
--   channel_role(channel, user) 'owner' | 'member' | 'published' | NULL (no access, or no such channel).
-- Read = role is not NULL; a NULL role always raises 'Channel not found', so "no access" and "does not exist" look
-- the same. Owner: edit, share, publish, delete. Unpublish: owner or any admin. A member may remove only themself.
--
-- RPCs (all RETURNS jsonb, SECURITY DEFINER, pinned search_path, EXECUTE for authenticated only):
--   list_channels()                                                   ChannelSummary[]
--   get_channel(p_channel_id)                                         Channel
--   create_channel(p_name, p_description, p_filters, p_search_term, p_order_by)   Channel
--   update_channel(p_channel_id, p_name, p_description, p_filters, p_search_term, p_order_by)   Channel (full replace)
--   delete_channel(p_channel_id)                                      {"id"}
--   add_channel_member(p_channel_id, p_email)                         Channel
--   remove_channel_member(p_channel_id, p_user_id)                    Channel, or {"id", "left": true} when I left
--   set_channel_published(p_channel_id, p_published)                  Channel
--   get_channel_starred(p_channel_id, p_filter, p_language, p_search_term, p_limit)   {"snippets", "total"}
--   mark_channel_seen(p_channel_id)                                   {"previous_seen_at", "last_seen_at"}
--   set_channel_digest(p_channel_id, p_frequency, p_weekday, p_content)   {"frequency","weekday","content","last_sent_at"}
--
-- get_channel_starred calls get_snippets (unchanged) with the channel's filters plus starredBy by_me+by_others,
-- page 0 of 100, 'latest', no count, then keeps the snippets starred by the owner or a member. Limit: only the
-- 100 most recent matching snippets that anyone starred are considered (see the function).
--
-- Needs nothing beyond main (get_snippets of 20261109120100, filter_options_cache.source_type of
-- 20261211150100 for the sourceTypes fallback in channel_rpc_filter, read on call). Apply in one transaction.
-- Rollback (drops every channel; no other object depends on these):
--   DROP FUNCTION public.list_channels(), public.get_channel(uuid),
--     public.create_channel(text, text, jsonb, text, text), public.update_channel(uuid, text, text, jsonb, text, text),
--     public.delete_channel(uuid), public.add_channel_member(uuid, text), public.remove_channel_member(uuid, uuid),
--     public.set_channel_published(uuid, boolean), public.get_channel_starred(uuid, jsonb, text, text, integer),
--     public.mark_channel_seen(uuid), public.set_channel_digest(uuid, text, integer, text),
--     public.channel_json(uuid, uuid), public.channel_summary_json(uuid, uuid), public.channel_person_json(uuid),
--     public.channel_rpc_filter(jsonb), public.check_channel_fields(text, text, text, text),
--     public.clean_channel_filters(jsonb), public.channel_role(uuid, uuid), public.require_channel_creator(),
--     public.require_channels_access(), public.can_use_channels(uuid);
--   DROP TABLE public.channel_digest_settings, public.channel_visits, public.channel_members, public.channels;

SET lock_timeout = '3s';

-- ---------------------------------------------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------------------------------------------

CREATE TABLE public.channels (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 80),
    description text NOT NULL DEFAULT '' CHECK (char_length(description) <= 500),
    owner uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    -- only languages, states, sources, sourceTypes, labels, politicalSpectrum (clean_channel_filters)
    filters jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(filters) = 'object'),
    search_term text NOT NULL DEFAULT '' CHECK (char_length(search_term) <= 200),
    order_by text NOT NULL DEFAULT 'latest' CHECK (order_by IN ('latest', 'activities', 'upvotes', 'comments')),
    published_at timestamptz,           -- NULL = not published
    published_by uuid REFERENCES auth.users(id) ON DELETE SET NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_channels_owner ON public.channels (owner);
CREATE INDEX idx_channels_published ON public.channels (published_at) WHERE published_at IS NOT NULL;

CREATE TABLE public.channel_members (   -- invited people; the owner is NOT a row here
    channel_id uuid NOT NULL REFERENCES public.channels(id) ON DELETE CASCADE,
    "user" uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    added_by uuid REFERENCES auth.users(id) ON DELETE SET NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, "user")
);
CREATE INDEX idx_channel_members_user ON public.channel_members ("user");

CREATE TABLE public.channel_visits (    -- "new since last visit"; also covers viewers of published channels
    channel_id uuid NOT NULL REFERENCES public.channels(id) ON DELETE CASCADE,
    "user" uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, "user")
);

CREATE TABLE public.channel_digest_settings (   -- one row per person per channel; nothing sends in v1
    channel_id uuid NOT NULL REFERENCES public.channels(id) ON DELETE CASCADE,
    "user" uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    frequency text NOT NULL DEFAULT 'off' CHECK (frequency IN ('off', 'daily', 'weekly')),
    weekday smallint NOT NULL DEFAULT 1 CHECK (weekday BETWEEN 0 AND 6),   -- 0 = Sunday; used when weekly
    content text NOT NULL DEFAULT 'starred_and_new' CHECK (content IN ('starred', 'starred_and_new')),
    last_sent_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, "user")
);

-- No policies on purpose: the browser never reads these tables; the SECURITY DEFINER RPCs check access.
ALTER TABLE public.channels ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.channel_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.channel_visits ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.channel_digest_settings ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.channels FROM anon, authenticated;
REVOKE ALL ON TABLE public.channel_members FROM anon, authenticated;
REVOKE ALL ON TABLE public.channel_visits FROM anon, authenticated;
REVOKE ALL ON TABLE public.channel_digest_settings FROM anon, authenticated;
GRANT ALL ON TABLE public.channels TO service_role;
GRANT ALL ON TABLE public.channel_members TO service_role;
GRANT ALL ON TABLE public.channel_visits TO service_role;
GRANT ALL ON TABLE public.channel_digest_settings TO service_role;

-- ---------------------------------------------------------------------------------------------------------------
-- Internal helpers (not callable by anon or authenticated; the RPCs run them as the function owner)
-- ---------------------------------------------------------------------------------------------------------------

-- THE channels gate. v1: admins only. To open channels to every logged-in user, make this return true.
CREATE OR REPLACE FUNCTION public.can_use_channels(p_user uuid)
 RETURNS boolean
 LANGUAGE sql
 STABLE
 SET search_path = public, extensions, pg_temp
AS $function$
    SELECT p_user IS NOT NULL AND EXISTS (
        SELECT 1
        FROM user_roles ur
        JOIN roles r ON r.id = ur.role
        WHERE ur."user" = p_user AND r.name = 'admin'
    );
$function$;

CREATE OR REPLACE FUNCTION public.require_channels_access()
 RETURNS uuid
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid := auth.uid();
BEGIN
    IF current_user_id IS NULL THEN
        RAISE EXCEPTION 'Only logged-in users can call this function';
    END IF;
    IF NOT public.can_use_channels(current_user_id) THEN
        RAISE EXCEPTION 'Only admin users can use channels';
    END IF;
    RETURN current_user_id;
END;
$function$;

-- Who may create and publish. v1: everyone who may use channels (admins). Later: admins or an 'editor' role.
CREATE OR REPLACE FUNCTION public.require_channel_creator()
 RETURNS uuid
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
BEGIN
    RETURN public.require_channels_access();
END;
$function$;

-- 'owner' | 'member' | 'published' | NULL. NULL also when the channel does not exist.
CREATE OR REPLACE FUNCTION public.channel_role(p_channel_id uuid, p_user uuid)
 RETURNS text
 LANGUAGE sql
 STABLE
 SET search_path = public, extensions, pg_temp
AS $function$
    SELECT CASE
        WHEN c.owner = p_user THEN 'owner'
        WHEN EXISTS (SELECT 1 FROM channel_members m WHERE m.channel_id = c.id AND m."user" = p_user) THEN 'member'
        WHEN c.published_at IS NOT NULL THEN 'published'
    END
    FROM channels c
    WHERE c.id = p_channel_id;
$function$;

-- Keeps only languages, states, sources, sourceTypes, labels, politicalSpectrum. Drops every other key (the
-- viewer-relative starredBy / labeledBy / upvotedBy, timespan, focusedTopic...), empty arrays and nulls; dedupes
-- arrays. Raises 'Invalid channel filters' (with a DETAIL) for a non-object, a non-array, a non-string or empty
-- item, more than 200 items, a label that is not the id of an existing label, or an unknown politicalSpectrum.
CREATE OR REPLACE FUNCTION public.clean_channel_filters(p_filters jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    v_key text;
    v_value jsonb;
    v_result jsonb := '{}'::jsonb;
BEGIN
    IF p_filters IS NULL OR jsonb_typeof(p_filters) = 'null' THEN
        RETURN v_result;
    END IF;
    IF jsonb_typeof(p_filters) <> 'object' THEN
        RAISE EXCEPTION 'Invalid channel filters' USING DETAIL = 'filters must be a JSON object';
    END IF;

    FOR v_key, v_value IN SELECT key, value FROM jsonb_each(p_filters) LOOP
        IF v_key = 'politicalSpectrum' THEN
            IF jsonb_typeof(v_value) = 'null' OR v_value = '""'::jsonb THEN
                CONTINUE;
            END IF;
            IF jsonb_typeof(v_value) <> 'string'
               OR (v_value #>> '{}') NOT IN ('left', 'center-left', 'center', 'center-right', 'right') THEN
                RAISE EXCEPTION 'Invalid channel filters' USING DETAIL = 'politicalSpectrum is not one of the five values';
            END IF;
            v_result := v_result || jsonb_build_object(v_key, v_value);
        ELSIF v_key IN ('languages', 'states', 'sources', 'sourceTypes', 'labels') THEN
            IF jsonb_typeof(v_value) = 'null' THEN
                CONTINUE;
            END IF;
            IF jsonb_typeof(v_value) <> 'array' THEN
                RAISE EXCEPTION 'Invalid channel filters' USING DETAIL = v_key || ' must be an array';
            END IF;
            IF jsonb_array_length(v_value) = 0 THEN
                CONTINUE;
            END IF;
            IF jsonb_array_length(v_value) > 200 THEN
                RAISE EXCEPTION 'Invalid channel filters' USING DETAIL = v_key || ' has more than 200 items';
            END IF;
            IF EXISTS (
                SELECT 1 FROM jsonb_array_elements(v_value) e
                WHERE jsonb_typeof(e) <> 'string' OR btrim(e #>> '{}') = ''
            ) THEN
                RAISE EXCEPTION 'Invalid channel filters' USING DETAIL = v_key || ' must hold non-empty strings';
            END IF;
            -- CASE, not OR: the uuid cast must only run on text that looks like a uuid
            IF v_key = 'labels' AND EXISTS (
                SELECT 1 FROM jsonb_array_elements_text(v_value) t(id)
                WHERE CASE
                    WHEN t.id ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                        THEN NOT EXISTS (SELECT 1 FROM labels l WHERE l.id = t.id::uuid)
                    ELSE true
                END
            ) THEN
                RAISE EXCEPTION 'Invalid channel filters' USING DETAIL = 'labels must be ids of existing labels';
            END IF;
            v_result := v_result || jsonb_build_object(v_key, (
                SELECT jsonb_agg(d.item ORDER BY d.pos)
                FROM (
                    SELECT DISTINCT ON (x.item) x.item, x.pos
                    FROM jsonb_array_elements_text(v_value) WITH ORDINALITY AS x(item, pos)
                    ORDER BY x.item, x.pos
                ) d
            ));
        END IF;
    END LOOP;

    RETURN v_result;
END;
$function$;

-- Name, description, search term and order checks shared by create_channel and update_channel.
CREATE OR REPLACE FUNCTION public.check_channel_fields(p_name text, p_description text, p_search_term text, p_order_by text)
 RETURNS void
 LANGUAGE plpgsql
 IMMUTABLE
 SET search_path = public, extensions, pg_temp
AS $function$
BEGIN
    IF char_length(btrim(coalesce(p_name, ''))) NOT BETWEEN 1 AND 80 THEN
        RAISE EXCEPTION 'A channel name must be 1 to 80 characters';
    END IF;
    IF char_length(btrim(coalesce(p_description, ''))) > 500 THEN
        RAISE EXCEPTION 'A channel description must be at most 500 characters';
    END IF;
    IF char_length(btrim(coalesce(p_search_term, ''))) > 200 THEN
        RAISE EXCEPTION 'A channel search term must be at most 200 characters';
    END IF;
    IF coalesce(p_order_by, 'latest') NOT IN ('latest', 'activities', 'upvotes', 'comments') THEN
        RAISE EXCEPTION 'Invalid channel order';
    END IF;
END;
$function$;

-- Saved filters -> the p_filter get_snippets reads. Mirrors the frontend's resolveSourceCodes
-- (verdad-frontend src/utils/sourceFilter.ts) on filter_options_cache: no sourceTypes -> unchanged; types whose
-- sources include some saved sources -> those; otherwise every code of the types; no code at all -> '__none__'.
-- Only used when get_channel_starred is called without p_filter (and later by a digest sender).
CREATE OR REPLACE FUNCTION public.channel_rpc_filter(p_filters jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    v_filters jsonb := coalesce(p_filters, '{}'::jsonb) - 'sourceTypes';
    v_types text[];
    v_codes text[];
    v_picked text[];
BEGIN
    IF jsonb_typeof(p_filters -> 'sourceTypes') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_filters -> 'sourceTypes') = 0 THEN
        RETURN v_filters;
    END IF;
    v_types := ARRAY(SELECT jsonb_array_elements_text(p_filters -> 'sourceTypes'));
    v_codes := ARRAY(
        SELECT DISTINCT foc.value FROM filter_options_cache foc
        WHERE foc.option_type = 'sources' AND coalesce(foc.source_type, 'radio') = ANY(v_types)
    );
    IF cardinality(v_codes) = 0 THEN
        RETURN v_filters || '{"sources": ["__none__"]}'::jsonb;
    END IF;
    IF jsonb_typeof(p_filters -> 'sources') = 'array' THEN
        v_picked := ARRAY(
            SELECT DISTINCT s FROM jsonb_array_elements_text(p_filters -> 'sources') s WHERE s = ANY(v_codes)
        );
    END IF;
    RETURN v_filters || jsonb_build_object(
        'sources', to_jsonb(CASE WHEN cardinality(v_picked) > 0 THEN v_picked ELSE v_codes END)
    );
END;
$function$;

-- {id, email, name, avatar_url}; name as get_users gives it (raw_user_meta_data->>'name'), falling back to the email.
CREATE OR REPLACE FUNCTION public.channel_person_json(p_user uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE
 SET search_path = public, extensions, pg_temp
AS $function$
    SELECT jsonb_build_object(
        'id', u.id,
        'email', u.email,
        'name', coalesce(nullif(btrim(u.raw_user_meta_data ->> 'name'), ''), u.email),
        'avatar_url', nullif(u.raw_user_meta_data ->> 'avatar_url', '')
    )
    FROM auth.users u
    WHERE u.id = p_user;
$function$;

-- ChannelSummary as p_user sees it (my_role, last_seen_at are p_user's).
CREATE OR REPLACE FUNCTION public.channel_summary_json(p_channel_id uuid, p_user uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE
 SET search_path = public, extensions, pg_temp
AS $function$
    SELECT jsonb_build_object(
        'id', c.id,
        'name', c.name,
        'description', c.description,
        'filters', c.filters,
        'search_term', c.search_term,
        'order_by', c.order_by,
        'owner_id', c.owner,
        'my_role', public.channel_role(c.id, p_user),
        'is_published', c.published_at IS NOT NULL,
        'published_at', c.published_at,
        'member_count', (SELECT count(*) FROM channel_members m WHERE m.channel_id = c.id),
        'last_seen_at', (SELECT v.last_seen_at FROM channel_visits v WHERE v.channel_id = c.id AND v."user" = p_user),
        'created_at', c.created_at,
        'updated_at', c.updated_at
    )
    FROM channels c
    WHERE c.id = p_channel_id;
$function$;

-- Channel = ChannelSummary + owner, members (only for the owner and members), label_names, missing_label_count, digest.
CREATE OR REPLACE FUNCTION public.channel_json(p_channel_id uuid, p_user uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE
 SET search_path = public, extensions, pg_temp
AS $function$
    SELECT public.channel_summary_json(c.id, p_user) || jsonb_build_object(
        'owner', public.channel_person_json(c.owner),
        'members', CASE WHEN public.channel_role(c.id, p_user) IN ('owner', 'member') THEN coalesce((
            SELECT jsonb_agg(
                public.channel_person_json(m."user") || jsonb_build_object(
                    'added_at', m.created_at,
                    'can_open', public.can_use_channels(m."user")
                ) ORDER BY m.created_at, m."user"
            )
            FROM channel_members m
            WHERE m.channel_id = c.id
        ), '[]'::jsonb) ELSE '[]'::jsonb END,
        'label_names', coalesce((
            SELECT jsonb_agg(jsonb_build_object('id', l.id, 'text', l.text, 'text_spanish', l.text_spanish) ORDER BY l.text)
            FROM labels l
            WHERE l.id::text IN (SELECT jsonb_array_elements_text(coalesce(c.filters -> 'labels', '[]'::jsonb)))
        ), '[]'::jsonb),
        'missing_label_count', (
            SELECT count(*)
            FROM jsonb_array_elements_text(coalesce(c.filters -> 'labels', '[]'::jsonb)) t(id)
            WHERE NOT EXISTS (SELECT 1 FROM labels l WHERE l.id::text = t.id)
        ),
        'digest', coalesce((
            SELECT jsonb_build_object('frequency', d.frequency, 'weekday', d.weekday, 'content', d.content,
                                      'last_sent_at', d.last_sent_at)
            FROM channel_digest_settings d
            WHERE d.channel_id = c.id AND d."user" = p_user
        ), jsonb_build_object('frequency', 'off', 'weekday', 1, 'content', 'starred_and_new', 'last_sent_at', NULL))
    )
    FROM channels c
    WHERE c.id = p_channel_id;
$function$;

-- ---------------------------------------------------------------------------------------------------------------
-- RPCs
-- ---------------------------------------------------------------------------------------------------------------

-- Every channel where my role is not NULL (owner, member, or published), newest updated_at first.
CREATE OR REPLACE FUNCTION public.list_channels()
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    result jsonb;
BEGIN
    current_user_id := require_channels_access();

    SELECT coalesce(jsonb_agg(public.channel_summary_json(c.id, current_user_id) ORDER BY c.updated_at DESC, c.id), '[]'::jsonb)
    INTO result
    FROM channels c
    WHERE c.owner = current_user_id
       OR c.published_at IS NOT NULL
       OR EXISTS (SELECT 1 FROM channel_members m WHERE m.channel_id = c.id AND m."user" = current_user_id);

    RETURN result;
END;
$function$;

CREATE OR REPLACE FUNCTION public.get_channel(p_channel_id uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
BEGIN
    current_user_id := require_channels_access();
    IF public.channel_role(p_channel_id, current_user_id) IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    RETURN public.channel_json(p_channel_id, current_user_id);
END;
$function$;

CREATE OR REPLACE FUNCTION public.create_channel(
    p_name text,
    p_description text,
    p_filters jsonb,
    p_search_term text DEFAULT '',
    p_order_by text DEFAULT 'latest'
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_filters jsonb;
    v_id uuid;
BEGIN
    current_user_id := require_channel_creator();
    PERFORM public.check_channel_fields(p_name, p_description, p_search_term, p_order_by);
    v_filters := public.clean_channel_filters(p_filters);

    -- serialize one owner's creates so two tabs cannot both pass the limit
    PERFORM pg_advisory_xact_lock(hashtextextended('channels:' || current_user_id::text, 0));
    IF (SELECT count(*) FROM channels WHERE owner = current_user_id) >= 50 THEN
        RAISE EXCEPTION 'You have reached the limit of 50 channels';
    END IF;

    INSERT INTO channels (name, description, owner, filters, search_term, order_by)
    VALUES (btrim(p_name), btrim(coalesce(p_description, '')), current_user_id, v_filters,
            btrim(coalesce(p_search_term, '')), coalesce(p_order_by, 'latest'))
    RETURNING id INTO v_id;

    RETURN public.channel_json(v_id, current_user_id);
END;
$function$;

-- Full replace: the client sends every field.
CREATE OR REPLACE FUNCTION public.update_channel(
    p_channel_id uuid,
    p_name text,
    p_description text,
    p_filters jsonb,
    p_search_term text,
    p_order_by text
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_role text;
    v_filters jsonb;
BEGIN
    current_user_id := require_channels_access();
    v_role := public.channel_role(p_channel_id, current_user_id);
    IF v_role IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    IF v_role <> 'owner' THEN
        RAISE EXCEPTION 'Only the channel owner can do this';
    END IF;
    PERFORM public.check_channel_fields(p_name, p_description, p_search_term, p_order_by);
    v_filters := public.clean_channel_filters(p_filters);

    UPDATE channels
    SET name = btrim(p_name),
        description = btrim(coalesce(p_description, '')),
        filters = v_filters,
        search_term = btrim(coalesce(p_search_term, '')),
        order_by = coalesce(p_order_by, 'latest'),
        updated_at = now()
    WHERE id = p_channel_id;

    RETURN public.channel_json(p_channel_id, current_user_id);
END;
$function$;

CREATE OR REPLACE FUNCTION public.delete_channel(p_channel_id uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_role text;
BEGIN
    current_user_id := require_channels_access();
    v_role := public.channel_role(p_channel_id, current_user_id);
    IF v_role IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    IF v_role <> 'owner' THEN
        RAISE EXCEPTION 'Only the channel owner can do this';
    END IF;

    -- members, visits and digest settings go with it (ON DELETE CASCADE)
    DELETE FROM channels WHERE id = p_channel_id;
    RETURN jsonb_build_object('id', p_channel_id);
END;
$function$;

-- Share with an existing account, found by email (case and surrounding spaces ignored).
CREATE OR REPLACE FUNCTION public.add_channel_member(p_channel_id uuid, p_email text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_role text;
    v_member uuid;
BEGIN
    current_user_id := require_channels_access();
    v_role := public.channel_role(p_channel_id, current_user_id);
    IF v_role IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    IF v_role <> 'owner' THEN
        RAISE EXCEPTION 'Only the channel owner can do this';
    END IF;

    SELECT u.id INTO v_member
    FROM auth.users u
    WHERE lower(u.email) = lower(btrim(coalesce(p_email, '')))
    ORDER BY u.created_at
    LIMIT 1;
    IF v_member IS NULL THEN
        RAISE EXCEPTION 'No VERDAD account uses that email';
    END IF;
    IF v_member = current_user_id THEN
        RAISE EXCEPTION 'You already own this channel';
    END IF;
    IF EXISTS (SELECT 1 FROM channel_members WHERE channel_id = p_channel_id AND "user" = v_member) THEN
        RAISE EXCEPTION 'That person is already in this channel';
    END IF;
    IF (SELECT count(*) FROM channel_members WHERE channel_id = p_channel_id) >= 50 THEN
        RAISE EXCEPTION 'This channel has reached the limit of 50 members';
    END IF;

    INSERT INTO channel_members (channel_id, "user", added_by) VALUES (p_channel_id, v_member, current_user_id);
    RETURN public.channel_json(p_channel_id, current_user_id);
END;
$function$;

-- The owner removes anyone; a member removes only themself ("leave"). Removing someone also drops their digest
-- setting for the channel, so a later sender cannot mail them a channel they left.
CREATE OR REPLACE FUNCTION public.remove_channel_member(p_channel_id uuid, p_user_id uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_role text;
BEGIN
    current_user_id := require_channels_access();
    v_role := public.channel_role(p_channel_id, current_user_id);
    IF v_role IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    IF v_role <> 'owner' AND p_user_id IS DISTINCT FROM current_user_id THEN
        RAISE EXCEPTION 'Only the channel owner can do this';
    END IF;

    DELETE FROM channel_members WHERE channel_id = p_channel_id AND "user" = p_user_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'That person is not in this channel';
    END IF;
    DELETE FROM channel_digest_settings WHERE channel_id = p_channel_id AND "user" = p_user_id;

    IF v_role <> 'owner' THEN
        RETURN jsonb_build_object('id', p_channel_id, 'left', true);
    END IF;
    RETURN public.channel_json(p_channel_id, current_user_id);
END;
$function$;

-- Publish: owner (and require_channel_creator). Unpublish: owner, or any admin (moderation). Same value as now:
-- changes nothing. An admin who unpublishes a channel they neither own nor belong to gets my_role null back.
CREATE OR REPLACE FUNCTION public.set_channel_published(p_channel_id uuid, p_published boolean)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_role text;
    v_is_published boolean;
BEGIN
    current_user_id := require_channels_access();
    v_role := public.channel_role(p_channel_id, current_user_id);
    IF v_role IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    IF p_published IS NULL THEN
        RAISE EXCEPTION 'p_published is required';
    END IF;

    SELECT published_at IS NOT NULL INTO v_is_published FROM channels WHERE id = p_channel_id;
    IF v_is_published = p_published THEN
        RETURN public.channel_json(p_channel_id, current_user_id);
    END IF;

    IF p_published THEN
        PERFORM require_channel_creator();
        IF v_role <> 'owner' THEN
            RAISE EXCEPTION 'Only the channel owner can do this';
        END IF;
        UPDATE channels SET published_at = now(), published_by = current_user_id WHERE id = p_channel_id;
    ELSE
        IF v_role <> 'owner' AND NOT coalesce('admin' = ANY(get_roles()), false) THEN
            RAISE EXCEPTION 'Only the channel owner can do this';
        END IF;
        UPDATE channels SET published_at = NULL, published_by = NULL WHERE id = p_channel_id;
    END IF;

    RETURN public.channel_json(p_channel_id, current_user_id);
END;
$function$;

-- The starred section: snippets that match the channel and are starred by its owner or a member.
-- p_filter is the same resolved filter the client sends get_snippets for the feed (sourceTypes already turned into
-- source codes). Only languages, states, sources, labels and politicalSpectrum are kept; starredBy is set here.
-- With p_filter NULL the saved filters (sourceTypes resolved by channel_rpc_filter) and the saved search term are
-- used instead. auth.uid() is still the caller inside get_snippets, so hidden snippets, starred_by_user and like
-- status are the viewer's.
-- Limit: get_snippets returns the 100 most recent matching snippets starred by anyone; member stars on older ones
-- are not seen. total counts within those 100. Cost: one get_snippets page without the count.
CREATE OR REPLACE FUNCTION public.get_channel_starred(
    p_channel_id uuid,
    p_filter jsonb,
    p_language text DEFAULT 'english',
    p_search_term text DEFAULT '',
    p_limit integer DEFAULT 12
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_channel channels;
    v_filter jsonb;
    v_search_term text;
    v_limit integer := least(greatest(coalesce(p_limit, 12), 1), 100);
    v_people uuid[];
    v_snippets jsonb;
    v_result jsonb;
BEGIN
    current_user_id := require_channels_access();
    IF public.channel_role(p_channel_id, current_user_id) IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    IF p_filter IS NOT NULL AND jsonb_typeof(p_filter) NOT IN ('object', 'null') THEN
        RAISE EXCEPTION 'Invalid channel filters' USING DETAIL = 'p_filter must be a JSON object';
    END IF;

    SELECT * INTO v_channel FROM channels WHERE id = p_channel_id;

    IF p_filter IS NULL OR jsonb_typeof(p_filter) = 'null' THEN
        v_filter := public.channel_rpc_filter(v_channel.filters);
        v_search_term := v_channel.search_term;
    ELSE
        v_filter := p_filter;
        v_search_term := coalesce(p_search_term, '');
    END IF;
    v_filter := coalesce((
        SELECT jsonb_object_agg(f.key, f.value)
        FROM jsonb_each(v_filter) f
        WHERE f.key IN ('languages', 'states', 'sources', 'labels', 'politicalSpectrum')
    ), '{}'::jsonb) || '{"starredBy": ["by_me", "by_others"]}'::jsonb;

    v_people := ARRAY(
        SELECT v_channel.owner
        UNION
        SELECT m."user" FROM channel_members m WHERE m.channel_id = p_channel_id
    );

    v_snippets := public.get_snippets(
        coalesce(p_language, 'english'), v_filter, 0, 100, 'latest', v_search_term, false
    ) -> 'snippets';

    WITH starred AS (
        SELECT e.snippet, st.starred_by, st.last_starred_at
        FROM jsonb_array_elements(coalesce(v_snippets, '[]'::jsonb)) AS e(snippet)
        CROSS JOIN LATERAL (
            SELECT array_agg(DISTINCT uss."user") AS starred_by, max(uss.created_at) AS last_starred_at
            FROM user_star_snippets uss
            WHERE uss.snippet = (e.snippet ->> 'id')::uuid
              AND uss."user" = ANY(v_people)
        ) st
        WHERE st.last_starred_at IS NOT NULL
    )
    SELECT jsonb_build_object(
        'snippets', coalesce((
            SELECT jsonb_agg(
                k.snippet || jsonb_build_object('starred_by', to_jsonb(k.starred_by), 'last_starred_at', k.last_starred_at)
                ORDER BY k.last_starred_at DESC, k.snippet ->> 'id'
            )
            FROM (
                SELECT * FROM starred ORDER BY last_starred_at DESC, snippet ->> 'id' LIMIT v_limit
            ) k
        ), '[]'::jsonb),
        'total', (SELECT count(*) FROM starred)
    )
    INTO v_result;

    RETURN v_result;
END;
$function$;

-- Upsert my visit; returns the value before the update (null on a first visit).
CREATE OR REPLACE FUNCTION public.mark_channel_seen(p_channel_id uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_previous timestamptz;
    v_now timestamptz;
BEGIN
    current_user_id := require_channels_access();
    IF public.channel_role(p_channel_id, current_user_id) IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;

    SELECT last_seen_at INTO v_previous
    FROM channel_visits
    WHERE channel_id = p_channel_id AND "user" = current_user_id;

    INSERT INTO channel_visits (channel_id, "user", last_seen_at)
    VALUES (p_channel_id, current_user_id, now())
    ON CONFLICT (channel_id, "user") DO UPDATE SET last_seen_at = EXCLUDED.last_seen_at
    RETURNING last_seen_at INTO v_now;

    RETURN jsonb_build_object('previous_seen_at', v_previous, 'last_seen_at', v_now);
END;
$function$;

-- My own digest setting for one channel (upsert). Nothing is sent in v1.
CREATE OR REPLACE FUNCTION public.set_channel_digest(
    p_channel_id uuid,
    p_frequency text,
    p_weekday integer DEFAULT 1,
    p_content text DEFAULT 'starred_and_new'
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path = public, extensions, pg_temp
AS $function$
DECLARE
    current_user_id uuid;
    v_row channel_digest_settings;
BEGIN
    current_user_id := require_channels_access();
    IF public.channel_role(p_channel_id, current_user_id) IS NULL THEN
        RAISE EXCEPTION 'Channel not found';
    END IF;
    IF p_frequency IS NULL OR p_frequency NOT IN ('off', 'daily', 'weekly') THEN
        RAISE EXCEPTION 'Invalid digest frequency';
    END IF;
    IF coalesce(p_weekday, 1) NOT BETWEEN 0 AND 6 THEN
        RAISE EXCEPTION 'Invalid digest weekday';
    END IF;
    IF coalesce(p_content, 'starred_and_new') NOT IN ('starred', 'starred_and_new') THEN
        RAISE EXCEPTION 'Invalid digest content';
    END IF;

    INSERT INTO channel_digest_settings (channel_id, "user", frequency, weekday, content, updated_at)
    VALUES (p_channel_id, current_user_id, p_frequency, coalesce(p_weekday, 1), coalesce(p_content, 'starred_and_new'), now())
    ON CONFLICT (channel_id, "user") DO UPDATE
    SET frequency = EXCLUDED.frequency, weekday = EXCLUDED.weekday, content = EXCLUDED.content, updated_at = now()
    RETURNING * INTO v_row;

    RETURN jsonb_build_object('frequency', v_row.frequency, 'weekday', v_row.weekday, 'content', v_row.content,
                              'last_sent_at', v_row.last_sent_at);
END;
$function$;

-- ---------------------------------------------------------------------------------------------------------------
-- Grants. Supabase's default privileges give anon and authenticated EXECUTE on new functions; take them back.
-- ---------------------------------------------------------------------------------------------------------------

REVOKE EXECUTE ON FUNCTION public.can_use_channels(uuid) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.require_channels_access() FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.require_channel_creator() FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.channel_role(uuid, uuid) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.clean_channel_filters(jsonb) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.check_channel_fields(text, text, text, text) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.channel_rpc_filter(jsonb) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.channel_person_json(uuid) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.channel_summary_json(uuid, uuid) FROM public, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.channel_json(uuid, uuid) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.can_use_channels(uuid) TO service_role;
GRANT EXECUTE ON FUNCTION public.channel_role(uuid, uuid) TO service_role;
GRANT EXECUTE ON FUNCTION public.clean_channel_filters(jsonb) TO service_role;
GRANT EXECUTE ON FUNCTION public.channel_rpc_filter(jsonb) TO service_role;
GRANT EXECUTE ON FUNCTION public.channel_json(uuid, uuid) TO service_role;

REVOKE EXECUTE ON FUNCTION public.list_channels() FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.get_channel(uuid) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.create_channel(text, text, jsonb, text, text) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.update_channel(uuid, text, text, jsonb, text, text) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.delete_channel(uuid) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.add_channel_member(uuid, text) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.remove_channel_member(uuid, uuid) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.set_channel_published(uuid, boolean) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.get_channel_starred(uuid, jsonb, text, text, integer) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.mark_channel_seen(uuid) FROM public, anon;
REVOKE EXECUTE ON FUNCTION public.set_channel_digest(uuid, text, integer, text) FROM public, anon;
GRANT EXECUTE ON FUNCTION public.list_channels() TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.get_channel(uuid) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.create_channel(text, text, jsonb, text, text) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.update_channel(uuid, text, text, jsonb, text, text) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.delete_channel(uuid) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.add_channel_member(uuid, text) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.remove_channel_member(uuid, uuid) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.set_channel_published(uuid, boolean) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.get_channel_starred(uuid, jsonb, text, text, integer) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mark_channel_seen(uuid) TO authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.set_channel_digest(uuid, text, integer, text) TO authenticated, service_role;

NOTIFY pgrst, 'reload schema';
