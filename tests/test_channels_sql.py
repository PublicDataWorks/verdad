"""Channels mode v1 (feed-frontend/channels-design.md, 3.1-3.6).

Static checks on the migration text (no database): the admin-only gate lives in one function, every RPC goes
through it, a NULL role is 'Channel not found', the tables are closed to the browser, and the starred section
reuses get_snippets instead of copying its filter logic.
"""

import re
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parent.parent / "supabase" / "migrations"
SQL = (MIGRATIONS / "20261212100000_channels.sql").read_text()

RPCS = {
    "list_channels": "",
    "get_channel": "uuid",
    "create_channel": "text, text, jsonb, text, text",
    "update_channel": "uuid, text, text, jsonb, text, text",
    "delete_channel": "uuid",
    "add_channel_member": "uuid, text",
    "remove_channel_member": "uuid, uuid",
    "set_channel_published": "uuid, boolean",
    "get_channel_starred": "uuid, jsonb, text, text, integer",
    "mark_channel_seen": "uuid",
    "set_channel_digest": "uuid, text, integer, text",
}
HELPERS = {
    "can_use_channels": "uuid",
    "require_channels_access": "",
    "require_channel_creator": "",
    "channel_role": "uuid, uuid",
    "clean_channel_filters": "jsonb",
    "check_channel_fields": "text, text, text, text",
    "channel_rpc_filter": "jsonb",
    "channel_person_json": "uuid",
    "channel_summary_json": "uuid, uuid",
    "channel_json": "uuid, uuid",
}
TABLES = ("channels", "channel_members", "channel_visits", "channel_digest_settings")
PER_CHANNEL = [name for name in RPCS if name not in ("list_channels", "create_channel")]


def function_text(name):
    match = re.search(rf"CREATE OR REPLACE FUNCTION public\.{name}\(.*?\$function\$;", SQL, re.S)
    assert match, name
    return match[0]


def body_of(name):
    text = function_text(name)
    return text[text.index("AS $function$") :]


def test_header_has_rollback_and_lists_every_rpc():
    header = SQL.split("CREATE TABLE", 1)[0]
    assert "Rollback" in header
    for name, args in {**RPCS, **HELPERS}.items():
        assert f"public.{name}({args})" in header, name
    for table in TABLES:
        assert f"public.{table}" in header


def test_every_function_is_created_once():
    for name in {**RPCS, **HELPERS}:
        assert SQL.count(f"CREATE OR REPLACE FUNCTION public.{name}(") == 1, name


@pytest.mark.parametrize("name", RPCS)
def test_rpc_is_security_definer_with_pinned_search_path_and_gated(name):
    text = function_text(name)
    assert "SECURITY DEFINER" in text
    assert "SET search_path = public, extensions, pg_temp" in text
    assert "RETURNS jsonb" in text
    body = body_of(name)
    assert re.search(r"current_user_id := require_(channels_access|channel_creator)\(\);", body), name


@pytest.mark.parametrize("name", HELPERS)
def test_helpers_pin_search_path(name):
    assert "SET search_path = public, extensions, pg_temp" in function_text(name)


def test_admin_gate_is_in_one_function():
    gate = body_of("can_use_channels")
    assert "r.name = 'admin'" in gate and 'ur."user" = p_user' in gate
    # the only place the channel functions decide who may use channels; the RPCs call require_*()
    for name in {**RPCS, **HELPERS}:
        if name in ("can_use_channels", "set_channel_published"):
            continue
        assert "'admin'" not in body_of(name), name
    access = body_of("require_channels_access")
    assert "auth.uid()" in access
    assert "RAISE EXCEPTION 'Only logged-in users can call this function'" in access
    assert "IF NOT public.can_use_channels(current_user_id) THEN" in access
    assert "RAISE EXCEPTION 'Only admin users can use channels'" in access
    assert "RETURN public.require_channels_access();" in body_of("require_channel_creator")
    # the members list reports whether each person can open channels with the same gate
    assert "'can_open', public.can_use_channels(m.\"user\")" in body_of("channel_json")


def test_create_and_publish_use_the_creator_check():
    assert "current_user_id := require_channel_creator();" in body_of("create_channel")
    assert "PERFORM require_channel_creator();" in body_of("set_channel_published")


def test_unpublish_by_any_admin_is_the_only_other_role_check():
    body = re.sub(r"\s+", " ", body_of("set_channel_published"))
    assert "IF v_role <> 'owner' AND NOT coalesce('admin' = ANY(get_roles()), false) THEN" in body
    assert body.index("ELSE IF v_role <> 'owner' AND NOT") > body.index("IF p_published THEN")


@pytest.mark.parametrize("name", list(RPCS) + list(HELPERS))
def test_no_execute_for_anon(name):
    args = {**RPCS, **HELPERS}[name]
    assert f"REVOKE EXECUTE ON FUNCTION public.{name}({args}) FROM public, anon" in SQL


@pytest.mark.parametrize("name", RPCS)
def test_rpcs_are_granted_to_authenticated(name):
    assert f"GRANT EXECUTE ON FUNCTION public.{name}({RPCS[name]}) TO authenticated, service_role;" in SQL


@pytest.mark.parametrize("name", HELPERS)
def test_helpers_are_not_callable_by_authenticated(name):
    assert f"REVOKE EXECUTE ON FUNCTION public.{name}({HELPERS[name]}) FROM public, anon, authenticated;" in SQL
    assert not re.search(rf"GRANT EXECUTE ON FUNCTION public\.{name}\([^)]*\) TO [^;]*authenticated", SQL)


@pytest.mark.parametrize("table", TABLES)
def test_tables_are_closed_to_the_browser(table):
    assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY;" in SQL
    assert f"REVOKE ALL ON TABLE public.{table} FROM anon, authenticated;" in SQL
    assert f"GRANT ALL ON TABLE public.{table} TO service_role;" in SQL


def test_no_policies():
    assert "CREATE POLICY" not in SQL.upper()


@pytest.mark.parametrize("name", PER_CHANNEL)
def test_per_channel_rpcs_check_the_role(name):
    body = body_of(name)
    assert "public.channel_role(p_channel_id, current_user_id)" in body
    assert "RAISE EXCEPTION 'Channel not found';" in body
    assert body.index("channel_role(") < body.index("RAISE EXCEPTION 'Channel not found'")


@pytest.mark.parametrize("name", ["update_channel", "delete_channel", "add_channel_member"])
def test_owner_only(name):
    body = body_of(name)
    assert "IF v_role <> 'owner' THEN" in body
    assert "RAISE EXCEPTION 'Only the channel owner can do this';" in body


def test_remove_member_allows_leaving():
    body = body_of("remove_channel_member")
    assert "IF v_role <> 'owner' AND p_user_id IS DISTINCT FROM current_user_id THEN" in body
    assert "jsonb_build_object('id', p_channel_id, 'left', true)" in body
    assert "DELETE FROM channel_digest_settings" in body


def test_channel_role_values():
    body = body_of("channel_role")
    assert "THEN 'owner'" in body and "THEN 'member'" in body and "THEN 'published'" in body
    assert body.index("'owner'") < body.index("'member'") < body.index("'published'")


@pytest.mark.parametrize("name", ["create_channel", "update_channel"])
def test_filters_are_cleaned_on_save(name):
    body = body_of(name)
    assert "v_filters := public.clean_channel_filters(p_filters);" in body
    assert "PERFORM public.check_channel_fields(p_name, p_description, p_search_term, p_order_by);" in body


def test_clean_channel_filters_keeps_exactly_the_saved_keys():
    body = body_of("clean_channel_filters")
    keys = set(re.findall(r"'(languages|states|sources|sourceTypes|labels|politicalSpectrum)'", body))
    assert keys == {"languages", "states", "sources", "sourceTypes", "labels", "politicalSpectrum"}
    for personal in ("starredBy", "labeledBy", "upvotedBy", "timespan", "focusedTopic"):
        assert personal not in body
    assert "jsonb_array_length(v_value) > 200" in body
    assert "'left', 'center-left', 'center', 'center-right', 'right'" in body
    assert "NOT EXISTS (SELECT 1 FROM labels l WHERE l.id = t.id::uuid)" in body
    assert body.count("RAISE EXCEPTION 'Invalid channel filters'") >= 5


def test_create_channel_limit():
    body = body_of("create_channel")
    assert "pg_advisory_xact_lock" in body
    assert "(SELECT count(*) FROM channels WHERE owner = current_user_id) >= 50" in body
    assert "RAISE EXCEPTION 'You have reached the limit of 50 channels';" in body


def test_add_member_by_email():
    body = body_of("add_channel_member")
    assert "lower(u.email) = lower(btrim(coalesce(p_email, '')))" in body
    assert "FROM auth.users u" in body
    for message in (
        "No VERDAD account uses that email",
        "You already own this channel",
        "That person is already in this channel",
        "This channel has reached the limit of 50 members",
    ):
        assert f"RAISE EXCEPTION '{message}';" in body


def test_starred_section_reuses_get_snippets():
    body = body_of("get_channel_starred")
    assert "public.get_snippets(" in body
    assert "coalesce(p_language, 'english'), v_filter, 0, 100, 'latest', v_search_term, false" in body
    assert '\'{"starredBy": ["by_me", "by_others"]}\'::jsonb' in body
    assert "FROM user_star_snippets uss" in body and 'uss."user" = ANY(v_people)' in body
    # no copy of get_snippets' filter logic
    for column in ("political_leaning", "location_state", "radio_station_code", "confidence_scores"):
        assert column not in body
    # the viewer-relative keys a client might send are dropped before starredBy is set
    assert "WHERE f.key IN ('languages', 'states', 'sources', 'labels', 'politicalSpectrum')" in body
    assert "least(greatest(coalesce(p_limit, 12), 1), 100)" in body
    assert "'starred_by', to_jsonb(k.starred_by), 'last_starred_at', k.last_starred_at" in body
    assert "'total', (SELECT count(*) FROM starred)" in body


def test_get_snippets_is_unchanged():
    assert "FUNCTION public.get_snippets" not in SQL


def test_channel_rpc_filter_mirrors_resolve_source_codes():
    body = body_of("channel_rpc_filter")
    assert "coalesce(p_filters, '{}'::jsonb) - 'sourceTypes'" in body
    assert "foc.option_type = 'sources' AND coalesce(foc.source_type, 'radio') = ANY(v_types)" in body
    assert '\'{"sources": ["__none__"]}\'::jsonb' in body


def test_mark_seen_returns_the_previous_value():
    body = body_of("mark_channel_seen")
    assert "ON CONFLICT (channel_id, \"user\") DO UPDATE" in body
    assert "jsonb_build_object('previous_seen_at', v_previous, 'last_seen_at', v_now)" in body


def test_digest_validation():
    body = body_of("set_channel_digest")
    assert "p_frequency NOT IN ('off', 'daily', 'weekly')" in body
    assert "NOT BETWEEN 0 AND 6" in body
    assert "NOT IN ('starred', 'starred_and_new')" in body
    assert "ON CONFLICT (channel_id, \"user\") DO UPDATE" in body


def test_channel_json_keys():
    summary = body_of("channel_summary_json")
    keys = re.findall(r"^\s+'([a-z_]+)',", summary, re.M)
    assert keys == [
        "id", "name", "description", "filters", "search_term", "order_by", "owner_id", "my_role", "is_published",
        "published_at", "member_count", "last_seen_at", "created_at", "updated_at",
    ]  # fmt: skip
    channel = body_of("channel_json")
    for key in ("'owner'", "'members'", "'label_names'", "'missing_label_count'", "'digest'"):
        assert key in channel
    # members only for the owner and members; a published-only viewer gets []
    assert "CASE WHEN public.channel_role(c.id, p_user) IN ('owner', 'member') THEN" in channel
