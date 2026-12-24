"""Stage 3 bar report: run rows to paired, weighted rate differences, bootstrap intervals and a verdict.

Pure: no network, no pipeline imports. Row shapes are documented in docs/PROMPT_EVALUATION.md.
"""

import random
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime

BASELINE = "baseline"
PICK_LINE = 85
MARGIN_HIGH, MARGIN_FEED = 6.0, 2.5  # percentage points
FAIL_LEVEL, PASS_LEVEL = 0.98, 0.90
FAILURE_GAP, VOID_GAP = 3.0, 6.0  # percentage points
OUTAGE_LIMIT = 0.10  # share of clips run during a search outage
MIN_CLIPS = 100  # below it a bootstrap interval can have no width and pass by default
DRAWS, SEED = 2000, 2026

# Written into a run's header before its first clip; the report judges by the header, not by these.
DEFAULT_RULES = {
    "pick_line": PICK_LINE,
    "margin_high": MARGIN_HIGH,
    "margin_feed": MARGIN_FEED,
    "fail_level": FAIL_LEVEL,
    "pass_level": PASS_LEVEL,
    "failure_gap": FAILURE_GAP,
    "void_gap": VOID_GAP,
    "outage_limit": OUTAGE_LIMIT,
    "min_clips": MIN_CLIPS,
}
SEARCH_TOOLS = ("searxng_web_search", "jina_web_search", "rozio_search")
PAGE_READ_TOOLS = ("web_url_read", "rozio_open")


@dataclass(frozen=True)
class Comparison:
    diff: float  # percentage points, second arm minus first
    fail_interval: tuple[float, float]
    pass_interval: tuple[float, float]
    clips: int


def _clip_rows(rows):
    return [row for row in rows if row.get("kind") == "clip"]


def _share(runs, hit):
    per_clip = defaultdict(list)
    for row in runs:
        per_clip[row["snippet_id"]].append(1.0 if hit(row) else 0.0)
    return {sid: sum(hits) / len(hits) for sid, hits in per_clip.items()}


def _arm_runs(rows, arm):
    return [row for row in rows if row.get("kind") == "run" and row["arm"] == arm]


def _completed(row):
    # What production could store: an answer its schema accepts, with a score.
    return bool(row.get("ok")) and bool(row.get("schema_ok")) and row.get("overall") is not None


def _at_or_above(row, line):
    return _completed(row) and row["overall"] >= line


def clip_rates(rows: list[dict], arm: str, line: float, completed_only: bool = False) -> dict[str, float]:
    runs = [row for row in _arm_runs(rows, arm) if _completed(row) or not completed_only]
    return _share(runs, lambda row: _at_or_above(row, line))


def failure_rates(rows: list[dict], arm: str) -> dict[str, float]:
    return _share(_arm_runs(rows, arm), lambda row: not _completed(row))


def rejection_rates(rows: list[dict], arm: str) -> dict[str, float]:
    return _share([row for row in _arm_runs(rows, arm) if row.get("ok")], lambda row: not row.get("schema_ok"))


def production_rates(rows: list[dict], line: float) -> dict[str, float]:
    return {row["snippet_id"]: float(row["prod_overall"] >= line) for row in _clip_rows(rows)}


def run_split(rows: list[dict], line: float) -> tuple[dict[str, float], dict[str, float]]:
    runs = _arm_runs(rows, BASELINE)
    return tuple(_share([row for row in runs if row["run"] == i], lambda row: _at_or_above(row, line)) for i in (0, 1))


def weights(rows: list[dict]) -> dict[str, int]:
    return {row["snippet_id"]: row["weight"] for row in _clip_rows(rows)}


def _percentile(ordered, q):
    position = q * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _interval(ordered, level):
    tail = (1 - level) / 2
    return (_percentile(ordered, tail), _percentile(ordered, 1 - tail))


def compare(
    a: dict[str, float],
    b: dict[str, float],
    weights: dict[str, int],
    levels: tuple[float, float] = (FAIL_LEVEL, PASS_LEVEL),
) -> Comparison | None:
    """Weighted paired difference, b minus a, over the clips both hold.

    Clips are resampled together: the weight follows production's score, so group sizes are noise too.
    """
    pairs = [(weights[sid], (b[sid] - a[sid]) * 100) for sid in sorted(set(a) & set(b) & set(weights))]
    if not pairs:
        return None

    def weighted(sample):
        return sum(weight * diff for weight, diff in sample) / sum(weight for weight, _ in sample)

    rng = random.Random(SEED)
    draws = sorted(weighted(rng.choices(pairs, k=len(pairs))) for _ in range(DRAWS))
    return Comparison(
        diff=weighted(pairs),
        fail_interval=_interval(draws, levels[0]),
        pass_interval=_interval(draws, levels[1]),
        clips=len(pairs),
    )


def _excludes_zero(interval):
    return interval[0] > 0 or interval[1] < 0


def _inside(interval, margin):
    return -margin <= interval[0] and interval[1] <= margin


def verdict(
    high: Comparison | None,
    feed: Comparison | None,
    failure_gap: float,
    fidelity: Comparison | None,
    outage: bool,
    rule: dict,
    rejections: Comparison | None = None,
) -> tuple[str, list[str]]:
    """VOID, FAIL, PASS or OPEN by ``rule`` (DEFAULT_RULES keys), and what caused it (nothing for PASS)."""
    names = (f"share at {rule['pick_line']}+", f"share at {rule.get('feed_line', 'the feed line')}+")
    sizes = [got.clips for got in (high, feed, fidelity) if got is not None]
    if sizes and min(sizes) < rule["min_clips"]:
        return "OPEN", [f"fewer than {rule['min_clips']} clips"]
    void = []
    if outage:
        void.append("more clips ran during a search outage than the limit allows")
    if fidelity is None:
        void.append("no clip to compare the kit baseline with production")
    elif _excludes_zero(fidelity.fail_interval):
        void.append("the kit baseline clearly differs from production")
    elif abs(fidelity.diff) > rule["void_gap"]:
        void.append(f"the kit baseline is more than {rule['void_gap']} points from production")
    if void:
        return "VOID", void
    if high is None or feed is None:
        return "OPEN", ["no clip holds both arms"]
    compared = ((names[0], high, rule["margin_high"]), (names[1], feed, rule["margin_feed"]))
    fail = [f"the {name} clearly moved" for name, got, _ in compared if _excludes_zero(got.fail_interval)]
    if failure_gap > rule["failure_gap"]:
        fail.append(f"failed runs are up {failure_gap:.1f} points (limit {rule['failure_gap']})")
    # Rare rejections stay far under the failure gap; the interval sees them without failing on chance.
    if rejections is not None and rejections.fail_interval[0] > 0:
        fail.append("schema rejections are clearly up")
    if fail:
        return "FAIL", fail
    wide = [
        f"the {rule['pass_level']:.0%} interval of the {name} is not inside ±{margin}"
        for name, got, margin in compared
        if not _inside(got.pass_interval, margin)
    ]
    return ("OPEN", wide) if wide else ("PASS", [])


def arms(rows: list[dict]) -> list[str]:
    return sorted({row["arm"] for row in rows if row.get("kind") == "run"} - {BASELINE})


def _usable(rows, arm):
    """The rows an arm is judged on, and the clips left out: run in a search outage, no completed run in either arm."""
    outage = {row["snippet_id"] for row in _clip_rows(rows) if row.get("outage")}
    rows = [row for row in rows if row["snippet_id"] not in outage]
    runs = _arm_runs(rows, BASELINE) + _arm_runs(rows, arm)
    # A clip where every run of both arms failed says nothing about the prompts and would pull the difference to 0.
    dead = {row["snippet_id"] for row in runs} - {row["snippet_id"] for row in runs if _completed(row)}
    return [row for row in rows if row["snippet_id"] not in dead], len(outage), len(dead)


def mark_outages(rows: list[dict], readings: list[dict], engines, reach_s: float) -> list[dict]:
    """Clip rows with ``outage`` set when one of ``engines`` was down in the last reading before the clip's
    start, in a reading during it, or in the first one after its end if within ``reach_s`` of it.
    """
    timed = sorted((datetime.fromisoformat(r["at"]), bool(set(r["unresponsive"]) & set(engines))) for r in readings)
    ats = [at for at, _ in timed]

    def hit(row):
        start, end = (datetime.fromisoformat(row[key]) for key in ("started_at", "finished_at"))
        before = bisect_right(ats, start) - 1
        after = max(bisect_left(ats, end), before + 1)
        if after < len(ats) and (ats[after] - end).total_seconds() > reach_s:
            after -= 1
        return any(down for _, down in timed[max(before, 0) : after + 1])

    return [
        row | {"outage": hit(row)}
        if row.get("kind") == "clip" and row.get("started_at") and row.get("finished_at")
        else row
        for row in rows
    ]


POOL_KEYS = (*DEFAULT_RULES, "feed_line", "runs", "model", "pause_engines", "poll_s")


def pool(first: tuple[dict, list[dict]], second: tuple[dict, list[dict]]) -> tuple[dict, list[dict]]:
    """Two runs as one: the arms both ran on the same prompts, under the first run's header."""
    (header, rows), (other, more) = first, second
    differ = sorted(key for key in POOL_KEYS if header.get(key) != other.get(key))
    if differ:
        raise ValueError(f"the runs differ in {', '.join(differ)}")
    text, other_text = header.get("text_arms", ()), other.get("text_arms", ())
    shared = {
        name: digest
        for name, digest in (header.get("arms") or {}).items()
        if (other.get("arms") or {}).get(name) == digest and (name in text) == (name in other_text)
    }
    if BASELINE not in shared or len(shared) < 2:
        raise ValueError("the runs have no arm to pool: baseline and a candidate must have the same prompts in both")
    twice = {row["snippet_id"] for row in _clip_rows(rows)} & {row["snippet_id"] for row in _clip_rows(more)}
    if twice:
        raise ValueError(f"clips in both runs: {len(twice)}")
    pooled = header | {
        "run_id": f"{header.get('run_id')} + {other.get('run_id')}",
        "arms": shared,
        "rounds": header.get("rounds", 0) + other.get("rounds", 0),
        "rounds_paused": header.get("rounds_paused", 0) + other.get("rounds_paused", 0),
        "engines_down": dict(Counter(header.get("engines_down", {})) + Counter(other.get("engines_down", {}))),
    }
    return pooled, [row for row in rows + more if row.get("kind") != "run" or row["arm"] in shared]


def _rejected(runs):
    return sum(1 for row in runs if row.get("ok") and not row.get("schema_ok"))


def arm_verdict(header: dict, rows: list[dict], arm: str) -> tuple[str, dict]:
    rule = DEFAULT_RULES | header
    usable, outage_clips, dead_clips = _usable(rows, arm)
    w = weights(usable)
    levels = (rule["fail_level"], rule["pass_level"])

    def pair(first, second):
        return compare(first, second, w, levels)

    def arm_pair(rates, *line):
        return pair(rates(usable, BASELINE, *line), rates(usable, arm, *line))

    def fidelity(line):
        # Production's side has no failed run (a failed clip is never polled), so the kit's side drops them too.
        return pair(production_rates(usable, line), clip_rates(usable, BASELINE, line, completed_only=True))

    arm_runs, baseline_runs = _arm_runs(usable, arm), _arm_runs(usable, BASELINE)
    numbers = {
        "high": arm_pair(clip_rates, rule["pick_line"]),
        "feed": arm_pair(clip_rates, rule["feed_line"]),
        "failures": arm_pair(failure_rates),
        "rejections": arm_pair(rejection_rates),
        "fidelity": fidelity(rule["pick_line"]),
        "fidelity_feed": fidelity(rule["feed_line"]),
        "noise": pair(*run_split(usable, rule["pick_line"])),
        "noise_feed": pair(*run_split(usable, rule["feed_line"])),
        "rejected": _rejected(arm_runs),
        "rejected_baseline": _rejected(baseline_runs),
        "runs_baseline": len(baseline_runs),
        "runs": len(arm_runs),
        "outage_clips": outage_clips,
        "dead_clips": dead_clips,
        "clips": len(_clip_rows(rows)),
    }
    outage = outage_clips > rule["outage_limit"] * numbers["clips"]
    failure_gap = numbers["failures"].diff if numbers["failures"] else 0.0
    result, numbers["causes"] = verdict(
        numbers["high"], numbers["feed"], failure_gap, numbers["fidelity"], outage, rule, numbers["rejections"]
    )
    return result, numbers


def _span(interval):
    return f"{interval[0]:+.1f} to {interval[1]:+.1f}"


def _comparison_row(label, comparison, limit="", shares=("", "")):
    if comparison is None:
        return f"| {label} | no data | | | | | {limit} |"
    return (
        f"| {label} | {shares[0]} | {shares[1]} | {comparison.diff:+.1f} | {_span(comparison.fail_interval)} | "
        f"{_span(comparison.pass_interval)} | {limit} |"
    )


def _weighted_mean(values: dict[str, float], w: dict[str, int], only=None):
    keys = [sid for sid in values if sid in w and (only is None or sid in only)]
    total = sum(w[sid] for sid in keys)
    return sum(w[sid] * values[sid] for sid in keys) / total if total else None


def _run_mean(runs, w, value):
    """Weighted mean of value(run) over the runs where it is not None."""
    pairs = [(w[row["snippet_id"]], value(row)) for row in runs if row["snippet_id"] in w]
    pairs = [(weight, v) for weight, v in pairs if v is not None]
    total = sum(weight for weight, _ in pairs)
    return sum(weight * v for weight, v in pairs) / total if total else None


def _fmt(value, spec):
    return "no data" if value is None else format(value, spec)


def _tool_count(wanted):
    def count(row):
        calls = row.get("tool_calls")
        return None if calls is None else sum(1 for call in calls if wanted(call))

    return count


def _failed(call):
    result = call.get("result")
    return "error" in call or (isinstance(result, dict) and bool(result.get("failed")))


def _score(row):
    return row["overall"] if _completed(row) else None


def _final_turn(field):
    def value(row):
        turns = (row.get("usage") or {}).get("turns")
        return turns[-1].get(field) if turns else None

    return value


def _clip_means(runs):
    per_clip = defaultdict(list)
    for row in runs:
        if _score(row) is not None:
            per_clip[row["snippet_id"]].append(row["overall"])
    return {sid: sum(scores) / len(scores) for sid, scores in per_clip.items()}


def _arm_section(header, rows, arm):
    rule = DEFAULT_RULES | header
    result, n = arm_verdict(header, rows, arm)
    usable = _usable(rows, arm)[0]
    w = weights(usable)
    runs = {name: _arm_runs(usable, name) for name in (BASELINE, arm)}
    model = rule.get("model", "the main model")
    pick, feed = rule["pick_line"], rule["feed_line"]

    def shares(rates, *line):
        both = [rates(usable, name, *line) for name in (BASELINE, arm)]
        shared = set(both[0]) & set(both[1])
        return tuple(_fmt(_weighted_mean(r, w, shared), ".1%") for r in both)

    lines = [
        f"### {arm}",
        "",
        f"**Verdict: {result}**",
        *([f"Cause: {'; '.join(n['causes'])}."] if n["causes"] else []),
        "",
        f"| Measure | Baseline | {arm} | Difference (points) | {rule['fail_level']:.0%} interval | "
        f"{rule['pass_level']:.0%} interval | Limit |",
        "|---|---|---|---|---|---|---|",
        _comparison_row(f"Share at {pick}+", n["high"], f"±{rule['margin_high']}", shares(clip_rates, pick)),
        _comparison_row(
            f"Share at {feed}+ (feed line)", n["feed"], f"±{rule['margin_feed']}", shares(clip_rates, feed)
        ),
        _comparison_row("Failed runs", n["failures"], f"+{rule['failure_gap']}", shares(failure_rates)),
        f"| Schema rejections | {n['rejected_baseline']} of {n['runs_baseline']} runs | "
        f"{n['rejected']} of {n['runs']} runs | | | | counted as failed runs |",
        _comparison_row(
            "Schema rejections, share of answered runs",
            n["rejections"],
            f"{rule['fail_level']:.0%} interval above 0",
            shares(rejection_rates),
        ),
        _comparison_row(
            f"Validity: kit baseline minus production, share at {pick}+", n["fidelity"], f"±{rule['void_gap']}"
        ),
        _comparison_row(
            f"Validity at the feed line: kit baseline minus production, share at {feed}+", n["fidelity_feed"]
        ),
        _comparison_row(f"Noise: baseline run 1 minus run 0, share at {pick}+", n["noise"]),
        _comparison_row(f"Noise: baseline run 1 minus run 0, share at {feed}+", n["noise_feed"]),
        "",
        f"| Per run | Baseline | {arm} |",
        "|---|---|---|",
    ]
    per_run = (
        ("Searches per run", _tool_count(lambda call: call.get("tool") in SEARCH_TOOLS), ".2f"),
        (
            "Failed searches per run",
            _tool_count(lambda call: call.get("tool") in SEARCH_TOOLS and _failed(call)),
            ".2f",
        ),
        ("Page reads per run", _tool_count(lambda call: call.get("tool") in PAGE_READ_TOOLS), ".2f"),
        (
            "Failed page reads per run",
            _tool_count(lambda call: call.get("tool") in PAGE_READ_TOOLS and _failed(call)),
            ".2f",
        ),
        ("Cost per run (USD)", lambda row: row.get("cost_usd"), ".3f"),
        ("Mean score, completed runs", _score, ".1f"),
        ("Answer tokens, final turn", _final_turn("candidates_token_count"), ".0f"),
        ("Thinking tokens, final turn", _final_turn("thoughts_token_count"), ".0f"),
        ("Context characters", lambda row: row.get("context_chars"), ".0f"),
        ("Political score", lambda row: row.get("political_score"), "+.2f"),
    )
    if header.get("web_provider") == "rozio":
        per_run += (
            ("Offload calls per run", _tool_count(lambda call: call.get("tool") == "rozio_offload"), ".2f"),
            (
                "Failed Offload calls per run",
                _tool_count(lambda c: c.get("tool") == "rozio_offload" and _failed(c)),
                ".2f",
            ),
        )
    for label, value, spec in per_run:
        lines.append(f"| {label} | " + " | ".join(_fmt(_run_mean(runs[name], w, value), spec) for name in runs) + " |")

    other = [
        f"{sum(1 for row in rs if row.get('analyzed_by') not in (None, model))} of {len(rs)}" for rs in runs.values()
    ]
    lines.append(f"| Runs on another model than {model} | " + " | ".join(other) + " |")
    counts = (
        ("Runs answered by the restructure call", lambda row: "restructure" in (row.get("usage") or {})),
        ("Runs with the model's own transcription", lambda row: bool(row.get("own_text"))),
        ("Runs with emotional_tone", lambda row: bool(row.get("emotional_tone"))),
    )
    for label, hit in counts:
        lines.append(f"| {label} | " + " | ".join(f"{sum(map(hit, rs))} of {len(rs)}" for rs in runs.values()) + " |")

    means = {name: _clip_means(runs[name]) for name in runs}
    shift = {sid: means[arm][sid] - means[BASELINE][sid] for sid in set(means[arm]) & set(means[BASELINE])}
    lines += [
        "",
        "| Paired by clip | Value |",
        "|---|---|",
        f"| Mean score shift | {_fmt(_weighted_mean(shift, w), '+.1f')} |",
        f"| Clips with a completed run in both arms | {len(shift)} |",
        f"| Clips with no completed run in either arm, left out | {n['dead_clips']} |",
        "",
        f"| Status: share of runs (mean score) | Baseline | {arm} |",
        "|---|---|---|",
    ]
    statuses = sorted({str(row.get("verification_status")) for name in runs for row in runs[name] if row.get("ok")})
    for status in statuses:
        cells = []
        for name in runs:
            hit = [row for row in runs[name] if row.get("ok") and str(row.get("verification_status")) == status]
            total = sum(w.get(row["snippet_id"], 0) for row in runs[name])
            share = sum(w.get(row["snippet_id"], 0) for row in hit) / total if total else None
            cells.append(f"{_fmt(share, '.1%')} ({_fmt(_run_mean(hit, w, _score), '.1f')})")
        lines.append(f"| {status} | " + " | ".join(cells) + " |")

    reasons = {name: Counter(reason for row in runs[name] for reason in row.get("gate_reasons") or []) for name in runs}
    lines += ["", f"| Gate reason (runs) | Baseline | {arm} |", "|---|---|---|"]
    for reason in sorted(set(reasons[BASELINE]) | set(reasons[arm])):
        lines.append(f"| {reason} | {reasons[BASELINE][reason]} | {reasons[arm][reason]} |")

    languages = defaultdict(set)
    for row in _clip_rows(usable):
        languages[str(row.get("language") or "unknown")].add(row["snippet_id"])
    lines += [
        "",
        f"| Language | Difference at {pick}+ (points) | {rule['pass_level']:.0%} interval | Clips |",
        "|---|---|---|---|",
    ]
    rates = [clip_rates(usable, name, pick) for name in (BASELINE, arm)]
    for language, ids in sorted(languages.items()):
        got = compare(
            *({sid: r[sid] for sid in r if sid in ids} for r in rates), w, (rule["fail_level"], rule["pass_level"])
        )
        lines.append(
            f"| {language} | no data | | 0 |"
            if got is None
            else f"| {language} | {got.diff:+.1f} | {_span(got.pass_interval)} | {got.clips} |"
        )
    return lines + ["", "Language lines are a lead, not a verdict: with few clips they move by chance.", ""]


def render(header: dict, rows: list[dict]) -> str:
    rule = DEFAULT_RULES | header
    lines = [f"# Stage 3 bar report: {header.get('run_id', '')}", ""]
    if header.get("web_provider") == "rozio":
        lines += ["Web provider: Rozio. Health checks probe MCP tool availability. Costs exclude Rozio credits.", ""]
    clips = _clip_rows(rows)
    candidates = arms(rows)
    if not clips or not candidates:
        return "\n".join(lines + ["no data: the run has no clip with a candidate arm.", ""])
    by_weight = Counter(row["weight"] for row in clips)
    outage_clips = sum(1 for row in clips if row.get("outage"))
    engines_down = header.get("engines_down", {})
    text_arms = header.get("text_arms", ())
    lines += [
        f"- Started: {header.get('started_at', '')} | git sha: {header.get('git_sha', '')}",
        "- Arms (prompt hash): "
        + ", ".join(
            f"{name} `{digest}`" + (" (transcript, no audio)" if name in text_arms else "")
            for name, digest in (header.get("arms") or {}).items()
        ),
        f"- Rules, fixed in the run header: pick line {rule['pick_line']}, feed line {rule['feed_line']}, margins "
        f"±{rule['margin_high']} and ±{rule['margin_feed']} points, fail level {rule['fail_level']:.0%}, pass level "
        f"{rule['pass_level']:.0%}, failure gap {rule['failure_gap']} points, void gap {rule['void_gap']} points",
        f"- Clips: {len(clips)} (" + ", ".join(f"weight {k}: {v}" for k, v in sorted(by_weight.items())) + ")",
        f"- Clips run during a search outage, left out: {outage_clips} of {len(clips)} "
        f"(VOID above {rule['outage_limit']:.0%})",
        f"- Rounds paused by a search outage: {header.get('rounds_paused', 0)} of {header.get('rounds', 0)} "
        "health readings",
        f"- Engines unresponsive, of {header.get('rounds', 0)} health readings: "
        + (", ".join(f"{name} {n}" for name, n in sorted(engines_down.items(), key=lambda e: -e[1])) or "none"),
        f"- Clips with an empty pre-fetch: {sum(1 for row in clips if row.get('prefetched') == 0)} of {len(clips)}",
        "- Shares are weighted by clip weight and paired by clip; a failed run counts as below both lines.",
        "",
        "## Verdicts",
        "",
    ]
    for arm in candidates:
        lines += _arm_section(header, rows, arm)
    return "\n".join(lines)
