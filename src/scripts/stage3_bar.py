#!/usr/bin/env python3
"""The Stage 3 bar: run baseline and candidate Stage 3 prompts side by side on clips production just finished.

Read-only on Supabase. Usage and verdict rules: docs/PROMPT_EVALUATION.md, "The Stage 3 bar".
"""

import argparse
import asyncio
import base64
import contextlib
import copy
import functools
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import aiohttp
from botocore.exceptions import ClientError
from dotenv import load_dotenv
from google import genai
from google.genai.types import Content, Part
from pydantic import ValidationError
from pydub import AudioSegment

load_dotenv()  # before the pipeline imports: web_tools reads SEARXNG_URL when it loads
# The Stage 3 helpers are Prefect tasks in production; run them as plain functions here.
os.environ["ENABLE_PREFECT_DECORATOR"] = "false"

from processing_pipeline.constants import ProcessingStatus, review_threshold  # noqa: E402
from processing_pipeline.gemini_retry import GEMINI_HTTP_OPTIONS, with_retries  # noqa: E402
from processing_pipeline.model_config import (  # noqa: E402
    STAGE3_FLEX_DEFAULTS,
    stage3_main_model,
    stage3_prefetch_sources,
    stage3_prompt_cache,
)
from processing_pipeline.stage_3 import executors, rozio, tasks, web_tools  # noqa: E402
from processing_pipeline.stage_3.models import Stage3Output  # noqa: E402
from processing_pipeline.supabase_utils import SupabaseClient  # noqa: E402
from src.scripts.evaluate_prompt import REQUIRED_ENV as EVAL_REQUIRED_ENV  # noqa: E402
from src.scripts.evaluate_prompt import (  # noqa: E402
    EvalDataSource,
    check_env,
    describe_prompt,
    estimate_cost,
    load_candidate_from_dir,
)
from src.scripts.stage3_bar_report import BASELINE, DEFAULT_RULES, PICK_LINE, mark_outages, pool, render  # noqa: E402

MAX_AGE_H, NEAR_COPY = 3.0, 0.85
ANALYSED = (ProcessingStatus.PROCESSED, ProcessingStatus.READY_FOR_REVIEW, ProcessingStatus.REVIEWING)
POLL_S, RUNS, MAX_IN_FLIGHT = 900, 2, 12
HEALTH_QUERY, PROBE_TRIES, PROBE_PAUSE_S, PROBE_FAILED = "noticias", 3, 5, "probe-failed"
# Production analyses with engines down too; bing is the one web engine that answers us, so the bar stops with it.
PAUSE_ENGINES = (PROBE_FAILED, "bing")
# Without the Parallel key every pre-fetch returns nothing, with no error.
REQUIRED_ENV = (*EVAL_REQUIRED_ENV, "PARALLEL_API_KEY")
REFUSED, ENDED_EARLY = 2, 3
STORE_RETRY_S = (30, 120, 300)
PROMPT_FIELDS = ("system_instruction", "user_prompt", "output_schema")
CACHED_INPUT_SHARE = 0.1
TEXT_WINDOW_S = 20  # Stage 1's line length
TEXT_URI = "bar://clip-transcript"
TRANSCRIPT_HEADER = (
    "## Transcript of the audio clip\n\n"
    "The audio is not attached. This is the machine transcript of the whole clip; each line starts with its time "
    "from the start of the clip.\n\n"
)


def pick_weight(snippet_id: str, prod_overall: float) -> int:
    """1 for a clip production scored at the pick line, 2 for every second clip below it, 0 for the rest."""
    if prod_overall >= PICK_LINE:
        return 1
    return 2 if int(hashlib.sha256(snippet_id.encode()).hexdigest(), 16) % 2 == 0 else 0


def too_old(recorded_at: datetime, now: datetime) -> bool:
    return now - recorded_at > timedelta(hours=MAX_AGE_H)


def _trigrams(text: str) -> set[str]:
    # Same shape as pg_trgm, which production's repeat lookup uses: lowercased words, padded.
    grams = set()
    for word in re.sub(r"[^\w]+", " ", text.lower()).split():
        padded = f"  {word} "
        grams.update(padded[i : i + 3] for i in range(len(padded) - 2))
    return grams


def is_near_copy(excerpt: str | None, picked: list[str]) -> bool:
    if not excerpt:
        return False
    grams = _trigrams(excerpt)
    for other in picked:
        other_grams = _trigrams(other)
        union = grams | other_grams
        if union and len(grams & other_grams) / len(union) >= NEAR_COPY:
            return True
    return False


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _stage3_overall(row: dict):
    # Stage 4 overwrites confidence_scores after a review and keeps Stage 3's analysis in previous_analysis.
    source = row["previous_analysis"] if isinstance(row.get("previous_analysis"), dict) else row
    return _number((source.get("confidence_scores") or {}).get("overall"))


def poll(supabase: SupabaseClient, active_prompt_id: str, seen: set[str], now: datetime) -> list[dict]:
    """Unseen clips production analysed under the active prompt in the last MAX_AGE_H, with ``prod_overall``."""
    cutoff = (now - timedelta(hours=MAX_AGE_H)).isoformat()
    response = (
        supabase.client.table("snippets")
        .select("id, recorded_at, status, confidence_scores, previous_analysis, stage_3_prompt_version_id")
        .gte("recorded_at", cutoff)
        .is_("repeat_of", "null")
        .in_("status", [status.value for status in ANALYSED])
        .eq("stage_3_prompt_version_id", active_prompt_id)
        .order("recorded_at")
        .execute()
    )
    rows = []
    for row in response.data or []:
        overall = _stage3_overall(row)
        if row["id"] not in seen and overall is not None:
            rows.append(row | {"prod_overall": overall})
    return rows


@dataclass(frozen=True)
class Arm:
    name: str
    prompt_version: dict
    text: bool = False  # the model reads the clip's Stage 1 transcript, no audio


def clip_text(words: list[dict], offset_s: float, duration_s: float) -> str:
    """The words that start inside the clip, as Stage 1's ``[MM:SS] text`` lines timed from the clip's start."""
    lines: dict[int, list[str]] = {}
    for word in words:
        at = word["start"] - offset_s
        if 0 <= at < duration_s:
            lines.setdefault(int(at // TEXT_WINDOW_S), []).append(word["text"])
    return "\n".join(
        f"[{window * TEXT_WINDOW_S // 60:02}:{window * TEXT_WINDOW_S % 60:02}] {' '.join(texts)}"
        for window, texts in sorted(lines.items())
    )


def clip_transcript(supabase: SupabaseClient, snippet: dict, audio: str) -> tuple[str, str | None]:
    """The clip's text cut from its recording's Stage 1 words, and who transcribed it."""
    row = supabase.get_snippet_by_id(
        snippet["id"], select="stage_1_llm_response(timestamped_transcription, transcriptor)"
    )
    stage_1 = (row or {}).get("stage_1_llm_response") or {}
    # Stage 2 stores the clip's start as its recorded_at.
    offset = datetime.fromisoformat(snippet["recorded_at"]) - datetime.fromisoformat(
        snippet["audio_file"]["recorded_at"]
    )
    text = clip_text(
        (stage_1.get("timestamped_transcription") or {}).get("words") or [],
        offset.total_seconds(),
        len(AudioSegment.from_file(audio)) / 1000,  # the stored duration is rounded to whole seconds
    )
    if not text:
        raise ValueError(f"no Stage 1 transcript words inside clip {snippet['id']}")
    return text, stage_1.get("transcriptor")


class _NoUpload:
    def upload(self, file):
        return SimpleNamespace(
            name=TEXT_URI, uri=TEXT_URI, mime_type="text/plain", state=SimpleNamespace(name="ACTIVE")
        )

    def delete(self, name):
        pass


class TextClient:
    """A Gemini client for a text arm: Stage3Executor runs as it is, the transcript goes where it puts the audio."""

    def __init__(self, client, transcript: str):
        self._client, self.transcript = client, transcript
        self.files = _NoUpload()
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self._generate_content))

    def __getattr__(self, name):
        return getattr(self._client, name)

    def _swap(self, content):
        if not isinstance(content, Content) or not any(_is_clip(part) for part in content.parts or []):
            return content
        text = Part.from_text(text=TRANSCRIPT_HEADER + self.transcript)
        return content.model_copy(update={"parts": [text if _is_clip(part) else part for part in content.parts]})

    async def _generate_content(self, *, model, contents, config):
        return await self._client.aio.models.generate_content(
            model=model, contents=[self._swap(content) for content in contents], config=config
        )


def _is_clip(part) -> bool:
    return bool(part.file_data) and part.file_data.file_uri == TEXT_URI


# The tool calls of the run in progress; every run is its own asyncio task, so each sees its own list.
_TOOL_CALLS: ContextVar[list | None] = ContextVar("stage3_bar_tool_calls", default=None)
# Per answer of the run in progress: it had a top-level transcription before the pipeline filled it.
_OWN_TEXT: ContextVar[list | None] = ContextVar("stage3_bar_own_text", default=None)


def _recorded(name, tool):
    @functools.wraps(tool)  # the model must see the same declaration as in production
    async def wrapper(*args, **kwargs):
        call = {"tool": name, "args": dict(kwargs)}
        started = time.monotonic()
        try:
            call["result"] = await tool(*args, **kwargs)
            return call["result"]
        except Exception as e:
            call["error"] = f"{type(e).__name__}: {e}"
            raise
        finally:
            call["seconds"] = round(time.monotonic() - started, 3)
            calls = _TOOL_CALLS.get()
            if calls is not None:
                calls.append(call)

    wrapper.bar_recorded = True
    return wrapper


def _recorded_fill(fill):
    @functools.wraps(fill)
    def wrapper(output):
        seen = _OWN_TEXT.get()
        if seen is not None:
            text = output.get("transcription")
            seen.append(isinstance(text, str) and bool(text.strip()))
        return fill(output)

    wrapper.bar_recorded = True
    return wrapper


def install_recorder() -> None:
    """Wrap Stage 3's web tools and its text fill so each run keeps its tool calls and who wrote the transcription."""
    for name, tool in list(executors.WEB_TOOLS.items()):
        if not getattr(tool, "bar_recorded", False):
            executors.WEB_TOOLS[name] = _recorded(name, tool)
    if rozio.api_key():
        # A new Rozio instance is bound per analysis, so wrap the methods before binding.
        for name in rozio.TOOLS:
            tool = getattr(rozio.Rozio, name)
            if not getattr(tool, "bar_recorded", False):
                setattr(rozio.Rozio, name, _recorded(name, tool))
    if not getattr(executors.fill_text_from_context, "bar_recorded", False):
        executors.fill_text_from_context = _recorded_fill(executors.fill_text_from_context)


def _schema_ok(response: dict) -> bool:
    try:
        Stage3Output.model_validate(response)
    except ValidationError:
        return False
    return True


def _cost(usage: dict, model: str, now: datetime) -> float | None:
    # estimate_cost bills cached input tokens in full; Gemini bills them at CACHED_INPUT_SHARE of the input price.
    full = estimate_cost(usage, model, now.date())
    cached = estimate_cost({"prompt_token_count": usage.get("cached_content_token_count", 0)}, model, now.date())
    return None if full is None else full - cached * (1 - CACHED_INPUT_SHARE)


def _scored(result: dict, now: datetime) -> dict:
    response = result["response"]
    grounding = json.loads(result["grounding_metadata"])
    scores = response.get("confidence_scores") or {}
    gate = grounding.get("evidence_gate") or {}
    usage = grounding.get("token_usage") or result.get("usage") or {}
    overall = _number(scores.get("overall"))
    return {
        "ok": True,
        "error": None,
        "overall": overall,
        "overall_before_gate": gate.get("original_overall") if gate.get("applied") else overall,
        "verification_status": scores.get("verification_status"),
        "gate_reasons": gate.get("reasons") or [],
        "schema_ok": _schema_ok(response),
        "analyzed_by": result["analyzed_by"],
        "usage": usage,
        "cost_usd": _cost(usage, result["analyzed_by"], now),
        "response": response,
        "grounding": grounding,
    }


FAILED = {
    "ok": False,
    "overall": None,
    "overall_before_gate": None,
    "verification_status": None,
    "gate_reasons": [],
    "schema_ok": False,
    "analyzed_by": None,
    "usage": {},
    "cost_usd": None,
    "response": None,
    "grounding": None,
}


async def _run(
    arm: Arm,
    index: int,
    row: dict,
    gemini_client,
    audio: str,
    metadata: dict,
    sources,
    now: datetime,
    transcript: str | None,
):
    calls: list[dict] = []
    own_text: list[bool] = []
    _TOOL_CALLS.set(calls)
    _OWN_TEXT.set(own_text)
    attempts = 0
    cache_prompt = stage3_prompt_cache()
    client = TextClient(gemini_client, transcript) if arm.text else gemini_client

    async def attempt():
        nonlocal attempts
        attempts += 1
        calls.clear()  # the row keeps the tool calls of the attempt that answered
        own_text.clear()
        # Production's entry, standard tier: Flex would let the arms of a clip drift apart in time.
        return await tasks.analyze_with_fallback(
            client,
            audio,
            copy.deepcopy(metadata),
            arm.prompt_version,
            None,
            sources,
            STAGE3_FLEX_DEFAULTS,
            cache_prompt,
        )

    started = time.monotonic()
    try:
        outcome = _scored(await with_retries(attempt), now)
    except Exception as e:
        print(f"[bar] {row['snippet_id']} {arm.name} run {index} failed: {type(e).__name__}: {e}")
        outcome = FAILED | {"error": f"{type(e).__name__}: {e}"}
    return (
        row
        | {"arm": arm.name, "run": index}
        | outcome
        | {"own_text": bool(own_text) and own_text[-1]}
        | {"attempts": attempts, "seconds": round(time.monotonic() - started, 1), "tool_calls": calls}
    )


def _language(snippet: dict) -> str | None:
    language = snippet.get("language")
    primary = language.get("primary_language") if isinstance(language, dict) else language
    return primary.strip().lower() if isinstance(primary, str) and primary.strip() else None


async def run_clip(
    snippet: dict, weight: int, arms: list[Arm], runs: int, gemini_client, data_source, workdir: str, now: datetime
) -> list[dict]:
    """Every run of every arm on one clip, started together on one shared pre-fetch: the clip row, then the run rows."""
    # jsonb key order, as production's fetch RPC returns it: the model reads this block as text.
    audio_file = dict(sorted(snippet["audio_file"].items(), key=lambda item: (len(item[0]), item[0])))
    snippet = snippet | {"audio_file": audio_file}
    recorded_at = datetime.fromisoformat(snippet["recorded_at"])
    row = {
        "kind": "run",
        "snippet_id": snippet["id"],
        "age_h": round((now - recorded_at).total_seconds() / 3600, 2),
        "started_at": now.isoformat(),
    }
    text = any(arm.text for arm in arms)
    audio = await asyncio.to_thread(data_source.download_audio, snippet, workdir)
    try:
        transcript = transcriptor = None
        if text:  # before get_metadata rewrites audio_file.recorded_at
            transcript, transcriptor = await asyncio.to_thread(clip_transcript, data_source.supabase, snippet, audio)
        sources = await tasks.prefetch_sources(snippet)  # before get_metadata drops the Stage 1 explanation
        metadata = tasks.get_metadata(snippet)
        run_rows = await asyncio.gather(
            *(
                _run(arm, index, row, gemini_client, audio, metadata, sources, now, transcript)
                for arm in arms
                for index in range(runs)
            )
        )
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(audio)
    clip = {
        "kind": "clip",
        "snippet_id": snippet["id"],
        "weight": weight,
        "prod_overall": snippet["prod_overall"],
        "recorded_at": snippet["recorded_at"],
        "station": (snippet.get("audio_file") or {}).get("radio_station_code"),
        "language": _language(snippet),
        "prefetched": len(sources or []),
    }
    if text:
        clip |= {"transcriptor": transcriptor, "transcript": transcript}
    return [clip, *run_rows]


class _Store:
    def append(self, key: str, line: str) -> None:
        self.put(key, (self.get(key) or "") + line + "\n")


class LocalStore(_Store):
    def __init__(self, root: str):
        self.root = root

    def _path(self, key):
        return os.path.join(self.root, *key.split("/"))

    def put(self, key: str, text: str) -> None:
        path = self._path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(f"{path}.tmp", "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(f"{path}.tmp", path)  # a killed run leaves no half-written clip

    def get(self, key: str) -> str | None:
        try:
            with open(self._path(key), encoding="utf-8") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def keys(self, prefix: str) -> list[str]:
        found = []
        for folder, _, names in os.walk(self.root):
            for name in names:
                key = os.path.relpath(os.path.join(folder, name), self.root).replace(os.sep, "/")
                if key.startswith(prefix) and not key.endswith(".tmp"):
                    found.append(key)
        return sorted(found)


class R2Store(_Store):
    def __init__(self, s3_client, bucket: str, prefix: str):
        self.s3, self.bucket, self.prefix = s3_client, bucket, prefix

    def put(self, key: str, text: str) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=self.prefix + key, Body=text.encode("utf-8"))

    def get(self, key: str) -> str | None:
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=self.prefix + key)["Body"]
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                return None
            raise
        return body.read().decode("utf-8")

    def keys(self, prefix: str) -> list[str]:
        found, more = [], {}
        while True:
            page = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix + prefix, **more)
            found += [item["Key"][len(self.prefix) :] for item in page.get("Contents", [])]
            if not page.get("IsTruncated"):
                return sorted(found)
            more = {"ContinuationToken": page["NextContinuationToken"]}


async def searxng_unresponsive() -> set[str]:
    """The engines SearXNG reports as unresponsive for one fixed query; ``{PROBE_FAILED}`` after PROBE_TRIES tries."""
    for attempt in range(PROBE_TRIES):
        if attempt:
            await asyncio.sleep(PROBE_PAUSE_S)
        try:
            async with aiohttp.ClientSession(
                timeout=web_tools.HTTP_TIMEOUT, connector=aiohttp.TCPConnector(ssl=web_tools._ssl_context)
            ) as session:
                params = {"q": HEALTH_QUERY, "format": "json"}
                async with session.get(f"{web_tools.SEARXNG_URL}/search", params=params) as response:
                    response.raise_for_status()
                    data = await response.json()
            return {entry if isinstance(entry, str) else entry[0] for entry in data.get("unresponsive_engines") or []}
        except Exception as e:
            print(f"[bar] search health probe {attempt + 1} of {PROBE_TRIES} failed: {type(e).__name__}: {e}")
    return {PROBE_FAILED}


def build_arms(args, data_source) -> list[Arm]:
    """The baseline (the active prompt) and one arm per ``--arm NAME=DIR``; ``NAME=active`` repeats the baseline."""
    active = data_source.active_prompt()
    arms = [Arm(BASELINE, active)]
    for spec in args.arm:
        name, _, source = spec.partition("=")
        if not name or not source or name in {arm.name for arm in arms}:
            raise ValueError(f"bad --arm {spec!r}: NAME=DIR or NAME=active, each name once, never '{BASELINE}'")
        text = name in args.text_arm
        arms.append(Arm(name, active if source == "active" else load_candidate_from_dir(source), text))
    unknown = set(args.text_arm) - {arm.name for arm in arms[1:]}
    if unknown:
        raise ValueError(f"bad --text-arm {sorted(unknown)}: name an arm given with --arm")
    return arms


def _check_env() -> None:
    check_env(REQUIRED_ENV)
    if not stage3_prefetch_sources():
        raise ValueError("STAGE3_PREFETCH_SOURCES is off; production analyses with pre-fetched sources")
    if not rozio.api_key() and not web_tools.SEARXNG_URL:
        raise ValueError("the search tool loaded without SEARXNG_URL; export it before the start")


def _git_sha() -> str:
    if os.getenv("VERDAD_SHA"):  # set by the launcher: the Machine runs from a tarball
        return os.environ["VERDAD_SHA"]
    try:
        git = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True, cwd=os.path.dirname(__file__)
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return git.stdout.strip()


def _prompt_hash(arm: Arm) -> str:
    fields = {name: arm.prompt_version.get(name) for name in PROMPT_FIELDS} | ({"input": "text"} if arm.text else {})
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:16]


def _header(args, arms: list[Arm], now: datetime, git_sha: str) -> dict:
    text_arms = [arm.name for arm in arms if arm.text]
    header = DEFAULT_RULES | {
        "run_id": args.run_id,
        "git_sha": git_sha,
        "started_at": now.isoformat(),
        "margin_high": args.margin_high,
        "margin_feed": args.margin_feed,
        "feed_line": review_threshold(stage3_main_model()),
        "runs": args.runs,
        "pause_engines": list(PAUSE_ENGINES),
        "poll_s": POLL_S,
        "model": stage3_main_model(),
        "arms": {arm.name: _prompt_hash(arm) for arm in arms},
        "prompts": {arm.name: describe_prompt(arm.prompt_version) for arm in arms},
    }
    if rozio.api_key():
        # Different pause engines also prevent pooling or resuming a SearXNG run with Rozio.
        header.update(web_provider="rozio", pause_engines=[PROBE_FAILED])
    # No key without a text arm: a run started before text arms must still resume.
    return header | ({"text_arms": text_arms} if text_arms else {})


def _open_run(store, header: dict) -> dict:
    """Write the header of a new run, or return the stored one of a run being resumed."""
    stored = store.get("header.json")
    if stored is None:
        store.put("header.json", json.dumps(header, indent=2))
        return header
    stored = json.loads(stored)
    changed = sorted(k for k in header if k not in ("started_at", "git_sha") and header[k] != stored.get(k))
    if changed:
        raise ValueError(f"run {header['run_id']} was started with other {', '.join(changed)}; use a new --run-id")
    return stored


def _resume(store) -> tuple[set[str], list[str]]:
    """The clips a run already holds, and their excerpts for the near-copy check."""
    seen, picked = set(), []
    for key in store.keys("clips/"):
        clip = json.loads((store.get(key) or "").split("\n", 1)[0])
        seen.add(clip["snippet_id"])
        if clip.get("excerpt"):
            picked.append(clip["excerpt"])
    return seen, picked


class _PromptChanged(Exception):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def follow(args, store, data_source, gemini_client, clock=_utcnow, sleep=asyncio.sleep) -> int:
    """Every POLL_S: read search health, poll production, run the picked clips, store them.

    Returns 0, 2 when it refuses to start, 3 when production activated another Stage 3 prompt mid-run.
    """
    git_sha = _git_sha()
    try:
        arms = build_arms(args, data_source)
        header = _open_run(store, _header(args, arms, clock(), git_sha))
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return REFUSED

    install_recorder()
    # From the first start: a restart must not buy the full --hours again.
    deadline = datetime.fromisoformat(header["started_at"]) + timedelta(hours=args.hours)
    seen, picked = _resume(store)
    written = len(seen)
    limit = args.max_clips or float("inf")
    slots = asyncio.Semaphore(max(1, args.max_in_flight // (len(arms) * args.runs)))
    baseline_id = arms[0].prompt_version["id"]
    code = 0

    async def write(method, key: str, text: str) -> None:
        # A short store outage must not cost a paid clip.
        for delay in (*STORE_RETRY_S, None):
            try:
                return await asyncio.to_thread(method, key, text)
            except Exception as e:
                if delay is None:
                    raise
                print(f"[bar] store write {key} failed, next try in {delay} s: {type(e).__name__}: {e}")
                await sleep(delay)

    async def paused() -> bool:
        if key := rozio.api_key():
            # Check authentication and tool availability without buying a search on every poll.
            try:
                async with asyncio.timeout(10), rozio.connect(key) as client:
                    names = {tool.name for tool in (await client.list_tools()).tools}
                down = set() if {"search", "open", "offload"} <= names else {PROBE_FAILED}
            except Exception:
                down = {PROBE_FAILED}
        else:
            down = await searxng_unresponsive()
        reading = json.dumps({"at": clock().isoformat(), "unresponsive": sorted(down)})
        try:
            await write(store.append, "health.jsonl", reading)
        except Exception as e:
            print(f"[bar] store is down, reading lost: {reading}: {type(e).__name__}: {e}")
            return True  # no clip is paid for while its rows could not be stored
        return bool(down & set(header["pause_engines"]))

    def pick(now: datetime) -> list[tuple]:
        # poll only returns clips of the baseline prompt: after a prompt deploy it would find none, for ever.
        if data_source.active_prompt()["id"] != baseline_id:
            raise _PromptChanged
        chosen = []
        for row in poll(data_source.supabase, baseline_id, seen, now):
            if written + len(chosen) >= limit:
                break
            weight = pick_weight(row["id"], row["prod_overall"])
            snippet = data_source.fetch_snippet(row["id"]) if weight else None
            excerpt = tasks.stage_1_excerpt(snippet) if snippet else None
            if not snippet or is_near_copy(excerpt, picked + [e for _, _, e in chosen if e]):
                seen.add(row["id"])
                continue
            chosen.append((snippet | {"prod_overall": row["prod_overall"]}, weight, excerpt))
        return chosen

    async def run_one(snippet: dict, weight: int, excerpt: str | None, workdir: str) -> None:
        nonlocal written
        async with slots:
            now = clock()
            seen.add(snippet["id"])  # run or not, a clip gets one turn
            if too_old(datetime.fromisoformat(snippet["recorded_at"]), now):
                return
            try:
                rows = await run_clip(snippet, weight, arms, args.runs, gemini_client, data_source, workdir, now)
            except Exception as e:
                print(f"[bar] clip {snippet['id']} not run: {type(e).__name__}: {e}")
                return
            rows[0] |= {"excerpt": excerpt, "git_sha": git_sha, "started_at": now.isoformat()}
            rows[0]["finished_at"] = clock().isoformat()
            lines = "".join(json.dumps(row, default=str) + "\n" for row in rows)
            try:
                await write(store.put, f"clips/{snippet['id']}.jsonl", lines)
            except Exception as e:
                print(f"[bar] clip {snippet['id']} lost, not stored: {type(e).__name__}: {e}")
                return
            if excerpt:
                picked.append(excerpt)
            written += 1
            print(f"[bar] clip {written} stored: {snippet['id']} (weight {weight})")

    with tempfile.TemporaryDirectory() as workdir:
        while written < limit and (started := clock()) < deadline:
            if await paused():
                print("[bar] search or the store is down: no new clip this round")
            else:
                try:
                    chosen = pick(started)
                except _PromptChanged:
                    print("[bar] production activated another Stage 3 prompt: the run ends here", file=sys.stderr)
                    code = ENDED_EARLY
                    break
                except Exception as e:
                    print(f"[bar] poll failed, next try in {POLL_S} s: {type(e).__name__}: {e}")
                    chosen = []
                await asyncio.gather(*(run_one(*clip, workdir) for clip in chosen))
            if written < limit:
                await sleep(max(0.0, POLL_S - (clock() - started).total_seconds()))
        await paused()  # the reading after the last clips, for the report's outage marks
    return code


def _answer_facts(response) -> dict:
    response = response if isinstance(response, dict) else {}
    context, leaning = response.get("context"), response.get("political_leaning")
    return {
        "context_chars": sum(len(part) for part in context.values() if isinstance(part, str))
        if isinstance(context, dict)
        else None,
        "political_score": leaning.get("score") if isinstance(leaning, dict) else None,
        "emotional_tone": response.get("emotional_tone") is not None,
    }


def _slim(row: dict) -> dict:
    """A row without what the report does not read: answers (three facts stay), grounding, texts, tool results."""
    facts = _answer_facts(row["response"]) if "response" in row else {}
    row = {
        key: value for key, value in row.items() if key not in ("response", "grounding", "excerpt", "transcript")
    } | facts
    if row.get("tool_calls"):
        row["tool_calls"] = [
            {"tool": call["tool"]}
            | ({"error": call["error"]} if "error" in call else {})
            | (
                {"result": {"failed": True}}
                if isinstance(call.get("result"), dict) and call["result"].get("failed")
                else {}
            )
            for call in row["tool_calls"]
        ]
    return row


def _lines(text: str | None) -> list[dict]:
    return [json.loads(line) for line in (text or "").splitlines() if line.strip()]


def load_run(store) -> tuple[dict, list[dict]]:
    """A run's header and slimmed rows, with paused-round counts and outage marks from the health readings."""
    header = json.loads(store.get("header.json") or "{}")
    rows = [_slim(row) for key in store.keys("clips/") for row in _lines(store.get(key))]
    readings, engines = _lines(store.get("health.jsonl")), header.get("pause_engines", PAUSE_ENGINES)
    paused = sum(1 for reading in readings if set(reading["unresponsive"]) & set(engines))
    down = Counter(engine for reading in readings for engine in reading["unresponsive"] if engine != PROBE_FAILED)
    header |= {"rounds": len(readings), "rounds_paused": paused, "engines_down": dict(down)}
    return header, mark_outages(rows, readings, engines, 2 * header.get("poll_s", POLL_S))


READBACK_CHUNK = 900
READBACK_PAUSE_S = 0.25  # Fly drops log lines printed in a burst
READBACK_LINE = re.compile(r"RB1 (\d+)/(\d+) ([A-Za-z0-9+/=]+)")
READBACK_END = re.compile(r"RB1 END sha256=([0-9a-f]{64})")
READBACK_FILE = re.compile(r"header\.json|health\.jsonl|clips/[\w.-]+\.jsonl")
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _dump_lines(files: dict[str, str]) -> list[str]:
    text = base64.b64encode(gzip.compress(json.dumps(files).encode("utf-8"))).decode("ascii")
    chunks = [text[i : i + READBACK_CHUNK] for i in range(0, len(text), READBACK_CHUNK)]
    lines = [f"RB1 {index}/{len(chunks)} {chunk}" for index, chunk in enumerate(chunks, 1)]
    return [*lines, f"RB1 END sha256={hashlib.sha256(text.encode('ascii')).hexdigest()}"]


def dump_run(store, write=print, sleep=time.sleep) -> None:
    """Print a run, slimmed as the report reads it, in short checksummed lines: its way out through a Machine's log."""
    files = {key: store.get(key) or "" for key in ("header.json", "health.jsonl")}
    for key in store.keys("clips/"):
        files[key] = "".join(json.dumps(_slim(row)) + "\n" for row in _lines(store.get(key)))
    for line in _dump_lines(files):
        write(line)
        sleep(READBACK_PAUSE_S)


def load_dump(log: str, store) -> int:
    """Rebuild in ``store`` the run whose dump lines ``log`` holds; returns its number of clips."""
    log = ANSI.sub("", log)
    found = READBACK_LINE.findall(log)
    if not found:
        raise ValueError("incomplete dump: no line of it in the log")
    total, chunks = int(found[-1][1]), {int(index): chunk for index, _, chunk in found}
    missing = sum(1 for index in range(1, total + 1) if index not in chunks)
    if missing:
        raise ValueError(f"incomplete dump: {missing} of {total} lines missing")
    end = READBACK_END.search(log)
    if end is None:
        raise ValueError("incomplete dump: no end line")
    text = "".join(chunks[index] for index in range(1, total + 1))
    if hashlib.sha256(text.encode("ascii")).hexdigest() != end[1]:
        raise ValueError("checksum mismatch: the log changed a line of the dump")
    files = json.loads(gzip.decompress(base64.b64decode(text)))
    unexpected = sorted(key for key in files if not READBACK_FILE.fullmatch(key))
    if unexpected:
        raise ValueError(f"unexpected file in the dump: {unexpected[0]}")
    stale = sorted(set(store.keys("clips/")) - set(files))
    if stale:
        raise ValueError(f"the folder holds a clip the dump does not: {stale[0]}")
    for key, content in files.items():
        store.put(key, content)
    return sum(1 for key in files if key.startswith("clips/"))


def _count(value: str) -> int:
    if int(value) < 1:
        raise argparse.ArgumentTypeError(f"{value} is below 1")
    return int(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    follow_cmd = commands.add_parser("follow", help="follow production and run every arm on its fresh clips")
    report_cmd = commands.add_parser("report", help="write the report of a run")
    dump_cmd = commands.add_parser("dump", help="print a run in log lines, for `load` where the bucket is out of reach")
    load_cmd = commands.add_parser("load", help="rebuild a dumped run in a local folder from a log file")
    for command in (follow_cmd, report_cmd, dump_cmd, load_cmd):
        command.add_argument("--run-id", required=True)
        command.add_argument("--store", required=True, help="'r2' (bar/<run id>/ in the bucket) or a local folder")
    follow_cmd.add_argument(
        "--arm", action="append", required=True, metavar="NAME=DIR", help="a prompts folder, or NAME=active for an A/A"
    )
    follow_cmd.add_argument(
        "--text-arm", action="append", default=[], metavar="NAME", help="an arm that reads the transcript, no audio"
    )
    follow_cmd.add_argument("--hours", type=float, default=48.0, help="stop picking this long after the first start")
    follow_cmd.add_argument("--runs", type=_count, default=RUNS, help="analyses per arm and clip")
    follow_cmd.add_argument("--max-in-flight", type=_count, default=MAX_IN_FLIGHT, help="analyses at once")
    follow_cmd.add_argument("--max-clips", type=_count, help="stop when the run holds this many clips")
    follow_cmd.add_argument("--margin-high", type=float, default=DEFAULT_RULES["margin_high"])
    follow_cmd.add_argument("--margin-feed", type=float, default=DEFAULT_RULES["margin_feed"])
    report_cmd.add_argument("--out", required=True)
    report_cmd.add_argument("--pool", metavar="RUN_ID", help="a second run of the same store, judged together with it")
    load_cmd.add_argument("--log", required=True, help="a file with the log of the Machine that ran `dump`")
    return parser


def _store(args, data_source):
    if args.store == "r2":
        return R2Store(data_source.s3, data_source.bucket, f"bar/{args.run_id}/")
    return LocalStore(os.path.join(args.store, args.run_id))


def _read_command(args) -> int:
    """report, dump and load: the commands that start no analysis."""
    if args.command == "load":
        if args.store == "r2":
            raise ValueError("load writes a local folder, not the bucket")
        with open(args.log, encoding="utf-8", errors="replace") as handle:
            clips = load_dump(handle.read(), _store(args, None))
        print(f"Run {args.run_id} loaded into {args.store}, clips: {clips}")
        return 0
    data_source = EvalDataSource.from_env() if args.store == "r2" else None
    if args.command == "dump":
        dump_run(_store(args, data_source), write=functools.partial(print, flush=True))
        return 0
    header, rows = load_run(_store(args, data_source))
    if args.pool:
        second = SimpleNamespace(store=args.store, run_id=args.pool)
        header, rows = pool((header, rows), load_run(_store(second, data_source)))
    with open(args.out, "w", encoding="utf-8") as handle:
        handle.write(render(header, rows))
    print(f"Report written to {args.out}")
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command != "follow":
            return _read_command(args)
        _check_env()
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return REFUSED
    data_source = EvalDataSource.from_env()
    # Production's client (stage_3/flows.py): no SDK retries, with_retries does them.
    gemini_client = genai.Client(api_key=os.getenv("GOOGLE_GEMINI_KEY"), http_options=GEMINI_HTTP_OPTIONS)
    return asyncio.run(follow(args, _store(args, data_source), data_source, gemini_client))


if __name__ == "__main__":
    sys.exit(main())
