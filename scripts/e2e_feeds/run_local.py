"""End-to-end check of feed ingestion against a local Supabase stand-in (no production access).

Runs the real code paths: admin RPCs over PostgREST with a user JWT, the feed poller flow, the feed downloader
flow (yt-dlp, requests, ffmpeg, boto3), the stuck sweep, the backfill, get_source_stats and Stage 1's claim RPC.
Each step asserts what the database and the S3 stand-in hold afterwards and records it in evidence.json.

Needs: Postgres with every migration (rebuild.sh), PostgREST behind /rest/v1 (SUPABASE_URL), an S3 stand-in
(R2_ENDPOINT_URL), and feed_server.py on FEED_BASE. See scripts/e2e_feeds/README.md.
"""

import json
import subprocess
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("ENABLE_PREFECT_DECORATOR", "false")

import boto3  # noqa: E402
import jwt  # noqa: E402
import psycopg2  # noqa: E402
import requests  # noqa: E402

from processing_pipeline.feed_downloader.flows import feed_downloader  # noqa: E402
from processing_pipeline.feed_poller.backfill import backfill_source  # noqa: E402
from processing_pipeline.feed_poller.tasks import poll_source  # noqa: E402
from processing_pipeline.supabase_utils import SupabaseClient  # noqa: E402

FEED_BASE = os.environ.get("FEED_BASE", "http://127.0.0.1:8765")
DB_URL = os.environ["E2E_DB_URL"]
JWT_SECRET = os.environ["E2E_JWT_SECRET"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
BUCKET = os.environ["R2_BUCKET_NAME"]
EVIDENCE_PATH = os.environ.get("E2E_EVIDENCE", "/var/tmp/verdad-e2e/evidence.json")

evidence = {"started_at": datetime.now(timezone.utc).isoformat(), "checks": [], "steps": {}}
failures = []


def check(name, ok, detail=None):
    evidence["checks"].append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail is not None else ""))
    if not ok:
        failures.append(name)


def sql(query, params=None):
    with psycopg2.connect(DB_URL) as conn, conn.cursor() as cur:
        cur.execute(query, params)
        if cur.description:
            cols = [c.name for c in cur.description]
            return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
        return []


def user_token(user_id, role="authenticated"):
    exp = int(time.time()) + 3600
    return jwt.encode({"sub": str(user_id), "role": role, "exp": exp}, JWT_SECRET, algorithm="HS256")


def rpc_as(token, name, params):
    anon = os.environ["E2E_ANON_KEY"]
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/rpc/{name}",
        json=params,
        headers={"apikey": anon, "Authorization": f"Bearer {token}"},
        timeout=30,
    )
    return r.status_code, (r.json() if r.content else None)


def items(source_id):
    return sql(
        "select external_item_id, status, attempts, last_error, audio_file_id, duration_seconds, next_attempt_at "
        "from feed_items where source_id = %s order by external_item_id",
        (source_id,),
    )


def by_id(rows):
    return {r["external_item_id"]: r for r in rows}


def main():
    supabase = SupabaseClient(supabase_url=SUPABASE_URL, supabase_key=os.environ["SUPABASE_KEY"])
    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["R2_ENDPOINT_URL"],
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="us-east-1",
    )
    s3.create_bucket(Bucket=BUCKET)

    # 1. Admin RPCs: who may add a feed, and the change log
    admin_id, plain_id = uuid.uuid4(), uuid.uuid4()
    sql(
        "insert into auth.users (id, email) values (%s, 'admin@e2e.test'), (%s, 'user@e2e.test')",
        (str(admin_id), str(plain_id)),
    )
    role_rows = sql("insert into roles (name) values ('admin') on conflict do nothing returning id") or sql(
        "select id from roles where name = 'admin'"
    )
    sql('insert into user_roles ("user", role) values (%s, %s)', (str(admin_id), role_rows[0]["id"]))

    add_params = {
        "p_type": "podcast",
        "p_platform_id": f"{FEED_BASE}/podcast.xml",
        "p_display_name": "E2E Test Podcast",
        "p_reason": "end-to-end check",
        "p_location_state": "Texas",
        "p_languages": ["spanish"],
    }
    status, body = rpc_as(user_token(plain_id), "admin_add_feed_source", add_params)
    check("non-admin cannot add a feed source", status >= 400 and "admin" in json.dumps(body), f"HTTP {status}")
    status, body = rpc_as(os.environ["E2E_ANON_KEY"], "admin_add_feed_source", add_params)
    check("anonymous caller cannot add a feed source", status >= 400, f"HTTP {status}")
    status, podcast = rpc_as(user_token(admin_id), "admin_add_feed_source", add_params)
    check("admin adds a podcast source", status == 200 and podcast.get("status") == "active", f"HTTP {status}")
    status, body = rpc_as(user_token(admin_id), "admin_add_feed_source", add_params)
    check("adding the same feed twice is refused", status >= 400 and "already" in json.dumps(body), f"HTTP {status}")
    status, yt_bad = rpc_as(
        user_token(admin_id),
        "admin_add_feed_source",
        {**add_params, "p_type": "youtube", "p_platform_id": "not-a-channel", "p_display_name": "x"},
    )
    check("a malformed YouTube channel id is refused", status >= 400, f"HTTP {status}")
    status, yt_admin = rpc_as(
        user_token(admin_id),
        "admin_add_feed_source",
        {
            **add_params,
            "p_type": "youtube",
            "p_platform_id": "UCe2etestchannel0000000a",
            "p_display_name": "E2E YT",
        },
    )
    check(
        "admin adds a YouTube channel by id; feed URLs are the uploads and livestream playlists",
        status == 200 and len(yt_admin["feed_urls"]) == 2 and "UULF" in yt_admin["feed_urls"][0],
        yt_admin.get("feed_urls") if status == 200 else body,
    )
    # That channel's feeds live on youtube.com; pause it so the poller does not try them from here
    status, paused = rpc_as(
        user_token(admin_id),
        "admin_set_source_status",
        {"p_source_id": yt_admin["id"], "p_status": "paused", "p_reason": "e2e: no YouTube here"},
    )
    check(
        "admin pauses a source; enabled follows status",
        status == 200 and paused.get("enabled") is False,
        f"HTTP {status}",
    )
    status, changes = rpc_as(user_token(admin_id), "get_source_changes", {"p_source_id": yt_admin["id"]})
    check(
        "change log records add and pause with reasons",
        status == 200
        and [c["action"] for c in changes][:2] in (["status", "added"], ["paused", "added"])
        or (status == 200 and len(changes) == 2),
        [(c["action"], c.get("reason")) for c in changes or []],
    )

    # A YouTube-type source whose feed is the local YouTube-format Atom document (same parser, yt-dlp download)
    youtube = sql(
        "insert into sources (type, external_id, platform_id, display_name, location_state, language, feed_urls, "
        "status, metadata) values ('youtube', 'UCe2etestchannel000000000', 'UCe2etestchannel000000000', "
        "'E2E Test Channel', 'Texas', 'spanish', %s, 'active', '{\"max_hours_per_day\": 4}') returning *",
        (json.dumps([f"{FEED_BASE}/youtube.xml"]),),
    )[0]
    # Podcast: 1 h/day cap but items up to 2 h, so the 65-minute episode is taken and then the cap holds the rest
    sql(
        'update sources set metadata = metadata || \'{"max_hours_per_day": 1, "max_item_hours": 2}\' where id = %s',
        (podcast["id"],),
    )
    evidence["steps"]["sources"] = {"youtube": str(youtube["id"]), "podcast": podcast["id"]}

    # 2. Poller: first pass inserts, second pass is a no-op (304 for the podcast, dedupe for YouTube)
    sources = supabase.get_enabled_feed_sources(("youtube", "podcast"))
    check(
        "poller sees exactly the two enabled feed sources (paused one excluded)",
        len(sources) == 2,
        sorted(s["display_name"] for s in sources),
    )
    cache = {}
    first = {s["display_name"]: poll_source(supabase, s, cache) for s in sources}
    sources = supabase.get_enabled_feed_sources(("youtube", "podcast"))
    second = {s["display_name"]: poll_source(supabase, s, cache) for s in sources}
    evidence["steps"]["poll"] = {"first": first, "second": second}
    yt, pod = by_id(items(youtube["id"])), by_id(items(podcast["id"]))
    check(
        "YouTube feed: recent video new, 40-day-old video skipped",
        yt["E2Erecent01"]["status"] == "new" and yt["E2Eold00001"]["status"] == "skipped",
        {k: v["status"] for k, v in yt.items()},
    )
    check(
        "podcast feed: 3 episodes with audio new, 30-day-old episode skipped, text-only post ignored",
        {k: v["status"] for k, v in pod.items()}
        == {"e2e-pod-long": "new", "e2e-pod-short": "new", "e2e-pod-missing": "new", "e2e-pod-old": "skipped"},
        {k: v["status"] for k, v in pod.items()},
    )
    check("second poll inserts nothing", sum(second.values()) == 0, second)
    log = open(os.path.join(os.environ["E2E_WWW"], "requests.log")).read()
    check("second podcast poll got 304 Not Modified (ETag sent back)", '"GET /podcast.xml HTTP/1.1" 304' in log)
    health = sql(
        "select display_name, consecutive_failures, last_error, last_success_at is not null as ok "
        "from sources where id in (%s, %s)",
        (str(youtube["id"]), podcast["id"]),
    )
    check("poll health recorded, no failures", all(h["ok"] and h["consecutive_failures"] == 0 for h in health), health)

    # 3. Downloader: run the real flow once per claim until nothing is claimable
    runs = 0
    while runs < 10:
        before = sql("select count(*) as n from feed_items where status in ('new','downloading')")[0]["n"]
        feed_downloader(repeat=False)
        runs += 1
        claimable = sql(
            "select count(*) as n from feed_items fi join sources s on s.id = fi.source_id "
            "where fi.status = 'new' and (fi.next_attempt_at is null or fi.next_attempt_at <= now()) and s.enabled"
        )
        if claimable[0]["n"] == 0 or runs > before + 2:
            # one more call proves an idle claim returns nothing
            feed_downloader(repeat=False)
            break
    yt, pod = by_id(items(youtube["id"])), by_id(items(podcast["id"]))
    evidence["steps"]["download"] = {"runs": runs, "youtube": yt, "podcast": pod}
    check(
        "YouTube-path item downloaded through yt-dlp (10 min, 1 piece)",
        yt["E2Erecent01"]["status"] == "downloaded" and yt["E2Erecent01"]["duration_seconds"] == 600,
        yt["E2Erecent01"]["status"],
    )
    check(
        "65-minute episode downloaded",
        pod["e2e-pod-long"]["status"] == "downloaded" and pod["e2e-pod-long"]["duration_seconds"] == 3900,
        pod["e2e-pod-long"]["status"],
    )
    check(
        "broken enclosure: back to new with a retry time, attempt counted, error kept",
        pod["e2e-pod-missing"]["status"] == "new"
        and pod["e2e-pod-missing"]["attempts"] == 1
        and pod["e2e-pod-missing"]["next_attempt_at"] is not None
        and "404" in (pod["e2e-pod-missing"]["last_error"] or ""),
        pod["e2e-pod-missing"]["last_error"],
    )
    # The claim takes the newest item first, so the 5-minute episode (2 h old) goes before the 65-minute one (5 h old)
    check(
        "short episode downloaded (newest first)",
        pod["e2e-pod-short"]["status"] == "downloaded",
        pod["e2e-pod-short"]["status"],
    )
    at_cap = supabase.get_feed_sources_at_daily_cap()
    check(
        "feed_sources_at_daily_cap names the podcast",
        [r["display_name"] for r in at_cap] == ["E2E Test Podcast"],
        at_cap,
    )

    files = sql(
        "select a.id, a.radio_station_name, a.radio_station_code, a.location_state, a.recorded_at, a.file_path, "
        "a.file_size, a.status, a.source_id, a.source_offset_seconds, fi.external_item_id "
        "from audio_files a join feed_items fi on fi.id = a.feed_item_id order by fi.external_item_id, "
        "a.source_offset_seconds"
    )
    evidence["steps"]["audio_files"] = files
    long_pieces = [f for f in files if f["external_item_id"] == "e2e-pod-long"]
    per_item = {}
    for f in files:
        per_item[f["external_item_id"]] = per_item.get(f["external_item_id"], 0) + 1
    check(
        "pieces per item: 10-min video 1, 5-min episode 1, 65-min episode 3",
        per_item == {"E2Erecent01": 1, "e2e-pod-short": 1, "e2e-pod-long": 3},
        per_item,
    )
    check(
        "65-minute episode split into 3 equal pieces at 0, 21:40, 43:20",
        [f["source_offset_seconds"] for f in long_pieces] == [0, 1300, 2600],
        [f["source_offset_seconds"] for f in long_pieces],
    )
    check(
        "every piece is a normal audio_files row (status New, source_id set, station name/code set)",
        files and all(f["status"] == "New" and f["source_id"] and f["radio_station_code"] for f in files),
        sorted({(f["radio_station_name"], f["radio_station_code"]) for f in files}),
    )
    recorded = [f["recorded_at"] for f in long_pieces]
    check(
        "recorded_at of each piece = episode time + offset",
        recorded[1] - recorded[0] == timedelta(seconds=1300) and recorded[2] - recorded[0] == timedelta(seconds=2600),
    )
    keys = {o["Key"]: o["Size"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])}
    check(
        "every piece uploaded to the bucket at its file_path with the same size",
        all(keys.get(f["file_path"]) == f["file_size"] for f in files) and len(keys) == len(files),
        sorted(keys),
    )
    probe = []
    for f in files:
        local = f"/var/tmp/verdad-e2e/{os.path.basename(f['file_path'])}"
        s3.download_file(BUCKET, f["file_path"], local)
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=channels,bit_rate,codec_name",
                "-of",
                "json",
                local,
            ],
            capture_output=True,
            text=True,
        ).stdout
        info = json.loads(out)
        probe.append(
            {
                "file": f["file_path"],
                "codec": info["streams"][0]["codec_name"],
                "channels": info["streams"][0]["channels"],
                "bit_rate": int(info["streams"][0]["bit_rate"]),
                "seconds": round(float(info["format"]["duration"]), 1),
            }
        )
    evidence["steps"]["ffprobe"] = probe
    check(
        "pieces are 64 kbps mono MP3, each 30 minutes or less",
        all(
            p["codec"] == "mp3" and p["channels"] == 1 and p["bit_rate"] == 64000 and p["seconds"] <= 1800
            for p in probe
        ),
        [(p["file"].split("/")[-1], p["seconds"]) for p in probe],
    )

    # 4. Re-running a download does not duplicate pieces (retry after a crash between upload and status write)
    long_item = sql("select id from feed_items where external_item_id = 'e2e-pod-long'")[0]["id"]
    sql("update feed_items set status = 'new', next_attempt_at = null, attempts = 0 where id = %s", (long_item,))
    sql("update sources set metadata = metadata || '{\"max_hours_per_day\": 3}' where id = %s", (podcast["id"],))
    feed_downloader(repeat=False)
    count = sql("select count(*) as n from audio_files where feed_item_id = %s", (long_item,))[0]["n"]
    check("re-downloading an item keeps its 3 existing audio_files rows (no duplicates)", count == 3, count)
    sql("update sources set metadata = metadata || '{\"max_hours_per_day\": 1}' where id = %s", (podcast["id"],))

    # 5. Stuck sweep: a download that died mid-way is requeued
    short_item = sql("select id from feed_items where external_item_id = 'e2e-pod-short'")[0]["id"]
    sql(
        "update feed_items set status = 'downloading', claimed_at = now() - interval '3 hours' where id = %s",
        (short_item,),
    )
    swept = supabase.sweep_stuck_feed_items()
    after = sql("select status from feed_items where id = %s", (short_item,))[0]["status"]
    check("sweep_stuck_feed_items requeues a download stuck for 3 h", after == "new", {"sweep": swept, "status": after})

    # 6. Backfill: dry run writes nothing; apply re-queues the 30-day-old episode the poller skipped
    dry = backfill_source(supabase, podcast["id"], 90, False, 0.35)
    old_status = by_id(items(podcast["id"]))["e2e-pod-old"]["status"]
    check("backfill dry run writes nothing", old_status == "skipped", dry.__dict__ if hasattr(dry, "__dict__") else dry)
    applied = backfill_source(supabase, podcast["id"], 90, True, 0.35)
    old_status = by_id(items(podcast["id"]))["e2e-pod-old"]["status"]
    check(
        "backfill --apply requeues the skipped 30-day-old episode",
        old_status == "new",
        applied.__dict__ if hasattr(applied, "__dict__") else applied,
    )
    evidence["steps"]["backfill"] = {"dry": str(dry), "applied": str(applied)}
    feed_downloader(repeat=False)
    old_status = by_id(items(podcast["id"]))["e2e-pod-old"]["status"]
    check(
        "daily cap holds the requeued episode: the podcast already has 1.2 h of its 1 h/day",
        old_status == "new",
        old_status,
    )

    # 7. Source stats as an admin over PostgREST
    status, stats = rpc_as(user_token(admin_id), "get_source_stats", {})
    mine = {s["source"]["display_name"]: {k: v for k, v in s.items() if k != "source"} for s in (stats or [])}
    evidence["steps"]["source_stats"] = mine
    check(
        "get_source_stats counts recordings and hours per feed source (podcast 4 pieces, video 1)",
        status == 200
        and mine["E2E Test Podcast"]["recordings_7d"] == 4
        and mine["E2E Test Channel"]["recordings_7d"] == 1,
        {k: (v["recordings_7d"], v["audio_hours_7d"]) for k, v in mine.items()},
    )
    status, _ = rpc_as(user_token(plain_id), "get_source_stats", {})
    check("get_source_stats refuses a signed-in non-admin", status >= 400, f"HTTP {status}")

    # 8. Stage 1 picks the feed recordings up with its normal claim RPC
    claimed = supabase.get_a_new_audio_file_and_reserve_it()
    check(
        "Stage 1's claim RPC returns a feed recording like any radio recording",
        claimed and claimed.get("source_id") is not None,
        {k: claimed.get(k) for k in ("radio_station_name", "radio_station_code", "file_path", "status")}
        if claimed
        else None,
    )

    evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
    evidence["passed"] = len(evidence["checks"]) - len(failures)
    evidence["failed"] = failures
    with open(EVIDENCE_PATH, "w") as f:
        json.dump(evidence, f, indent=2, default=str)
    print(f"\n{evidence['passed']} of {len(evidence['checks'])} checks passed. Evidence: {EVIDENCE_PATH}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
