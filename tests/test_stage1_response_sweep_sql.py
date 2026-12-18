"""Text checks on the sweep for stage_1_llm_responses rows stuck in Processing (VER-504)."""

from pathlib import Path

MIGRATION = (
    Path(__file__).resolve().parent.parent
    / "supabase"
    / "migrations"
    / "20261209100000_sweep_stuck_stage1_responses.sql"
)


def statements():
    return "\n".join(line for line in MIGRATION.read_text().splitlines() if not line.lstrip().startswith("--"))


def test_both_branches_take_only_processing_rows_stuck_2_hours_to_7_days():
    sql = statements()
    for condition in (
        "WHERE r.status = 'Processing'",
        "AND r.updated_at < now() - interval '2 hours'",
        "AND r.updated_at > now() - interval '7 days'",
    ):
        assert sql.count(condition) == 2, condition


def test_a_row_is_requeued_once_and_then_goes_to_error():
    sql = statements()
    assert "sweep_stuck_stage_1_llm_responses(p_max_attempts integer DEFAULT 1)" in sql
    assert "SET status = 'New', retry_attempts = r.retry_attempts + 1" in sql
    assert "AND r.retry_attempts < p_max_attempts" in sql
    assert "SET status = 'Error', error_message = " in sql
    assert "AND r.retry_attempts >= p_max_attempts" in sql


def test_column_add_gives_up_on_a_lock_instead_of_blocking_the_pipeline():
    sql = statements()
    assert sql.index("SET lock_timeout = '3s';") < sql.index("ALTER TABLE public.stage_1_llm_responses")
    assert "ADD COLUMN IF NOT EXISTS retry_attempts smallint NOT NULL DEFAULT 0;" in sql


def test_only_service_role_may_call_the_sweep():
    sql = statements()
    function = "public.sweep_stuck_stage_1_llm_responses(integer)"
    assert f"REVOKE EXECUTE ON FUNCTION {function} FROM public, anon, authenticated;" in sql
    assert f"GRANT EXECUTE ON FUNCTION {function} TO service_role;" in sql


def test_sweep_is_scheduled_hourly():
    assert (
        "cron.schedule('sweep_stuck_stage_1_llm_responses', '45 * * * *', "
        "'SELECT public.sweep_stuck_stage_1_llm_responses()')"
    ) in statements()
