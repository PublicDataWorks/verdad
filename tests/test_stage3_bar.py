import asyncio
import hashlib
import io
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from google.genai.types import Content, FunctionDeclaration

from processing_pipeline.constants import review_threshold
from processing_pipeline.gemini_retry import GEMINI_HTTP_OPTIONS
from processing_pipeline.model_config import STAGE3_FLEX_DEFAULTS, stage3_main_model
from processing_pipeline.stage_3 import executors
from src.scripts import stage3_bar as bar
from src.scripts import stage3_bar_report as report

NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def unwrapped_fill(monkeypatch):
    # install_recorder wraps it in place
    monkeypatch.setattr(executors, "fill_text_from_context", executors.fill_text_from_context)


def test_pick_weight_takes_every_high_clip_and_half_of_the_rest():
    ids = [str(uuid.UUID(int=i)) for i in range(200)]
    assert all(bar.pick_weight(i, 85) == 1 for i in ids)
    low = [bar.pick_weight(i, 84.9) for i in ids]
    assert set(low) == {0, 2} and 70 <= low.count(2) <= 130
    assert low == [bar.pick_weight(i, 10) for i in ids]


def test_too_old_at_three_hours():
    assert not bar.too_old(NOW - timedelta(hours=3), NOW)
    assert bar.too_old(NOW - timedelta(hours=3, seconds=1), NOW)


EXCERPT = (
    "El gobierno oculta las cifras reales de la inflación y los grandes medios no dicen nada, porque los bancos "
    "centrales ya decidieron que el dólar va a desaparecer el próximo año y nadie quiere que la gente saque su "
    "dinero antes de tiempo. Eso lo confirmó un funcionario que prefirió no dar su nombre por miedo a represalias."
)


def test_near_copy_and_missing_excerpt():
    assert bar.is_near_copy("el gobierno oculta las cifras reales", ["El gobierno oculta las cifras reales."])
    assert not bar.is_near_copy(None, ["x"])
    assert not bar.is_near_copy("x", [])


def test_near_copy_survives_a_shifted_cut_and_small_edits_in_a_long_excerpt():
    words = EXCERPT.split()
    shifted = " ".join(words[3:]) + " Y eso es todo."
    assert bar.is_near_copy(shifted.replace("dólar", "dolar"), ["otra cosa distinta", EXCERPT])
    other = "La alcaldía anunció que el puente nuevo abrirá en marzo, después de dos años de obras y varios retrasos."
    assert not bar.is_near_copy(other, [EXCERPT])


class FakeQuery:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args))
            return self

        return record

    def execute(self):
        return type("Response", (), {"data": self.rows})()


class FakeSupabase:
    def __init__(self, rows):
        self.query = FakeQuery(rows)
        self.client = type("Client", (), {"table": lambda _, name: self.query.table(name)})()


def polled(row_id, overall=90, **extra):
    return {
        "id": row_id,
        "recorded_at": "2026-12-10T11:00:00+00:00",
        "status": "Processed",
        "confidence_scores": {"overall": overall},
        "previous_analysis": None,
        "stage_3_prompt_version_id": "pv",
    } | extra


def test_poll_skips_seen_and_unscored_clips():
    fake = FakeSupabase(
        [
            polled("ok-id"),
            polled("seen-id"),
            polled("no-scores", confidence_scores=None),
            polled("text-score", overall="high"),
            polled("bool-score", overall=True),
        ]
    )
    assert [row["id"] for row in bar.poll(fake, "pv", {"seen-id"}, NOW)] == ["ok-id"]


def test_poll_asks_for_fresh_non_repeat_analysed_clips_of_the_active_prompt():
    fake = FakeSupabase([])
    bar.poll(fake, "pv", set(), NOW)
    calls = fake.query.calls
    assert ("table", ("snippets",)) in calls
    assert ("gte", ("recorded_at", "2026-12-10T09:00:00+00:00")) in calls
    assert ("is_", ("repeat_of", "null")) in calls
    assert ("in_", ("status", ["Processed", "Ready for review", "Reviewing"])) in calls
    assert ("eq", ("stage_3_prompt_version_id", "pv")) in calls


def test_poll_reads_stage_3s_own_score_when_stage_4_has_rewritten_it():
    reviewed = polled("reviewed", overall=40, previous_analysis={"confidence_scores": {"overall": 92}})
    lost = polled("lost", overall=95, previous_analysis={"title": "no scores kept"})
    fake = FakeSupabase([reviewed, polled("fresh", overall=30), lost])
    assert [(row["id"], row["prod_overall"]) for row in bar.poll(fake, "pv", set(), NOW)] == [
        ("reviewed", 92),
        ("fresh", 30),
    ]


def both(text):
    return {"spanish": text, "english": text}


def valid_response(overall=87, status="verified_false"):
    """The smallest dict Stage3Output accepts."""
    return {
        "transcription": "t",
        "translation": "t",
        "title": both("t"),
        "summary": both("s"),
        "explanation": both("e"),
        "disinformation_categories": [both("c")],
        "keywords_detected": ["k"],
        "language": {"primary_language": "Spanish", "dialect": "d", "register": "r"},
        "context": dict.fromkeys(("before", "before_en", "after", "after_en", "main", "main_en"), "x"),
        "confidence_scores": {
            "overall": overall,
            "verification_status": status,
            "analysis": {
                "claims": [],
                "validation_checklist": dict.fromkeys(
                    (
                        "specific_claims_quoted",
                        "evidence_provided",
                        "scoring_falsity",
                        "defensible_to_factcheckers",
                        "consistent_explanations",
                        "uncertain_claims_scored_low",
                    ),
                    True,
                ),
                "score_adjustments": {"initial_score": overall, "final_score": overall, "adjustment_reason": "r"},
            },
            "categories": [{"category": "c", "score": overall}],
        },
        "emotional_tone": [],
        "political_leaning": {
            "score": 0.0,
            "evidence": dict.fromkeys(("policy_positions", "arguments", "rhetoric", "sources", "solutions"), []),
            "explanation": both("p") | {"score_adjustments": {"initial_score": 0, "final_score": 0, "reasoning": "r"}},
        },
        "thought_summaries": "th",
        "verification_evidence": {
            "searches_performed": [],
            "verification_summary": {
                "total_searches": 0,
                "claims_contradicted": 0,
                "claims_unverifiable": 0,
                "key_findings": "k",
            },
        },
    }


def analysis(response=None, gate=None, usage=None):
    """What tasks.analyze_with_fallback returns."""
    usage = usage or {"prompt_token_count": 1_000_000, "candidates_token_count": 0, "turns": [{}]}
    grounding = {"token_usage": usage, "tool_usage": {}} | ({"evidence_gate": gate} if gate else {})
    return {
        "response": response or valid_response(),
        "grounding_metadata": json.dumps(grounding),
        "thought_summaries": "th",
        "usage": {k: v for k, v in usage.items() if isinstance(v, int)},
        "analyzed_by": "gemini-3.8-flash",
    }


def full_snippet(snippet_id="clip-1", excerpt=EXCERPT):
    return {
        "id": snippet_id,
        "file_path": f"radio/{snippet_id}.mp3",
        "prod_overall": 91,
        "language": {"primary_language": "Spanish"},
        "stage_1_llm_response": {
            "detection_result": {
                "flagged_snippets": [
                    {
                        "uuid": snippet_id,
                        "transcription": excerpt,
                        "keywords_detected": ["k"],
                        "explanation": "why it was flagged",
                        "start_time": "00:00:30",
                        "end_time": "00:01:30",
                    }
                ]
            }
        },
        "audio_file": {"radio_station_code": "TEST-FM", "recorded_at": "2026-12-10T10:30:00Z"},
        "start_time": "00:00:30",
        "end_time": "00:01:30",
        "duration": "00:01:00",
        "recorded_at": "2026-12-10T10:30:00+00:00",
    }


ACTIVE_PROMPT = {"id": "pv", "version": "1.0.0", "system_instruction": "s", "user_prompt": "u", "output_schema": {}}


class FakeSource:
    supabase = None

    def __init__(self):
        self.downloaded, self.excerpts, self.recorded_at, self.missing = [], {}, {}, set()
        self.prompts = [ACTIVE_PROMPT]

    def active_prompt(self):
        return self.prompts.pop(0) if len(self.prompts) > 1 else self.prompts[0]

    def fetch_snippet(self, snippet_id):
        if snippet_id in self.missing:
            return None
        words = (hashlib.sha256(f"{snippet_id}-{i}".encode()).hexdigest()[:8] for i in range(12))
        snippet = full_snippet(snippet_id, self.excerpts.get(snippet_id) or " ".join(words))
        return snippet | {"recorded_at": self.recorded_at.get(snippet_id, snippet["recorded_at"])}

    def download_audio(self, snippet, dest_dir):
        path = os.path.join(dest_dir, os.path.basename(snippet["file_path"]))
        with open(path, "wb") as handle:
            handle.write(b"audio")
        self.downloaded.append(path)
        return path


@pytest.fixture
def stage3(monkeypatch):
    """Fakes for the pre-fetch and the analysis; `stage3.results` maps (arm id, run order) to a result or an error."""

    class Calls:
        sources = [
            {"title": "a", "url": "https://a.example", "excerpts": []},
            {"title": "b", "url": "u", "excerpts": []},
        ]
        prefetches, analyses, results = 0, [], {}

    async def prefetch(snippet):
        assert bar.tasks.stage_1_flagged(snippet).get("explanation"), "the real pre-fetch needs it"
        Calls.prefetches += 1
        return Calls.sources

    async def analyze(client, audio, metadata, prompt_version, service_tier, sources, flex, cache_prompt):
        order = sum(1 for call in Calls.analyses if call["prompt"] is prompt_version)
        Calls.analyses.append(
            {
                "prompt": prompt_version,
                "audio": audio,
                "audio_exists": os.path.exists(audio),
                "metadata": metadata,
                "sources": sources,
                "args": (service_tier, flex, cache_prompt),
            }
        )
        outcome = Calls.results.get((prompt_version["id"], order), analysis())
        if isinstance(outcome, Exception):
            raise outcome
        return await outcome(order) if callable(outcome) else outcome

    monkeypatch.setattr(bar.tasks, "prefetch_sources", prefetch)
    monkeypatch.setattr(bar.tasks, "analyze_with_fallback", analyze)
    monkeypatch.delenv("STAGE3_PROMPT_CACHE", raising=False)
    return Calls


ARMS = [bar.Arm("baseline", {"id": "pv"}), bar.Arm("b2", {"id": "pv2"})]


def run_clip(tmp_path, arms=ARMS, runs=2):
    source = FakeSource()
    rows = asyncio.run(bar.run_clip(full_snippet(), 1, arms, runs, None, source, str(tmp_path), NOW))
    return rows, source


def test_run_clip_shares_one_prefetch_and_keeps_failed_runs(stage3, tmp_path):
    stage3.results[("pv2", 1)] = RuntimeError("boom")
    rows, source = run_clip(tmp_path)
    assert stage3.prefetches == 1
    assert {id(call["sources"]) for call in stage3.analyses} == {id(stage3.sources)}
    assert rows[0] == {
        "kind": "clip",
        "snippet_id": "clip-1",
        "weight": 1,
        "prod_overall": 91,
        "recorded_at": "2026-12-10T10:30:00+00:00",
        "station": "TEST-FM",
        "language": "spanish",
        "prefetched": 2,
    }
    failed = [row for row in rows[1:] if not row["ok"]]
    assert len(rows) == 5 and len(failed) == 1
    assert (failed[0]["arm"], failed[0]["run"], failed[0]["overall"]) == ("b2", 1, None)
    assert failed[0]["error"] == "RuntimeError: boom"
    assert [(row["arm"], row["run"]) for row in rows[1:]] == [("baseline", 0), ("baseline", 1), ("b2", 0), ("b2", 1)]


def test_run_clip_calls_production_entry_with_standard_tier_and_its_own_metadata(stage3, tmp_path, monkeypatch):
    monkeypatch.setenv("STAGE3_PROMPT_CACHE", "true")
    rows, source = run_clip(tmp_path)
    calls = stage3.analyses
    assert {call["args"] for call in calls} == {(None, STAGE3_FLEX_DEFAULTS, True)}
    assert len({id(call["metadata"]) for call in calls}) == 4
    assert all(call["metadata"]["additional_info"]["recorded_at_iso"] == "2026-12-10T10:30:00+00:00" for call in calls)
    assert all(call["audio_exists"] for call in calls) and {call["audio"] for call in calls} == set(source.downloaded)
    assert not os.path.exists(source.downloaded[0])


def test_run_row_carries_scores_status_gate_usage_and_cost(stage3, tmp_path):
    gate = {"applied": True, "cap": 40, "reasons": ["verification_status is 'uncertain'"], "original_overall": 92}
    stage3.results[("pv2", 0)] = analysis(valid_response(40, "uncertain"), gate)
    rows, _ = run_clip(tmp_path, runs=1)
    base, capped = rows[1], rows[2]
    assert (base["overall"], base["overall_before_gate"], base["gate_reasons"]) == (87, 87, [])
    assert (capped["overall"], capped["overall_before_gate"]) == (40, 92)
    assert capped["gate_reasons"] == ["verification_status is 'uncertain'"]
    assert (base["verification_status"], capped["verification_status"]) == ("verified_false", "uncertain")
    assert base["schema_ok"] and base["ok"] and base["error"] is None and base["attempts"] == 1
    assert base["analyzed_by"] == "gemini-3.8-flash" and base["usage"]["turns"] == [{}]
    assert base["cost_usd"] == pytest.approx(0.75)
    assert base["age_h"] == pytest.approx(1.5) and base["started_at"] == NOW.isoformat()
    assert base["response"]["title"] == both("t") and base["tool_calls"] == [] and base["seconds"] >= 0


def test_run_row_tells_a_transcription_the_model_wrote_from_one_the_pipeline_filled(stage3, tmp_path, fake_tools):
    async def answered(response):
        return analysis(executors.fill_text_from_context(response))

    slim = {key: value for key, value in valid_response().items() if key != "transcription"}
    stage3.results[("pv", 0)] = lambda order: answered(valid_response() | {"transcription": "x x x"})
    stage3.results[("pv2", 0)] = lambda order: answered(slim)
    bar.install_recorder()
    rows, _ = run_clip(tmp_path, runs=1)
    assert rows[1]["own_text"] is True and rows[2]["own_text"] is False
    assert rows[1]["response"]["transcription"] == rows[2]["response"]["transcription"] == "x x x"


def test_run_row_without_a_recorded_fill_has_no_own_text(stage3, tmp_path):
    stage3.results[("pv2", 0)] = RuntimeError("boom")
    rows, _ = run_clip(tmp_path, runs=1)
    assert [row["own_text"] for row in rows[1:]] == [False, False]


def test_run_cost_prices_cached_input_tokens_at_a_tenth(stage3, tmp_path):
    usage = {"prompt_token_count": 1_000_000, "cached_content_token_count": 400_000, "turns": [{}]}
    stage3.results[("pv2", 0)] = analysis(usage=usage)
    rows, _ = run_clip(tmp_path, runs=1)
    assert rows[2]["cost_usd"] == pytest.approx(0.6 * 0.75 + 0.4 * 0.075)


def test_run_row_flags_a_response_the_production_schema_rejects(stage3, tmp_path):
    broken = valid_response()
    del broken["title"]
    stage3.results[("pv2", 0)] = analysis(broken)
    rows, _ = run_clip(tmp_path, runs=1)
    assert rows[1]["schema_ok"] and not rows[2]["schema_ok"] and rows[2]["ok"]


def test_run_row_takes_a_score_that_is_not_a_number_as_no_score(stage3, tmp_path):
    stage3.results[("pv2", 0)] = analysis(valid_response("high"))
    rows, _ = run_clip(tmp_path, runs=1)
    assert rows[2]["ok"] and not rows[2]["schema_ok"]
    assert rows[2]["overall"] is None and rows[2]["overall_before_gate"] is None


def test_run_clip_hands_the_model_the_audio_file_keys_in_production_order(stage3, tmp_path):
    snippet = full_snippet()
    snippet["audio_file"] = {
        "radio_station_name": "Test FM",
        "radio_station_code": "TEST-FM",
        "location_state": "FL",
        "location_city": "Miami",
        "recorded_at": "2026-12-10T10:30:00Z",
        "recording_day_of_week": "Thursday",
    }
    rows = asyncio.run(bar.run_clip(snippet, 1, ARMS[:1], 1, None, FakeSource(), str(tmp_path), NOW))
    assert rows[0]["station"] == "TEST-FM"
    assert list(stage3.analyses[0]["metadata"]["additional_info"]) == [
        "recorded_at",
        "location_city",
        "location_state",
        "radio_station_code",
        "radio_station_name",
        "recording_day_of_week",
        "recorded_at_iso",
        "time_zone",
    ]


def test_run_clip_downloads_the_audio_before_it_pays_for_a_prefetch(stage3, tmp_path):
    class NoAudio(FakeSource):
        def download_audio(self, snippet, dest_dir):
            raise RuntimeError("404")

    with pytest.raises(RuntimeError, match="404"):
        asyncio.run(bar.run_clip(full_snippet(), 1, ARMS, 2, None, NoAudio(), str(tmp_path), NOW))
    assert stage3.prefetches == 0 and stage3.analyses == []


def test_run_row_keeps_only_the_tool_calls_of_the_attempt_that_answered(stage3, tmp_path, fake_tools, monkeypatch):
    async def retrying(attempt):
        try:
            return await attempt()
        except RuntimeError:
            return await attempt()

    async def searching_then_failing(order):
        await executors.WEB_TOOLS["searxng_web_search"](query="first try")
        raise RuntimeError("503")

    async def searching(order):
        await executors.WEB_TOOLS["searxng_web_search"](query="second try")
        return analysis()

    monkeypatch.setattr(bar, "with_retries", retrying)
    stage3.results[("pv", 0)], stage3.results[("pv", 1)] = searching_then_failing, searching
    bar.install_recorder()
    rows, _ = run_clip(tmp_path, arms=ARMS[:1], runs=1)
    assert rows[1]["attempts"] == 2 and [call["args"] for call in rows[1]["tool_calls"]] == [{"query": "second try"}]


def test_run_clip_counts_an_empty_prefetch_as_zero(stage3, tmp_path):
    stage3.sources = None
    rows, _ = run_clip(tmp_path, runs=1)
    assert rows[0]["prefetched"] == 0 and rows[1]["ok"]


@pytest.fixture
def fake_tools(monkeypatch):
    async def searxng_web_search(query: str, pageno: int = 1) -> dict:
        """Search.

        Args:
            query: The query.
            pageno: The page.
        """
        return {"query": query, "results": []}

    async def web_url_read(url: str) -> dict:
        """Read.

        Args:
            url: The URL.
        """
        raise TimeoutError("slow page")

    tools = {tool.__name__: tool for tool in (searxng_web_search, web_url_read)}
    monkeypatch.setattr(executors, "WEB_TOOLS", dict(tools))
    return tools


def test_recorder_captures_calls_per_run(stage3, tmp_path, fake_tools):
    async def searching(order):
        await executors.WEB_TOOLS["searxng_web_search"](query=f"q{order}")
        return analysis()

    stage3.results[("pv", 0)] = stage3.results[("pv", 1)] = searching
    bar.install_recorder()
    rows, _ = run_clip(tmp_path)
    by_run = {(row["arm"], row["run"]): row["tool_calls"] for row in rows[1:]}
    assert by_run[("b2", 0)] == [] and by_run[("b2", 1)] == []
    for order in (0, 1):
        (call,) = by_run[("baseline", order)]
        assert call["tool"] == "searxng_web_search" and call["args"] == {"query": f"q{order}"}
        assert call["result"] == {"query": f"q{order}", "results": []} and call["seconds"] >= 0


def test_recorder_records_a_tool_error_and_lets_it_through(stage3, tmp_path, fake_tools):
    async def reading(order):
        with pytest.raises(TimeoutError):
            await executors.WEB_TOOLS["web_url_read"](url="https://x.example")
        return analysis()

    stage3.results[("pv", 0)] = reading
    bar.install_recorder()
    rows, _ = run_clip(tmp_path, arms=ARMS[:1], runs=1)
    (call,) = rows[1]["tool_calls"]
    assert call["error"] == "TimeoutError: slow page" and "result" not in call


def test_recorder_keeps_the_tool_declaration_the_model_sees(monkeypatch):
    monkeypatch.setattr(executors, "WEB_TOOLS", dict(executors.WEB_TOOLS))

    def declared():
        return {
            name: FunctionDeclaration.from_callable_with_api_option(callable=tool).model_dump(mode="json")
            for name, tool in executors.WEB_TOOLS.items()
        }

    before, originals = declared(), dict(executors.WEB_TOOLS)
    bar.install_recorder()
    assert declared() == before
    assert all(executors.WEB_TOOLS[name] is not tool for name, tool in originals.items())
    assert {name: tool.__name__ for name, tool in executors.WEB_TOOLS.items()} == {name: name for name in originals}


def test_recorder_installs_once(fake_tools):
    bar.install_recorder()
    wrapped, fill = dict(executors.WEB_TOOLS), executors.fill_text_from_context
    bar.install_recorder()
    assert executors.WEB_TOOLS == wrapped and wrapped["web_url_read"] is not fake_tools["web_url_read"]
    assert executors.fill_text_from_context is fill


def test_a_tool_call_outside_a_run_is_not_recorded(fake_tools):
    bar.install_recorder()
    assert asyncio.run(executors.WEB_TOOLS["searxng_web_search"](query="q")) == {"query": "q", "results": []}


class FakeS3:
    """Dict-backed, two keys per listing page."""

    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body):
        self.objects[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken="0"):
        keys = sorted(key for bucket, key in self.objects if bucket == Bucket and key.startswith(Prefix))
        start = int(ContinuationToken)
        page = {"IsTruncated": start + 2 < len(keys)}
        if keys[start : start + 2]:
            page["Contents"] = [{"Key": key} for key in keys[start : start + 2]]
        if page["IsTruncated"]:
            page["NextContinuationToken"] = str(start + 2)
        return page


@pytest.fixture(params=["local", "r2"])
def store(request, tmp_path):
    if request.param == "local":
        return bar.LocalStore(str(tmp_path / "run"))
    return bar.R2Store(FakeS3(), "bucket", "bar/run-1/")


def test_stores_round_trip(store):
    assert store.get("header.json") is None and store.keys("") == []
    store.put("header.json", "{}")
    for name in "bca":
        store.put(f"clips/{name}.jsonl", f"{name} ñ")
    store.append("health.jsonl", "one")
    store.append("health.jsonl", "two")
    assert store.get("clips/b.jsonl") == "b ñ"
    assert store.get("health.jsonl") == "one\ntwo\n"
    assert store.keys("clips/") == ["clips/a.jsonl", "clips/b.jsonl", "clips/c.jsonl"]
    assert store.keys("") == ["clips/a.jsonl", "clips/b.jsonl", "clips/c.jsonl", "header.json", "health.jsonl"]
    store.put("clips/a.jsonl", "again")
    assert store.get("clips/a.jsonl") == "again"


def test_r2_store_stays_inside_its_prefix_and_lets_other_errors_through():
    s3 = FakeS3()
    first, second = bar.R2Store(s3, "bucket", "bar/one/"), bar.R2Store(s3, "bucket", "bar/two/")
    first.put("header.json", "1")
    assert second.get("header.json") is None and second.keys("") == []
    assert list(s3.objects) == [("bucket", "bar/one/header.json")]

    def denied(Bucket, Key):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

    s3.get_object = denied
    with pytest.raises(ClientError):
        first.get("header.json")


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


def after(seconds):
    return NOW + timedelta(seconds=seconds)


@pytest.fixture
def follower(monkeypatch, tmp_path):
    """A follower on fakes: `feed` is what production has finished (a row's `at` delays it), `health` the readings."""
    for name in bar.REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("STAGE3_PREFETCH_SOURCES", "true")
    monkeypatch.setenv("VERDAD_SHA", "abc123")
    monkeypatch.setattr(bar.web_tools, "SEARXNG_URL", "http://searx")
    monkeypatch.setattr(executors, "WEB_TOOLS", dict(executors.WEB_TOOLS))

    class World:
        clock, source = Clock(), FakeSource()
        root = str(tmp_path / "stores")
        store = bar.LocalStore(os.path.join(root, "t"))
        feed, health, poll_errors, fail = [], [], [], set()
        ran, poll_times, in_flight, peak, clip_seconds = [], [], 0, 0, 0
        tool_calls = []

        def run(self, *argv):
            args = bar.build_parser().parse_args(["follow", "--run-id", "t", "--store", self.root, *argv])
            return asyncio.run(bar.follow(args, self.store, self.source, None, self.clock, self.clock.sleep))

        def clip_files(self):
            return self.store.keys("clips/")

    world = World()

    def poll(supabase, active_prompt_id, seen, now):
        world.poll_times.append(now)
        if world.poll_errors:
            raise world.poll_errors.pop(0)
        return [
            {k: v for k, v in row.items() if k != "at"} | {"prod_overall": row["confidence_scores"]["overall"]}
            for row in world.feed
            if row.get("at", NOW) <= now and row["id"] not in seen
        ]

    async def run_clip(snippet, weight, arms, runs, gemini_client, data_source, workdir, now):
        world.ran.append(snippet["id"])
        world.in_flight += 1
        world.peak = max(world.peak, world.in_flight)
        for _ in range(3):
            await asyncio.sleep(0)
        world.clock.now += timedelta(seconds=world.clip_seconds)
        world.in_flight -= 1
        if snippet["id"] in world.fail:
            raise RuntimeError("no audio")
        clip = {
            "kind": "clip",
            "snippet_id": snippet["id"],
            "weight": weight,
            "prod_overall": snippet["prod_overall"],
            "prefetched": 2,
            "outage": False,
        }
        run = {"kind": "run", "snippet_id": snippet["id"], "ok": True, "overall": snippet["prod_overall"]}
        run |= {"schema_ok": True, "response": {"title": "t"}, "grounding": {"g": 1}, "tool_calls": world.tool_calls}
        return [clip, *(run | {"arm": arm.name, "run": i} for arm in arms for i in range(runs))]

    async def unresponsive():
        return world.health.pop(0) if world.health else set()

    monkeypatch.setattr(bar, "poll", poll)
    monkeypatch.setattr(bar, "run_clip", run_clip)
    monkeypatch.setattr(bar, "searxng_unresponsive", unresponsive)
    return world


AA = ("--arm", "aa=active")


@pytest.mark.parametrize("broken", ["STAGE3_PREFETCH_SOURCES", "PARALLEL_API_KEY", "SUPABASE_URL", "tool url"])
def test_main_refuses_follow_before_it_builds_a_client(follower, monkeypatch, broken):
    if broken == "tool url":  # in .env only: the variable is set, the search tool read it too early
        monkeypatch.setattr(bar.web_tools, "SEARXNG_URL", "")
    else:
        monkeypatch.delenv(broken)
    monkeypatch.setattr(bar.EvalDataSource, "from_env", lambda: pytest.fail("built a client"))
    assert bar.main(["follow", "--run-id", "t", *AA, "--store", follower.root]) == 2
    assert follower.store.keys("") == []


def test_follow_refuses_a_bad_arm(follower):
    assert follower.run("--arm", "baseline=active") == 2
    assert follower.store.keys("") == []


def test_rozio_bar_probes_mcp_records_calls_and_keeps_runs_separate(follower, monkeypatch):
    from contextlib import asynccontextmanager

    monkeypatch.setenv("STAGE3_WEB_PROVIDER", "rozio")
    monkeypatch.setenv("ROZIO_API_KEY", "fixture-key")
    monkeypatch.delenv("SEARXNG_URL")
    monkeypatch.setattr(bar.web_tools, "SEARXNG_URL", "")
    monkeypatch.setattr(bar, "searxng_unresponsive", lambda: pytest.fail("unexpected SearXNG probe"))
    # install_recorder wraps methods on this class.
    monkeypatch.setattr(bar.rozio, "Rozio", type("TestRozio", (bar.rozio.Rozio,), {}))
    tools = [SimpleNamespace(name=name) for name in ("search", "open", "offload")]
    client = AsyncMock()
    client.list_tools.side_effect = [SimpleNamespace(tools=[]), SimpleNamespace(tools=tools)]

    @asynccontextmanager
    async def connect(key):
        yield client

    monkeypatch.setattr(bar.rozio, "connect", connect)
    bar._check_env()
    assert follower.run(*AA, "--hours", "0.25") == 0
    header = json.loads(follower.store.get("header.json"))
    assert header["web_provider"] == "rozio" and header["pause_engines"] == [bar.PROBE_FAILED]
    assert [r["unresponsive"] for r in bar._lines(follower.store.get("health.jsonl"))] == [[bar.PROBE_FAILED], []]
    client.call_tool.assert_not_awaited()
    search = executors.offered_tools()["rozio_search"]
    assert FunctionDeclaration.from_callable_with_api_option(callable=search).parameters.required == ["query"]
    monkeypatch.setattr(bar.rozio, "_request", AsyncMock(return_value={"session_id": "real", "results": []}))
    calls = []
    monkeypatch.setattr(bar, "_TOOL_CALLS", SimpleNamespace(get=lambda: calls))
    asyncio.run(search(query="one"))
    assert len(calls) == 1 and calls[0]["tool"] == "rozio_search" and "real" not in str(calls)
    monkeypatch.delenv("STAGE3_WEB_PROVIDER")
    assert follower.run(*AA, "--hours", "0.25") == bar.REFUSED


def test_follow_writes_the_header_with_the_rules_before_the_first_clip(follower, monkeypatch):
    monkeypatch.setattr(
        bar, "load_candidate_from_dir", lambda d: ACTIVE_PROMPT | {"id": f"tree:{d}", "user_prompt": "b"}
    )
    follower.feed = [polled("a")]
    assert follower.run(*AA, "--arm", "b2=prompts", "--hours", "0.25", "--margin-high", "9", "--runs", "1") == 0
    header = json.loads(follower.store.get("header.json"))
    digest = header["arms"]["baseline"]
    assert len(digest) == 16 and header["arms"] == {"baseline": digest, "aa": digest, "b2": header["arms"]["b2"]}
    assert header["arms"]["b2"] != digest
    assert header == report.DEFAULT_RULES | {
        "run_id": "t",
        "git_sha": "abc123",
        "started_at": NOW.isoformat(),
        "margin_high": 9.0,
        "margin_feed": 2.5,
        "feed_line": review_threshold(stage3_main_model()),
        "runs": 1,
        "pause_engines": ["probe-failed", "bing"],
        "poll_s": 900,
        "model": stage3_main_model(),
        "arms": header["arms"],
        "prompts": {"baseline": "pv (v1.0.0)", "aa": "pv (v1.0.0)", "b2": "tree:prompts (v1.0.0)"},
    }
    rows = [json.loads(line) for line in follower.store.get("clips/a.jsonl").splitlines()]
    assert [row["kind"] for row in rows] == ["clip", "run", "run", "run"]
    assert rows[0]["started_at"] == rows[0]["finished_at"] == NOW.isoformat() and rows[0]["excerpt"]
    assert rows[0]["git_sha"] == "abc123"
    assert all(getattr(tool, "bar_recorded", False) for tool in executors.WEB_TOOLS.values())
    assert rows[1]["response"] == {"title": "t"}


def test_follow_resumes_without_rerunning(follower):
    follower.feed = [polled("a"), polled("b")]
    assert follower.run(*AA, "--max-clips", "1") == 0
    assert follower.ran == ["a"] and follower.clock.now == NOW
    header = follower.store.get("header.json")
    follower.clock.now = after(600)
    assert follower.run(*AA, "--hours", "0.25") == 0
    assert follower.ran == ["a", "b"] and follower.clip_files() == ["clips/a.jsonl", "clips/b.jsonl"]
    assert follower.store.get("header.json") == header
    assert follower.poll_times == [NOW, after(600)], "--hours counts from the first start"


def test_follow_refuses_a_restart_under_other_arms_or_rules(follower):
    follower.feed = [polled("a"), polled("b")]
    assert follower.run(*AA, "--max-clips", "1") == 0
    assert follower.run("--arm", "bb=active") == 2
    assert follower.run(*AA, "--runs", "3") == 2
    assert follower.run(*AA, "--margin-feed", "5") == 2
    header = json.loads(follower.store.get("header.json"))
    follower.store.put("header.json", json.dumps(header | {"pause_engines": ["google", "probe-failed"]}))
    assert follower.run(*AA) == 2
    assert follower.ran == ["a"]


def test_follow_skips_near_copies_also_after_a_restart(follower):
    follower.source.excerpts = dict.fromkeys("abc", EXCERPT)
    follower.feed = [polled("a"), polled("b"), polled("other")]
    assert follower.run(*AA, "--hours", "0.25") == 0
    assert follower.ran == ["a", "other"]
    follower.feed.append(polled("c"))
    assert follower.run(*AA, "--hours", "0.5") == 0
    assert follower.ran == ["a", "other"] and len(follower.poll_times) == 2


def test_follow_skips_a_near_copy_that_arrives_in_a_later_round(follower):
    follower.source.excerpts = dict.fromkeys("ab", EXCERPT)
    follower.feed = [polled("a"), polled("b") | {"at": after(900)}]
    assert follower.run(*AA, "--hours", "0.5") == 0
    assert follower.ran == ["a"] and len(follower.poll_times) == 2


def test_follow_takes_weights_from_the_production_score(follower):
    low = [str(i) for i in range(40) if bar.pick_weight(str(i), 50) == 2][:2]
    skipped = next(str(i) for i in range(40) if bar.pick_weight(str(i), 50) == 0)
    follower.feed = [polled(low[0], 50), polled(skipped, 50), polled("high", 85), polled(low[1], 84.9)]
    assert follower.run(*AA, "--hours", "0.25") == 0
    assert follower.ran == [low[0], "high", low[1]]
    weights = {key: json.loads(follower.store.get(key).splitlines()[0])["weight"] for key in follower.clip_files()}
    assert weights == {f"clips/{low[0]}.jsonl": 2, "clips/high.jsonl": 1, f"clips/{low[1]}.jsonl": 2}


def test_follow_runs_through_other_engines_down_and_the_report_marks_the_clips_around_an_outage(follower):
    follower.feed = [polled("a"), polled("b") | {"at": after(900)}, polled("c") | {"at": after(3600)}]
    follower.health = [set(), {"google", "brave"}, {"probe-failed"}, {"brave"}, set(), {"probe-failed"}]
    assert follower.run(*AA, "--hours", "1.25") == 0
    assert follower.poll_times == [NOW, after(900), after(2700), after(3600)], "an engine down is production's state"
    assert follower.ran == ["a", "b", "c"]
    readings = [json.loads(line) for line in follower.store.get("health.jsonl").splitlines()]
    assert readings == [
        {"at": NOW.isoformat(), "unresponsive": []},
        {"at": after(900).isoformat(), "unresponsive": ["brave", "google"]},
        {"at": after(1800).isoformat(), "unresponsive": ["probe-failed"]},
        {"at": after(2700).isoformat(), "unresponsive": ["brave"]},
        {"at": after(3600).isoformat(), "unresponsive": []},
        {"at": after(4500).isoformat(), "unresponsive": ["probe-failed"]},
    ]
    header, rows = bar.load_run(follower.store)
    outage = {row["snippet_id"]: row["outage"] for row in rows if row["kind"] == "clip"}
    assert outage == {"a": False, "b": True, "c": True}
    assert (header["rounds_paused"], header["rounds"]) == (2, 6)
    assert header["engines_down"] == {"brave": 2, "google": 1}


def test_follow_pauses_while_bing_does_not_answer(follower):
    follower.feed = [polled("a")]
    follower.health = [{"bing"}, {"bing news", "google"}]
    assert follower.run(*AA, "--hours", "0.5") == 0
    assert follower.poll_times == [after(900)], "bing carries production's searches: no kit load once it stops"
    assert follower.ran == ["a"]
    header, _ = bar.load_run(follower.store)
    assert (header["rounds_paused"], header["rounds"]) == (1, 3)


def test_follow_polls_every_poll_s_and_stops_after_hours(follower):
    follower.feed = [polled("a")]
    follower.clip_seconds = 300
    assert follower.run(*AA, "--hours", "0.5") == 0
    assert follower.poll_times == [NOW, after(900)] and follower.clock.now == after(1800)
    assert follower.ran == ["a"]


@pytest.mark.parametrize("cap, peak", [("1", 1), ("4", 1), ("12", 3)])
def test_follow_caps_the_clips_in_flight(follower, cap, peak):
    follower.feed = [polled(f"clip-{i}") for i in range(5)]
    assert follower.run(*AA, "--hours", "0.25", "--max-in-flight", cap) == 0
    assert follower.peak == peak and len(follower.ran) == 5


def test_follow_stops_at_max_clips_without_waiting(follower):
    follower.feed = [polled(f"clip-{i}") for i in range(5)]
    assert follower.run(*AA, "--max-clips", "2") == 0
    assert follower.ran == ["clip-0", "clip-1"] and len(follower.clip_files()) == 2
    assert follower.clock.now == NOW


def test_follow_rechecks_the_age_when_the_clips_turn_comes(follower):
    aging = (NOW - timedelta(hours=2, minutes=55)).isoformat()
    follower.source.recorded_at = {"aging": aging}
    follower.feed = [polled("fresh"), polled("aging", recorded_at=aging)]
    follower.clip_seconds = 600
    assert follower.run(*AA, "--hours", "0.5", "--max-in-flight", "4") == 0
    assert follower.ran == ["fresh"] and follower.clip_files() == ["clips/fresh.jsonl"]


def test_follow_outlives_a_failed_poll_a_failed_clip_and_a_missing_snippet(follower):
    follower.feed = [polled("bad"), polled("gone"), polled("good")]
    follower.fail, follower.source.missing = {"bad"}, {"gone"}
    follower.poll_errors = [RuntimeError("supabase 521")]
    assert follower.run(*AA, "--hours", "0.75") == 0
    assert follower.ran == ["bad", "good"], "a clip that failed is not tried again"
    assert follower.clip_files() == ["clips/good.jsonl"] and len(follower.poll_times) == 3


def test_follow_ends_the_run_when_production_activates_another_prompt(follower):
    follower.feed = [polled("a"), polled("b") | {"at": after(900)}]
    follower.source.prompts = [ACTIVE_PROMPT, ACTIVE_PROMPT, ACTIVE_PROMPT | {"id": "pv-next"}]
    assert follower.run(*AA) == 3
    assert follower.ran == ["a"] and follower.poll_times == [NOW]
    assert len(follower.store.get("health.jsonl").splitlines()) == 3
    assert follower.run(*AA) == 2, "the stored run belongs to the old prompt"


class FlakyStore(bar.LocalStore):
    """Fails the first `failures[name]` writes of keys starting with `name`."""

    def __init__(self, root, **failures):
        super().__init__(root)
        self.failures = failures

    def put(self, key, text):
        for name in self.failures:
            if key.startswith(name) and self.failures[name] > 0:
                self.failures[name] -= 1
                raise ConnectionError("r2 is down")
        super().put(key, text)


def test_follow_retries_a_store_write(follower):
    follower.store = FlakyStore(follower.store.root, clips=2, health=2)
    follower.feed = [polled("a")]
    assert follower.run(*AA, "--max-clips", "1") == 0
    assert follower.clip_files() == ["clips/a.jsonl"] and follower.store.failures == {"clips": 0, "health": 0}
    assert len(follower.store.get("health.jsonl").splitlines()) == 2


def test_follow_starts_no_clip_while_the_store_is_down_and_outlives_a_lost_clip(follower):
    follower.store = FlakyStore(follower.store.root, health=4, clips=4)
    follower.feed = [polled("a"), polled("b") | {"at": after(1800)}]
    assert follower.run(*AA, "--hours", "1") == 0
    assert follower.poll_times[0] > NOW, "the first round could not store its reading, so it picked nothing"
    assert follower.ran == ["a", "b"] and follower.clip_files() == ["clips/b.jsonl"]


def test_load_run_judges_a_run_by_the_pause_rule_it_was_started_with(follower):
    follower.feed = [polled("a")]
    follower.health = [{"google"}]
    assert follower.run(*AA, "--hours", "0.25") == 0
    header = json.loads(follower.store.get("header.json"))
    follower.store.put("header.json", json.dumps(header | {"pause_engines": ["google", "probe-failed"]}))
    header, rows = bar.load_run(follower.store)
    assert header["rounds_paused"] == 1
    assert [row["outage"] for row in rows if row["kind"] == "clip"] == [True]


def test_load_run_slims_the_rows_and_keeps_the_store_whole(follower):
    follower.feed = [polled("a")]
    follower.tool_calls = [
        {"tool": "web_url_read", "args": {"url": "u"}, "seconds": 1.0, "result": {"failed": True, "error": "403"}},
        {"tool": "searxng_web_search", "args": {"query": "q"}, "seconds": 1.0, "result": {"results": ["x" * 500]}},
        {"tool": "web_url_read", "args": {"url": "v"}, "seconds": 9.0, "error": "TimeoutError: slow page"},
    ]
    assert follower.run(*AA, "--hours", "0.25") == 0
    header, rows = bar.load_run(follower.store)
    assert header["run_id"] == "t" and [row["kind"] for row in rows] == ["clip"] + ["run"] * 4
    assert "excerpt" not in rows[0]
    assert all("response" not in row and "grounding" not in row for row in rows)
    assert rows[1]["tool_calls"] == [
        {"tool": "web_url_read", "result": {"failed": True}},
        {"tool": "searxng_web_search"},
        {"tool": "web_url_read", "error": "TimeoutError: slow page"},
    ]
    assert '"results": ["xxx' in follower.store.get("clips/a.jsonl")


def test_load_run_keeps_what_the_report_reads_of_the_answer(follower):
    follower.feed = [polled("a")]
    assert follower.run(*AA, "--hours", "0.25") == 0
    _, rows = bar.load_run(follower.store)
    assert "context_chars" not in rows[0]
    assert all({"context_chars", "political_score", "emotional_tone"} <= set(row) for row in rows[1:])
    answer = valid_response() | {"political_leaning": {"score": -0.5}, "emotional_tone": []}
    assert bar._slim({"response": answer}) == {"context_chars": 6, "political_score": -0.5, "emotional_tone": True}
    assert bar._slim({"response": None}) == {"context_chars": None, "political_score": None, "emotional_tone": False}


def test_report_command_reads_the_store_and_writes_the_file(follower, tmp_path):
    follower.feed = [polled("a"), polled("b")]
    assert follower.run(*AA, "--hours", "0.25") == 0
    out = tmp_path / "bar-report.md"
    assert bar.main(["report", "--run-id", "t", "--store", follower.root, "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "# Stage 3 bar report: t" in text and "### aa" in text and "**Verdict:" in text
    assert "Clips: 2" in text


def test_report_command_on_an_empty_store_says_no_data(tmp_path):
    out = tmp_path / "bar-report.md"
    assert bar.main(["report", "--run-id", "none", "--store", str(tmp_path), "--out", str(out)]) == 0
    assert "no data" in out.read_text(encoding="utf-8")


def test_report_command_pools_a_second_run_of_the_same_store(follower, tmp_path, capsys):
    follower.feed = [polled("a")]
    assert follower.run(*AA, "--hours", "0.25") == 0
    second = bar.LocalStore(os.path.join(follower.root, "u"))
    second.put("header.json", follower.store.get("header.json").replace('"run_id": "t"', '"run_id": "u"'))
    second.put("clips/b.jsonl", follower.store.get("clips/a.jsonl").replace('"snippet_id": "a"', '"snippet_id": "b"'))
    out = tmp_path / "pooled.md"
    assert bar.main(["report", "--run-id", "t", "--pool", "u", "--store", follower.root, "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "# Stage 3 bar report: t + u" in text and "Clips: 2" in text
    assert bar.main(["report", "--run-id", "t", "--pool", "t", "--store", follower.root, "--out", str(out)]) == 2
    assert "clips in both runs: 1" in capsys.readouterr().err


def dumped(store):
    lines = []
    bar.dump_run(store, write=lines.append, sleep=lambda seconds: None)
    return lines


def test_dump_and_load_carry_a_run_through_a_log_into_a_local_store(follower, tmp_path, monkeypatch):
    monkeypatch.setattr(bar, "READBACK_CHUNK", 200)
    follower.feed = [polled("a"), polled("b")]
    follower.health = [{"google"}]
    assert follower.run(*AA, "--hours", "0.25") == 0
    lines = dumped(follower.store)
    assert len(lines) > 3 and lines[-1].startswith("RB1 END sha256=")
    assert all(len(line) < 230 for line in lines)
    # As `fly logs` prints them: a prefix, colour codes, other lines between.
    log = "boot\n" + "\n".join(f"2026-12-23T04:00:00Z app[e82] sjc [info]\x1b[32m{line}\x1b[0m" for line in lines)
    copy = bar.LocalStore(str(tmp_path / "copy"))
    assert bar.load_dump(log, copy) == 2
    assert bar.load_run(copy) == bar.load_run(follower.store)
    assert copy.get("header.json") == follower.store.get("header.json")
    assert '"response"' in follower.store.get("clips/a.jsonl") and '"response"' not in copy.get("clips/a.jsonl")


def test_load_dump_refuses_a_log_with_a_lost_or_changed_line(follower, tmp_path, monkeypatch):
    monkeypatch.setattr(bar, "READBACK_CHUNK", 200)
    follower.feed = [polled("a")]
    assert follower.run(*AA, "--hours", "0.25") == 0
    lines = dumped(follower.store)
    total = len(lines) - 1
    copy = bar.LocalStore(str(tmp_path / "copy"))
    with pytest.raises(ValueError, match=f"incomplete dump: 1 of {total} lines missing"):
        bar.load_dump("\n".join(lines[:1] + lines[2:]), copy)
    with pytest.raises(ValueError, match="incomplete dump: no end line"):
        bar.load_dump("\n".join(lines[:-1]), copy)
    with pytest.raises(ValueError, match="incomplete dump: no line"):
        bar.load_dump("nothing of a dump", copy)
    changed = [lines[0], f"RB1 2/{total} {lines[0].split(' ')[2]}", *lines[2:]]
    with pytest.raises(ValueError, match="checksum mismatch"):
        bar.load_dump("\n".join(changed), copy)
    assert copy.keys("") == []


def test_load_dump_refuses_a_folder_with_a_clip_the_dump_does_not_hold(follower, tmp_path):
    follower.feed = [polled("a")]
    assert follower.run(*AA, "--hours", "0.25") == 0
    log = "\n".join(dumped(follower.store))
    copy = bar.LocalStore(str(tmp_path / "copy"))
    assert bar.load_dump(log, copy) == 1
    assert bar.load_dump(log, copy) == 1
    copy.put("clips/b.jsonl", "{}\n")
    copy.put("header.json", "{}")
    with pytest.raises(ValueError, match="the folder holds a clip the dump does not: clips/b.jsonl"):
        bar.load_dump(log, copy)
    assert copy.get("header.json") == "{}"


def test_load_dump_writes_run_files_only(tmp_path):
    copy = bar.LocalStore(str(tmp_path / "copy"))
    with pytest.raises(ValueError, match="unexpected file in the dump: clips/../../x.jsonl"):
        bar.load_dump("\n".join(bar._dump_lines({"header.json": "{}", "clips/../../x.jsonl": "{}"})), copy)
    assert copy.keys("") == [] and not (tmp_path / "x.jsonl").exists()


def test_dump_and_load_commands_feed_the_report(follower, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(bar, "READBACK_PAUSE_S", 0)
    follower.feed = [polled("a")]
    assert follower.run(*AA, "--hours", "0.25") == 0
    assert bar.main(["dump", "--run-id", "t", "--store", follower.root]) == 0
    log = tmp_path / "machine.log"
    log.write_text(capsys.readouterr().out, encoding="utf-8")
    local = str(tmp_path / "local")
    assert bar.main(["load", "--run-id", "t", "--store", local, "--log", str(log)]) == 0
    assert "clips: 1" in capsys.readouterr().out
    out = tmp_path / "bar-report.md"
    assert bar.main(["report", "--run-id", "t", "--store", local, "--out", str(out)]) == 0
    assert "Clips: 1" in out.read_text(encoding="utf-8")


def test_load_command_refuses_a_broken_log_and_the_bucket(tmp_path, capsys):
    log = tmp_path / "machine.log"
    log.write_text("nothing of a dump", encoding="utf-8")
    assert bar.main(["load", "--run-id", "t", "--store", str(tmp_path / "local"), "--log", str(log)]) == 2
    assert "incomplete dump" in capsys.readouterr().err
    assert bar.main(["load", "--run-id", "t", "--store", "r2", "--log", str(log)]) == 2
    assert "local folder" in capsys.readouterr().err


@pytest.mark.parametrize("spec", ["local", "r2"])
def test_main_hands_follow_the_production_client_and_the_store(follower, monkeypatch, tmp_path, spec):
    source = SimpleNamespace(s3=FakeS3(), bucket="audio")
    got = {}

    async def follow(args, store, data_source, gemini_client):
        got.update(store=store, source=data_source, client=gemini_client, hours=args.hours)
        return 0

    monkeypatch.setattr(bar.EvalDataSource, "from_env", lambda: source)
    monkeypatch.setattr(bar.genai, "Client", lambda **kwargs: kwargs)
    monkeypatch.setattr(bar, "follow", follow)
    store = "r2" if spec == "r2" else str(tmp_path)
    assert bar.main(["follow", "--run-id", "t", *AA, "--store", store]) == 0
    assert got["client"] == {"api_key": "x", "http_options": GEMINI_HTTP_OPTIONS}
    assert got["source"] is source and got["hours"] == 48
    got["store"].put("header.json", "{}")
    if spec == "r2":
        assert list(source.s3.objects) == [("audio", "bar/t/header.json")]
    else:
        assert (tmp_path / "t" / "header.json").read_text() == "{}"


@pytest.mark.parametrize("option", ["--runs", "--max-in-flight", "--max-clips"])
def test_parser_refuses_a_count_below_one(option):
    with pytest.raises(SystemExit):
        bar.build_parser().parse_args(["follow", "--run-id", "t", "--store", "s", *AA, option, "0"])


def test_build_arms_takes_the_active_prompt_and_directories_and_rejects_bad_names(monkeypatch):
    monkeypatch.setattr(bar, "load_candidate_from_dir", lambda d: {"id": f"tree:{d}"})

    def build(*specs):
        argv = ["follow", "--run-id", "t", "--store", "s", *(part for spec in specs for part in ("--arm", spec))]
        return bar.build_arms(bar.build_parser().parse_args(argv), FakeSource())

    arms = build("aa=active", "b2=prompts")
    assert [arm.name for arm in arms] == ["baseline", "aa", "b2"]
    assert arms[1].prompt_version is arms[0].prompt_version is ACTIVE_PROMPT
    assert arms[2].prompt_version == {"id": "tree:prompts"}
    for bad in (["baseline=active"], ["no-source"], ["=prompts"], ["aa="], ["aa=active", "aa=prompts"]):
        with pytest.raises(ValueError, match="--arm"):
            build(*bad)


def fake_aiohttp(payload=None, errors=(), requests=None):
    """`errors`: one per request, None for a request that answers; requests past its end answer."""
    errors = list(errors)

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def raise_for_status(self):
            if errors and (error := errors.pop(0)):
                raise error

        async def json(self):
            return payload

    class Session(Response):
        def __init__(self, **kwargs):
            pass

        def get(self, url, params):
            if requests is not None:
                requests.append((url, params))
            return Response()

    return SimpleNamespace(ClientSession=Session, TCPConnector=lambda **kwargs: None)


def test_searxng_unresponsive_names_the_engines(monkeypatch):
    requests = []
    payload = {"results": [], "unresponsive_engines": [["google", "Suspended: CAPTCHA"], ["brave", "timeout"]]}
    monkeypatch.setattr(bar, "aiohttp", fake_aiohttp(payload, requests=requests))
    monkeypatch.setattr(bar.web_tools, "SEARXNG_URL", "http://searx")
    assert asyncio.run(bar.searxng_unresponsive()) == {"google", "brave"}
    assert requests == [("http://searx/search", {"q": "noticias", "format": "json"})]
    monkeypatch.setattr(bar, "aiohttp", fake_aiohttp({"results": []}))
    assert asyncio.run(bar.searxng_unresponsive()) == set()


def test_searxng_unresponsive_reports_a_failed_probe_only_after_three_tries(monkeypatch):
    monkeypatch.setattr(bar, "PROBE_PAUSE_S", 0)
    requests, payload = [], {"unresponsive_engines": [["brave", "timeout"]]}
    monkeypatch.setattr(bar, "aiohttp", fake_aiohttp(payload, [RuntimeError("502")] * 2, requests))
    assert asyncio.run(bar.searxng_unresponsive()) == {"brave"} and len(requests) == 3
    monkeypatch.setattr(bar, "aiohttp", fake_aiohttp(payload, [RuntimeError("502")] * 3, requests))
    assert asyncio.run(bar.searxng_unresponsive()) == {"probe-failed"} and len(requests) == 6


WORDS = [
    {"start": 99.9, "end": 100.2, "text": "antes"},
    {"start": 100.0, "end": 100.4, "text": "El"},
    {"start": 119.9, "end": 120.3, "text": "gobierno"},
    {"start": 120.0, "end": 120.5, "text": "oculta"},
    {"start": 165.2, "end": 165.9, "text": "cifras"},
    {"start": 170.0, "end": 170.4, "text": "después"},
]


def test_clip_text_keeps_the_words_inside_the_clip_timed_from_its_start():
    assert bar.clip_text(WORDS, 100.0, 70.0) == "[00:00] El gobierno\n[00:20] oculta\n[01:00] cifras"
    assert bar.clip_text(WORDS, 500.0, 70.0) == ""


class TranscriptSupabase:
    def __init__(self, stage_1):
        self.stage_1, self.asked = stage_1, []

    def get_snippet_by_id(self, id, select="*"):
        self.asked.append((id, select))
        return {"stage_1_llm_response": self.stage_1}


def stage_1_text(words=WORDS, transcriptor="faster-whisper-large-v3"):
    return {
        "transcriptor": transcriptor,
        "timestamped_transcription": {"timestamped_transcription": "", "words": words},
    }


def text_snippet():
    # The clip starts 100 s into its recording.
    snippet = full_snippet()
    snippet["audio_file"]["recorded_at"] = "2026-12-10T10:28:20Z"
    return snippet


@pytest.fixture
def clip_audio(monkeypatch):
    """Sets the decoded length of the clip's audio in ms; 70 s until a test sets another."""

    def set_ms(ms):
        monkeypatch.setattr(bar.AudioSegment, "from_file", lambda path: range(ms))

    set_ms(70_000)
    return set_ms


def test_clip_transcript_cuts_the_stage_1_words_at_the_clips_place_in_the_recording(clip_audio):
    supabase = TranscriptSupabase(stage_1_text())
    assert bar.clip_transcript(supabase, text_snippet(), "clip.mp3") == (
        "[00:00] El gobierno\n[00:20] oculta\n[01:00] cifras",
        "faster-whisper-large-v3",
    )
    assert supabase.asked == [("clip-1", "stage_1_llm_response(timestamped_transcription, transcriptor)")]


def test_clip_transcript_ends_where_the_audio_ends_not_at_the_rounded_stored_duration(clip_audio):
    clip_audio(70_400)
    snippet = text_snippet() | {"duration": "00:01:10"}
    text, _ = bar.clip_transcript(TranscriptSupabase(stage_1_text()), snippet, "clip.mp3")
    assert text.endswith("[01:00] cifras después")


@pytest.mark.parametrize("stage_1", [None, {"transcriptor": "w", "timestamped_transcription": None}, stage_1_text([])])
def test_clip_transcript_refuses_a_clip_without_words(stage_1, clip_audio):
    with pytest.raises(ValueError, match="transcript"):
        bar.clip_transcript(TranscriptSupabase(stage_1), text_snippet(), "clip.mp3")


TEXT_ARMS = [*ARMS, bar.Arm("text", {"id": "pv3"}, text=True)]


def run_text_clip(tmp_path, stage_1):
    source = FakeSource()
    source.supabase = TranscriptSupabase(stage_1)
    client = object()
    rows = asyncio.run(bar.run_clip(text_snippet(), 1, TEXT_ARMS, 1, client, source, str(tmp_path), NOW))
    return rows, client


def test_run_clip_gives_a_text_arm_the_transcript_and_every_other_arm_the_audio(
    stage3, tmp_path, monkeypatch, clip_audio
):
    clients = []
    analyze = bar.tasks.analyze_with_fallback

    async def spy(client, *args):
        clients.append(client)
        return await analyze(client, *args)

    monkeypatch.setattr(bar.tasks, "analyze_with_fallback", spy)
    rows, client = run_text_clip(tmp_path, stage_1_text())
    assert clients[:2] == [client, client] and isinstance(clients[2], bar.TextClient)
    assert clients[2].transcript == "[00:00] El gobierno\n[00:20] oculta\n[01:00] cifras"
    assert (rows[0]["transcriptor"], rows[0]["transcript"]) == ("faster-whisper-large-v3", clients[2].transcript)
    assert bar._slim(rows[0])["transcriptor"] and "transcript" not in bar._slim(rows[0])
    assert [(row["arm"], row["ok"]) for row in rows[1:]] == [("baseline", True), ("b2", True), ("text", True)]
    assert len({id(call["metadata"]) for call in stage3.analyses}) == 3
    assert all(
        call["metadata"]["additional_info"]["recorded_at_iso"] == "2026-12-10T10:30:00+00:00"
        for call in stage3.analyses
    )


def test_run_clip_runs_no_arm_and_pays_no_prefetch_for_a_clip_without_a_transcript(stage3, tmp_path, clip_audio):
    with pytest.raises(ValueError, match="transcript"):
        run_text_clip(tmp_path, None)
    assert stage3.prefetches == 0 and stage3.analyses == []


def test_run_clip_without_a_text_arm_reads_no_transcript(stage3, tmp_path):
    rows, _ = run_clip(tmp_path)  # FakeSource.supabase is None: a read would raise
    assert "transcriptor" not in rows[0]


@pytest.mark.parametrize("cached", [False, True])
def test_text_client_runs_the_production_executor_without_an_upload_and_with_the_transcript_for_the_audio(
    cached, monkeypatch, fake_tools
):
    monkeypatch.setattr(executors.prompt_cache, "_CACHES", {})
    inner = Mock()
    inner.caches.list.return_value = []
    inner.caches.create.return_value.name = "caches/x"
    search = SimpleNamespace(name="searxng_web_search", args={"query": "q"})
    inner.aio.models.generate_content = AsyncMock(
        side_effect=[
            Mock(usage_metadata=None, candidates=[Mock(content=Mock(parts=[Mock(function_call=search)]))]),
            Mock(
                text=json.dumps(valid_response()),
                usage_metadata=None,
                candidates=[Mock(content=Mock(parts=[]), finish_reason=None)],
            ),
        ]
    )
    sources = [{"title": "a", "url": "https://a.example", "excerpts": ["e"]}]
    result = asyncio.run(
        executors.Stage3Executor.run_async(
            gemini_client=bar.TextClient(inner, "[00:00] El gobierno"),
            model_name=stage3_main_model(),
            audio_file="clip.mp3",
            metadata={"additional_info": {"recorded_at_iso": "2026-12-10T10:30:00+00:00"}},
            prompt_version=ACTIVE_PROMPT,
            prefetched_sources=sources,
            cache_prompt=cached,
        )
    )
    assert result["response"]["confidence_scores"]["verification_status"] == "verified_false"
    inner.files.upload.assert_not_called()
    inner.files.delete.assert_not_called()
    first, second = (call.kwargs for call in inner.aio.models.generate_content.await_args_list)
    for request in (first, second):
        parts = [part for content in request["contents"] if isinstance(content, Content) for part in content.parts]
        assert not any(part.file_data for part in parts)
        assert [part.text for part in parts].count(bar.TRANSCRIPT_HEADER + "[00:00] El gobierno") == 1
    (content,) = first["contents"]
    assert content.parts[0].text.startswith(("\n\n" if cached else "u\n\n") + "## Snippet Data")
    assert content.parts[1].text == bar.TRANSCRIPT_HEADER + "[00:00] El gobierno"
    assert content.parts[2].text.startswith(executors.PREFETCHED_SOURCES_HEADER)
    assert first["config"].cached_content == ("caches/x" if cached else None)
    assert inner.caches.create.call_count == cached


def test_text_client_leaves_other_requests_and_the_rest_of_the_client_alone():
    inner = Mock()
    inner.aio.models.generate_content = AsyncMock(return_value="answer")
    client = bar.TextClient(inner, "t")
    assert asyncio.run(client.aio.models.generate_content(model="m", contents=["restructure"], config=None)) == "answer"
    assert inner.aio.models.generate_content.await_args.kwargs == {
        "model": "m",
        "contents": ["restructure"],
        "config": None,
    }
    assert client.caches is inner.caches


def test_build_arms_marks_the_text_arms_and_rejects_a_name_that_is_no_candidate(monkeypatch):
    monkeypatch.setattr(bar, "load_candidate_from_dir", lambda d: {"id": f"tree:{d}"})

    def build(*argv):
        return bar.build_arms(
            bar.build_parser().parse_args(["follow", "--run-id", "t", "--store", "s", *argv]), FakeSource()
        )

    arms = build("--arm", "b2=prompts", "--arm", "text=candidates/text", "--text-arm", "text")
    assert [(arm.name, arm.text) for arm in arms] == [("baseline", False), ("b2", False), ("text", True)]
    for bad in ("baseline", "other"):
        with pytest.raises(ValueError, match="--text-arm"):
            build("--arm", "b2=prompts", "--text-arm", bad)


def test_follow_writes_the_text_arms_into_the_header_and_refuses_a_restart_under_others(follower):
    follower.feed = [polled("a"), polled("b")]
    assert follower.run(*AA, "--text-arm", "aa", "--max-clips", "1") == 0
    header = json.loads(follower.store.get("header.json"))
    assert header["text_arms"] == ["aa"] and header["arms"]["aa"] != header["arms"]["baseline"]
    assert follower.run(*AA) == 2
    assert follower.ran == ["a"]
