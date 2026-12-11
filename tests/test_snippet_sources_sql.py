"""VER-526: get_snippet_sources and the Source filter's per-source type.

Static checks on the migration text (no database): who may call what, the anon feed line, the offset arithmetic,
and that get_filtering_options only gained the 'type' key.
"""

import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from processing_pipeline.constants import CONFIDENCE_THRESHOLD, GEMINI_3_CONFIDENCE_THRESHOLD, GEMINI_3_PREFIX

MIGRATIONS = Path(__file__).resolve().parent.parent / "supabase" / "migrations"
SOURCES_SQL = (MIGRATIONS / "20261211150000_get_snippet_sources.sql").read_text()
FILTER_SQL = (MIGRATIONS / "20261211150100_filter_options_source_type.sql").read_text()
BASELINE_SQL = (MIGRATIONS / "20260915000000_baseline_public_schema.sql").read_text()


def function_text(sql, name):
    match = re.search(rf"CREATE OR REPLACE FUNCTION public\.{name}\(.*?\$function\$;", sql, re.S)
    assert match, name
    return match[0]


def collapse(text):
    return re.sub(r"\s+", " ", text).strip()


def test_states_the_dependency_on_the_feed_downloader_columns():
    header = SOURCES_SQL.split("CREATE OR REPLACE FUNCTION", 1)[0]
    assert "APPLY AFTER 20261211110000_feed_downloader.sql" in header
    body = function_text(SOURCES_SQL, "get_snippet_sources")
    # the columns PR #218 adds are only read inside plpgsql, which resolves them on first call, not at CREATE
    assert "LANGUAGE plpgsql" in body
    for column in ("af.feed_item_id", "af.source_offset_seconds"):
        assert column in body


def test_get_snippet_sources_is_security_definer_with_pinned_search_path():
    body = function_text(SOURCES_SQL, "get_snippet_sources")
    assert "SECURITY DEFINER" in body
    assert "SET search_path = public, extensions, pg_temp" in body
    assert "RETURNS jsonb" in body


def test_input_is_capped():
    body = function_text(SOURCES_SQL, "get_snippet_sources")
    assert "cardinality(p_snippet_ids) > 200" in body
    assert "RAISE EXCEPTION 'At most 200 snippet ids per call" in body


def test_grants():
    assert "REVOKE EXECUTE ON FUNCTION public.get_snippet_sources(uuid[]) FROM public;" in SOURCES_SQL
    assert "GRANT EXECUTE ON FUNCTION public.get_snippet_sources(uuid[]) TO anon, authenticated, service_role;" in SOURCES_SQL


def test_anon_sees_only_the_public_feed_line_and_not_hidden_snippets():
    body = collapse(function_text(SOURCES_SQL, "get_snippet_sources"))
    anon = body[body.index("current_user_id IS NULL AND") :]
    line = (
        f"s.status = 'Processed' AND (s.confidence_scores->>'overall')::INTEGER >= {GEMINI_3_CONFIDENCE_THRESHOLD} "
        f"AND ((s.confidence_scores->>'overall')::INTEGER >= {CONFIDENCE_THRESHOLD} "
        f"OR (s.analyzed_by LIKE '{GEMINI_3_PREFIX}%' AND s.reviewed_at IS NOT NULL))"
    )
    assert anon.startswith(f"current_user_id IS NULL AND {line} AND NOT EXISTS (SELECT 1 FROM user_hide_snippets")


def test_logged_in_users_follow_get_snippet_and_admins_see_hidden():
    body = collapse(function_text(SOURCES_SQL, "get_snippet_sources"))
    assert (
        "current_user_id IS NOT NULL AND s.status = 'Processed' "
        "AND (user_is_admin OR NOT EXISTS (SELECT 1 FROM user_hide_snippets uhs WHERE uhs.snippet = s.id))"
    ) in body
    # get_roles() raises for anon, so it is only called with a user
    assert "IF current_user_id IS NOT NULL THEN user_is_admin := coalesce('admin' = ANY(get_roles()), false);" in body


def test_offset_adds_piece_offset_clip_offset_and_start_time():
    body = collapse(function_text(SOURCES_SQL, "get_snippet_sources"))
    assert "af.source_offset_seconds + greatest(0, floor(extract(epoch FROM coalesce(s.recorded_at - af.recorded_at" in body
    assert "+ coalesce(floor(extract(epoch FROM s.start_time))::integer, 0)" in body


def test_result_keys():
    body = function_text(SOURCES_SQL, "get_snippet_sources")
    keys = re.findall(r"^\s+'([a-z_]+)',", body, re.M)
    assert keys == [
        "source_type",
        "source_name",
        "source_code",
        "original_url",
        "original_offset_seconds",
        "item_title",
        "published_at",
    ]
    # the code the Source filter sends (audio_files.radio_station_code), not sources.code (PR #220)
    assert "'source_code', af.radio_station_code" in body


def youtube_url_at(url, seconds):
    """The SQL of public.youtube_url_at, step for step, so its cases can be checked here."""
    if not url:
        return None
    if seconds is None or seconds <= 0:
        return url
    base = re.sub(r"([?&])t=[^&]*(&|$)", r"\1", url.split("#", 1)[0])
    base = re.sub(r"[?&]$", "", base)
    return base + ("&" if "?" in base else "?") + f"t={seconds}s"


def test_python_mirror_matches_the_sql():
    sql = function_text(SOURCES_SQL, "youtube_url_at")
    assert r"regexp_replace(split_part(p_url, '#', 1), '([?&])t=[^&]*(&|$)', '\1', 'g')" in sql
    assert "'[?&]$', ''" in sql
    assert "CASE WHEN strpos(base, '?') > 0 THEN '&' ELSE '?' END || 't=' || p_seconds || 's'" in sql


@pytest.mark.parametrize(
    ("url", "seconds", "expected"),
    [
        ("https://www.youtube.com/watch?v=aB3dE5gH7jK", 1925, "https://www.youtube.com/watch?v=aB3dE5gH7jK&t=1925s"),
        ("https://youtu.be/aB3dE5gH7jK", 75, "https://youtu.be/aB3dE5gH7jK?t=75s"),
        ("https://www.youtube.com/live/aB3dE5gH7jK", 75, "https://www.youtube.com/live/aB3dE5gH7jK?t=75s"),
        ("https://www.youtube.com/watch?v=aB3dE5gH7jK&t=10s", 75, "https://www.youtube.com/watch?v=aB3dE5gH7jK&t=75s"),
        ("https://www.youtube.com/watch?t=10&v=aB3dE5gH7jK", 75, "https://www.youtube.com/watch?v=aB3dE5gH7jK&t=75s"),
        ("https://www.youtube.com/watch?v=aB3dE5gH7jK#comments", 75, "https://www.youtube.com/watch?v=aB3dE5gH7jK&t=75s"),
        ("https://www.youtube.com/watch?v=aB3dE5gH7jK", 0, "https://www.youtube.com/watch?v=aB3dE5gH7jK"),
        (None, 75, None),
    ],
)
def test_youtube_url_at(url, seconds, expected):
    result = youtube_url_at(url, seconds)
    assert result == expected
    if result and seconds:
        assert parse_qs(urlsplit(result).query)["t"] == [f"{seconds}s"]


def test_filter_view_keeps_every_old_column_and_adds_source_type():
    old = BASELINE_SQL[BASELINE_SQL.index("CREATE MATERIALIZED VIEW IF NOT EXISTS public.filter_options_cache") :]
    old = old[: old.index(";")]
    new = FILTER_SQL[FILTER_SQL.index("CREATE MATERIALIZED VIEW public.filter_options_cache") :]
    new = new[: new.index(";")]
    for column in ("option_type", "value", "label", "secondary_value"):
        assert new.count(f"AS {column}") == old.count(f"AS {column}"), column
    assert new.count("NULL::text AS source_type") == 2 and "    sources.source_type\n" in new
    assert "LEFT JOIN public.sources src ON src.id = af.source_id" in new
    assert "COALESCE(max(src.type), 'radio'::text) AS source_type" in new
    assert "idx_filter_options_cache_type" in FILTER_SQL


def test_get_filtering_options_only_adds_the_type_key():
    old = collapse(function_text(BASELINE_SQL, "get_filtering_options"))
    new = collapse(function_text(FILTER_SQL, "get_filtering_options"))
    assert "SECURITY DEFINER SET search_path = public, extensions, pg_temp AS" in new
    new = new.replace(" SET search_path = public, extensions, pg_temp", "")
    new = new.replace(", 'type', source_type", "")
    new = re.sub(r"-- Fetch sources from cached view \(fast!\)\..*?p_filter\.sources\.", "-- Fetch sources from cached view (fast!)", new)
    assert new == old


def test_refresh_is_documented():
    assert "refresh_filter_options_cache()" in FILTER_SQL
