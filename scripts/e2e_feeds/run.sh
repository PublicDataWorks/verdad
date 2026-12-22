#!/bin/bash
# Feed ingestion end-to-end check on a throwaway local stack. Touches nothing outside this machine.
#
# Needs: Postgres 16 with pgvector and pg_cron on 127.0.0.1:54329 (trust auth), PostgREST on :3001 (docker image
# postgrest/postgrest), moto_server (pip install 'moto[server]'), ffmpeg, the repo venv. See README.md.
set -euo pipefail
cd "$(dirname "$0")/../.."
S=${E2E_DIR:-/var/tmp/verdad-e2e}
bash scripts/e2e_feeds/setup.sh
mkdir -p "$S/www"

# Fresh database with every migration in supabase/migrations
bash scripts/e2e_feeds/rebuild_db.sh 2>&1 | grep -v NOTICE || true
echo "migration errors other than the missing pgroonga / Supabase-only extensions:"
grep ERROR "$S/migrate.log" | grep -v -E 'pgroonga|is not available' || echo "  none"
docker restart e2e-postgrest >/dev/null && sleep 2

# Local feeds and audio
pkill -f feed_server.py 2>/dev/null || true
rm -f "$S/www/requests.log"
nohup .venv/bin/python scripts/e2e_feeds/feed_server.py --dir "$S/www" --port 8765 > "$S/feed_server.log" 2>&1 &
for _ in $(seq 1 60); do curl -sf -o /dev/null http://127.0.0.1:8765/podcast.xml && break; sleep 1; done

# S3 stand-in, fresh each run
pkill -f 'moto_server -p 54322' 2>/dev/null || true
nohup .venv/bin/moto_server -p 54322 > "$S/moto.log" 2>&1 &
sleep 2

source "$S/keys.env"
export PYTHONPATH=src ENABLE_PREFECT_DECORATOR=false
export SUPABASE_URL=http://127.0.0.1:54321 SUPABASE_KEY=$SERVICE_ROLE_KEY E2E_ANON_KEY=$ANON_KEY
export E2E_DB_URL=postgresql://postgres@127.0.0.1:54329/postgres E2E_JWT_SECRET=$JWT_SECRET E2E_WWW=$S/www
export R2_ENDPOINT_URL=http://127.0.0.1:54322 R2_ACCESS_KEY_ID=test R2_SECRET_ACCESS_KEY=test R2_BUCKET_NAME=e2e-audio
export AWS_DEFAULT_REGION=us-east-1
.venv/bin/python scripts/e2e_feeds/run_local.py
