-- VER-528: fields that fit radio, YouTube and podcast sources alike. Additive: external_id, enabled and the
-- audio_files label columns (radio_station_code / radio_station_name) are unchanged, so get_snippets, the Source
-- filter, the recorders and the Stage 1/3 prompts behave exactly as before.
--
--   code           short, stable, unique; used internally and in links. Radio: call sign (+ "-HD2" for an HD
--                  subchannel), else the old external_id ("ARAB"). YouTube/podcast: display name in capitals,
--                  letters and digits only, 18 characters at most ("VOZMEDIA"), the same value the feed
--                  downloader writes to audio_files.radio_station_code.
--   call_sign, hd_subchannel, frequency, band   radio only, parsed from "KABA - 90.3 FM" / "WRUM HD2 - 97.1 FM"
--   platform_id    the platform's own id: stream URL (radio), channel id (YouTube), feed URL (podcast)
--   homepage_url, languages, market
--   status         candidate | probation | active | paused | retired; kept in step with enabled by a trigger,
--                  so code that reads enabled (poller, downloader, recorders) needs no change
--   status_reason, added_by, added_reason
--
-- Apply in one transaction. sources has ~65 rows, so the backfill is instant.
-- Rollback: DROP TRIGGER sources_sync_status_enabled, DROP FUNCTION sources_sync_status_enabled() and
-- default_source_code(text, text, text), then DROP the added columns.

SET lock_timeout = '3s';

ALTER TABLE public.sources
    ADD COLUMN IF NOT EXISTS code text,
    ADD COLUMN IF NOT EXISTS call_sign text,
    ADD COLUMN IF NOT EXISTS hd_subchannel text,
    ADD COLUMN IF NOT EXISTS frequency numeric(6, 1),
    ADD COLUMN IF NOT EXISTS band text CHECK (band IN ('AM', 'FM')),
    ADD COLUMN IF NOT EXISTS platform_id text,
    ADD COLUMN IF NOT EXISTS homepage_url text,
    ADD COLUMN IF NOT EXISTS languages text[],
    ADD COLUMN IF NOT EXISTS market text,
    ADD COLUMN IF NOT EXISTS status text
        CHECK (status IN ('candidate', 'probation', 'active', 'paused', 'retired')),
    ADD COLUMN IF NOT EXISTS status_reason text,
    ADD COLUMN IF NOT EXISTS added_by text,
    ADD COLUMN IF NOT EXISTS added_reason text;

COMMENT ON COLUMN public.sources.code IS
    'Short, stable, unique code (VER-528): radio call sign, else capitals of the display name.';
COMMENT ON COLUMN public.sources.status IS
    'candidate | probation | active | paused | retired. enabled = status in (probation, active), kept by trigger.';
COMMENT ON COLUMN public.sources.languages IS 'ISO 639-1 codes, e.g. {es} or {ar,en}.';

-- Same rule as processing_pipeline.feed_downloader.tasks.source_code and src/scripts/backfill_sources.py
CREATE OR REPLACE FUNCTION public.default_source_code(p_type text, p_external_id text, p_display_name text)
 RETURNS text
 LANGUAGE sql
 IMMUTABLE
 SET search_path = ''
AS $function$
    SELECT CASE
        WHEN p_type = 'radio' THEN
            COALESCE(
                (SELECT m[1] || COALESCE('-' || m[2], '')
                 FROM regexp_match(p_external_id, '^([A-Z0-9]+)(?: (HD[0-9]))? - [0-9]+(?:\.[0-9]+)? (?:AM|FM)$') m),
                p_external_id
            )
        ELSE
            COALESCE(
                NULLIF(left(regexp_replace(upper(p_display_name), '[^A-Z0-9]', '', 'g'), 18), ''),
                left(p_external_id, 18)
            )
    END;
$function$;

-- Radio fields from the old external_id
UPDATE public.sources s
SET call_sign = m[1], hd_subchannel = m[2], frequency = m[3]::numeric, band = m[4]
FROM (
    SELECT id, regexp_match(external_id, '^([A-Z0-9]+)(?: (HD[0-9]))? - ([0-9]+(?:\.[0-9]+)?) (AM|FM)$') AS m
    FROM public.sources
    WHERE type = 'radio'
) parsed
WHERE s.id = parsed.id AND parsed.m IS NOT NULL AND s.call_sign IS NULL;

UPDATE public.sources
SET code = public.default_source_code(type, external_id, display_name)
WHERE code IS NULL;

-- A collision (two sources mapping to one code) keeps its full external_id instead, so the unique index holds
UPDATE public.sources s
SET code = s.external_id
WHERE s.code IN (SELECT code FROM public.sources GROUP BY code HAVING count(*) > 1);

UPDATE public.sources
SET platform_id = CASE WHEN type = 'radio' THEN stream_url ELSE external_id END
WHERE platform_id IS NULL;

UPDATE public.sources
SET status = CASE WHEN enabled THEN 'active' ELSE 'paused' END
WHERE status IS NULL;

ALTER TABLE public.sources ALTER COLUMN code SET NOT NULL;
ALTER TABLE public.sources ALTER COLUMN status SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS sources_code_key ON public.sources (code);

-- status and enabled stay in step. A write to status wins; a write to enabled alone maps to active or paused
-- (probation stays probation while enabled, candidate/retired stay as they are while disabled). A new row
-- without a code gets default_source_code.
CREATE OR REPLACE FUNCTION public.sources_sync_status_enabled()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path = ''
AS $function$
BEGIN
    IF NEW.code IS NULL THEN
        NEW.code := public.default_source_code(NEW.type, NEW.external_id, NEW.display_name);
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF NEW.status IS NULL THEN
            NEW.status := CASE WHEN NEW.enabled THEN 'active' ELSE 'paused' END;
        ELSE
            NEW.enabled := NEW.status IN ('probation', 'active');
        END IF;
    ELSIF NEW.status IS DISTINCT FROM OLD.status THEN
        NEW.enabled := NEW.status IN ('probation', 'active');
    ELSIF NEW.enabled IS DISTINCT FROM OLD.enabled THEN
        IF NEW.enabled AND NEW.status NOT IN ('probation', 'active') THEN
            NEW.status := 'active';
        ELSIF NOT NEW.enabled AND NEW.status IN ('probation', 'active') THEN
            NEW.status := 'paused';
        END IF;
    END IF;
    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS sources_sync_status_enabled ON public.sources;
CREATE TRIGGER sources_sync_status_enabled
    BEFORE INSERT OR UPDATE ON public.sources
    FOR EACH ROW EXECUTE FUNCTION public.sources_sync_status_enabled();
