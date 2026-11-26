@AGENTS.md

## Claude-specific notes

- `.claude/settings.json` runs `.claude/hooks/session-start.sh` on SessionStart (`startup|resume|fork`) in web
  sessions only: it re-links `.venv` to the venv outside the clone (`/opt/verdad/venv`), runs
  `scripts/cloud/setup.sh --core` (timeout 240 s, at most once per VM) only when the Python 3.11 venv, ffmpeg or
  `server/node_modules` is missing or stale, exports `PYTHONPATH=src` and `ENABLE_PREFECT_DECORATOR=false` (and
  `.venv/bin` on `PATH`), lists which credentials are set and prints a read-only auth probe table.
- `.claude/skills/verdad-heuristics-updater/`: use this skill for any change to disinformation categories,
  heuristics or detection prompts (`prompts/`); it knows the bilingual format and the Supabase import step.
- Use plan mode before touching `src/processing_pipeline/*/flows.py`, `supabase/migrations/`, `fly.*.toml`
  or `Dockerfile.*`; those changes affect the production topology.

## Cloud environment

Setup script, network allowlist, and the full env var table (where to get each value, scopes, risks):
`docs/CLOUD_ENVIRONMENT.md`; paste-ready variables: `docs/cloud-env.template`. Re-provision by hand with
`bash scripts/cloud/setup.sh` (idempotent, always exits 0, prints OK/FAILED per tool).

Env vars (`FLY_API_TOKEN`, `SUPABASE_ACCESS_TOKEN`, `SUPABASE_DB_URL`, `PREFECT_API_AUTH_STRING`, `SENTRY_AUTH_TOKEN`,
pipeline keys), the session-start probe table (`OK`/`DENIED`/`BLOCKED`/`SKIP`), by-hand auth checks, curl fallbacks
when `fly`/`supabase`/`psql` are missing, and the GitHub proxy note (`gh pr`/`gh issue` GraphQL is rejected; use
`gh api` REST) are all in that doc.

Safety: this environment talks to production. Be read-mostly by default (`fly status`, `fly logs`, `SELECT`s).
Confirm with a human before `fly deploy`, `fly machine destroy/restart`, `fly secrets set`, schema migrations
(`supabase db push`, files under `supabase/migrations/`), or any `DELETE`/`UPDATE` on production data.
