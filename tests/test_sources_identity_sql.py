"""VER-528 migration: radio codes parsed from the old external_id must stay unique and match the feed downloader."""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION = REPO_ROOT / "supabase" / "migrations" / "20261211120000_sources_identity_fields.sql"
RADIO_CODE = r"^([A-Z0-9]+)(?: (HD[0-9]))? - [0-9]+(?:\.[0-9]+)? (?:AM|FM)$"

sys.path.insert(0, str(REPO_ROOT / "src"))
from stations import load_stations  # noqa: E402


def radio_code(external_id):
    """Python copy of default_source_code() for radio, to check it against config/stations.yaml."""
    match = re.match(RADIO_CODE, external_id)
    if not match:
        return external_id
    return match[1] + (f"-{match[2]}" if match[2] else "")


def test_migration_uses_the_tested_pattern():
    sql = MIGRATION.read_text()
    assert f"regexp_match(p_external_id, '{RADIO_CODE}')" in sql


def test_every_station_gets_a_unique_code():
    codes = [radio_code(s.code) for s in load_stations()]
    assert len(codes) == len(set(codes)), sorted(c for c in codes if codes.count(c) > 1)


def test_radio_codes():
    assert radio_code("KABA - 90.3 FM") == "KABA"
    assert radio_code("WRUM HD2 - 97.1 FM") == "WRUM-HD2"
    assert radio_code("XEKAM - 950 AM") == "XEKAM"
    assert radio_code("RUMBA 4451") == "RUMBA 4451"


def test_feed_code_rule_matches_the_downloader():
    # processing_pipeline.feed_downloader.tasks.source_code: capitals, letters and digits, 18 characters
    sql = MIGRATION.read_text()
    assert "left(regexp_replace(upper(p_display_name), '[^A-Z0-9]', '', 'g'), 18)" in sql


def test_status_and_enabled_stay_in_step():
    sql = MIGRATION.read_text()
    assert "NEW.enabled := NEW.status IN ('probation', 'active');" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS sources_code_key ON public.sources (code);" in sql
