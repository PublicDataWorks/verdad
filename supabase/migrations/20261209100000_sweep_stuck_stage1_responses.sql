-- VER-504: a Stage 2 run that dies mid-row leaves its stage_1_llm_responses row in Processing. Rows stuck 2 h to
-- 7 days go back to New once; the next death ends in Error, because a row that kills the one Stage 2 run stops
-- clipping until the next restart. Older rows are a backlog decision.
-- Apply in one request (one transaction), after the Stage 2 code that skips already clipped snippets is deployed.
-- Rollback: cron.unschedule('sweep_stuck_stage_1_llm_responses'); DROP FUNCTION; DROP COLUMN (requeued rows stay New).

SET lock_timeout = '3s';

ALTER TABLE public.stage_1_llm_responses
    ADD COLUMN IF NOT EXISTS retry_attempts smallint NOT NULL DEFAULT 0;

COMMENT ON COLUMN public.stage_1_llm_responses.retry_attempts IS
    'Times sweep_stuck_stage_1_llm_responses() has re-queued this row for Stage 2. VER-504.';

RESET lock_timeout;

CREATE OR REPLACE FUNCTION public.sweep_stuck_stage_1_llm_responses(p_max_attempts integer DEFAULT 1)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path = ''
AS $function$
DECLARE
    requeued integer;
    errored integer;
BEGIN
    UPDATE public.stage_1_llm_responses r
    SET status = 'Error', error_message = 'Stuck in Processing again after ' || p_max_attempts || ' requeue(s)'
    WHERE r.status = 'Processing'
      AND r.updated_at < now() - interval '2 hours'
      AND r.updated_at > now() - interval '7 days'
      AND r.retry_attempts >= p_max_attempts;
    GET DIAGNOSTICS errored = ROW_COUNT;

    UPDATE public.stage_1_llm_responses r
    SET status = 'New', retry_attempts = r.retry_attempts + 1
    WHERE r.status = 'Processing'
      AND r.updated_at < now() - interval '2 hours'
      AND r.updated_at > now() - interval '7 days'
      AND r.retry_attempts < p_max_attempts;
    GET DIAGNOSTICS requeued = ROW_COUNT;

    RETURN jsonb_build_object('requeued', requeued, 'errored', errored);
END;
$function$;

-- Not an RPC: only the cron job (runs as postgres) and service_role may call it.
REVOKE EXECUTE ON FUNCTION public.sweep_stuck_stage_1_llm_responses(integer) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sweep_stuck_stage_1_llm_responses(integer) TO service_role;

-- pg_cron is absent on a local reset; skip the job there.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') THEN
        PERFORM cron.schedule('sweep_stuck_stage_1_llm_responses', '45 * * * *', 'SELECT public.sweep_stuck_stage_1_llm_responses()');
    END IF;
END $$;
