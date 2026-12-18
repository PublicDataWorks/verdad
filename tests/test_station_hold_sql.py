"""Text checks on the per-station Stage 3 hold: status 'Held' and the insert trigger that sets it (VER-540)."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = REPO_ROOT / "supabase" / "migrations"
ENUM_MIGRATION = MIGRATIONS / "20261214100000_snippet_status_held.sql"
HOLD_MIGRATION = MIGRATIONS / "20261214100100_stage3_station_hold.sql"
FLEX_HOLD_MIGRATION = MIGRATIONS / "20261208100000_stage3_flex_hold_claim.sql"
STAGE_3_TASKS = REPO_ROOT / "src" / "processing_pipeline" / "stage_3" / "tasks.py"


def statements(path):
    lines = (line.strip() for line in path.read_text().splitlines())
    return "\n".join(line for line in lines if line and not line.startswith("--"))


def hold_function():
    sql = statements(HOLD_MIGRATION)
    start = sql.index("CREATE OR REPLACE FUNCTION public.snippets_station_hold()")
    return sql[start : sql.index("$function$;", start)]


def test_enum_value_is_added_alone_so_the_next_file_can_use_it():
    assert statements(ENUM_MIGRATION).splitlines() == [
        "SET lock_timeout = '3s';",
        "ALTER TYPE public.processing_status ADD VALUE IF NOT EXISTS 'Held';",
        "RESET lock_timeout;",
    ]


def test_snippets_is_locked_before_station_priority_as_snippet_writers_do():
    sql = statements(HOLD_MIGRATION)
    lock = sql.index("LOCK TABLE public.snippets IN SHARE ROW EXCLUSIVE MODE;")
    assert sql.index("SET lock_timeout = '3s';") < lock < sql.index("ALTER TABLE public.station_priority")


def test_both_settings_ship_off():
    sql = statements(HOLD_MIGRATION)
    assert "ADD COLUMN IF NOT EXISTS stage3_hold boolean NOT NULL DEFAULT false," in sql
    assert "ADD COLUMN IF NOT EXISTS stage3_keep_one_in smallint CHECK (stage3_keep_one_in BETWEEN 2 AND 16);" in sql


def test_trigger_fires_on_insert_only_so_a_release_or_requeue_runs():
    sql = statements(HOLD_MIGRATION)
    assert (
        "CREATE OR REPLACE TRIGGER snippets_station_hold\n"
        "BEFORE INSERT ON public.snippets\n"
        "FOR EACH ROW EXECUTE FUNCTION public.snippets_station_hold();"
    ) in sql
    # DROP TRIGGER takes ACCESS EXCLUSIVE on snippets when the file is rerun.
    assert "DROP TRIGGER" not in sql


def test_only_a_snippet_entering_new_can_be_held():
    assert "IF NEW.status IS DISTINCT FROM 'New' OR NEW.audio_file IS NULL THEN\nRETURN NEW;" in hold_function()


def test_station_is_read_through_audio_files_not_the_trigger_filled_column():
    function = hold_function()
    assert "FROM public.audio_files af" in function
    assert "WHERE af.id = NEW.audio_file;" in function
    assert "NEW.radio_station_code" not in function


def test_sampling_byte_differs_from_the_flex_hold_arm_byte():
    assert "get_byte(uuid_send(NEW.id), 14) % v_keep_one_in <> 0" in hold_function()
    assert "get_byte(uuid_send(s.id), 15) % 2 = 0" in statements(FLEX_HOLD_MIGRATION)
    assert ".bytes[15] % 2 == 0" in STAGE_3_TASKS.read_text()


def test_function_runs_as_the_caller_with_a_pinned_search_path():
    function = hold_function()
    assert "SECURITY INVOKER" in function
    assert "SET search_path = ''" in function
    assert "SECURITY DEFINER" not in statements(HOLD_MIGRATION)
