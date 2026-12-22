#!/bin/bash
# Live feed ingestion check: real YouTube/podcast hosts and real Gemini, local database and bucket (live_run.py).
# Needs what run.sh needs, plus network access, GOOGLE_GEMINI_KEY, and a SearXNG for Stage 3's web search
# (SEARXNG_URL, default http://127.0.0.1:8888; see README.md). Costs a few cents of Gemini.
set -euo pipefail
cd "$(dirname "$0")/../.."
S=${E2E_DIR:-/var/tmp/verdad-e2e}
: "${GOOGLE_GEMINI_KEY:?set GOOGLE_GEMINI_KEY}"
bash scripts/e2e_feeds/setup.sh
bash scripts/e2e_feeds/rebuild_db.sh 2>&1 | grep -v NOTICE || true
echo "migration errors other than the missing pgroonga / Supabase-only extensions:"
grep ERROR "$S/migrate.log" | grep -v -E 'pgroonga|is not available' || echo "  none"
docker restart e2e-postgrest >/dev/null && sleep 2

pkill -f 'moto_server -p 54322' 2>/dev/null || true
nohup .venv/bin/moto_server -p 54322 > "$S/moto.log" 2>&1 &
sleep 2

source "$S/keys.env"
export PYTHONPATH=src ENABLE_PREFECT_DECORATOR=false
export SUPABASE_URL=http://127.0.0.1:54321 SUPABASE_KEY=$SERVICE_ROLE_KEY E2E_ANON_KEY=$ANON_KEY
export E2E_DB_URL=postgresql://postgres@127.0.0.1:54329/postgres E2E_JWT_SECRET=$JWT_SECRET
export R2_ENDPOINT_URL=http://127.0.0.1:54322 R2_ACCESS_KEY_ID=test R2_SECRET_ACCESS_KEY=test R2_BUCKET_NAME=e2e-audio
export AWS_DEFAULT_REGION=us-east-1 SEARXNG_URL=${SEARXNG_URL:-http://127.0.0.1:8888}
# Stage 1 in transcribe-first mode (docs/OPERATIONS.md, "Streamlined Stage 1"); see live_run.py for why
export STAGE1_TRANSCRIPTION_METHOD=${STAGE1_TRANSCRIPTION_METHOD:-transcribe} STAGE1_TRANSCRIBE_FIRST=${STAGE1_TRANSCRIBE_FIRST:-true}
export STAGE1_DETECTION_PASSES=${STAGE1_DETECTION_PASSES:-one} STAGE1_ANCHOR_TIMESTAMPS=${STAGE1_ANCHOR_TIMESTAMPS:-true}
export STAGE2_USE_WORD_TIMES=${STAGE2_USE_WORD_TIMES:-true}
export NO_PROXY=127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY} no_proxy=127.0.0.1,localhost${no_proxy:+,$no_proxy}

# The prompts the pipeline reads, from prompts/manifest.json, into the local prompt_versions table
PYTHONPATH=.:src .venv/bin/python src/scripts/import_prompts_to_db.py import --from-manifest 2>&1 | tail -3
.venv/bin/python scripts/e2e_feeds/live_run.py
