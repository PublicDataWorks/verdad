"""VER-527: snippet_reaches_public_feed must say exactly what get_snippets says (VER-466)."""

import re
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent.parent / "supabase" / "migrations"
STATS = MIGRATIONS / "20261211130000_source_stats.sql"
FEED = MIGRATIONS / "20261109120100_feed_line90_functions.sql"


def normalized(text):
    return re.sub(r"\s+", " ", text).strip()


def feed_rule_in_get_snippets():
    sql = FEED.read_text()
    start = sql.index("s.status = 'Processed' AND (s.confidence_scores->>'overall')::INTEGER >= 90")
    end = sql.index("s.reviewed_at IS NOT NULL))", start) + len("s.reviewed_at IS NOT NULL))")
    return normalized(sql[start:end])


def feed_rule_in_helper():
    sql = STATS.read_text()
    start = sql.index("SELECT p_status = 'Processed'") + len("SELECT ")
    end = sql.index(";", start)
    helper = normalized(sql[start:end])
    for column in ("status", "confidence_scores", "analyzed_by", "reviewed_at"):
        helper = helper.replace(f"p_{column}", f"s.{column}")
    return helper


def test_helper_matches_the_get_snippets_feed_rule():
    assert feed_rule_in_helper() == feed_rule_in_get_snippets()


def test_stats_are_admin_or_service_role_only():
    sql = STATS.read_text()
    assert "IF coalesce(auth.role(), '') <> 'service_role' THEN" in sql
    assert "RAISE EXCEPTION 'Only admin users can see source stats';" in sql
    assert "REVOKE EXECUTE ON FUNCTION public.get_source_stats() FROM public, anon;" in sql


def test_hidden_clips_are_not_public():
    assert "NOT EXISTS (SELECT 1 FROM public.user_hide_snippets uhs WHERE uhs.snippet = sn.id)" in STATS.read_text()
