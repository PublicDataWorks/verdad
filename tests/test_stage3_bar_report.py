import pytest

from src.scripts import stage3_bar_report as r


def rows_for(clips):
    """clips: [(snippet_id, weight, prod_overall, {arm: [overall | None, ...]})]"""
    out = []
    for sid, weight, prod, arms in clips:
        out.append({"kind": "clip", "snippet_id": sid, "weight": weight, "prod_overall": prod, "outage": False})
        for arm, scores in arms.items():
            for i, s in enumerate(scores):
                out.append(
                    {
                        "kind": "run",
                        "snippet_id": sid,
                        "arm": arm,
                        "run": i,
                        "ok": s is not None,
                        "overall": s,
                        "schema_ok": True,
                    }
                )
    return out


def test_failed_run_counts_as_below_the_line():
    rows = rows_for([("a", 1, 90, {"baseline": [90, None]})])
    assert r.clip_rates(rows, "baseline", 85) == {"a": 0.5}
    assert r.failure_rates(rows, "baseline") == {"a": 0.5}


def test_clip_rates_count_a_run_on_the_line_and_keep_arms_apart():
    rows = rows_for([("a", 1, 90, {"baseline": [85, 84.9], "b2": [10, 10]})])
    assert r.clip_rates(rows, "baseline", 85) == {"a": 0.5}
    assert r.clip_rates(rows, "b2", 85) == {"a": 0.0}


def test_production_rates_and_weights_come_from_clip_rows():
    rows = rows_for([("a", 1, 85, {"baseline": [0]}), ("b", 2, 84.9, {"baseline": [0]})])
    assert r.production_rates(rows, 85) == {"a": 1.0, "b": 0.0}
    assert r.weights(rows) == {"a": 1, "b": 2}


def test_run_split_separates_the_two_baseline_runs():
    rows = rows_for([("a", 1, 90, {"baseline": [90, 10], "b2": [90, 90]}), ("b", 2, 10, {"baseline": [None, 90]})])
    assert r.run_split(rows, 85) == ({"a": 1.0, "b": 0.0}, {"a": 0.0, "b": 1.0})


def test_compare_weights_clips_and_is_repeatable():
    base, cand, w = {"a": 1.0, "b": 0.0}, {"a": 0.0, "b": 0.0}, {"a": 1, "b": 2}
    first = r.compare(base, cand, w)
    assert first.diff == pytest.approx(-100 / 3)
    assert first.clips == 2
    assert first == r.compare(base, cand, w)


def test_compare_without_shared_clips_is_none():
    assert r.compare({"a": 1.0}, {"b": 1.0}, {"a": 1, "b": 1}) is None


def test_compare_ignores_clips_one_arm_lacks():
    full = r.compare({"a": 1.0, "b": 0.0}, {"a": 0.0}, {"a": 1, "b": 2})
    assert full.diff == pytest.approx(-100) and full.clips == 1


def test_compare_of_equal_arms_is_exactly_zero():
    rates = {str(i): float(i % 2) for i in range(40)}
    same = r.compare(rates, dict(rates), {k: 1 + int(k) % 2 for k in rates})
    assert (same.diff, same.fail_interval, same.pass_interval) == (0.0, (0.0, 0.0), (0.0, 0.0))


def test_compare_intervals_bracket_the_difference_and_the_fail_one_is_wider():
    base = {str(i): float(i % 3 == 0) for i in range(120)}
    cand = {str(i): float(i % 4 == 0) for i in range(120)}
    got = r.compare(base, cand, {k: 1 + int(k) % 2 for k in base})
    assert got.fail_interval[0] <= got.pass_interval[0] < got.diff < got.pass_interval[1] <= got.fail_interval[1]
    assert got.fail_interval[1] - got.fail_interval[0] > got.pass_interval[1] - got.pass_interval[0]


def test_compare_resamples_all_clips_together():
    # Constant inside each weight group, so only the mix of groups in a draw can move the result.
    base = {f"h{i}": 1.0 for i in range(10)} | {f"l{i}": 0.0 for i in range(30)}
    cand = dict.fromkeys(base, 0.0)
    got = r.compare(base, cand, {k: 1 if k.startswith("h") else 2 for k in base})
    assert got.diff == pytest.approx(-100 * 10 / 70)
    assert got.fail_interval[0] < got.diff < got.fail_interval[1]


def c(diff, half):
    return r.Comparison(diff, (diff - half, diff + half), (diff - half * 0.8, diff + half * 0.8), 100)


@pytest.mark.parametrize(
    "high, feed, gap, fidelity, outage, expected",
    [
        (c(0, 2), c(0, 1), 0, c(0, 2), False, "PASS"),
        (c(-9, 2), c(0, 1), 0, c(0, 2), False, "FAIL"),
        (c(0, 2), c(2, 1), 0, c(0, 2), False, "FAIL"),
        (c(3, 2), c(0, 1), 0, c(0, 2), False, "FAIL"),  # clearly moved, though inside the margin
        (c(0, 2), c(0, 1), 3.1, c(0, 2), False, "FAIL"),
        (c(0, 2), c(0, 1), 3.0, c(0, 2), False, "PASS"),
        (c(0, 8), c(0, 1), 0, c(0, 2), False, "OPEN"),
        (c(0, 2), c(0, 4), 0, c(0, 2), False, "OPEN"),
        (None, c(0, 1), 0, c(0, 2), False, "OPEN"),
        (c(0, 2), None, 0, c(0, 2), False, "OPEN"),
        (c(0, 2), c(0, 1), 0, c(7, 2), False, "VOID"),
        (c(0, 2), c(0, 1), 0, c(6.5, 9), False, "VOID"),
        (c(0, 2), c(0, 1), 0, c(0, 2), True, "VOID"),
        (c(-9, 2), c(0, 1), 0, None, False, "VOID"),
    ],
)
def test_verdict(high, feed, gap, fidelity, outage, expected):
    assert r.verdict(high, feed, gap, fidelity, outage, r.DEFAULT_RULES)[0] == expected


def test_verdict_uses_the_margins_it_is_given():
    args = (c(0, 8), c(0, 1), 0, c(0, 2), False)
    result, causes = r.verdict(*args, r.DEFAULT_RULES)
    assert result == "OPEN" and len(causes) == 1 and "±6.0" in causes[0]
    assert r.verdict(*args, r.DEFAULT_RULES | {"margin_high": 9.0}) == ("PASS", [])


def test_verdict_is_open_below_the_minimum_sample_whatever_the_numbers_say():
    few = r.Comparison(0.0, (0.0, 0.0), (0.0, 0.0), 99)
    assert r.verdict(few, c(0, 1), 0, c(0, 2), False, r.DEFAULT_RULES) == ("OPEN", ["fewer than 100 clips"])
    assert (
        r.verdict(c(-9, 2), c(0, 1), 0, r.Comparison(10.0, (9.0, 11.0), (9.0, 11.0), 5), True, r.DEFAULT_RULES)[0]
        == "OPEN"
    )
    assert r.verdict(few, c(0, 1), 0, c(0, 2), False, r.DEFAULT_RULES | {"min_clips": 99})[0] == "PASS"


def test_compare_levels_set_the_interval_widths():
    base = {str(i): float(i % 3 == 0) for i in range(120)}
    cand = {str(i): float(i % 4 == 0) for i in range(120)}
    w = dict.fromkeys(base, 1)
    narrow = r.compare(base, cand, w, levels=(0.5, 0.5))
    assert narrow.fail_interval == narrow.pass_interval
    assert (
        narrow.fail_interval[1] - narrow.fail_interval[0]
        < r.compare(base, cand, w).pass_interval[1] - r.compare(base, cand, w).pass_interval[0]
    )


HEADER = {
    "run_id": "t1",
    "git_sha": "abc1234",
    "started_at": "2026-12-17T00:00:00+00:00",
    "margin_high": 6.0,
    "margin_feed": 2.5,
    "feed_line": 90,
    "min_clips": 30,
    "model": "gemini-3.8-flash",
    "arms": {"baseline": "h0", "b2": "h1", "worse": "h2"},
}


def steady_clips(**arms):
    """30 clips production scored 87 and 30 it scored 50; every arm in `arms` maps (index, high) to its scores."""
    clips = []
    for i in range(60):
        high = i < 30
        prod = 87 if high else 50
        clips.append((f"c{i:02d}", 1, prod, {"baseline": [prod, prod]} | {a: f(i, high) for a, f in arms.items()}))
    return clips


def flipped(i, high):
    # 4 high clips drop and 4 low clips rise: no net move, but a wide interval.
    if i < 4:
        return [50, 50]
    if 30 <= i < 34:
        return [87, 87]
    return [87, 87] if high else [50, 50]


def section(text, arm):
    return text.split(f"### {arm}\n")[1].split("\n### ")[0]


def test_render_names_each_arm_and_its_verdict():
    rows = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50], worse=lambda i, high: [50, 50]))
    assert r.arms(rows) == ["b2", "worse"]
    text = r.render(HEADER, rows)
    assert "Verdict: PASS" in section(text, "b2")
    assert "Verdict: FAIL" in section(text, "worse")
    assert "h1" in text and "abc1234" in text


def test_render_marks_the_arms_that_read_the_transcript():
    rows = rows_for(steady_clips(b2=lambda i, high: [87, 87], worse=lambda i, high: [50, 50]))
    text = r.render(HEADER | {"text_arms": ["b2"]}, rows)
    assert "baseline `h0`, b2 `h1` (transcript, no audio), worse `h2`" in text
    assert "no audio" not in r.render(HEADER, rows)


def test_render_uses_header_margins():
    rows = rows_for(steady_clips(b2=flipped))
    assert "Verdict: OPEN" in section(r.render(HEADER, rows), "b2")
    wide = r.render(HEADER | {"margin_high": 9.0}, rows)
    assert "Verdict: PASS" in section(wide, "b2") and "±9.0" in wide


def test_render_without_rows_says_no_data():
    text = r.render(HEADER, [])
    assert "no data" in text and "Verdict" not in text


def test_arm_without_a_clip_shared_with_the_baseline_is_open_with_no_data():
    rows = rows_for([("a", 1, 87, {"baseline": [87, 87]}), ("b", 1, 87, {"b2": [87, 87]})])
    verdict, numbers = r.arm_verdict(HEADER, rows, "b2")
    assert verdict == "OPEN" and numbers["high"] is None
    assert "no data" in section(r.render(HEADER, rows), "b2")


def test_arm_verdict_takes_the_failure_and_void_gaps_from_the_header():
    failing = rows_for(steady_clips(b2=lambda i, high: [None, None] if i >= 56 else ([87, 87] if high else [50, 50])))
    assert r.arm_verdict(HEADER, failing, "b2")[0] == "FAIL"
    assert r.arm_verdict(HEADER | {"failure_gap": 10.0}, failing, "b2")[0] == "PASS"
    same = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50]))
    assert r.arm_verdict(HEADER | {"void_gap": -1.0}, same, "b2")[0] == "VOID"


def test_outage_clips_are_left_out_and_void_the_run_only_past_the_limit():
    rows = rows_for(steady_clips(b2=lambda i, high: [50, 50] if i == 0 else ([87, 87] if high else [50, 50])))
    rows[0]["outage"] = True  # clip c00, the only one where b2 differs
    verdict, numbers = r.arm_verdict(HEADER, rows, "b2")
    assert verdict == "PASS" and numbers["high"].clips == 59 and numbers["outage_clips"] == 1
    assert r.arm_verdict(HEADER | {"outage_limit": 0.0}, rows, "b2")[0] == "VOID"
    assert "1 of 60" in r.render(HEADER, rows)


def test_a_run_the_schema_rejects_or_without_a_score_counts_as_a_failed_run():
    rows = rows_for([("a", 1, 90, {"baseline": [90, 90, 90, 90]})])
    rows[1]["schema_ok"], rows[2]["overall"] = False, None
    assert r.clip_rates(rows, "baseline", 85) == {"a": 0.5}
    assert r.failure_rates(rows, "baseline") == {"a": 0.5}
    assert r.clip_rates(rows, "baseline", 85, completed_only=True) == {"a": 1.0}


def test_rejection_rates_are_shares_of_answered_runs():
    rows = rows_for([("a", 1, 90, {"baseline": [90, None, 90]}), ("b", 1, 90, {"baseline": [None]})])
    rows[1]["schema_ok"] = False
    assert r.rejection_rates(rows, "baseline") == {"a": 0.5}


def test_verdict_fails_when_the_rejection_interval_lies_above_zero():
    args = (c(0, 2), c(0, 1), 0, c(0, 2), False, r.DEFAULT_RULES)
    assert r.verdict(*args, rejections=c(2, 1)) == ("FAIL", ["schema rejections are clearly up"])
    assert r.verdict(*args, rejections=c(2, 2))[0] == "PASS"
    assert r.verdict(*args, rejections=c(-2, 1))[0] == "PASS"


def test_an_arm_fails_when_it_clearly_rejects_more_than_the_baseline():
    def reject(rows, arm, first):
        clips = {f"c{i:02d}" for i in range(first, first + 10)}
        for row in rows:
            if row.get("arm") == arm and row["run"] == 0 and row["snippet_id"] in clips:
                row["schema_ok"] = False
        return rows

    lenient = HEADER | {"failure_gap": 20.0}
    rows = reject(rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50])), "b2", 40)
    verdict, numbers = r.arm_verdict(lenient, rows, "b2")
    assert (verdict, numbers["causes"]) == ("FAIL", ["schema rejections are clearly up"])
    assert numbers["rejections"].diff == pytest.approx(100 * 5 / 60)
    assert "| Schema rejections, share of answered runs | 0.0% | 8.3% | +8.3 |" in r.render(lenient, rows)
    assert r.arm_verdict(lenient, reject(rows, "baseline", 50), "b2")[0] == "PASS", "as many as the baseline"


def test_a_few_schema_rejections_fail_an_arm_only_through_the_failure_gap():
    def rejected(count):
        rows = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50]))
        for row in [row for row in rows if row.get("arm") == "b2" and row["overall"] == 50][:count]:
            row["schema_ok"] = False
        return rows

    verdict, numbers = r.arm_verdict(HEADER, rejected(1), "b2")
    assert verdict == "PASS" and (numbers["rejected"], numbers["rejected_baseline"]) == (1, 0)
    assert "| Schema rejections | 0 of 120 runs | 1 of 120 runs |" in r.render(HEADER, rejected(1))
    verdict, numbers = r.arm_verdict(HEADER, rejected(8), "b2")
    assert verdict == "FAIL" and numbers["failures"].diff > 3 and "failed runs are up" in numbers["causes"][0]


def test_fidelity_is_kit_baseline_minus_production_over_completed_runs():
    clips = steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50])
    rows = rows_for([(sid, w, prod, arms | {"baseline": [87, None]}) for sid, w, prod, arms in clips])
    _, numbers = r.arm_verdict(HEADER, rows, "b2")
    assert numbers["fidelity"].diff == pytest.approx(50.0), "low clips now at 85+, failed runs not counted"
    assert numbers["fidelity_feed"].diff == 0
    assert "Validity at the feed line" in r.render(HEADER, rows)


def test_clips_with_no_completed_run_in_either_arm_are_left_out():
    dead = [(f"d{i}", 2, 50, {"baseline": [None, None], "b2": [None, None]}) for i in range(30)]
    rows = rows_for(steady_clips(b2=flipped) + dead)
    verdict, numbers = r.arm_verdict(HEADER, rows, "b2")
    assert verdict == "OPEN" and numbers["dead_clips"] == 30 and numbers["high"].clips == 60
    assert "| Clips with no completed run in either arm, left out | 30 |" in r.render(HEADER, rows)


def test_render_counts_runs_on_another_model():
    rows = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50]))
    for row in rows:
        if row["kind"] == "run":
            row["analyzed_by"] = (
                "gemini-3.5-flash" if row["arm"] == "b2" and row["snippet_id"] < "c03" else HEADER["model"]
            )
    assert "| Runs on another model than gemini-3.8-flash | 0 of 120 | 6 of 120 |" in r.render(HEADER, rows)


def test_render_shows_what_a_slimmer_answer_changes():
    rows = rows_for(steady_clips(a4=lambda i, high: [87, 87] if high else [50, 50]))
    for row in rows:
        if row["kind"] != "run":
            continue
        slim = row["arm"] == "a4"
        final = {"candidates_token_count": 4000 if slim else 6000, "thoughts_token_count": 5000}
        row["usage"] = {"turns": [{"candidates_token_count": 300, "thoughts_token_count": 100}, final]}
        if slim and row["snippet_id"] < "c03" and row["run"] == 0:
            row["usage"]["restructure"] = {"model": "m"}
        row["own_text"] = not slim
        row |= {"context_chars": 6, "political_score": 0.5 if slim else 0.25, "emotional_tone": not slim}
    detail = section(r.render(HEADER, rows), "a4")
    assert "| Answer tokens, final turn | 6000 | 4000 |" in detail
    assert "| Thinking tokens, final turn | 5000 | 5000 |" in detail
    assert "| Context characters | 6 | 6 |" in detail
    assert "| Political score | +0.25 | +0.50 |" in detail
    assert "| Runs answered by the restructure call | 0 of 120 | 3 of 120 |" in detail
    assert "| Runs with the model's own transcription | 120 of 120 | 0 of 120 |" in detail
    assert "| Runs with emotional_tone | 120 of 120 | 0 of 120 |" in detail


def test_render_answer_lines_survive_runs_without_an_answer():
    rows = rows_for(steady_clips(a4=lambda i, high: [None, None]))
    for row in rows:
        if row["kind"] == "run" and row["arm"] == "a4":
            row |= {"usage": {}, "response": None}
        elif row["kind"] == "run":
            row["usage"] = {"turns": []}
    detail = section(r.render(HEADER, rows), "a4")
    for label in ("Answer tokens, final turn", "Thinking tokens, final turn", "Context characters", "Political score"):
        assert f"| {label} | no data | no data |" in detail
    assert "| Runs answered by the restructure call | 0 of 120 | 0 of 120 |" in detail
    assert "| Runs with the model's own transcription | 0 of 120 | 0 of 120 |" in detail
    assert "| Runs with emotional_tone | 0 of 120 | 0 of 120 |" in detail


def test_render_detail_lists_status_mix_gate_reasons_tools_cost_and_languages():
    rows = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50]))
    for row in rows:
        if row["kind"] == "clip":
            row["language"] = "es" if row["snippet_id"] < "c30" else "ar"
            continue
        row["verification_status"] = "verified_false" if row["overall"] >= 85 else "insufficient_evidence"
        row["gate_reasons"] = ["no_cited_source"] if row["arm"] == "b2" and row["run"] == 0 else []
        row["cost_usd"] = 0.2 if row["arm"] == "b2" else 0.1
        row["tool_calls"] = [
            {"tool": "searxng_web_search", "result": {"results": []}},
            {"tool": "jina_web_search", "result": {"failed": True}} if row["arm"] == "b2" else {"tool": "other"},
            {"tool": "web_url_read", "result": {"failed": True}},
            {"tool": "web_url_read", "error": "boom"} if row["run"] == 0 else {"tool": "web_url_read", "result": {}},
        ]
    detail = section(r.render(HEADER, rows), "b2")
    assert "| verified_false | 50.0% (87.0) | 50.0% (87.0) |" in detail
    assert "| no_cited_source | 0 | 60 |" in detail
    assert "| Searches per run | 1.00 | 2.00 |" in detail
    assert "| Failed searches per run | 0.00 | 1.00 |" in detail
    assert "| Failed page reads per run | 1.50 | 1.50 |" in detail
    assert "| Cost per run (USD) | 0.100 | 0.200 |" in detail
    assert "| es | +0.0 |" in detail and "| ar | +0.0 |" in detail
    assert "Language lines are a lead, not a verdict" in detail
    assert "| Mean score shift | +0.0 |" in detail


def test_render_counts_rozio_tools():
    rows = rows_for(steady_clips(b2=flipped))
    for row in rows:
        if row["kind"] == "run":
            row["tool_calls"] = [
                {"tool": "rozio_search"},
                {"tool": "rozio_open"},
                {"tool": "rozio_offload", "result": {"failed": True}},
            ]
    detail = section(r.render(HEADER | {"web_provider": "rozio"}, rows), "b2")
    for label in ("Searches", "Page reads", "Offload calls", "Failed Offload calls"):
        assert f"| {label} per run | 1.00 | 1.00 |" in detail


def test_render_states_the_cause_of_each_verdict():
    rows = rows_for(steady_clips(b2=flipped, worse=lambda i, high: [None, 50]))
    text = r.render(HEADER, rows)
    assert "Cause: the 90% interval of the share at 85+ is not inside ±6.0" in section(text, "b2")
    worse = section(text, "worse")
    assert "the share at 85+ clearly moved" in worse and "failed runs are up 50.0 points" in worse
    rows[0]["outage"] = True
    assert "search outage" in section(r.render(HEADER | {"outage_limit": 0.0}, rows), "b2")
    assert "Cause" not in section(r.render(HEADER | {"margin_high": 9.0}, rows[1:]), "b2")


def timed_clip(sid, started, finished):
    return {"kind": "clip", "snippet_id": sid, "started_at": at(started), "finished_at": at(finished)}


def at(minute):
    return f"2026-12-10T12:{minute:02d}:00+00:00"


def reading(minute, *engines):
    return {"at": at(minute), "unresponsive": list(engines)}


def test_mark_outages_reads_the_readings_around_and_inside_each_clip():
    rows = [
        timed_clip("before-the-drop", 1, 4),
        timed_clip("across-a-bad-reading", 10, 20),
        timed_clip("after-the-recovery", 31, 34),
        timed_clip("other-engine-down", 46, 48),
        {"kind": "run", "snippet_id": "before-the-drop", "arm": "baseline"},
    ]
    readings = [reading(0), reading(15, "google", "brave"), reading(30), reading(45, "brave"), reading(59)]
    marked = r.mark_outages(rows, readings, ["google"], 1800)
    assert {row["snippet_id"]: row["outage"] for row in marked if row["kind"] == "clip"} == {
        "before-the-drop": True,
        "across-a-bad-reading": True,
        "after-the-recovery": False,
        "other-engine-down": False,
    }
    assert marked[-1] == rows[-1] and "outage" not in rows[0]


def test_mark_outages_without_a_later_reading_judges_on_the_earlier_one():
    rows = [timed_clip("last", 16, 18)]
    assert r.mark_outages(rows, [reading(15, "google")], ["google"], 1800)[0]["outage"]
    assert not r.mark_outages(rows, [reading(15)], ["google"], 1800)[0]["outage"]
    assert not r.mark_outages(rows, [], ["google"], 1800)[0]["outage"]


def test_mark_outages_ignores_a_later_reading_out_of_reach():
    rows = [timed_clip("long-before", 1, 4)]
    readings = [reading(0), reading(40, "google")]
    assert not r.mark_outages(rows, readings, ["google"], 1800)[0]["outage"]
    assert r.mark_outages(rows, readings, ["google"], 3600)[0]["outage"]


def test_render_counts_clips_with_an_empty_prefetch():
    rows = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50]))
    clips = [row for row in rows if row["kind"] == "clip"]
    for row in clips:
        row["prefetched"] = 10
    clips[0]["prefetched"] = clips[1]["prefetched"] = 0
    assert "Clips with an empty pre-fetch: 2 of 60" in r.render(HEADER, rows)


def test_render_counts_the_paused_rounds():
    rows = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50]))
    text = r.render(HEADER | {"rounds": 192, "rounds_paused": 3}, rows)
    assert "Rounds paused by a search outage: 3 of 192 health readings" in text


def test_render_names_the_engines_that_were_unresponsive():
    rows = rows_for(steady_clips(b2=lambda i, high: [87, 87] if high else [50, 50]))
    text = r.render(HEADER | {"rounds": 192, "engines_down": {"brave": 12, "google": 190}}, rows)
    assert "Engines unresponsive, of 192 health readings: google 190, brave 12" in text
    assert "Engines unresponsive, of 0 health readings: none" in r.render(HEADER, rows)


def same_as_production(i, high):
    return [87, 87] if high else [50, 50]


def test_pool_judges_two_runs_as_one_by_the_arms_both_hold():
    clips = steady_clips(b2=same_as_production, worse=lambda i, high: [50, 50])
    rules = HEADER | {"min_clips": 40, "rounds": 100, "rounds_paused": 1, "engines_down": {"google": 90}}
    first = (rules, rows_for(clips[::2]))
    other = {"run_id": "t2", "arms": HEADER["arms"] | {"worse": "h9"}, "rounds": 92, "rounds_paused": 0}
    second = (rules | other | {"engines_down": {"google": 80, "brave": 2}}, rows_for(clips[1::2]))
    header, rows = r.pool(first, second)
    assert header["run_id"] == "t1 + t2" and header["arms"] == {"baseline": "h0", "b2": "h1"}
    assert (header["rounds"], header["rounds_paused"]) == (192, 1)
    assert header["engines_down"] == {"google": 170, "brave": 2}
    assert r.arms(rows) == ["b2"] and len(r.weights(rows)) == 60
    assert "Verdict: OPEN" in section(r.render(*first), "b2")
    assert "Verdict: PASS" in section(r.render(header, rows), "b2")


@pytest.mark.parametrize(
    "change, message",
    [
        ({"margin_high": 9.0}, "the runs differ in margin_high"),
        ({"model": "gemini-3.5-flash", "feed_line": 95}, "the runs differ in feed_line, model"),
        ({"arms": HEADER["arms"] | {"baseline": "h9"}}, "the runs have no arm to pool"),
        ({"arms": {"baseline": "h0", "b2": "h9"}}, "the runs have no arm to pool"),
        ({"arms": {"baseline": "h0", "b2": "h1"}, "text_arms": ["b2"]}, "the runs have no arm to pool"),
    ],
)
def test_pool_refuses_runs_that_are_not_judged_alike(change, message):
    rows = rows_for(steady_clips(b2=same_as_production))
    with pytest.raises(ValueError, match=message):
        r.pool((HEADER, rows[:150]), (HEADER | {"run_id": "t2"} | change, rows[150:]))


def test_pool_refuses_a_clip_that_is_in_both_runs():
    rows = rows_for(steady_clips(b2=same_as_production))
    with pytest.raises(ValueError, match="clips in both runs: 60"):
        r.pool((HEADER, rows), (HEADER | {"run_id": "t2"}, rows))
