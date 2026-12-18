-- VER-499: the reserve RPC takes a Flex hold mode, a cap in hours and the caller's gate state; without a mode it
-- runs the 20261113100000 statement. Apply in one request, before STAGE3_FLEX_HOLD goes on.
-- Rollback, in one request with STAGE3_FLEX_HOLD off (two signatures at once fail every claim):
--   DROP FUNCTION IF EXISTS public.fetch_a_new_snippet_and_reserve_it(uuid, text, integer, boolean);
--   then the reserve function and its three GRANTs from 20261113100000.

SET lock_timeout = '3s';

DROP FUNCTION IF EXISTS public.fetch_a_new_snippet_and_reserve_it(uuid);

CREATE OR REPLACE FUNCTION public.fetch_a_new_snippet_and_reserve_it(
    p_flow_run_id uuid DEFAULT NULL,
    p_hold_mode text DEFAULT NULL,
    p_hold_max_h integer DEFAULT 16,
    p_gate_closed boolean DEFAULT false
)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY INVOKER
AS $function$
DECLARE
    snippet_record jsonb;
BEGIN
    IF p_hold_mode IS NULL THEN
        UPDATE public.snippets
        SET status = 'Processing', claimed_by_flow_run = p_flow_run_id
        WHERE id = (
            SELECT id
            FROM public.snippets
            WHERE status = 'New'
            ORDER BY priority DESC, recorded_at DESC
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING (
            row_to_json(public.snippets.*)::jsonb - 'audio_file'::text - 'stage_1_llm_response'::text
        ) || jsonb_build_object(
            'audio_file', (
                SELECT jsonb_build_object(
                    'radio_station_name', af.radio_station_name,
                    'radio_station_code', af.radio_station_code,
                    'location_state', af.location_state,
                    'location_city', af.location_city,
                    'recorded_at', af.recorded_at,
                    'recording_day_of_week', af.recording_day_of_week
                )
                FROM public.audio_files af
                WHERE af.id = public.snippets.audio_file
            ),
            'stage_1_llm_response', (
                SELECT jsonb_build_object(
                    'detection_result', s1lr.detection_result
                )
                FROM public.stage_1_llm_responses s1lr
                WHERE s1lr.id = public.snippets.stage_1_llm_response
            )
        ) INTO snippet_record;
    ELSE
        -- Hold arm (all, or half = even last id byte; aired in the last 24 h): oldest first, skipped under the cap
        -- while the caller's gate is closed.
        UPDATE public.snippets
        SET status = 'Processing', claimed_by_flow_run = p_flow_run_id
        WHERE id = (
            SELECT s.id
            FROM public.snippets s
            CROSS JOIN LATERAL (
                SELECT COALESCE(
                    (p_hold_mode = 'all' OR (p_hold_mode = 'half' AND get_byte(uuid_send(s.id), 15) % 2 = 0))
                    AND s.recorded_at > now() - interval '24 hours',
                    false
                ) AS hold_arm
            ) h
            WHERE s.status = 'New'
              AND NOT (
                  COALESCE(p_gate_closed, false)
                  AND h.hold_arm
                  AND s.recorded_at > now() - make_interval(hours => COALESCE(p_hold_max_h, 16))
              )
            ORDER BY s.priority DESC, h.hold_arm DESC, CASE WHEN h.hold_arm THEN s.recorded_at END ASC, s.recorded_at DESC
            LIMIT 1
            FOR UPDATE OF s SKIP LOCKED
        )
        RETURNING (
            row_to_json(public.snippets.*)::jsonb - 'audio_file'::text - 'stage_1_llm_response'::text
        ) || jsonb_build_object(
            'audio_file', (
                SELECT jsonb_build_object(
                    'radio_station_name', af.radio_station_name,
                    'radio_station_code', af.radio_station_code,
                    'location_state', af.location_state,
                    'location_city', af.location_city,
                    'recorded_at', af.recorded_at,
                    'recording_day_of_week', af.recording_day_of_week
                )
                FROM public.audio_files af
                WHERE af.id = public.snippets.audio_file
            ),
            'stage_1_llm_response', (
                SELECT jsonb_build_object(
                    'detection_result', s1lr.detection_result
                )
                FROM public.stage_1_llm_responses s1lr
                WHERE s1lr.id = public.snippets.stage_1_llm_response
            )
        ) INTO snippet_record;
    END IF;

    RETURN snippet_record;
END;
$function$;

GRANT EXECUTE ON FUNCTION public.fetch_a_new_snippet_and_reserve_it(uuid, text, integer, boolean) TO anon;
GRANT EXECUTE ON FUNCTION public.fetch_a_new_snippet_and_reserve_it(uuid, text, integer, boolean) TO authenticated;
GRANT EXECUTE ON FUNCTION public.fetch_a_new_snippet_and_reserve_it(uuid, text, integer, boolean) TO service_role;
