"""Live feed ingestion check: real YouTube and podcast hosts, real Gemini, local database and bucket.

Same local stack as run_local.py (Postgres with every migration behind PostgREST, moto as the R2 stand-in), but the
sources are real: the admin RPC adds real YouTube channels and a real podcast feed, the poller reads their live
feeds, the downloader fetches one real video and one real episode, and Stages 1, 2 and 3 run on them with the
prompts from prompts/manifest.json. Nothing is written outside this machine except Gemini calls.

To keep the Gemini spend to cents, only one item per source is left `new` after polling; the rest are set to
`skipped`. Two more YouTube channels are added only to record how the downloader handles YouTube refusing a
datacenter IP (bot check, regional block); they never reach Gemini.

Stage 1 runs in transcribe-first mode by default here (live.sh): in the Dec 12 runs the default two-pass mode with
segment transcription failed on a podcast episode that opens with an English pre-roll ad (only the ad transcribed,
or output cut off) in 6 of 7 tries, and its segment step failed with "Segment count mismatch" once the ad was cut.
Override with STAGE1_TRANSCRIPTION_METHOD=segments STAGE1_TRANSCRIBE_FIRST=false STAGE1_DETECTION_PASSES=two.

Stage 1 builds an OpenAI client for the knowledge-base lookup at flow start. The local knowledge base is empty, so
when OPENAI_API_KEY is unset this script hands Stage 1 a stand-in that returns zero vectors (no KB match, as with an
empty KB in production). Token usage of every Gemini call is summed and written to the evidence file.

Run through live.sh. Env: the run.sh variables plus GOOGLE_GEMINI_KEY and SEARXNG_URL.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone

os.environ.setdefault("ENABLE_PREFECT_DECORATOR", "false")

import boto3  # noqa: E402
import jwt  # noqa: E402
import psycopg2  # noqa: E402
import requests  # noqa: E402
from google.genai import models as genai_models  # noqa: E402

from processing_pipeline.feed_downloader.flows import feed_downloader  # noqa: E402
from processing_pipeline.feed_poller.tasks import poll_source  # noqa: E402
from processing_pipeline.supabase_utils import SupabaseClient  # noqa: E402

DB_URL = os.environ["E2E_DB_URL"]
JWT_SECRET = os.environ["E2E_JWT_SECRET"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
BUCKET = os.environ["R2_BUCKET_NAME"]
EVIDENCE_PATH = os.environ.get("E2E_EVIDENCE", "/var/tmp/verdad-e2e/live-evidence.json")

# Univision 41 San Antonio answers yt-dlp from cloud IPs; VOZ Media and Telemundo 39 Dallas did not in the
# Dec 12 probe (bot check, "not available in your country"). The podcast is a short daily Spanish news summary.
PROCESSED_SOURCES = [
    {"p_type": "youtube", "p_platform_id": "UCRE80_g2o9cF542U56GK3Rg", "p_display_name": "Univision 41 San Antonio"},
    {
        "p_type": "podcast",
        "p_platform_id": os.environ.get("LIVE_PODCAST_FEED", "https://whileyouwereoutnews.com/es/podcast.xml"),
        "p_display_name": "While You Were Out en español",
    },
    # A political talk show, so Stage 1 has something to flag and Stages 2 and 3 run on a feed recording. A news
    # summary and a 22-minute panel show gave Stage 1 nothing to flag in the Dec 12 runs.
    {
        "p_type": "podcast",
        "p_platform_id": os.environ.get("LIVE_TALK_FEED", "https://feeds.ivoox.com/feed_fg_f12406674_filtro_1.xml"),
        "p_display_name": "Mañanas en Libertad",
    },
]
REFUSAL_SOURCES = [
    {"p_type": "youtube", "p_platform_id": "UCm8RLxPfpn7r6Nuu8lKnerQ", "p_display_name": "VOZ Media"},
    {"p_type": "youtube", "p_platform_id": "UCkpysxVhIQGZ9lNJJ8iNvIw", "p_display_name": "Telemundo 39 Dallas"},
]
# Item to process per source, by external id or a piece of the title (default: the newest `new` item). An older,
# `skipped` item can be picked too; it is put back to `new` as backfill_source --apply would.
PICK = {"Mañanas en Libertad": "injerencia de Marruecos en las elecciones", **json.loads(os.environ.get("LIVE_PICK", "{}"))}

evidence = {"started_at": datetime.now(timezone.utc).isoformat(), "checks": [], "steps": {}, "gemini_usage": {}}
failures = []
usage = defaultdict(lambda: defaultdict(int))


def check(name, ok, detail=None):
    evidence["checks"].append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail is not None else ""), flush=True)
    if not ok:
        failures.append(name)


def sql(query, params=None):
    with psycopg2.connect(DB_URL) as conn, conn.cursor() as cur:
        cur.execute(query, params)
        if cur.description:
            cols = [c.name for c in cur.description]
            return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
        return []


def user_token(user_id):
    return jwt.encode(
        {"sub": str(user_id), "role": "authenticated", "exp": int(time.time()) + 3600}, JWT_SECRET, algorithm="HS256"
    )


def rpc_as(token, name, params):
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/rpc/{name}",
        json=params,
        headers={"apikey": os.environ["E2E_ANON_KEY"], "Authorization": f"Bearer {token}"},
        timeout=30,
    )
    return r.status_code, (r.json() if r.content else None)


# --- Gemini token accounting -------------------------------------------------------------------------------------


def _record(model, response):
    meta = getattr(response, "usage_metadata", None)
    if not meta:
        return
    u = usage[str(model)]
    u["calls"] += 1
    for field in ("prompt_token_count", "candidates_token_count", "thoughts_token_count", "cached_content_token_count"):
        u[field] += getattr(meta, field, None) or 0
    for detail in getattr(meta, "prompt_tokens_details", None) or []:
        u[f"prompt_{str(detail.modality).split('.')[-1].lower()}_tokens"] += detail.token_count or 0


_sync_generate = genai_models.Models.generate_content
_async_generate = genai_models.AsyncModels.generate_content


def _counting_sync(self, *args, **kwargs):
    response = _sync_generate(self, *args, **kwargs)
    _record(kwargs.get("model"), response)
    return response


async def _counting_async(self, *args, **kwargs):
    response = await _async_generate(self, *args, **kwargs)
    _record(kwargs.get("model"), response)
    return response


genai_models.Models.generate_content = _counting_sync
genai_models.AsyncModels.generate_content = _counting_async


class _ZeroEmbeddings:
    """Stand-in for OpenAI embeddings against the empty local knowledge base."""

    class embeddings:  # noqa: N801 - mirrors openai_client.embeddings.create
        @staticmethod
        def create(model, input):  # noqa: A002
            class Item:
                embedding = [1.0] + [0.0] * 3071  # search_kb_entries truncates to the first dims, so not all zero there

            class Response:
                data = [Item() for _ in input]

            return Response()


# --- steps -------------------------------------------------------------------------------------------------------


def ffprobe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,bit_rate:stream=channels,codec_name", "-of", "json",
         path],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    return {
        "duration": round(float(data["format"]["duration"]), 1),
        "bit_rate": int(data["format"]["bit_rate"]),
        "codec": data["streams"][0]["codec_name"],
        "channels": data["streams"][0]["channels"],
    }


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

    prompts = sql("select stage, sub_stage, version from prompt_versions where is_active order by stage, sub_stage")
    check("prompts from prompts/manifest.json are active in the local database", len(prompts) >= 5, len(prompts))

    # 1. An admin adds the real sources through the admin RPC
    admin_id = uuid.uuid4()
    sql("insert into auth.users (id, email) values (%s, 'admin@e2e.test')", (str(admin_id),))
    role = sql("insert into roles (name) values ('admin') on conflict do nothing returning id") or sql(
        "select id from roles where name = 'admin'"
    )
    sql('insert into user_roles ("user", role) values (%s, %s)', (str(admin_id), role[0]["id"]))
    added = {}
    for params in PROCESSED_SOURCES + REFUSAL_SOURCES:
        status, body = rpc_as(
            user_token(admin_id),
            "admin_add_feed_source",
            {**params, "p_reason": "live e2e", "p_location_state": "Texas", "p_languages": ["spanish"]},
        )
        check(f"admin adds {params['p_display_name']} ({params['p_type']})", status == 200, body if status != 200 else
              body.get("feed_urls"))
        if status == 200:
            added[params["p_display_name"]] = body
    evidence["steps"]["sources"] = added

    # 2. The poller reads the live feeds
    sources = supabase.get_enabled_feed_sources(("youtube", "podcast"))
    cache = {}
    polled = {s["display_name"]: poll_source(supabase, s, cache) for s in sources}
    second = {s["display_name"]: poll_source(supabase, s, cache) for s in supabase.get_enabled_feed_sources(
        ("youtube", "podcast"))}
    evidence["steps"]["poll"] = {"first": polled, "second": second}
    health = sql(
        "select display_name, consecutive_failures, last_error, last_success_at is not null as ok from sources "
        "where type in ('youtube', 'podcast') order by display_name"
    )
    for name in added:
        check(f"poll of the live feed for {name} inserted items", (polled.get(name) or 0) > 0, polled.get(name))
    check("second poll inserts nothing", sum(second.values()) == 0, second)
    check("poll health: every source ok, no failures", all(h["ok"] and h["consecutive_failures"] == 0 for h in health),
          health)
    item_counts = sql(
        "select s.display_name, fi.status, count(*) as n from feed_items fi join sources s on s.id = fi.source_id "
        "group by 1, 2 order by 1, 2"
    )
    evidence["steps"]["items_after_poll"] = item_counts
    print("items after poll:", [(r["display_name"], r["status"], r["n"]) for r in item_counts])

    # 3. Keep one item per source, hold back the rest
    chosen = {}
    for name, src in added.items():
        rows = sql(
            "select id, external_item_id, title, status, duration_seconds, published_at from feed_items "
            "where source_id = %s order by published_at desc",
            (src["id"],),
        )
        wanted = PICK.get(name)
        pick = next((r for r in rows if wanted and (r["external_item_id"] == wanted or wanted in (r["title"] or ""))),
                    next((r for r in rows if r["status"] == "new"), None))
        if not pick:
            continue
        chosen[name] = pick
        sql(
            "update feed_items set status = 'skipped' where source_id = %s and status = 'new' and id <> %s",
            (src["id"], pick["id"]),
        )
        sql("update feed_items set status = 'new' where id = %s", (pick["id"],))
    evidence["steps"]["chosen"] = {k: {**v, "id": str(v["id"])} for k, v in chosen.items()}
    for name, row in chosen.items():
        print(f"chosen for {name}: {row['external_item_id']} {row['title']!r}")

    # 4. The downloader takes each one
    for _ in range(len(chosen) + 2):
        feed_downloader(repeat=False)
    results = {}
    for name, row in chosen.items():
        results[name] = sql(
            "select status, attempts, last_error, duration_seconds, audio_file_id, next_attempt_at from feed_items "
            "where id = %s",
            (row["id"],),
        )[0]
    evidence["steps"]["download"] = results
    for name in [p["p_display_name"] for p in PROCESSED_SOURCES]:
        r = results.get(name, {})
        check(f"{name}: real item downloaded", r.get("status") == "downloaded", r.get("last_error") or r.get("status"))
    for name in [p["p_display_name"] for p in REFUSAL_SOURCES]:
        r = results.get(name, {})
        check(
            f"{name}: YouTube refusal handled (item stays retryable, error kept, no audio_files row)",
            r.get("status") in ("new", "failed") and r.get("last_error") and not r.get("audio_file_id"),
            {"status": r.get("status"), "attempts": r.get("attempts"), "error": (r.get("last_error") or "")[:160],
             "next_attempt_at": r.get("next_attempt_at")},
        )

    files = sql(
        "select af.id, af.file_path, af.file_size, af.recorded_at, af.status, af.radio_station_name, "
        "af.radio_station_code, af.source_id, fi.external_item_id from audio_files af "
        "join feed_items fi on fi.id = af.feed_item_id order by af.file_path"
    )
    pieces = {}
    os.makedirs("/var/tmp/verdad-e2e/live-audio", exist_ok=True)
    for f in files:
        local = os.path.join("/var/tmp/verdad-e2e/live-audio", os.path.basename(f["file_path"]))
        s3.download_file(BUCKET, f["file_path"], local)
        pieces[f["file_path"]] = {**ffprobe(local), "bytes": os.path.getsize(local), "row_bytes": f["file_size"]}
    evidence["steps"]["audio_files"] = [{**f, "id": str(f["id"])} for f in files]
    evidence["steps"]["pieces"] = pieces
    check(
        "each downloaded item became audio_files rows whose bucket object matches (size, 64 kbps mono MP3)",
        files
        and all(
            p["bytes"] == p["row_bytes"] and p["codec"] == "mp3" and p["channels"] == 1 and 60000 <= p["bit_rate"] <= 70000
            for p in pieces.values()
        ),
        pieces,
    )

    # 5. Stages 1-3 on the real recordings
    from processing_pipeline.stage_1 import flows as stage_1_flows
    from processing_pipeline.stage_1 import initial_disinformation_detection
    from processing_pipeline.stage_2 import audio_clipping
    from processing_pipeline.stage_3 import in_depth_analysis

    if not os.getenv("OPENAI_API_KEY"):
        stage_1_flows._create_openai_client = lambda: _ZeroEmbeddings()

    for f in files:
        started = time.monotonic()
        initial_disinformation_detection(audio_file_id=str(f["id"]), limit=1)
        print(f"Stage 1 on {f['file_path']}: {time.monotonic() - started:.0f} s", flush=True)
    s1 = sql(
        "select r.id, af.file_path, r.status, r.error_message, af.status as audio_status, af.error_message as af_error, "
        "jsonb_array_length(coalesce(r.initial_detection_result->'flagged_snippets', '[]')) as initial_flags, "
        "jsonb_array_length(coalesce(r.detection_result->'flagged_snippets', '[]')) as flags, "
        "length(r.initial_transcription) as transcript_chars, left(r.initial_transcription, 300) as transcript_start "
        "from audio_files af left join stage_1_llm_responses r on r.audio_file = af.id order by af.file_path"
    )
    evidence["steps"]["stage_1"] = [{**r, "id": str(r["id"]) if r["id"] else None} for r in s1]
    check(
        "Stage 1 processed every feed recording (transcript written, audio file Processed)",
        s1 and all(r["audio_status"] == "Processed" and r["transcript_chars"] for r in s1),
        [(r["file_path"], r["audio_status"], r["af_error"], r["transcript_chars"], r["initial_flags"], r["flags"])
         for r in s1],
    )

    for _ in range(len(s1) + 1):
        audio_clipping(context_before_seconds=90, context_after_seconds=60, repeat=False)
    snippets = sql(
        "select s.id, s.file_path, s.duration, s.status, s.start_time, s.end_time, af.file_path as audio_path "
        "from snippets s join audio_files af on af.id = s.audio_file order by s.file_path"
    )
    evidence["steps"]["stage_2"] = [{**s, "id": str(s["id"])} for s in snippets]
    flagged = sum(r["flags"] or 0 for r in s1)
    check(
        "Stage 2 clipped one snippet per Stage 1 flag, uploaded to the bucket",
        len(snippets) == flagged
        and all(s3.head_object(Bucket=BUCKET, Key=s["file_path"])["ContentLength"] > 0 for s in snippets),
        {"flags": flagged, "snippets": len(snippets)},
    )

    if snippets:
        # Stage 3 is most of the spend (about $0.13 a snippet with web search), so analyse LIVE_STAGE3_MAX of them
        analysed = [str(s["id"]) for s in snippets][: int(os.environ.get("LIVE_STAGE3_MAX", "1"))]
        asyncio.run(in_depth_analysis(snippet_ids=analysed, skip_review=False, repeat=False))
        s3_rows = sql(
            "select id, status, error_message, title->>'english' as title, confidence_scores->>'overall' as overall, "
            "disinformation_categories, left(summary->>'english', 400) as summary from snippets "
            "where id = any(%s::uuid[]) order by id",
            (analysed,),
        )
        evidence["steps"]["stage_3"] = [{**r, "id": str(r["id"])} for r in s3_rows]
        check(
            "Stage 3 analysed every snippet (status Processed or Ready for review, title and score written)",
            s3_rows and all(r["status"] in ("Processed", "Ready for review") and r["title"] for r in s3_rows),
            [(r["status"], r["overall"], r["title"], r["error_message"]) for r in s3_rows],
        )
    else:
        evidence["steps"]["stage_3"] = "no snippets: Stage 1 flagged nothing in these recordings"
        print("Stage 3 skipped: Stage 1 flagged nothing", flush=True)

    evidence["gemini_usage"] = {model: dict(u) for model, u in usage.items()}


if __name__ == "__main__":
    try:
        main()
    finally:
        evidence["gemini_usage"] = {model: dict(u) for model, u in usage.items()}
        evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
        evidence["failures"] = failures
        with open(EVIDENCE_PATH, "w") as fh:
            json.dump(evidence, fh, indent=2, default=str)
        print(f"\n{len(evidence['checks']) - len(failures)} of {len(evidence['checks'])} checks passed. "
              f"Evidence: {EVIDENCE_PATH}")
        print("Gemini usage:", json.dumps(evidence["gemini_usage"], indent=1))
    sys.exit(1 if failures else 0)
