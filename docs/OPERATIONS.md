# Operations

Everything below is read from the repo (`fly.*.toml`, `Dockerfile.*`, `scripts/`, `src/processing_pipeline/main.py`).
Items marked **unknown** are not recorded anywhere in the repo; ask a maintainer before relying on them.

## Fly apps

| Fly app (config) | Dockerfile | Entrypoint | Process groups (`FLY_PROCESS_GROUP`) |
|---|---|---|---|
| `prefect` (`fly.prefect.toml`) | `Dockerfile.prefect` (prefecthq/prefect:3.4.24-python3.11 + supercronic + flyctl) | `server`: `scripts/start_prefect_server.sh` (port 4200, health `/api/health`); `cron`: `scripts/start_cron.sh` | `server`, `cron` |
| `processing-worker` (`fly.processing_worker.toml`) | `Dockerfile.processing_worker` (python3.12 + node22 + ffmpeg + `@google/gemini-cli@0.20.0`) | `scripts/trigger_processing_worker.sh` -> waits for `https://prefect.fly.dev/api/health` -> `python src/processing_pipeline/main.py` | `initial_disinformation_detection`, `initial_disinformation_detection_2`, `audio_clipping`, `in_depth_analysis`, `regenerate_timestamped_transcript`, `redo_main_detection`, `undo_disinformation_detection`, `undo_audio_clipping`, `analysis_review`, `analysis_review_2`, `embedding`, `feed_poller` |
| `recording-worker` (`fly.recording_worker.toml`) | `Dockerfile.recording_worker` (python:3.12-slim + ffmpeg) | `scripts/recording.sh` -> `python src/recording.py` | `max_recorder` (`recorder: max` stations, currently 34 enabled, 8 GB), `lite_recorder` (`recorder: lite`, currently 14 enabled, 6 GB) |
| `generic-recording-worker` (`fly.generic_recording_worker.toml`) | `Dockerfile.generic_recording_worker` (ubuntu + Chrome + pulseaudio) | `scripts/generic_recording.sh` -> `python src/generic_recording.py` | `radio_khot`, `radio_kisf`, `radio_krgt`, `radio_wkaq`, `radio_wado`, `radio_waqi` (one machine each; the `process_group` of each `recorder: generic` station in `config/stations.yaml`) |
| `verdad-searxng` (`fly.searxng.toml`) | `Dockerfile.searxng` (searxng/searxng:2026.9.20 + `searxng/config/settings.yml`) | image default | none; serves `https://verdad-searxng.fly.dev` used via `SEARXNG_URL` (stage 3 tools, stage 4 MCP) |
| `verdad-dev` (`fly.dev.toml`) | `Dockerfile.generic_recording_worker` | same as generic recorder | none defined. Purpose **unknown** (looks like a scratch app) |
| `verdad-server` (`server/fly.server.toml`) | `server/Dockerfile.server` | Express/TS app on port 3000 (Liveblocks auth, Resend email) | `app` |

Each process group is one Fly machine. `src/processing_pipeline/main.py` maps the group name to a Prefect flow and
calls `serve(flow.to_deployment(name=...))`, so the deployments exist only while the worker machine is running.
`initial_disinformation_detection_2` and `analysis_review_2` are second copies of the stage 1 / stage 4 workers.

## Deploying

```bash
fly deploy -c fly.processing_worker.toml      # from the repo root; same for the other root fly.*.toml files
cd server && fly deploy -c fly.server.toml    # the server app builds from server/
```

- App deploys are manual; no workflow in `.github/` runs `fly deploy`. `.github/workflows/ci.yml` runs lint + tests.
  Prompt changes are the exception: `prompts-check.yml` (PR: unit tests + manifest bump check),
  `prompt-evaluation.yml` (PR: runs `src/scripts/evaluate_prompt.py` and posts a report comment) and
  `prompts-deploy.yml` (push to `main`: `import_prompts_to_db.py import --from-manifest`). The last two start a
  one-off Machine in the `processing-worker` app via `scripts/ci/fly_prompt_job.sh`, authenticated with the
  `FLY_API_TOKEN` repository secret; see `docs/PROMPT_EVALUATION.md`.
- Secrets (`SUPABASE_*`, `R2_*`, `GOOGLE_GEMINI_KEY`, `OPENAI_API_KEY`, `SEARXNG_URL`, `SENTRY_DSN`, ...) are Fly
  secrets per app (`fly secrets list -a <app>`); their values are not in the repo. `PREFECT_API_URL` is set in each
  `fly.*.toml` `[env]` (and hard-coded as `https://prefect.fly.dev/api` in `scripts/*.sh` and `Dockerfile.prefect`).
- The Prefect API requires basic auth (VER-384, since 2026-09-18): `PREFECT_SERVER_API_AUTH_STRING` on the `prefect`
  app, and the same `user:password` as `PREFECT_API_AUTH_STRING` on `prefect` (cron scripts), `processing-worker`,
  `recording-worker` and `generic-recording-worker`. The Prefect client and CLI read it from the env; raw `curl`
  needs `-u "$PREFECT_API_AUTH_STRING"`. `GET /api/health` and `/api/ready` stay open (Fly health check). The UI
  loads and asks for the same credential. Rotating it is not zero-downtime: Prefect accepts one value, so clients
  and server disagree until all four apps carry the new one. Set it on the four apps back to back (each
  `fly secrets set` restarts that app, which orphans its runs anyway), then recreate the runs as in the restart
  gotchas below. Only the first enablement could go clients first, because a server without auth ignores the header.
- `verdad-server`'s `POST /api/liveblocks-auth` issues a room-scoped Liveblocks token (VER-385): a non-admin gets
  full access to the one snippet room it asked for, and only if that `room` is a `public.snippets.id` uuid the user
  could open (`Processed` and not in `user_hide_snippets`, the `get_snippet` rule) -- anything else answers
  `403 {"error":"Room not found"}`. A request without a `room` (the frontend's inbox
  notifications) gets a token with no room permissions, and users carrying the `admin` role in `public.user_roles`
  still get the `*` wildcard for moderation. Deploy it with `cd server && fly deploy -c fly.server.toml`.
- `verdad-server`'s `POST /api/feed-sources/resolve {"url": ...}` (VER-526) turns a pasted YouTube link (channel,
  `@handle`, `/c/`, `/user/` or video URL) or podcast feed/page URL into what `admin_add_feed_source` needs:
  `{type, platform_id, display_name, homepage_url, language, expected_hours_per_day, items_per_day, recent_items}`.
  Admins only: the bearer token is checked with Supabase Auth and the `admin` role is read from `user_roles` (the
  tables `get_roles()` reads); 401 without a valid token, 403 for non-admins. It fetches the pasted URL from the
  server, so it refuses non-http(s) URLs, non-default ports, credentials in URLs and any host that resolves to a
  private, loopback, link-local or reserved address (checked at connect time and on every redirect, at most 3),
  with an 8 s timeout and a 2 MB body cap. Errors: `400 invalid_url|blocked_url`, `422 not_found` (no channel or
  feed found), `502 upstream_error`. `FEED_RESOLVE_FIXTURES=<json>` answers every fetch from local files (local
  test stacks without internet only; never set it on Fly). Needs no new secret.
- Who has deploy rights and the Fly org/billing owner: **unknown** (org name `verdad` per CLAUDE.md).

## The 6-hourly restart cycle (`prefect` app, `cron` process)

`scripts/start_cron.sh` writes this crontab and runs it with supercronic:

```
0 */6 * * *        /app/restart_all.sh                         # every 6 hours
0 1 * * *          python3 /app/delete_flow_runs.py            # daily 01:00 UTC
7,22,37,52 * * * * python3 /app/ensure_recording_runs.py      # recording watchdog (takes the lock itself)
15 * * * *         python3 /app/check_recording_coverage.py    # hourly recording coverage monitor
```

So the restart runs at 00:00/06:00/12:00/18:00 UTC. `start_cron.sh` exports `PYTHONPATH=/app/src` (for
`stations.py`) and `RECORDING_LOCK_FILE` (default `/tmp/verdad-recording.lock`), and refuses to start without
`flock`.

### The recording lock

`restart_all.sh` and the watchdog must never overlap: the watchdog would see the runs the restart just cancelled
and start replacements while `start_recording.sh` is starting its own. Both use one lock file,
`$RECORDING_LOCK_FILE`, exported once by `start_cron.sh`; `restart_all.sh` and `ensure_recording_runs.py` fall back
to the same `/tmp/verdad-recording.lock` when it is unset (manual runs).

- `restart_all.sh` takes it with `flock(1)` (`exec 9>...; flock -w`), waiting up to `RESTART_LOCK_WAIT_SECONDS`
  (default 300) for a watchdog tick to finish, then proceeds anyway. It holds it for the whole restart and runs
  every child with fd 9 closed (`9>&-`), so a daemon left behind by flyctl cannot inherit the lock and outlive the
  script.
- `ensure_recording_runs.py` takes it itself with a non-blocking `flock(2)`. If it is held it prints
  `watchdog: restart in progress, skipping tick` and exits 0 (and still checks in OK with Sentry Crons). This
  covers a manual run during a restart too.

`scripts/restart_all.sh` does, in order (each slow step bounded with `timeout(1)` so a hung API call cannot hold
the lock forever):

1. `src/scripts/cancel_all_flows.py` (timeout 300 s): sets every Running/Pending/Scheduled flow run (paginated) to
   Cancelling, then polls until those runs leave Cancelling/Running, at most `CANCEL_WAIT_SECONDS` (default 90,
   polling every `CANCEL_POLL_INTERVAL_SECONDS`, default 5). Runs still Cancelling after that belong to dead workers
   and are forced to Cancelled. Scheduled runs are included so a Late run left behind during an outage cannot
   survive the restart next to the one `start_recording.sh` creates; the server turns Scheduled -> Cancelling
   straight into Cancelled for a run with no infrastructure (`BypassCancellingFlowRunsWithNoInfra`, reported as a
   REJECT with a Cancelled state). Every write checks the returned `OrchestrationResult`; rejected writes are
   reported, not counted as done. Before VER-424 the machines were restarted 2 s after the Cancelling write, so
   live runs got SIGTERM mid-cancellation, Prefect marked them Crashed ("Crash detected! Execution was
   aborted...") and Sentry reported each one every 6 hours.
2. `fly machine restart <id>` (timeout 120 s each) for each id in `$FLY_MACHINE_IDS` (comma-separated Fly secret
   on the `prefect` app; values **unknown**). Needs flyctl auth on that machine (`FLY_API_TOKEN`, **unknown** how it
   is provided).
3. Waits 30 s, runs `start_recording.sh` (timeout 600 s; one `prefect deployment run` per station, 54 stations),
   waits 10 s, runs `start_processing.sh` (timeout 600 s; N runs per stage: `STAGE_{1..5}_FLOW_RUNS`, defaults
   2/1/2/1/1; plus one Stage 1 GPU run per name in `GPU_WORKER_NAMES`).

`delete_flow_runs.py` deletes old cancelled flow runs in batches (`BATCH_SIZE`, `DELAY_BETWEEN_BATCHES`).

### Dead workers leave zombie and stuck runs

When a worker machine dies, Prefect does not notice. On 2026-10-09 08:11 UTC every recorder worker exited
with code 1; Fly restarted the machines, but their max/lite flow runs stayed **Running** (only the six generic
runs became Crashed) and nothing recorded until the 12:00 restart created new runs. So "the deployment has an
active run" says nothing about liveness. Likewise a run set to Cancelling whose worker is gone never finishes
cancelling: about 2050 such runs had piled up in Cancelling, which `delete_flow_runs.py` also could not clear.

The liveness signal that works is task activity: a healthy recording run starts a `capture_audio_stream` task
(then `upload_to_r2_and_clean_up`, `insert_recorded_audio_file_into_database`) at least every ~30 min, one per
1800 s chunk.

### Recording watchdog (`ensure_recording_runs.py`, VER-421)

`src/scripts/ensure_recording_runs.py` runs at :07/:22/:37/:52 and skips any tick while `restart_all.sh` holds the
recording lock (above). It reads the station list from `stations.py` (the same `"<flow name>/<code>"` list
`start_recording.sh` triggers) and for each deployment:

- Scheduled (including Late) run present: no new run is created (it would only queue behind it). One older than
  30 min means no worker is picking it up: it is logged as a warning and counted as `stuck_scheduled`, which
  fails the tick (exit 2, Sentry error event and ERROR check-in), except on a tick that just started a stopped
  worker machine. Age is counted from the run's expected start time. Before VER-429 it only logged, so on 2026-10-16
  runs sat Late for over two hours behind stopped recorder machines while every tick said `healthy=54`.
- Pending run: healthy while it has been Pending for under 10 min (by its Pending state timestamp). An older one
  is stuck (the runner that took it is gone) and is set to Cancelling with `watchdog: stuck in Pending for N min`.
- Running run that started, or whose newest task run started, within 45 min: healthy. Any other Running run is a
  zombie and is set to **Cancelling** (not forced to Crashed) with `watchdog: no task activity for N min`. The
  serve() Runner kills a flow's process only when it sees Cancelling, so if the watchdog misjudged a live run,
  Cancelling stops it; a forced Crashed state would leave it recording next to its replacement (two recorders,
  duplicate `audio_files` rows).
- Cancelling run older than 10 min: forced to Cancelled with `watchdog: stale cancellation`.
- No healthy run left: creates one with `create_flow_run_from_deployment` (does not wait for it), unless a run is
  on its way out: a zombie or stuck Pending run set to Cancelling this tick, or a Cancelling run younger than
  10 min, defers the new run to a later tick.

Recovery time follows from that: about 15 min (one tick) when a station has no run at all, and up to about 70 min
when its run is left Running as a zombie (45 min of no task activity before it is called a zombie, then one tick
in which it sits in Cancelling for the 10-min close, then the tick that closes it and starts the replacement).

Before the Prefect checks, a full tick (no `--codes` / `--close-stale-cancelling`) checks the worker **machines**
(VER-429): it lists the machines of `WATCHDOG_WORKER_APPS` (default `recording-worker,generic-recording-worker,
processing-worker`) with `fly machine list --json` and runs `fly machine start` for every machine in
`$FLY_MACHINE_IDS` (the list `restart_all.sh` restarts) that is `stopped` or `suspended` and has been for at least
`WATCHDOG_MACHINE_STOPPED_MINUTES` (default 5; a younger stop may be a deploy or a host reboot in progress; the
stop time is the machine's newest event, else `updated_at`). Each flyctl call times out after 30 s and the whole
check after 120 s (one error), so a degraded Fly API cannot hold the lock past `restart_all.sh`'s wait. A
started machine is logged, counted as `machines_started` and sent to Sentry as a **warning** (fingerprint
`["recording-watchdog", "machines", <UTC date-hour>]`); a flyctl failure is counted in `errors`; an id that is in
no listed app is logged as a warning. The check runs under the recording lock like everything else, and it runs
even when the Prefect API is unreachable. **To keep a worker machine stopped on purpose, remove its id from the
`FLY_MACHINE_IDS` secret first**, or the next tick starts it again.

After the per-station checks, a normal run (no `--codes`) sweeps **every** deployment, processing ones included,
for Cancelling runs older than 10 min and forces them to Cancelled, so the backlog drains and
`delete_flow_runs.py` can delete it. A sweep failure is logged and counted, never fatal.

Every state write checks the `OrchestrationResult` it gets back: only ACCEPT counts as done, REJECT/ABORT/WAIT is
logged with the server's reason and counted as `rejected`. Every per-station failure (including a 5xx
`PrefectHTTPStatusError` after the client's own retries) is caught, logged and counted in `errors`; one station
never stops the others. The run prints one summary line (`checked= healthy= started= zombies_cancelled=
stale_pending_cancelled= stale_cancels_closed= deferred= missing= stuck_scheduled= machines_started= rejected=
errors=`). Exit codes: 0 = clean (or skipped for the lock), 1 = Prefect API unreachable at the start (health
check), 2 = finished with errors, rejected writes or runs stuck in Scheduled.

With `SENTRY_DSN` set (and not `--dry-run`), an unreachable API or any errors/rejections send a Sentry error event
(`check=recording_watchdog`, fingerprint `["recording-watchdog", "errors", <UTC date-hour>]`), flushed with a 30 s
timeout. Full ticks (no `--codes` / `--close-stale-cancelling`) also check in with Sentry Crons (see below).

```bash
python3 /app/ensure_recording_runs.py --dry-run                 # on the cron machine: log only, no writes
python3 /app/ensure_recording_runs.py --codes "WLEL - 94.3 FM"  # just these stations (codes as in stations.yaml; skips the global sweep)
python3 /app/ensure_recording_runs.py --close-stale-cancelling  # only the global stale-Cancelling sweep
PYTHONPATH=src python src/scripts/ensure_recording_runs.py --dry-run   # from a checkout (needs PREFECT_API_*)
```

Thresholds are env vars: `WATCHDOG_SCHEDULED_STALE_MINUTES` (30), `WATCHDOG_PENDING_STALE_MINUTES` (10),
`WATCHDOG_RUNNING_IDLE_MINUTES` (45), `WATCHDOG_CANCELLING_STALE_MINUTES` (10), `WATCHDOG_CONCURRENCY` (8),
`WATCHDOG_MACHINE_STOPPED_MINUTES` (5), `WATCHDOG_WORKER_APPS`. Cron output is in `fly logs -a prefect`.

### Fly restart policy and host reboots (VER-429)

The machines that must always run use `[[restart]] policy = "always"`: both recorder machines, the six
generic recorders, the five always-on processing groups (the ones in `FLY_MACHINE_IDS`) and the prefect `cron`
machine. The on-demand processing groups (`*_2`, `redo_*`, `undo_*`, `regenerate_timestamped_transcript`) and the
Prefect server (woken by the proxy's autostart) keep Fly's default. Per Fly staff, the policy only governs
automatic recovery: `fly machine stop` still leaves a machine stopped. Fly's default is `on-failure` with 10 retries, and
on 2026-10-16 that default cost about 3 hours of recording: Fly rebooted every host ("Platform Wide Rolling Host
Reboots", 16:22 to 05:15 UTC). While the prefect-postgres host was down (20:55 to 21:10) both recorder machines and
the processing workers went down and stayed **stopped** until `restart_all.sh` restarted them at 00:05. Their
start scripts wait only for `/api/health`, which answers without the database, so `serve()` most likely failed
and exited repeatedly until the retries ran out (the machine event logs that would show it had been overwritten).
`always` restarts on every exit with no cap. The watchdog's machine check (above) is the second line of defence.
A `fly deploy` from a toml without the `[[restart]]` section would put machines back on the default, so keep it.
The `[[restart]]` block takes effect only on `fly deploy`, and the cron machine is normally shipped with
`fly machine update --image`, so a machine's live policy can differ from the toml. Check it with
`fly machine list -a <app> --json | jq '.[] | {id, restart: .config.restart}'` and set it with
`fly machine update <id> --restart always -y` (VER-429 did this for the 13 `FLY_MACHINE_IDS` machines and cron
on 2026-10-18). Under `always` a machine that can never start (a bad image, or a generic recorder whose station
was disabled in `stations.yaml` while its process group still exists) crash-loops instead of stopping after 10
tries, so disable a generic station's process group in the toml along with the yaml entry.

### Sentry Crons monitors

Both cron scripts check in with Sentry Crons when `SENTRY_DSN` is set, so Sentry alerts when a script stops
running at all (for example because the `cron` machine is down), not only when a run reports a problem. Each run
sends an in-progress check-in on start and OK or ERROR (non-zero exit) on finish; the monitors are created from
the config the check-ins carry (`sentry_sdk.crons.monitor`), all in UTC:

| Slug | Script | Schedule | Check-in margin | Max runtime |
|---|---|---|---|---|
| `recording-watchdog` | `ensure_recording_runs.py` (full ticks only) | `7,22,37,52 * * * *` | 5 min | 10 min |
| `recording-coverage` | `check_recording_coverage.py` (not `--dry-run`) | `15 * * * *` | 10 min | 10 min |

Why the full restart exists is **not documented** in the repo. Observable facts: every flow loops forever
(`repeat=True`, or `limit` for stage 1) and sleeps 60 s when idle; the stage workers `serve(..., limit=100)`; the restart is the only thing that
re-creates flow runs after a worker machine dies. Treat it as load-bearing until someone confirms otherwise.

## Recording coverage monitor (`prefect` app, `cron` process; VER-422)

`src/scripts/check_recording_coverage.py` (copied to `/app/check_recording_coverage.py` in the image) runs hourly
from the same crontab (`15 * * * * python3 /app/check_recording_coverage.py`) and sends a Sentry event, level
`error`, for each recording gap it finds in `audio_files`:

- **Fleet**: no row with `created_at` in the last `FLEET_WINDOW_MIN` minutes (default 60). One event
  (`station=fleet`); per-station alerts are suppressed while it fires and the event's `stale_stations` extra lists
  them instead.
- **Per station**: for every `enabled` station in `config/stations.yaml` (all recorders; `enabled: false` is
  ignored), the newest `recorded_at` is older than `STATION_STALE_MIN` minutes (default 90) or there is no row in
  the lookback (`COVERAGE_LOOKBACK_HOURS`, default 24). `recorded_at` is the chunk *start*, chunks are 30 minutes,
  and the 6-hourly restart drops the partial chunk, so a healthy station can be up to ~75 minutes stale at the :15
  check right after a restart, plus the couple of minutes the restart itself takes: the 90-minute threshold has
  only about 13 minutes of margin there. A station the watchdog recovers mid-cycle (a zombie can take up to ~70
  min) has a real gap, so it can raise a short per-station alert that clears on its own: the next hourly run
  finds fresh chunks and sends nothing more for it (the Sentry issue itself stays open until resolved).

Events carry tags `check=recording_coverage`, `station`, `recorder` and extras `last_recorded_at`, `gap_began`
(last chunk start + 30 min), `minutes_stale`. The fingerprint is `["recording-coverage", <station code or
"fleet">, <UTC timestamp the gap began>]`: for a station, its last chunk start + 30 min (`gap_began`); for the
fleet, the last `created_at`. That value does not move during one outage, so its hourly runs add events to the same
issue, while a new outage, even a second one on the same day, opens a new Sentry issue (and its new-issue alert). A
station with nothing in the lookback gets one extra `limit=1` query for its last row within
`COVERAGE_HISTORY_DAYS` (default 30) so the timestamp stays stable once the outage is older than the lookback; with
nothing in that window it is `unknown`.

Cost per run: one PostgREST page of `audio_files` (`recorded_at >= now - 24h`, newest first, on
`idx_audio_files_recorded_at`) when every station is healthy, since paging stops once all enabled stations have
been seen; up to ~3 pages of 1000 when a station is dead. The fleet check reads `created_at` from those rows rather
than filtering on it, because `created_at` has no index.

Secrets on the `prefect` app: `SUPABASE_URL`, `SUPABASE_KEY` (service key; the script only issues GETs, sent as `apikey` and
`Authorization: Bearer`) and `SENTRY_DSN` (the recording-worker Sentry project's DSN). Thresholds come from the env
vars above or the matching flags (`--fleet-window-min`, `--station-stale-min`, `--lookback-hours`,
`--history-days`); a non-integer env value prints a warning and uses the default. Every run prints one summary
line to the cron log (`fly logs -a prefect`) and flushes Sentry with a 30 s timeout. Exit codes: 0 = checks ran,
1 = `SUPABASE_*` missing or the query failed (also sent to Sentry when the DSN is set, fingerprint
`["recording-coverage", "monitor-error", <UTC date-hour>]`, and the Crons check-in is ERROR), 2 = `SENTRY_DSN`
missing (checks still run and print, nothing is sent).

Run it by hand without sending anything:

```bash
fly ssh console -a prefect --machine <cron machine id> -C "python3 /app/check_recording_coverage.py --dry-run"
# from a checkout, with SUPABASE_URL/SUPABASE_KEY exported (the script does not read .env):
python src/scripts/check_recording_coverage.py --dry-run --station-stale-min 60
```

## Adding or disabling a station

The station list is `config/stations.yaml` (loaded and validated by `src/stations.py`). Nothing else holds
station data: both recorders, `scripts/start_recording.sh` and the generic recorder all read that file.

1. **Edit `config/stations.yaml` and the snapshots in `tests/test_stations.py` together.** Add an entry with
   `code`, `name`, `url`, `state` and `recorder` (`max` | `lite` | `generic`), or set `enabled: false` on an
   existing one to stop recording it. `code` and `url` must be unique. The tests pin the per-recorder code
   lists, the station count, the Prefect run strings and the set of disabled stations, so `make check` fails
   until the snapshots match the YAML; update them in the same commit. Check your edit locally:

   ```bash
   PYTHONPATH=src python -m stations codes --recorder max     # what the max machine will serve
   PYTHONPATH=src python -m stations prefect-runs             # what start_recording.sh will trigger
   make check
   ```

   `code` is the Prefect deployment name and `url` determines the R2 prefix
   (`radio_<last 6 hex of sha256(url)>/`): renaming a code orphans its deployment, and changing a url moves
   where that station's audio lands.

2. **Check memory sizing** if you added a `recorder: max` station. `max_recorder` runs one ffmpeg process per
   station on a single 8 GB / 8 shared-CPU machine (`lite_recorder` is 6 GB); bump `[[vm]] memory` in
   `fly.recording_worker.toml` in the same PR if the count grows meaningfully. Prefer `lite` when unsure.

3. **A `recorder: generic` station needs more.** It also needs `process_group: radio_<slug>`, a `driver` block
   (unique PulseAudio `sink`/`source`, plus the play-button and video-element CSS selectors of its web player),
   a matching `[processes]` entry and `[[vm]]`/`[scale]` sizing in `fly.generic_recording_worker.toml`, and one
   Fly machine of its own (Chrome + PulseAudio, 2 GB each).

4. **Deploy.** Both apps that read the file:

   ```bash
   fly deploy -c fly.recording_worker.toml          # the recorders themselves
   fly deploy -c fly.prefect.toml                   # the cron image copies config/stations.yaml + src/stations.py
   fly deploy -c fly.generic_recording_worker.toml  # only for a generic station
   ```

   Deployments exist only while the worker machine runs, so the new station starts recording after the
   recording worker restarts and the next `start_recording.sh` triggers its run (at most 6 hours; run
   `/app/start_recording.sh` on the `cron` machine to do it now).

5. **Refresh the frontend filter options.** The `sources` filter comes from the `filter_options_cache`
   materialized view, which nothing refreshes automatically:

   ```sql
   select refresh_filter_options_cache();
   ```

   Until then a new station's snippets are not filterable by source (and a disabled station keeps appearing).

   The same holds for YouTube channels and podcasts: a feed appears in the Source filter only after its first
   pieces are recorded **and** the view is refreshed. Since VER-526 (`20261211150100`) each source in
   `get_filtering_options().sources` also carries `type` (`radio`, `youtube` or `podcast`, from
   `audio_files.source_id` -> `sources.type`), which the frontend uses to filter by source type.

No Supabase schema change is involved: `audio_files` stores `radio_station_name`/`radio_station_code`/
`location_state` per recording, denormalized by the recorder.

The five dead `lite` stations (WOLS, WNZK, WGSP, WYMY, KMRO) were disabled on 2026-09-24, and five `max`
stations with no audio for months (KENO, KNNR, WURN, KFUE, WDJA) on 2026-10-09 (VER-425). Both take effect only
after a deploy.

## Holding a station out of Stage 3

A station keeps recording and its clips are still flagged and cut, but some or all of them skip the Stage 3
fact-check (VER-540). Two columns on `station_priority` set it, both off by default:

- `stage3_keep_one_in = N` (2 to 16): Stage 3 runs 1 new clip in N; the rest are held.
- `stage3_hold = true`: every new clip is held.

The trigger `snippets_station_hold` gives a held clip the status `Held` when Stage 2 inserts it. No stage claims
that status, so no deploy or restart is needed. A setting acts on clips inserted after it; clips already `New` run.

```sql
-- 1 in 8 on, with the exact code (a wrong code changes 0 rows without an error). A full hold wins, so clear it:
UPDATE station_priority SET stage3_hold = false, stage3_keep_one_in = 8 WHERE radio_station_code = 'WWFE - 670 AM'
RETURNING radio_station_code, stage3_hold, stage3_keep_one_in;
-- Off: stage3_keep_one_in = NULL, stage3_hold = false. Held clips stay Held.

-- Held clips per station:
SELECT radio_station_code, count(*) FROM snippets WHERE status = 'Held' GROUP BY 1 ORDER BY 2 DESC;

-- Release, in batches by recorded_at. Each released clip costs one Stage 3 run:
UPDATE snippets SET status = 'New'
WHERE status = 'Held' AND radio_station_code = 'WWFE - 670 AM' AND recorded_at >= '...' AND recorded_at < '...';
```

- The kept clips are those whose id byte 14 modulo N is 0. The Flex hold reads byte 15, so the two do not interact.
- `Held` is not the Flex hold (`STAGE3_FLEX_HOLD`): a clip that waits for Flex is a `New` row.
- A held clip gets no repeat copy: the repeat check runs inside Stage 3.
- A released clip is scored as it enters `New`, so old clips of a tier A station run ahead of the backlog.
- Only a station with a `station_priority` row can be held. A source without a row always runs.
- Do not pass a held id to `reprocess_snippets.py --stage 4`: it sends an unanalysed clip to review.
- Rollback: settings off, release or leave the held clips, then
  `DROP TRIGGER snippets_station_hold ON snippets; DROP FUNCTION snippets_station_hold();` and
  `ALTER TABLE station_priority DROP COLUMN stage3_hold, DROP COLUMN stage3_keep_one_in;`. The enum value `Held`
  stays; Postgres cannot drop it.

## YouTube and podcast feeds

Feed sources are rows in `sources` with `type` `youtube` or `podcast` (schema: migration
`20260917034500_sources_feed_items.sql`). Radio does not use this path yet.

- **Poller** (`feed_poller` process group, deployment `Feed Poller/Feed Poller`, VER-333): one loop for every
  enabled feed source. Each cycle (60 s) it polls the sources whose `poll_interval_seconds` has passed since
  `last_polled_at`, fetches each URL in `feed_urls`, and inserts one `feed_items` row per video or episode
  (`ON CONFLICT (source_id, external_item_id) DO NOTHING`, so re-polling is free). Items published more than
  `metadata.poll_max_age_days` (default 7) before their first poll are inserted as `skipped`; history is the
  backfill's job. On success it sets `last_success_at` and resets `consecutive_failures`; on failure it
  increments them, stores `last_error`, and waits `poll_interval_seconds * 2^failures` (capped at 6 h) before
  the next try. One failing source never stops the others.
- A YouTube source has two feed URLs: `UULF<channel>` (uploads without Shorts) and `UULV<channel>` (livestream
  recordings). The native feed holds 15 entries, is not date-ordered, and has no duration
  (VER-331), so items are deduped by video id and durations come from the downloader.
- A podcast source has one feed URL (RSS 2.0 or Atom, VER-523). Each episode with an audio enclosure becomes a
  feed item: `external_item_id` = the `guid` (else the enclosure URL), `item_url` = the episode page (else the
  enclosure), `media_url` = the enclosure the downloader fetches, `duration_seconds` from `itunes:duration`.
  Episodes without audio are logged and skipped. To add one (needs a human):
  `insert into sources (type, external_id, display_name, location_state, feed_urls, enabled)
  values ('podcast', '<feed url>', '<show name>', '<state or null>', '["<feed url>"]', false);`
- **Downloader** (`feed_downloader` process group, deployment `Feed Downloader/Feed Downloader`, VER-522;
  migrations `20261211110000` and `20261211110100`). Claims one `new` item at a time with
  `fetch_a_new_feed_item_and_reserve_it` (newest first, `FOR UPDATE SKIP LOCKED`, only enabled sources, only items
  whose `next_attempt_at` has passed, only sources under their daily cap). YouTube goes through
  `yt-dlp -f "bestaudio[format_note*=original]/bestaudio"` (never the dubbed default track); podcasts fetch
  `media_url`. ffmpeg makes 64 kbps mono MP3 in equal pieces of 30 minutes or less, uploaded to
  `feeds/<type>/<code>/<feed_item_id>_<offset>.mp3` and inserted into `audio_files` with `source_id`,
  `feed_item_id` and `source_offset_seconds`; `radio_station_name` = display name and `radio_station_code` =
  `metadata.code` or the display name in capitals without spaces, so Stage 1 and 3 need no change.
  - **Daily cap**: `sources.metadata.max_hours_per_day` (default 4) hours of audio downloaded in the last 24 hours.
    A source at its cap is skipped by the claim; the downloader logs it once when the list of capped sources
    changes. An item longer than `metadata.max_item_hours` (default: the daily cap) is marked `skipped`.
  - **Retries**: a failed item goes back to `new` with `next_attempt_at` 15, then 30 min later, and to `failed`
    after 3 attempts. A livestream that has not ended goes back to `new` for an hour without using an attempt.
    "Sign in to confirm you're not a bot" pauses the loop for 10 minutes. `sweep_stuck_feed_items` (run by the
    flow hourly) requeues items left in `downloading` for 2 hours by a cancelled run.
  - A retried item never duplicates pieces: pieces already in `audio_files` for that `feed_item_id` are kept.
  - Bump `yt-dlp` in `requirements.txt` when YouTube downloads start failing; old versions break.
- **Backfill** (deployment `Feed Backfill/Feed Backfill`, served by the `feed_poller` machine, VER-524): one-time
  history for one source. Dry run by default: prints items, hours of audio, cost (with `cost_per_audio_hour` or
  `$FEED_COST_PER_AUDIO_HOUR`) and how long the daily cap needs to drain it, given what new uploads already use.
  With `apply=True` it inserts the items as `new` (and requeues items the poller had skipped for their age); the
  downloader then fetches them newest first, under the same cap. YouTube history comes from
  `yt-dlp --flat-playlist` (no player requests), stopping at the cutoff; podcasts filter their own RSS.
  `python -m processing_pipeline.feed_poller.backfill --source-id <uuid> --days 90` from `src/` does the same.
  90-day listing on Dec 11: VOZ Media 392 items / 244 h, Telemundo 39 Dallas 933 / 46 h, Univision 41 San
  Antonio 872 / 307 h. VOZ and Univision upload 2.7 and 3.4 h a day, so at the default 4 h cap a 90-day
  backfill would take months.
- Switch a source on or off with `update sources set enabled = ... where id = ...` (needs a human, like any
  production write). The poller picks it up on its next cycle.

## Source fields (`sources`, VER-528)

Migration `20261211120000` adds fields that fit radio, YouTube and podcasts. `code` is short, unique and stable:
the call sign for radio (`KABA`, `WRUM-HD2`), else the old `external_id` (`ARAB`); for feeds the display name in
capitals without spaces (`VOZMEDIA`), the same value the feed downloader writes to `audio_files.radio_station_code`.
`call_sign`, `hd_subchannel`, `frequency` and `band` are parsed from `external_id`; `platform_id` is the stream
URL (radio), channel id (YouTube) or feed URL (podcast). `status` (`candidate`, `probation`, `active`, `paused`,
`retired`) and `enabled` are kept in step by the `sources_sync_status_enabled` trigger: set `status` (with
`status_reason`) and `enabled` follows, so the recorders, poller and downloader, which read `enabled`, need no
change. `languages` and `market` start empty. `external_id` and the `audio_files` label columns are unchanged.

## Feed admin RPCs (VER-529)

Migration `20261211140000` (needs `20261211120000`) gives the admin page four RPCs. Each refuses anyone without
the `admin` role, needs a reason, and writes a row to `source_changes` (who, when, why, old and new status).

- `admin_add_feed_source(p_type, p_platform_id, p_display_name, p_reason, ...)`: YouTube by channel id (`UC` + 22
  characters; the page turns a pasted link or `@handle` into the id before calling) or podcast by feed URL. The
  source is `active` at once with `metadata.max_hours_per_day = 4`. Only PDW raises that cap, in SQL.
- `admin_suggest_radio_station(p_display_name, p_reason, ...)`: adds a radio row as `candidate`. It records
  nothing: PDW tests the stream, adds it to `config/stations.yaml` and sets it `active` with the service role.
- `admin_set_source_status(p_source_id, p_status, p_reason)`: `active`, `paused` or `retired` (remove). An admin
  cannot start a radio candidate or set `probation`.
- `get_source_changes(p_source_id)`: the log for one source, newest first.

The table has RLS on and no policies, so it is read only through `get_source_changes` or with the service role.

## Source stats (`get_source_stats()`, VER-527)

One call returns, per row of `sources`: recordings, audio hours (from file size; every recorder writes 64 kbps),
clips and clips that reached the public feed over 7 and 30 days, the last recording in the window, and for
feeds the last successful poll and failures in a row. `stopped` flags an enabled radio station with nothing
recorded in 24 hours. Recordings match a source by `audio_files.source_id`, else radio `external_id` =
`radio_station_code`. "Public" uses `snippet_reaches_public_feed()` (the `get_snippets` rule; a test keeps them
equal) and excludes hidden clips. Admins and `service_role` only.

```sql
select e->'source'->>'display_name' as source, e->>'recordings_7d' as rec_7d, e->>'audio_hours_7d' as hours_7d,
       e->>'clips_7d' as clips_7d, e->>'public_clips_7d' as public_7d, e->>'stopped' as stopped
from jsonb_array_elements(get_source_stats()) e;   -- as service_role, e.g. in the SQL editor
```

## Switching models

Every Gemini call resolves its model at call time in `src/processing_pipeline/model_config.py`, from an env var on
the `processing-worker` app. Unset or empty means today's production model, so nothing changes until a variable is
set. A value that is not a `GeminiModel` member is passed through as a plain string; a value that is not a single
model id (spaces, a swallowed `# comment`) raises `ValueError` when the call runs.

| Variable | Call sites | Default | Persisted as |
|---|---|---|---|
| `STAGE1_TRANSCRIPTION_MODEL` | Stage 1 initial (untimed) transcription | `gemini-3.5-flash-lite` | not stored |
| `STAGE1_DETECTION_MODEL` | Stage 1 initial and main detection, also in `redo_main_detection` / `regenerate_timestamped_transcript` | `gemini-3.8-flash` | not stored |
| `STAGE1_TRANSCRIPTION_METHOD` | Stage 1 timestamped transcription: `segments`, `transcribe` or `open_model` (GPU worker only, see below) | `segments` | (see `transcriptor`) |
| `STAGE1_TIMESTAMP_MODEL` | Stage 1 timestamped transcription | `gemini-3.5-flash-lite` with `segments`, `gemini-3.5-transcribe` with `transcribe` | `stage_1_llm_responses.transcriptor` |
| `STAGE1_TRANSCRIBE_FIRST` | Stage 1 flow shape: one transcription per recording supplies every transcript (needs `STAGE1_TRANSCRIPTION_METHOD=transcribe` or `open_model`) | `false` | `transcriptor` on every row |
| `STAGE1_DETECTION_PASSES` | Stage 1 detection: `two` (initial, then main when flagged) or `one` (main only, every recording; needs `STAGE1_TRANSCRIBE_FIRST=true`) | `two` | `initial_detection_result` is null with `one` |
| `STAGE1_ANCHOR_TIMESTAMPS` | Stage 1 main detection: flagged snippet times from word timestamps where the row has them | `false` | per snippet in `detection_result` |
| `STAGE1_DETECTION_CACHE` | Stage 1 main detection: the system instruction and the fixed prompt text (everything above the knowledge-base block) sit in one Gemini explicit cache per worker process (1 h TTL, rebuilt 5 min before it ends) and bill at the cached rate; the call sends only the knowledge-base block, metadata and transcript. If the cache cannot be created or Gemini refuses a call on it (a 4xx other than 408 and 429), detection runs uncached until the next rebuild; a call on it that fails another way (503, 504, 429) is redone uncached once and the cache stays on. Needs detection prompt 3.2.0 or later and a model with explicit caching (VER-482) | `false` | `detection_result.token_usage` on the Stage 1 row (`cached_content_token_count`, `detection_cache`, `attempts`); `Detection token usage: prompt=… cached=…` in the run log |
| `STAGE1_SERVICE_TIER` | Stage 1 main detection tier: `flex` makes one half-price Flex call per recording (on the detection cache when `STAGE1_DETECTION_CACHE` is on, 16 min timeout instead of 10). Any Flex API error or timeout redoes the call on standard; there is no Flex retry or pause, because a waiting call holds one file worker (`STAGE1_FILE_WORKERS`) (VER-501) | `standard` | `flex` (true or false) in `detection_result.token_usage` on the Stage 1 row, only when the tier is `flex`; `Flex detection call dropped` in the run log |
| `STAGE1_FILE_WORKERS` | Stage 1 recordings one run keeps in flight at once (GPU worker, see below) | `1` | not stored |
| `STAGE1_SKIP_SHORT_TRANSCRIPTS` | Stage 1: no detection on a recording with almost no speech (needs `STAGE1_TRANSCRIPTION_METHOD=open_model`; GPU worker env only, see below) | `false` | `detection_result.skipped` on the skipped row |
| `STAGE2_USE_WORD_TIMES` | Stage 2 clipping: cut snippets that carry `start_s`/`end_s` at millisecond precision around the words | `false` | `snippets.start_time`/`end_time`/`duration`/`recorded_at` |
| `STAGE2_CONTEXT_BEFORE_S` / `STAGE2_CONTEXT_AFTER_S` | Stage 2 padding for the word-time cut, float seconds >= 0 | the flow's `context_before_seconds` / `context_after_seconds` (90 / 60 in `main.py`) | (the clip itself) |
| `STAGE3_MAIN_MODEL` | Stage 3 analysis (tool loop); the review and feed line is 90 for `gemini-3.*`, 95 for any other model (VER-466) | `gemini-3.8-flash` | `snippets.analyzed_by` |
| `STAGE3_FALLBACK_MODEL` | Stage 3 analysis after any non-auth API error from the main model | `gemini-3.5-flash` | `snippets.analyzed_by` |
| `STAGE3_RESTRUCTURE_MODEL` | Stage 3 JSON restructuring when the analysis fails validation | `gemini-3.8-flash` | not stored |
| `STAGE3_REPEAT_DEDUP` | Stage 3 queue loop: a snippet whose Stage 1 excerpt matches a Processed original of the same station (trigram 0.85, within 7 days either way, same Stage 3 prompt version) gets that analysis copied instead of a Gemini call (VER-465). A Stage 3 prompt bump finds no sources for up to 7 days | `false` | `snippets.repeat_of` |
| `STAGE3_SERVICE_TIER` | Stage 3 main-model analysis tier: `flex` is half price but slower (up to 15 min per call). Flex calls time out after 16 min instead of 10. A Flex 429/503/timeout redoes that turn on standard (a 503 only once the `STAGE3_FLEX_RETRIES` budget is spent), and the rest of that analysis stays on standard; after 3 such turns in a row the process skips Flex for `STAGE3_FLEX_PAUSE_S`. The fallback model always runs on standard (VER-476) | `standard` | `flex_turns`/`flex_drops` in `grounding_metadata.token_usage` |
| `STAGE3_FLEX_RETRIES` | Flex retries per analysis after a Flex 503 (at capacity), 0 to 10; once spent, the next refused turn goes to standard. Within a turn the wait is 15 s, then doubles, up to 120 s. A Flex 429 or timeout is never retried on Flex | `0` | `flex_tries` per turn in `grounding_metadata.token_usage.turns`; log line `Flex at capacity; retrying` |
| `STAGE3_FLEX_PAUSE_S` | Seconds a process skips Flex after 3 Flex turns in a row went to standard | `1800` | log line `Flex dropped 3 calls in a row` |
| `STAGE3_FLEX_HOLD` | Only with `STAGE3_SERVICE_TIER=flex`: `half` or `all` makes a clip wait in the queue for Flex when Flex refuses its first call (a 503 with the `STAGE3_FLEX_RETRIES` budget spent) instead of running it at full price. The clip goes back to `New` with no Error and no change to `analysis_attempts`; that loop then claims no waiting clip for 15 min (also while `STAGE3_FLEX_PAUSE_S` runs), and waiting clips are served oldest first. `half` holds clips whose id ends in an even byte. Any other Flex error, a clip past `STAGE3_FLEX_HOLD_MAX_H`, the fallback model and by-id runs behave as without it. See "Flex hold" below before turning it on (VER-499) | `off` | `hold` (`arm`, `age_h` at claim, `capped`) in `grounding_metadata.token_usage`; log lines `Flex hold: <id> back to New`, `Flex gate closed for 15 min`, `Hold cap passed` |
| `STAGE3_FLEX_HOLD_MAX_H` | Hours after airing (`recorded_at`) past which a clip no longer waits, 1 to 19 | `16` | `hold.capped` |
| `STAGE3_PREFETCH_SOURCES` | Stage 3: one Parallel Decisions call per clip (the Stage 1 explanation as input, 0.001 USD) before the analysis; its cited sources (title, URL, excerpts) follow the audio in the first request and count as tool-returned URLs for the evidence gate. The web tools stay on. Needs the `PARALLEL_API_KEY` secret; a failed or timed-out call (20 s) leaves the clip analyzed without sources (VER-481) | `false` | `grounding_metadata.prefetched_sources` (source count; absent when the clip had none) |
| `STAGE3_PROMPT_CACHE` | Stage 3 main model: the first model call of an analysis reads the tool declarations, the system instruction and the fixed prompt (about 30k tokens) from one Gemini explicit cache and bills them at the cached rate; later calls send them inline and rely on implicit caching. With it on, the fixed prompt is its own user message on every call. All Stage 3 runs share the cache: it is found by display name (`stage3-prompt-<hash of model, system instruction, prompt and tools>`), has a 1 h TTL and is extended every 30 min by each run that uses it, so it ends within an hour of the last analysis. If the cache cannot be listed, renewed or created, or the API refuses a call on it (a 4xx other than 408/429), that call runs uncached and the run stays uncached for up to 30 min. Not used by the fallback model. Measured on `gemini-3.8-flash`: two full analyses on standard, and one first call on Flex, which accepted the cache (4 Dec 2026); Gemini 4 models cache implicitly across requests and do not need it (VER-493) | `false` | `cached_content_token_count` of the first entry in `grounding_metadata.token_usage.turns`; log line `Stage 3 prompt cache created` |
| `STAGE4_RESEARCHER_MODEL` | Stage 4 `kb_researcher` and `web_researcher` | `gemini-3.8-flash` | not stored |
| `STAGE4_REVIEWER_MODEL` | Stage 4 `analysis_reviewer` | `gemini-3.8-flash` | `snippets.reviewed_by` |
| `STAGE4_REVIEWER_THINKING` | Stage 4 `analysis_reviewer` thinking level (`minimal`/`low`/`medium`/`high`); 3.x defaults to `high`, whose thoughts count against the agent's 16k output cap and truncated review JSON | `medium` on Gemini 3.x, the model default on 2.5, nothing on Gemma | not stored |
| `STAGE4_REVIEWER_SERVICE_TIER` | Stage 4 `analysis_reviewer` tier: `flex` is half price but slower (up to 15 min per call, timeout 16 min). A Flex 429/503/timeout redoes the call on standard (a 503 only once the `STAGE4_REVIEWER_FLEX_RETRIES` budget is spent). The researcher agents stay on standard | `standard` | `flex_turns`/`flex_drops`/`flex_tries` in `grounding_metadata.stage_4_token_usage` (`total` and `by_agent.analysis_reviewer`) |
| `STAGE4_REVIEWER_FLEX_RETRIES` | Flex retries per reviewer call after a Flex 503 (at capacity), 0 to 10. The wait is 15 s, then doubles, up to 120 s. A Flex 429 or timeout is never retried on Flex | `0` | `flex_tries`; log line `Flex at capacity; retrying` |
| `STAGE4_KB_WRITER_MODEL` | Stage 4 `kb_updater` (off: `KB_UPDATER_ENABLED = False`) | `gemini-3.8-flash` | `kb_entries.created_by_model` |

```bash
fly secrets set -a processing-worker STAGE1_TRANSCRIPTION_MODEL=gemini-3.5-flash-lite \
    STAGE1_DETECTION_MODEL=gemini-3.5-flash-lite STAGE1_TRANSCRIPTION_METHOD=transcribe
fly secrets unset -a processing-worker STAGE1_TRANSCRIPTION_MODEL STAGE1_DETECTION_MODEL STAGE1_TRANSCRIPTION_METHOD  # back
```

Any variable left unset stays on its default. No default names `gemini-2.5-pro` or `gemini-2.5-flash`: Google
routes requests for them to other models from December 1, 2026 (VER-486). When moving every call to another model,
set every row of the table, including `STAGE3_RESTRUCTURE_MODEL`, which is easy to miss because it only runs when an
analysis fails validation.

`fly secrets set` restarts the app's machines, which orphans in-flight runs and leaves the workers idle until runs
are recreated (see "Workers idle after any deploy" in the gotchas below). The variables apply to every process group of the app, so the second Stage 1 and Stage 4 workers
switch together with the first.

**Flex hold (VER-499).** Order: apply migration `20261208100000_stage3_flex_hold_claim.sql` in one request and
record it, deploy the code with `STAGE3_FLEX_HOLD` unset, then `fly secrets set -a processing-worker
STAGE3_FLEX_HOLD=half`, recreate the runs (`scripts/start_processing.sh`) and check that every Stage 3 run claims
clips. With the setting on and the migration missing, every claim fails and the Stage 3 loops stop. Rollback:
`fly secrets unset -a processing-worker STAGE3_FLEX_HOLD` and recreate the runs; waiting clips are plain `New` rows
and run at once. To also restore the old function, follow the migration header: drop the four-argument signature
first, because two signatures make every claim fail. A repeat copy carries its source's `token_usage`, so read
`hold` only on rows with `repeat_of IS NULL`.

**Thinking config.** Call sites state a 2.5-style thinking budget and `thinking_config()` sends what the model accepts:
the budget on Gemini 2.x (2.5 Pro gets at least 128, since it cannot turn thinking off); on Gemini 3.x a
`thinking_level` instead, because 3.x rejects `thinking_budget` with 400 INVALID_ARGUMENT (budget 0 = `minimal`,
or `low` on 3.8 Flash, which rejects `minimal`; up to 1024 = `low`, up to 4096 = `medium`, more = `high`); nothing at
all on Gemma, which rejects any thinking config.

**Model limits to check before switching.** Gemma 4 rejects audio input, so it can only take the text-only calls
(`STAGE1_DETECTION_MODEL`, `STAGE3_RESTRUCTURE_MODEL`, the Stage 4 agents), never `STAGE1_TRANSCRIPTION_MODEL`,
`STAGE1_TIMESTAMP_MODEL` or the Stage 3 analysis. Stage 3 falls back to `STAGE3_FALLBACK_MODEL` on any 4xx other
than 401/403, so a main model that rejects a request shows up only as `analyzed_by` = the fallback model.

**The `transcribe` method** (`stage_1/transcribe_executor.py`) replaces 90 inline 20 s clips per recording with one
request: the mp3 goes up through the Files API and `gemini-3.5-transcribe` is called on the interactions endpoint
(`POST /v1beta/interactions`, verbatim mode, word timestamps; `generate_content` returns no timestamps). The API
caps a timestamped request at 30 minutes, so a recording longer than 1799.5 s is cut to its first 1799 s with
`ffmpeg -c copy` (the last second of a 30 min recording is not transcribed). Words are placed in 20 s windows by
start time and written in the segments method's exact `[MM:SS] text` format, one line per window from `00:00`, an
empty window being `[MM:SS] ` as before, so main detection, Stage 2 clipping and the detection prompt are unchanged;
word timestamps past the end of the audio go into the last window. The timestamped-transcription prompt in
`prompt_versions` is not used by this method. 429/5xx and dropped connections are retried after 30, 60 and 120 s,
then the task's own Prefect retries apply; any other HTTP error fails the audio file with the response text.

**Streamlined Stage 1** (`STAGE1_TRANSCRIBE_FIRST`, `STAGE1_DETECTION_PASSES`, `STAGE1_ANCHOR_TIMESTAMPS`; all off by
default). With `STAGE1_TRANSCRIBE_FIRST=true`, `process_audio_file` calls Transcribe once at the start and derives
every transcript from that one response (`TranscribeResult`): its plain text is `initial_transcription` (KB retrieval
and initial detection read it), and its `[MM:SS]` view feeds main detection. Skipped: the whole-file upload to
`STAGE1_TRANSCRIPTION_MODEL` (the untimed pass) and, for flagged recordings, the second audio call. Stored:
`transcriptor` = the Transcribe model on every row (today it is null when nothing is flagged);
`timestamped_transcription` = `{"timestamped_transcription": "[MM:SS] ...", "words": [{"text", "start", "end",
"speaker"}]}` on rows that ran main detection (null otherwise, as today; about 3,400 words per 30 min file);
`transcription_prompt_version_id` = null, since Transcribe takes no prompt. `STAGE1_DETECTION_PASSES=one` drops initial
detection and runs main detection on every recording (`initial_detection_result` null), one text call per file
instead of one or two; note that `redo_main_detection` still skips rows whose `initial_detection_result` has no
flags, so it does not redo single-pass rows. `STAGE1_ANCHOR_TIMESTAMPS=true` matches each flagged snippet's
`transcription` against the stored words (`stage_1/anchor.py`; normalized tokens, `difflib`, accepted at a match
score of 0.6 or more and within 60 s of the model's window) and writes `start_time`/`end_time` as whole-second MM:SS
(start rounded down, end up), plus `start_s`, `end_s`, `anchor_score`, `anchor_status` and the model's originals in
`llm_start_time`/`llm_end_time`; a rejected match keeps the model's times. Unless `STAGE2_USE_WORD_TIMES` is on
(see below), Stage 2 is unchanged except that it now clamps an end past the audio (word ends can land at 1800 s on a
file trimmed to 1799 s) instead of failing the response, so the 90 s / 60 s padding and the "position inside the clip" meaning of `snippets.start_time` hold. The
flow checks the combination at start: `STAGE1_TRANSCRIBE_FIRST=true` with the `segments` method, `open_model`
without transcribe-first, or `STAGE1_DETECTION_PASSES=one` without transcribe-first, fails the run with a `ValueError`. Transcribe is 100
requests/day on Tier 1, against about 2,400 recordings/day: do not turn transcribe-first on in production before the
quota is raised. Fully streamlined:

```bash
fly secrets set -a processing-worker STAGE1_TRANSCRIPTION_METHOD=transcribe STAGE1_TRANSCRIBE_FIRST=true \
    STAGE1_DETECTION_PASSES=one STAGE1_ANCHOR_TIMESTAMPS=true
```

**Open-model transcription on a GPU worker** (`STAGE1_TRANSCRIPTION_METHOD=open_model`, VER-446/VER-450). A
machine outside Fly with an NVIDIA GPU runs Stage 1 with open models instead of Gemini audio calls
(`stage_1/open_model_executor.py` routes, `stage_1/open_model_engines.py` holds the models). Per recording, Whisper
large-v3 votes the language over 30 s windows (windows with under 5 s of speech do not vote). Arabic goes to Cohere
Transcribe Arabic in 20 s chunks, with word times from the omniASR CTC 1B v2 forced aligner (both Apache 2.0);
everything else goes to Whisper large-v3 with the voted language forced (Silero VAD threshold 0.1,
`condition_on_previous_text=False`, word timestamps). Words are NFKC-normalized and give the same `TranscribeResult` as
the `transcribe` method, so detection, anchoring and Stage 2 are unchanged. `transcriptor` is
`faster-whisper-large-v3` or `cohere-transcribe-arabic+omniASR_CTC_1B_v2` per row. It needs transcribe-first; Stage 1
detection still calls Gemini (text only). Setup, Python 3.11 and CUDA 12:

```bash
uv venv --python 3.11 .venv
uv pip install -r requirements.txt -r requirements-gpu.txt --override requirements-gpu-overrides.txt
source .venv/bin/activate
SP=.venv/lib/python3.11/site-packages/nvidia
export LD_LIBRARY_PATH=$SP/cublas/lib:$SP/cudnn/lib   # CTranslate2 (Whisper) loads cuBLAS/cuDNN from torch's wheels
export PYTHONPATH=src STAGE1_TRANSCRIPTION_METHOD=open_model STAGE1_TRANSCRIBE_FIRST=true \
    FLY_PROCESS_GROUP=initial_disinformation_detection_gpu WORKER_NAME=hcmc-1   # plus the processing-worker secrets
python src/processing_pipeline/main.py
```

The worker serves `Stage 1: Initial Disinformation Detection GPU <WORKER_NAME>`, one run at a time, so a new
machine is a new `WORKER_NAME`. Inside that run `STAGE1_FILE_WORKERS` recordings are in flight at once (default 1):
downloads and Gemini detection overlap while every model call queues on one GPU thread. `start_processing.sh` creates one run per name in `GPU_WORKER_NAMES` (comma-separated,
on the `prefect` app next to `STAGE_{1..5}_FLOW_RUNS`; empty by default); between ticks start one with
`prefect deployment run "Stage 1: Initial Disinformation Detection/Stage 1: Initial Disinformation Detection GPU <WORKER_NAME>"`.
A run stops after 10,000 recordings, so it lasts until the next 6-hourly restart. `OPEN_MODEL_COHERE_PATH` points at a local copy of the Cohere model (default: the
Hugging Face id `CohereLabs/cohere-transcribe-arabic-07-2026`, a gated repo: it needs `HF_TOKEN` from an account
granted access). Without the GPU packages the run fails at start
with "needs requirements-gpu.txt", before it claims a recording.

**Skipping recordings with a short transcript** (`STAGE1_SKIP_SHORT_TRANSCRIPTS`, VER-495; off by default). About a
third of recordings are music with almost no speech. With the flag on, a recording skips KB retrieval and detection
(no Gemini call, no OpenAI embedding call) when its file is under 100,000 bytes, or when its plain transcript, scaled
to a full recording, is under 5,000 characters: `round(chars * 14,400,757 / file_size) < 5,000` (14,400,757 bytes =
30 min at 64 kbps; constants in `stage_1/constants.py`, rule in `is_short_transcript`). The scaling keeps a short
recording with dense speech in detection; a row with no `file_size` is always detected. On 7 days of open-model
transcripts (9 to 15 Dec 2026, 16,788 recordings) the rule covered 26.5% of recordings, which had produced 1 of
the 758 snippets at confidence 85 or more, none at 90+. The cut was measured on open-model transcripts only, so the flag
with any other `STAGE1_TRANSCRIPTION_METHOD` fails the run at start with a `ValueError`. Set it in the GPU worker's
environment only, never as a `processing-worker` Fly secret: the Fly Stage 1 process groups share those secrets, run
another method, and would fail every run. Transcription is unchanged. A skipped recording ends `Processed`, and its
Stage 1 row is `Processed` with both transcripts (the `[MM:SS]` one with its words),
`detection_prompt_version_id` = null and `detection_result` = `{"flagged_snippets": [], "skipped": {"reason":
"short_transcript", "transcript_chars", "file_size", "duration_s"}}`. So `detection_result is not null` no longer
means detection ran; `detection_prompt_version_id is not null` does. Count the skips through
`audio_files.recorded_at` (the Stage 1 table has no index on its dates):

```sql
select count(*) filter (where r.detection_result->'skipped'->>'reason' = 'short_transcript') as skipped,
       count(*) as total
from stage_1_llm_responses r join audio_files a on a.id = r.audio_file
where a.recorded_at >= now() - interval '1 day';
```

A skipped recording makes no snippet, so what the gate loses cannot be measured while it is on. To audit or reverse
it: turn the flag off on every GPU worker (environment, then restart the service), then run
`Stage 1: Undo Disinformation Detection` on the skipped recordings, about 100 ids per run (the ids travel in the
request URL). A worker that still has the flag on would skip a re-queued recording again. Undo deletes every Stage 1
row of a recording, then sets the recording back to `New`, so pick only recordings whose every Stage 1 row is a
skip row and that have no row in `snippets`. A failed run can leave recordings `Processed` with no Stage 1 row: run
it again with the same ids.
Each re-queued recording is transcribed again: 30 days of skips is about 24,600 recordings, about 10 days of one GPU
worker.

**Word-boundary clipping** (`STAGE2_USE_WORD_TIMES`, `STAGE2_CONTEXT_BEFORE_S`, `STAGE2_CONTEXT_AFTER_S`; off by
default). Without it, Stage 2 cuts from the whole-second `start_time`/`end_time` even when Stage 1 anchored the
snippet. With `STAGE2_USE_WORD_TIMES=true`, a flagged snippet with `start_s`/`end_s` is cut from
`start_s - STAGE2_CONTEXT_BEFORE_S` to `end_s + STAGE2_CONTEXT_AFTER_S` with millisecond precision, clamped to the
audio (`extract_snippet_clip_at_word_times` in `stage_2/tasks.py`); a snippet without word times (not anchored, or
from a row without words) is cut exactly as before, with the flow's padding. The stored columns keep their meaning:
`snippets.start_time`/`end_time` are positions inside the clip as whole-second MM:SS (start rounded down, so the
frontend's seek lands just before the first word; end rounded up, capped at the clip length), `duration` is the clip
length rounded to the nearest second, `recorded_at` is the recording start plus the clip offset (with milliseconds).
Unset padding variables fall back to the flow parameters, so turning the flag on alone keeps the 90 s lead-in
journalists asked for and the 60 s tail; since the anchor already wrote whole-second times, clip edges move by under a
second. A value that is not a number of seconds >= 0 marks each response `Error` with the variable named in
`error_message`. Reduce the padding only after Stage 3 has been re-evaluated on the shorter clips: Stage 3 analyzes
the clip audio itself (with the Stage 1 snippet as metadata), so less context changes its analysis and the confidence
scores that gate Stage 4, not only what reviewers hear.

```bash
fly secrets set -a processing-worker STAGE1_ANCHOR_TIMESTAMPS=true STAGE2_USE_WORD_TIMES=true
```

## Triggering one stage run against production

Deployment names are `"<flow name>/<deployment name>"` (from `main.py`; note stage 3 differs in case):

```bash
export PREFECT_API_URL=https://prefect.fly.dev/api
export PREFECT_API_AUTH_STRING=user:password   # the Fly secret value; see "Secrets" above
prefect deployment run "Stage 1: Initial Disinformation Detection/Stage 1: Initial Disinformation Detection" \
    --params '{"audio_file_id": "<uuid>", "limit": 1}'
prefect deployment run "Stage 3: In-depth Analysis/Stage 3: In-Depth Analysis" \
    --params '{"snippet_ids": ["<uuid>"], "skip_review": false, "repeat": false}'
prefect deployment run "Stage 4: Analysis Review/Stage 4: Analysis Review" \
    --params '{"snippet_ids": ["<uuid>"], "repeat": false}'
prefect deployment run "Stage 1: Undo Disinformation Detection/Stage 1: Undo Disinformation Detection" \
    --params '{"audio_file_ids": ["<uuid>"]}'
```

The matching worker machine must be up for the run to be picked up (`fly status -a processing-worker`).
For local, non-Prefect runs use `scripts/run_stage.py` (see `AGENTS.md`); it uses whatever `.env` points at and
refuses the production project unless `--allow-production` is passed.

## Gotchas learned in production (September 2026)

- **Workers idle after any deploy or `prefect` app restart.** Processing flow runs are created only by the
  6-hourly cron (00:00/06:00/12:00/18:00 UTC); a freshly deployed `serve()` has nothing to serve until then.
  Recording runs are also re-created by the watchdog within ~15 min when none exist (see "Recording watchdog"
  above). Either wait
  for the tick or create the runs yourself:

  ```bash
  API=https://prefect.fly.dev/api   # every call needs -u "$PREFECT_API_AUTH_STRING" (basic auth, VER-384)
  ID=$(curl -sS -u "$PREFECT_API_AUTH_STRING" "$API/deployments/name/Stage%203%3A%20In-depth%20Analysis/Stage%203%3A%20In-Depth%20Analysis" | jq -r .id)
  curl -sS -u "$PREFECT_API_AUTH_STRING" -X POST "$API/deployments/$ID/create_flow_run" -H 'content-type: application/json' \
      -d '{"parameters": {"repeat": true, "skip_review": false, "snippet_ids": []}}'
  ```

  Per tick the cron creates `STAGE_{1..5}_FLOW_RUNS` runs per stage (Fly secrets on the `prefect` app; production
  currently 4/1/5/1/1). Dead runs stay `Running` in the UI until the next tick cancels them; harmless.
- **`fly secrets set ... -a prefect` (or any `prefect` restart) crashes every running flow run within ~2 min**
  ("Concurrency lease renewal failed"). Do it when nothing targeted is in flight, then recreate the runs as above.
- **OOM leaves zombie runs.** When a worker machine is OOM-killed (`exit_code=137` in `fly machine status`) the
  process restarts but its Prefect runs never resume and keep showing `Running`. Check `fly logs`, not Prefect
  state. The stage 3 machine runs 4 GB for this reason (5 loop runs plus targeted by-id runs).
- **Every restart strands in-flight rows** in `Processing`/`Reviewing`. A cancelled or crashed Stage 3 run frees
  its own clip first (VER-479, migration `20261113100000`): its hook calls `release_flow_run_snippets` for
  `Processing` rows whose `claimed_by_flow_run` is the run (a by-id run resets the rows named in `snippet_ids`).
  Only a crash counts toward `snippets.analysis_attempts` (shared with the error sweep); once that is 3, the next
  crash sends the clip to `Error`, so it cannot loop.
  The pg_cron job `sweep_stuck_snippets` (hourly at :05, migration `20260917080000`) covers the rest: it puts
  rows older than 2 h back to `New` / `Ready for review`. `cron.job_run_details` shows
  the runs; `SELECT public.sweep_stuck_snippets()` by hand returns how many rows it moved. Stage 1 audio files get
  the same from `sweep_stuck_audio_files` (hourly at :35, migration `20261103120000`, VER-452): `Processing` rows
  stuck 2 h to 7 days, with no `stage_1_llm_responses` row, go back to `New`; older ones are left for a backlog
  decision. Each requeue counts in `audio_files.retry_attempts` (shared with the error sweep); at 3 the row goes to
  `Error` ("Stage 1 run died 3 times in Processing"), so a file that kills its run cannot loop. A cancelled or
  crashed Stage 1 loop run frees its own files first (VER-461, migration `20261106100000`): its hook calls
  `release_flow_run_audio_files` for rows whose `claimed_by_flow_run` is the run; rows with a Stage 1 response go
  to `Processed`, the rest to `New`, and only a crash counts toward `retry_attempts`. The sweep still covers runs
  whose serve process died with them, and also sets `Processing` rows stuck over 2 h with a Stage 1 response
  to `Processed`, at any age. Queue depth for watching the Stage 1 fleet:

  ```sql
  SELECT status, count(*), min(recorded_at), max(recorded_at) FROM public.audio_files
  WHERE status IN ('New', 'Processing') GROUP BY status;
  ```

  Stage 2 rows (`stage_1_llm_responses`) are swept by `sweep_stuck_stage_1_llm_responses` (hourly at :45, VER-504)
  once migration `20261209100000` is applied: a `Processing` row stuck 2 h to 7 days goes back to `New` and counts
  in `stage_1_llm_responses.retry_attempts`; the next time it sticks it goes to `Error` ("Stuck in Processing again
  after 1 requeue(s)"). The cap is 1 because production has one Stage 2 run, and a row that kills it (an OOM while
  decoding, for example) stops clipping until the next restart. A missing audio file (HTTP 404 from R2) does not
  end the loop: the run marks the row `Error` and goes on. Any other download failure still ends the run, so in
  an R2 outage the waiting rows stay `New` and only the row in flight is left for this sweep. A rerun clips only
  the segments that have no snippet row yet, so a partly clipped row makes no duplicate. Rows stuck over 7 days
  are never touched (a backlog decision, as for audio files); count them with:

  ```sql
  SELECT count(*), min(updated_at), max(updated_at) FROM public.stage_1_llm_responses
  WHERE status = 'Processing' AND updated_at < now() - interval '7 days';
  ```
- **Stage 3 polls `New` newest-first**, so old rows never drain on their own; reprocess them by id.
- **`Error` is otherwise terminal.** Nothing in the pipeline re-selects an `Error` row, and because transcription
  is a Stage 3 output a snippet that fails Stage 3 has no text and cannot be found by search. The function
  `public.sweep_retryable_errors(p_batch, p_max_attempts)` (migration `20260918030000`, VER-382) moves a bounded
  batch of retryable rows (fixed VER-363 `KeyError`s, Gemini 503/429/500/empty response, Stage 4 MCP session
  failures; never the deliberate `skipped_backlog_*` or `Intentionally Hidden` parks) back to `New`, or to
  `Ready for review` for `[Stage 4]` failures, incrementing `snippets.analysis_attempts` each time and giving up
  after `p_max_attempts` (default 3). **It is not scheduled by default**: `p_batch` is the Gemini-quota dial
  (VER-379). Enable with `SELECT cron.schedule('sweep_retryable_errors', '*/10 * * * *',
  $$SELECT public.sweep_retryable_errors(200)$$)`, pause with `cron.unschedule`, and run one batch by hand with
  `SELECT public.sweep_retryable_errors(50)`, which returns counts by destination. It never matches
  `[Stage 3 repeat]` rows (VER-465: the copied analysis was written but labelling failed); rerun those by id.
- **Stage 1 audio `Error`s retry from pg_cron.** `public.sweep_retryable_audio_errors(p_batch, p_max_attempts)`
  (migrations `20261001100000` + `20261001160000`, VER-417; job `sweep_retryable_audio_errors` at :25 and :55, batch
  20) moves audio files that failed Stage 1 on a Gemini 503/429/empty reply or a statement timeout back to `New`:
  recorded in the last 7 days, failed over an hour ago, no `stage_1_llm_responses` row, at most 3 times
  (`audio_files.retry_attempts`); `'NoneType' object is not subscriptable` only once, since repeats never recovered.
  "Too long" and segment-mismatch errors are deterministic and stay. Pause with
  `SELECT cron.unschedule('sweep_retryable_audio_errors')`; effect: 7-day audio `Error` count by `error_message`
  and `cron.job_run_details` for the job.
- **The 95+ Error backlog drains through Stage 3.** `public.drain_error_backlog_95(p_batch)` (migration
  `20260924100000`, VER-389) moves up to `p_batch` `Error` rows scoring 95+ and recorded since 2026-08-01 back to
  `New`, `[Stage 4]` failures included, so Stage 3 rebuilds the evidence. Each row is drained once and logged in
  `snippet_requeue_log` under batch `drain-95-<utc day>`. Not scheduled by default; schedule, yield query, pause
  and rollback are in `supabase/database/sql/cleanup_2026_09/16_drain_error_backlog_95.sql`.
- **Search hit share is recorded hourly** (VER-402, migration `20260924120000`). pg_cron job
  `record_search_hit_stats` (`7 * * * *`) writes the last full hour's Stage 3 analysis and query hit counts, plus
  Stage 4 search counts, to `public.search_hit_stats`. Only rows recorded in the last 7 days count: old reprocessed
  claims hit less for reasons unrelated to search. Rows are bucketed by `updated_at`, so a Stage 4 review, like or
  comment moves a row into that hour; a backfill is approximate. When under 60% of analyses (at least 20) have a
  hit two hours running, it posts once per streak to the webhook in Vault secret `ops_alerts_slack_webhook`; switch
  channels with `vault.update_secret`. Backfill with `SELECT public.record_search_hit_stats(h, p_alert => false)
  FROM generate_series(<from>, <to>, interval '1 hour') h`; test the alert with `p_min_share => 1.01` on the last
  hour, then re-run it with the defaults. Pause with `cron.unschedule('record_search_hit_stats')`.
- **Stage 1 stalls post to Slack** (VER-487, migrations `20261117100000`, `20261117120000`). pg_cron job `check_stage1_stall`
  (`4,19,34,49 * * * *`) looks at recordings of the last 24 h: when at least one has waited in `New` or
  `Processing` for over 60 min and none finished in 60 min, it posts once to the same `ops_alerts_slack_webhook`,
  then once more when a recording finishes again. Each stall is a row in `public.stage1_stall_alerts`. No audio
  arriving does not alert (the recording monitors own that), and the 6-hourly restart pause (about 35 min) stays
  under the line. Nothing watches the job itself: the reply from Slack is not read. Dry run
  `SELECT public.check_stage1_stall(p_alert => false)`; test the post with `SELECT public.check_stage1_stall(0, 0)`,
  the next run posts the recovery. Stop it with `SELECT cron.unschedule('check_stage1_stall')`, which deletes the job;
  resume with `SELECT cron.schedule('check_stage1_stall', '4,19,34,49 * * * *', 'SELECT public.check_stage1_stall()')`.
  Remove it all with the unschedule, then `DROP FUNCTION public.check_stage1_stall(integer, integer, boolean)` and
  `DROP TABLE public.stage1_stall_alerts`; to drop only the ❌ prefix, re-run the function from `20261117100000`.
- **`cron.job_run_details` keeps 7 days.** pg_cron job `prune_cron_job_run_details` (`20 3 * * *`, VER-410,
  migration `20260925100000`) deletes older runs, and failed runs with no end time by their start time; pg_cron
  never prunes on its own.
- **Feed search uses only the 8 `idx_snippets_ua_*` PGroonga indexes**; the accent-sensitive ones were dropped
  2026-09-28 (VER-414, migration `20260928100000`). PGroonga files (`pgrn.*`) count in `pg_database_size` but not
  per relation, and a dropped index's files stay until VACUUM or `SELECT pgroonga_vacuum();`.
- **Pipeline searches run SearXNG's `general` engines only** (no category is sent). Google, DuckDuckGo and Qwant
  CAPTCHA our Fly IP and Bing returns it junk (Sep 2026), so `searxng/config/settings.yml` also puts Google News,
  Bing News, Reuters and full-text Wikipedia (`mediawiki`, en + es) in `general` (VER-411).
- **Stage 3 can fall back to Jina search** (`jina_web_search`, VER-415) when SearXNG found nothing relevant: offered
  only when the `JINA_API_KEY` secret is set, after a SearXNG search, at most once per analysis, in `no-content`
  mode (a flat 10k prepaid tokens per search; with page text one search cost ~120k). Out of tokens = the call fails
  and the analysis goes on. Token balance: the Jina API dashboard for that key. Each analysis stores
  `grounding_metadata.tool_usage` (VER-416): runs per tool, and per search tool how many cited sources it returned;
  Jina rescued the analysis when `sources_by_tool.jina_web_search > 0` and `searxng_web_search` is 0.
- **Stage 4 does not write to the knowledge base** since 2026-09-25 (VER-412): `KB_UPDATER_ENABLED`
  (`stage_4/constants.py`) is `False`, so the review pipeline runs without `kb_updater`. The KB is still read,
  but since 2026-09-28 (VER-413) it holds only the 18 analyst-written entries: every pipeline-written entry was
  deactivated in one restorable batch (`supabase/database/sql/cleanup_2026_09/17_kb_reset_pipeline_entries.sql`).
- **Transient Gemini errors are retried** (`src/processing_pipeline/gemini_retry.py`: 429/5xx and empty or
  unparseable output, waits of 30 s, 2 min, 5 min) in Stage 3 and Stage 4; the snippet only reaches `Error`
  after the fourth failure, with that message stored. Rerun those ids once the outage is over.
- **Token counts per clip** (VER-490) sit in `snippets.grounding_metadata`. Stage 3 writes `token_usage`: sums for
  the analysis model, `turns` (the counts and a `flex` flag per model turn), `restructure` (the coercion call's
  counts and model) and `flex_turns`/`flex_drops`. Stage 4 writes `stage_4_token_usage` (`total` and `by_agent`,
  last attempt only) and moves the Stage 3 record under `stage_3_verification_evidence.token_usage` (it stays only
  in `previous_analysis` when that record has no `searches_performed`). A repeat carries a copy of its source's
  counts, so sum spend with `repeat_of IS NULL`. Failed attempts are not stored; they print
  `Stage 3 attempt failed; tokens used:` or `Stage 4 attempt failed; tokens used:`. A dropped Flex call leaves no
  counts. Each turn also carries `flex_tries`, the Flex calls made for it (see `STAGE3_FLEX_RETRIES`).
- **Stage 4 reviews carry a tool record and a citation check** (VER-391) in `snippets.grounding_metadata`:
  `stage_4_tool_record` lists every `searxng_web_search` / `web_url_read` call (query or URL, status, returned URLs;
  the record's `time_range` is null since VER-392 hid that argument from the Stage 4 searcher),
  every `search_knowledge_base` call (curated entries' source URLs) and `observed_urls` (`url_key` of everything the
  tools put in front of the model); `stage_4_citation_check` lists every URL in the reviewer's visible text with
  `observed` true/false and the `unobserved` ones (neither a tool returned them nor the Stage 3 record holds them).
  `upsert_knowledge_entry` rejects an unobserved URL as a KB source. The check caps the scores at 40 with a
  `[Citation check]` note for any of its `reasons`: an unobserved article URL in the reviewer's text; an
  unobserved article URL in the web researcher's prose (`web_research_unobserved`, VER-393; recorded but not
  capped when `evidence_backed` is true, i.e. `stage_4_verification_evidence.admissible_contradicting`, VER-405);
  a fabricated /
  `verified_false` verdict with nothing retrieved in the session, i.e. no web search with results, no page read,
  no curated KB source (`retrieval`, VER-369 item 2; the Stage 3 record is the evidence gate's business, not
  this rule's). Setting `CITATION_CHECK_CAPS` (`stage_4/constants.py`, on since 2026-09-22) to `False` switches
  all three back to record-only. The check's `original_*` are the scores as received (already 40 when the
  evidence gate fired first; the gate's own `original_*` hold the pre-gate values). `evidence_gate` is stored
  only when it applied; the citation check always. To undo a period of capping, run
  `supabase/database/sql/rollback/2026-09-22_stage_4_citation_check_restore.sql`.
  `stage_4_verification_evidence` (VER-396) is the source list from the fenced `evidence` block that
  `stage_4/web_researcher` 1.1.0 writes at the end of its report, each contradicting result marked
  `url_observed_in_tools` against the tool record, plus `admissible_contradicting` (whether one of them passes
  the gate's URL and date rules) and `dropped` (entries that failed validation). The gate judges the Stage 3
  record and these results together, so a review that read a contradicting article a tool returned is not
  capped for lack of a Stage 3 source; a URL no tool returned still never counts. Rows reviewed before 1.1.0
  have no such key.
- **The web researcher's first model turn is forced to be a `searxng_web_search` call** (VER-406, `force_first_search`
  in `stage_4/agents.py`): on Flash the agent otherwise skipped the tools in about half of the reviews and narrated a
  search report from memory. After one tool answer the model chooses freely again.
- **A transient DB error on the fetch-work RPC no longer kills the stage loop** (VER-378, VER-494): statement timeout
  (`57014`), lock/deadlock, server restart (`57P01`-`57P03`), any class-08 connection error, PostgREST's own
  `PGRST000`-`PGRST002` (cannot reach Postgres / schema cache reloading after DDL) or gateway 502/503/504/520-526/530
  reads as "no work" and the loop
  retries after its 60 s sleep; before, the run failed and the stage sat idle until the next cron tick. Any other
  error (a 500 included) still fails the run. Production DDL still pushes the pipeline's queries past their
  timeout, so expect a dip while it runs.
- **A failed `Error` status write no longer kills the stage loop** (VER-503): when an item fails and the `Error`
  write fails too (a Supabase outage longer than one call), the handler logs `Could not mark ... as Error` (Stage 5:
  `Could not save the Error row`) and the loop goes on. The item keeps its in-flight status: the hourly stuck sweeps
  pick up a Stage 1 file and a Stage 3 or 4 clip, Stage 5 fetches the snippet again (no embedding row was saved),
  and a Stage 2 `stage_1_llm_responses` row stays `Processing` until its own sweep requeues it (VER-504, above).
- **Gemini quota**: about 2,800 stage 3 analyses per day at the current tier, reset 07:00 UTC (midnight PT).
  5 loop runs already use most of it; `429 RESOURCE_EXHAUSTED` errors need a requeue after the reset.
- **PostgREST statement timeout is 2 min**: big counts/updates time out through the API; use the Supabase SQL
  editor (or `psql`). Targeted reprocessing of many ids: `src/scripts/reprocess_snippets.py`.
- **Run `src/scripts/*` against production from a one-off machine** with the current image
  (`fly machines list -a processing-worker --json | jq -r '.[0].config.image'`) and inherited secrets:

  ```bash
  fly machine run <image> -a processing-worker -r sjc --detach --restart no \
      --vm-memory 1024 --metadata prompt_job=<tag> --entrypoint bash -- -c "cd /app && python src/scripts/<script>.py"
  fly logs -m <machine id> --no-tail; fly machine destroy <machine id> --force
  ```
- The Prefect API and UI (`https://prefect.fly.dev`) sit behind basic auth (`PREFECT_API_AUTH_STRING`, VER-384);
  the only anonymous endpoints are `GET /api/health` and `/api/ready`.

## Database schema and migrations

`supabase/migrations/` is the only place schema changes belong. It holds the baseline, one comment-only placeholder
per version production has already applied (29), and `applied_versions.txt`.

- **`20260915000000_baseline_public_schema.sql`** is a generated snapshot of the live `public` and `profiles`
  schemas (33 tables, 1 materialized view, 3 enums, 54 functions, 22 triggers, 59 non-constraint indexes, RLS
  on all 33 tables, 16 policies, grants and comments; regenerated 2026-09-17 before it was marked applied). It was produced by `scripts/dump_schema_baseline.py`, which
  only runs `SELECT`s against the catalog through the Supabase Management API. **It has never been executed
  against production** - production already has every object in it, and the file refuses to run where
  `public.snippets` exists. It is the only file up to its version with SQL in it, so a fresh database
  (`supabase start`, `supabase db reset`) is built from it alone, and it is the reference for what runs in
  production.
- The 29 comment-only files are placeholders for the versions in `supabase_migrations.schema_migrations`: 24 whose
  SQL never landed in git, plus the 2024 `remote_schema` dump and the four bare-date `20260129_*` files (renamed to
  the 14-digit versions the database recorded) whose bodies the baseline supersedes; git history keeps them. They
  exist so `supabase migration list` lines up, and `tests/test_migrations.py` asserts they stay comment-only.
- `applied_versions.txt` is `supabase_migrations.schema_migrations` as of the date in its header; the tests check
  that every manifest version has a file and that files up to the baseline are in the manifest (newer files are
  pending until applied and repaired). `make migrations-manifest` refreshes it and `make baseline-check` regenerates the
  baseline and diffs it against the committed file (both need `SUPABASE_ACCESS_TOKEN`).
- What the baseline does not carry: object ownership, `ALTER DEFAULT PRIVILEGES`, `REVOKE`s, column-level grants,
  and grants to roles other than `anon`, `authenticated` and `service_role`. On a rebuilt database the 31
  `SECURITY DEFINER` functions therefore run as whoever applied the migration, not necessarily production's owner.
- `supabase/database/sql/` is historical hand-applied SQL, not migrations - see the README in that directory.

### Rules for new migrations

- One file per change in `supabase/migrations/`, named `YYYYMMDDHHMMSS_short_name.sql` with a **full 14-digit
  timestamp**. Never a bare date: `supabase` parses the leading digits as the version, so `20260914_a.sql` and
  `20260914_b.sql` are both version `20260914` and `supabase db push` fails on the `schema_migrations` primary
  key after the first one. Open PR #73 still uses bare dates.
- Date the file after the baseline (`20260915000000`), so it sorts after it.
- If you apply SQL by hand (SQL editor, dashboard, MCP), still commit the file, and then tell the database it
  is done: `supabase migration repair --linked --status applied <version>`. Skipping that is how the repo ended
  up with 28 remote-only versions.
- `CREATE INDEX CONCURRENTLY` cannot run inside a transaction, so it cannot run under `supabase db push`. Keep
  such statements in their own file, apply them by hand, and `migration repair --status applied` afterwards.
- Never edit a migration that has been applied; write a new one.

### Feed sources in the frontend (VER-526)

- `20261211150000_get_snippet_sources.sql`: `get_snippet_sources(p_snippet_ids uuid[])` (at most 200 ids) returns
  `{<snippet id>: {source_type, source_name, source_code, original_url, original_offset_seconds, item_title,
  published_at}}` for the snippet card's source line and its "open the original" link (YouTube `t=` link, podcast
  episode page). anon gets only snippets on the public feed line; logged-in users follow `get_snippet`. Apply it
  **after** `20261211110000_feed_downloader.sql` (#218): the function reads `audio_files.feed_item_id` and
  `source_offset_seconds` and errors on its first call until they exist.
- `20261211150100_filter_options_source_type.sql`: recreates `filter_options_cache` with a `source_type` column and
  adds `type` to each `get_filtering_options().sources` item. Independent of the feed PRs. Run
  `select refresh_filter_options_cache();` once a new feed has recorded pieces, or it is not in the Source filter.

### Human steps after a migration PR merges

Needs `SUPABASE_ACCESS_TOKEN` and the database password.

```bash
supabase link --project-ref dzujjhzgzguciwryzwlx
supabase migration list --linked                    # expect: 29 versions local = remote, baseline local-only
supabase migration repair --linked --status applied 20260915000000
supabase migration list --linked                    # expect: everything aligned, nothing local-only
supabase db diff --linked --schema public,profiles   # expect: no schema changes found (needs Docker)
```

Without Docker, `db diff` cannot build its shadow database; dump and compare instead:

```bash
supabase db dump --linked --schema public,profiles -f /tmp/live.sql
# then diff /tmp/live.sql against the baseline by object (ordering and formatting differ):
grep -E '^(CREATE|ALTER) ' /tmp/live.sql | sort > /tmp/live.objects
grep -E '^(CREATE|ALTER) ' supabase/migrations/20260915000000_baseline_public_schema.sql | sort > /tmp/base.objects
diff /tmp/live.objects /tmp/base.objects
```

If a later migration (e.g. PR #73 or `20260917034500_sources_feed_items.sql`) was applied by hand in the
meantime, `migration repair --linked --status applied` its 14-digit version too.

## Logs and monitoring

- Machine stdout/stderr: `fly logs -a processing-worker` (add `--machine <id>` for one process group; ids from
  `fly status -a <app>`). Same for `recording-worker`, `generic-recording-worker`, `prefect` (cron output lives here).
- Prefect UI: `https://prefect.fly.dev` (the `prefect` app exposes port 4200 over HTTPS). Flows use `log_prints=True`,
  so every `print()` in `src/` appears in the flow run logs. The UI asks for the `PREFECT_API_AUTH_STRING` credential.
- Sentry: `sentry_sdk.init(dsn=SENTRY_DSN)` in the three entrypoints. Project/org: **unknown**.
- Data-level health: row `status` columns (`New`, `Processing`, `Processed`, `Error`, `Ready for review`, `Reviewing`)
  on `audio_files`, `stage_1_llm_responses`, `snippets`; `error_message` holds the exception text. `snippets` also
  has `Held` (see "Holding a station out of Stage 3").
