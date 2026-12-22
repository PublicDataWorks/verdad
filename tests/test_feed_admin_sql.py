"""VER-529 migration: the admin RPCs must stay admin-only and build the same feed URLs as backfill_sources.py."""

import re
from pathlib import Path

from src.scripts.backfill_sources import YOUTUBE_CHANNELS, youtube_feed_urls

MIGRATION = Path(__file__).resolve().parent.parent / "supabase" / "migrations" / "20261211140000_feed_admin_rpcs.sql"
SQL = MIGRATION.read_text()
CHANNEL_ID = r"^UC[A-Za-z0-9_-]{22}$"
ADMIN_FUNCTIONS = ["admin_add_feed_source", "admin_suggest_radio_station", "admin_set_source_status", "get_source_changes"]


def function_body(name):
    match = re.search(rf"CREATE OR REPLACE FUNCTION public\.{name}\((.*?)\$function\$;", SQL, re.S)
    assert match, name
    return match[1]


def test_channel_id_pattern_accepts_the_channels_we_track():
    assert f"'{CHANNEL_ID}'" in SQL
    for channel_id, _, _ in YOUTUBE_CHANNELS:
        assert re.match(CHANNEL_ID, channel_id), channel_id
    assert not re.match(CHANNEL_ID, "@vozmedia")
    assert not re.match(CHANNEL_ID, "https://www.youtube.com/channel/UCm8RLxPfpn7r6Nuu8lKnerQ")


def test_youtube_feed_urls_match_backfill_sources():
    sql_urls = re.findall(r"'(https://www\.youtube\.com/feeds/videos\.xml\?playlist_id=UU..)' \|\| substr", SQL)
    python_urls = [url.removesuffix("x" * 22) for url in youtube_feed_urls("UC" + "x" * 22)]
    assert sql_urls == python_urls


def test_every_admin_function_checks_the_admin_role():
    for name in ADMIN_FUNCTIONS:
        body = function_body(name)
        assert "require_feed_admin()" in body, name
        assert "SECURITY DEFINER" in body, name
        assert "SET search_path = public, extensions, pg_temp" in body, name


def test_require_feed_admin_refuses_logged_out_and_non_admin_users():
    body = function_body("require_feed_admin")
    assert "auth.uid()" in body
    assert "'admin' = ANY(get_roles())" in body


def test_anon_cannot_call_them():
    for name in ["require_feed_admin", *ADMIN_FUNCTIONS]:
        assert re.search(rf"REVOKE EXECUTE ON FUNCTION public\.{name}\([^)]*\)\s+FROM public, anon;", SQL), name


def test_every_change_is_logged_with_a_reason():
    for name in ["admin_add_feed_source", "admin_suggest_radio_station", "admin_set_source_status"]:
        body = function_body(name)
        assert "A reason is required" in body, name
        assert "INSERT INTO source_changes" in body, name


def test_new_feeds_start_capped_and_radio_starts_as_candidate():
    assert "jsonb_build_object('max_hours_per_day', 4)" in function_body("admin_add_feed_source")
    assert "'candidate'" in function_body("admin_suggest_radio_station")
    assert "p_status NOT IN ('active', 'paused', 'retired')" in function_body("admin_set_source_status")
