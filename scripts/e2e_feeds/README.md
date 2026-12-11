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

Next step for the live run, with network and a Gemini key: point a source at one of the three Texas channels
already in production's `sources` (`UCm8RLxPfpn7r6Nuu8lKnerQ` VOZ Media, `UCkpysxVhIQGZ9lNJJ8iNvIw` Telemundo 39
Dallas, `UCRE80_g2o9cF542U56GK3Rg` Univision 41 San Antonio) and one Spanish podcast, import the prompts into
the local database with `import_prompts_to_db.py import --from-manifest`, and run
`scripts/run_stage.py --stage 1`, then 2 and 3, against the local stack.
