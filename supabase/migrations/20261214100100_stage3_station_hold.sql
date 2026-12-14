-- VER-540: a new snippet of a held station, or outside the kept 1 in N of a sampled one, enters as 'Held'; no stage
-- claims that status. Both settings ship off. Apply after 20261214100000, in one later request (LOCK TABLE needs a
-- transaction). On, off, release and rollback: docs/OPERATIONS.md, "Holding a station out of Stage 3".

SET lock_timeout = '3s';

-- Snippet writers lock snippets, then read station_priority; the other order can deadlock with them.
LOCK TABLE public.snippets IN SHARE ROW EXCLUSIVE MODE;

ALTER TABLE public.station_priority
    ADD COLUMN IF NOT EXISTS stage3_hold boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS stage3_keep_one_in smallint CHECK (stage3_keep_one_in BETWEEN 2 AND 16);
COMMENT ON COLUMN public.station_priority.stage3_hold IS
    'true: every new snippet of the station enters as Held and skips Stage 3. VER-540.';
COMMENT ON COLUMN public.station_priority.stage3_keep_one_in IS
    'N: Stage 3 runs 1 new snippet in N (id byte 14 modulo N = 0); the rest enter as Held. NULL: all run. VER-540.';

-- Station is read through audio_files, so trigger order does not matter. Byte 14: the Flex hold reads byte 15.
CREATE OR REPLACE FUNCTION public.snippets_station_hold()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY INVOKER
 SET search_path = ''
AS $function$
DECLARE
    v_hold boolean;
    v_keep_one_in smallint;
BEGIN
    IF NEW.status IS DISTINCT FROM 'New' OR NEW.audio_file IS NULL THEN
        RETURN NEW;
    END IF;

    SELECT sp.stage3_hold, sp.stage3_keep_one_in
    INTO v_hold, v_keep_one_in
    FROM public.audio_files af
    JOIN public.station_priority sp ON sp.radio_station_code = af.radio_station_code
    WHERE af.id = NEW.audio_file;

    IF v_hold OR (v_keep_one_in IS NOT NULL AND get_byte(uuid_send(NEW.id), 14) % v_keep_one_in <> 0) THEN
        NEW.status := 'Held';
    END IF;
    RETURN NEW;
END;
$function$;

-- Insert only: a release or requeue (status back to 'New') must run.
CREATE OR REPLACE TRIGGER snippets_station_hold
    BEFORE INSERT ON public.snippets
    FOR EACH ROW EXECUTE FUNCTION public.snippets_station_hold();

RESET lock_timeout;
