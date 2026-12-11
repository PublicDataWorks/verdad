#!/bin/bash
# One-time local stack for run.sh: Postgres 16 (pgvector, pg_cron) on :54329, PostgREST on :3001 behind a
# /rest/v1 gateway on :54321, JWT keys. Needs root, apt, docker. Everything lives under $E2E_DIR.
set -euo pipefail
cd "$(dirname "$0")"
S=${E2E_DIR:-/var/tmp/verdad-e2e}
PG=/usr/lib/postgresql/16/bin
mkdir -p "$S/www" && chown postgres "$S"
dpkg -s postgresql-16-pgvector postgresql-16-cron >/dev/null 2>&1 \
  || { apt-get update -qq && apt-get install -y -qq postgresql-16-pgvector postgresql-16-cron >/dev/null; }
if [ ! -d "$S/pg" ]; then
  su postgres -c "$PG/initdb -D $S/pg -U postgres --auth=trust" >/dev/null
  printf "port=54329\nlisten_addresses='127.0.0.1'\nshared_preload_libraries='pg_cron'\ncron.database_name='postgres'\nunix_socket_directories='%s'\n" "$S" >> "$S/pg/postgresql.conf"
fi
su postgres -c "$PG/pg_ctl -D $S/pg status" >/dev/null || su postgres -c "$PG/pg_ctl -D $S/pg -l $S/pg.log start" >/dev/null
docker info >/dev/null 2>&1 || { (dockerd > "$S/dockerd.log" 2>&1 &); sleep 5; }
if [ ! -f "$S/keys.env" ]; then
  secret=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)
  ../../.venv/bin/python - "$secret" > "$S/keys.env" <<'PY'
import sys, time, jwt
secret = sys.argv[1]
print(f"JWT_SECRET={secret}")
for role in ("service_role", "anon"):
    token = jwt.encode({"role": role, "iss": "supabase", "exp": int(time.time()) + 86400 * 30}, secret, algorithm="HS256")
    print(f"{role.upper()}_KEY={token}")
PY
fi
source "$S/keys.env"
docker rm -f e2e-postgrest >/dev/null 2>&1 || true
docker run -d --name e2e-postgrest --network host -e PGRST_DB_URI="postgres://authenticator:authpw@127.0.0.1:54329/postgres" \
  -e PGRST_DB_SCHEMAS=public -e PGRST_DB_ANON_ROLE=anon -e PGRST_JWT_SECRET="$JWT_SECRET" -e PGRST_SERVER_PORT=3001 \
  postgrest/postgrest:v16.5 >/dev/null
pgrep -f e2e_feeds/gateway.py >/dev/null || nohup ../../.venv/bin/python "$PWD/gateway.py" > "$S/gateway.log" 2>&1 &
echo "local stack up under $S"
