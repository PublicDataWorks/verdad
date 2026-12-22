# Feed ingestion end-to-end check

Runs the feed ingestion stack (VER-521 to VER-529) as one system on a throwaway local copy of the database. It
touches nothing outside the machine: no production Supabase, R2, Prefect, YouTube or Gemini.

```bash
sudo bash scripts/e2e_feeds/run.sh      # about 2 minutes; prints PASS/FAIL per check, writes evidence.json
```

`run.sh` calls `setup.sh` (Postgres 16 with pgvector and pg_cron on :54329, PostgREST 16.5 in Docker behind a
`/rest/v1` gateway on :54321, fresh JWT keys), `rebuild_db.sh` (Supabase roles and stubs from
`supabase_stubs.sql`, then every file in `supabase/migrations/` in order), `feed_server.py` (a YouTube-format Atom
feed, a podcast RSS feed with ETag, and generated audio on :8765), `moto_server` as the R2 stand-in on :54322,
and finally `run_local.py`.

`run_local.py` calls the real code: the admin RPCs over PostgREST with user JWTs, `poll_source`, the
`feed_downloader` flow (yt-dlp, requests, ffmpeg, boto3), `sweep_stuck_feed_items`, `backfill_source`,
`get_source_stats` and Stage 1's `fetch_a_new_audio_file_and_reserve_it`. Each step checks what the database and
the bucket hold afterwards.

## What it covers

| Area | Checks |
| ---- | ------ |
| Admin RPCs (VER-529) | non-admin and anonymous refused; admin adds a podcast and a YouTube channel; duplicate and malformed id refused; pause flips `enabled`; change log has both entries with reasons |
| Poller (VER-333, VER-523) | paused source not polled; new items `new`, older than 7 days `skipped`, text-only episode ignored; second poll inserts nothing and gets 304 from the ETag; health columns written |
| Downloader (VER-522) | YouTube path through yt-dlp, podcast path through the enclosure; 65 min becomes 3 equal pieces (0, 21:40, 43:20), 10 and 5 min stay 1 piece; 64 kbps mono MP3; `recorded_at` = start + offset; bucket key and size match each `audio_files` row; 404 goes back to `new` with a retry time; re-download makes no duplicate rows; daily cap holds a source's next item |
| Stuck sweep | a download stuck for 3 h goes back to `new` |
| Backfill (VER-524) | dry run writes nothing; `--apply` requeues an episode the poller skipped |
| Source stats (VER-527) | recordings and hours per feed source for an admin; refused for a non-admin |
| Stage 1 hand-off | Stage 1's claim RPC picks a feed piece like any radio recording |

## What it does not cover

- Real YouTube and podcast hosts (bot checks, the original-language track, livestream states). The sandbox this
  was built in blocks those hosts.
- Stages 1 to 3 on the new recordings: needs `GOOGLE_GEMINI_KEY` and audio with speech.
- `pgroonga` search indexes and Supabase-only extensions, which plain Postgres lacks. No feed object uses them.
- Prefect deployments and the Fly process groups. The flows run as plain functions (`ENABLE_PREFECT_DECORATOR=false`).

## Live run (real hosts, real Gemini)

```bash
sudo -E bash scripts/e2e_feeds/live.sh   # about 5 minutes and roughly $0.20 of Gemini; writes live-evidence.json
```

`live.sh` rebuilds the same local stack, imports the prompts from `prompts/manifest.json`, and runs
`live_run.py`: an admin adds real sources through `admin_add_feed_source` (Univision 41 San Antonio, VOZ Media and
Telemundo 39 Dallas on YouTube; two Spanish podcasts), the poller reads their live feeds, one item per source is
kept `new`, the downloader fetches them, and Stages 1, 2 and 3 run on the recordings (Stage 3 on one snippet,
`LIVE_STAGE3_MAX`). It needs network access, `GOOGLE_GEMINI_KEY`, and a SearXNG on `SEARXNG_URL` (default
`http://127.0.0.1:8888`) for Stage 3, for example the `searxng/searxng` image with `json` in `search.formats`.
Stage 1 runs in transcribe-first mode unless the `STAGE1_*` variables say otherwise; `live_run.py` says why.

What the Dec 12 run showed, from a Google Cloud IP in Virginia:

- Podcasts work end to end: feed, ETag, download, one 64 kbps mono piece, Stage 1 (3 flags on a 26-minute talk
  episode), Stage 2 (3 clips), Stage 3 (analysis with web search).
- YouTube feeds work, but YouTube refuses the downloads from cloud IPs: "Sign in to confirm you're not a bot", HTTP
  403 on the audio stream, and "not available in your country" for Telemundo 39. The downloader keeps each item
  `new` with the error and a retry time, as designed. Whether the processing worker's Fly IPs fare better is not
  known; `src/scripts/probe_youtube_access.py --download` on that machine answers it (VER-521).
