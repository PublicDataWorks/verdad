"""fetch_a_new_snippet_and_reserve_it lives in a migration and in loose SQL; both must match (VER-454)."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = REPO_ROOT / "supabase" / "migrations"
MIGRATION = MIGRATIONS / "20261208100000_stage3_flex_hold_claim.sql"
CLAIMS_MIGRATION = MIGRATIONS / "20261113100000_snippet_flow_run_claims.sql"
LOOSE_SQL = REPO_ROOT / "supabase" / "database" / "sql" / "fetch_a_new_snippet_and_reserve_it.sql"

START = "CREATE OR REPLACE FUNCTION public.fetch_a_new_snippet_and_reserve_it("
RELEASE_START = "CREATE OR REPLACE FUNCTION public.release_flow_run_snippets("
END = "$function$;"
STATEMENT_START = "UPDATE public.snippets"
STATEMENT_END = ") INTO snippet_record;"


def function_definition(path, start_marker=START):
    sql = path.read_text()
    start = sql.index(start_marker)
    end = sql.index(END, start) + len(END)
    return [line.strip() for line in sql[start:end].splitlines()]


def statement(lines):
    start = lines.index(STATEMENT_START)
    return lines[start : lines.index(STATEMENT_END, start) + 1]


def hold_statement():
    definition = function_definition(MIGRATION)
    return statement(definition[definition.index("ELSE") :])


def test_migration_and_loose_sql_define_the_same_function():
    assert function_definition(MIGRATION) == function_definition(LOOSE_SQL), (
        f"{MIGRATION.name} and {LOOSE_SQL.name} define different reserve bodies; change both "
        "(see .claude/rules/supabase-sql.md)"
    )


def test_reserve_without_a_hold_mode_runs_the_previous_statement():
    # Same row and same index plan for STAGE3_FLEX_HOLD=off and for code that sends no hold arguments (VER-499)
    definition = function_definition(MIGRATION)
    branch = definition[definition.index("IF p_hold_mode IS NULL THEN") : definition.index("ELSE")]
    assert statement(branch) == statement(function_definition(CLAIMS_MIGRATION))
    assert "ORDER BY priority DESC, recorded_at DESC" in branch
    assert "FOR UPDATE SKIP LOCKED" in branch


def test_hold_reserve_serves_the_hold_arm_oldest_first_in_one_statement():
    hold = hold_statement()
    assert (
        "ORDER BY s.priority DESC, h.hold_arm DESC, CASE WHEN h.hold_arm THEN s.recorded_at END ASC, s.recorded_at DESC"
        in hold
    )
    assert "FOR UPDATE OF s SKIP LOCKED" in hold
    assert hold.count(STATEMENT_START) == 1


def test_hold_reserve_skips_waiting_clips_under_the_cap_while_the_gate_is_closed():
    hold = " ".join(hold_statement())
    assert (
        "AND NOT ( COALESCE(p_gate_closed, false) AND h.hold_arm "
        "AND s.recorded_at > now() - make_interval(hours => COALESCE(p_hold_max_h, 16)) )"
    ) in hold


def test_hold_arm_is_the_even_last_id_byte_within_24_hours():
    # tasks.hold_state is the Python side of this rule
    hold = " ".join(hold_statement())
    assert (
        "(p_hold_mode = 'all' OR (p_hold_mode = 'half' AND get_byte(uuid_send(s.id), 15) % 2 = 0)) "
        "AND s.recorded_at > now() - interval '24 hours'"
    ) in hold


def test_reserve_stamps_the_claiming_flow_run_in_one_statement():
    definition = function_definition(MIGRATION)
    assert definition.count("SET status = 'Processing', claimed_by_flow_run = p_flow_run_id") == 2


def test_older_reserve_signatures_are_dropped():
    # Two signatures make the PostgREST call ambiguous
    assert "DROP FUNCTION IF EXISTS public.fetch_a_new_snippet_and_reserve_it();" in CLAIMS_MIGRATION.read_text()
    assert "\nDROP FUNCTION IF EXISTS public.fetch_a_new_snippet_and_reserve_it(uuid);" in MIGRATION.read_text()


def test_rollback_drops_the_hold_signature_before_restoring_the_old_one():
    rollback = "--   DROP FUNCTION IF EXISTS public.fetch_a_new_snippet_and_reserve_it(uuid, text, integer, boolean);"
    assert rollback in MIGRATION.read_text()
    assert "drops the (uuid) signature first" in LOOSE_SQL.read_text()


def test_release_requeues_only_the_run_clips_still_processing():
    release = function_definition(CLAIMS_MIGRATION, RELEASE_START)
    assert "WHERE s.claimed_by_flow_run = p_flow_run_id" in release
    assert "AND s.status = 'Processing';" in release


def test_release_stops_a_clip_that_keeps_crashing_its_run():
    release = function_definition(CLAIMS_MIGRATION, RELEASE_START)
    assert "SET status = 'New', analysis_attempts = s.analysis_attempts + p_count_attempt::integer" in release
    assert "AND p_count_attempt" in release
    assert "AND s.analysis_attempts >= p_max_attempts;" in release
