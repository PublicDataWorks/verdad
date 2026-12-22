#!/bin/bash
# Fresh local test database: Supabase roles and stubs, then every file in supabase/migrations in order.
cd "$(dirname "$0")/../.."
S=${E2E_DIR:-/var/tmp/verdad-e2e}
P="psql -h 127.0.0.1 -p 54329 -U postgres -q"
$P -d template1 -c "drop database if exists postgres with (force)" -c "create database postgres"
$P -d template1 <<'SQL'
do $$ begin
  if not exists (select from pg_roles where rolname = 'anon') then create role anon nologin noinherit; end if;
  if not exists (select from pg_roles where rolname = 'authenticated') then create role authenticated nologin noinherit; end if;
  if not exists (select from pg_roles where rolname = 'service_role') then create role service_role nologin noinherit bypassrls; end if;
  if not exists (select from pg_roles where rolname = 'authenticator') then create role authenticator login password 'authpw' noinherit; end if;
end $$;
grant anon, authenticated, service_role to authenticator;
SQL
$P -v ON_ERROR_STOP=1 -f scripts/e2e_feeds/supabase_stubs.sql || exit 1
: > "$S/migrate.log"
for f in $(ls supabase/migrations/*.sql | sort); do echo "== $f" >> "$S/migrate.log"; $P -f "$f" >> "$S/migrate.log" 2>&1; done
