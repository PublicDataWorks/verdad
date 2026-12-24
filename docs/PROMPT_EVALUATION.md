# Prompt evaluation loop

How a Stage 3 prompt change gets measured, reviewed and deployed. Companion to
`docs/PROMPT_MANAGEMENT.md` (PR #70), which covers the `prompt_versions` table, the
`import_prompts_to_db.py diff` drift check and day-to-day prompt management.

## The loop, end to end

1. **Edit the prompt files** under `prompts/` (for Stage 3: `prompts/stage_3/analysis_prompt.md`,
   `system_instruction.md`, `output_schema.json`).
2. **Bump the version in `prompts/manifest.json`** for the entry you changed and write a one-line
   `description` saying why. The manifest is the single source of truth for which files make up
   each `stage/sub_stage` entry and which semver version the working tree represents;
   `import_prompts_to_db.py` derives its `PROMPT_MAPPING` from it.
3. **Open a pull request.** Two workflows run:
   - `prompts-check.yml` runs the unit tests on a GitHub runner (no credentials needed) and fails
     if a prompt file changed without its manifest version being bumped.
   - `prompt-evaluation.yml` runs the harness (`src/scripts/evaluate_prompt.py`) with the PR's
     Stage 3 files as the candidate and the active database version as the baseline, on every
     eval set in `prompts/eval/` (or the sets named in the PR body with `Eval-set: <name>` lines),
     then posts one PR comment containing the report and updates it on every push. The harness
     itself runs on a one-off Fly Machine (see below); the workflow log carries the machine's
     output. A PR that changes no Stage 3 prompt file, eval set or script the job runs
     (`scripts/ci/eval_needed.py` has the list) starts no machine: the job ends green with a notice.
4. **Review the evidence comment.** The summary table gives "false positives fixed" on the reported
   snippets and "true positives lost" on the control snippets; the Evidence section quotes the
   candidate's explanation for every fixed case, and Regressions quotes it for every lost one.
5. **Merge.** `prompts-deploy.yml` runs `import --from-manifest` at the merged commit, which
   imports and activates only the entries whose manifest version differs from the active database
   version, then lists the active versions and fails if a second planning pass still has work to do.

## Where the jobs run

Evaluation and deploy both execute inside the `processing-worker` Fly app, not on the GitHub
runner: `scripts/ci/fly_prompt_job.sh` starts a one-off Machine from the app's current image, which
already holds every secret the pipeline needs (Supabase, Gemini, R2, SearXNG) and the same
dependencies and egress as production. The Machine downloads the repo tarball at the PR's commit,
runs `scripts/ci/run_prompt_job.sh`, posts the PR comment through `scripts/ci/post_pr_comment.py`,
and is destroyed when it exits; the runner only relays logs and the exit code. Consequences:

- GitHub holds one secret, `FLY_API_TOKEN`; no production credential is copied into Actions.
- A PR that adds a Python dependency cannot be evaluated until a Fly deploy has rebuilt the image.
- The job's short-lived `GITHUB_TOKEN` is passed to the Machine as an environment variable so it
  can post the comment; it expires when the workflow run ends.
- The per-run JSON (`eval-results-<set>.json`) and the markdown report are copied to R2 under
  `prompt-eval/<commit sha>/` before the Machine is destroyed; the PR comment names the key.
  Fetch with `aws s3 cp --endpoint-url $R2_ENDPOINT_URL s3://$R2_BUCKET_NAME/prompt-eval/<sha>/<file> .`
- Run limits: `WAIT_TIMEOUT` (default 180m) in `fly_prompt_job.sh`, `timeout-minutes` in the
  workflows. A Machine that outlives the wait is destroyed and the job fails.

The direct-RPC path (`import --version x.y.z --stages ...`) and the SQL recipe in the
`verdad-heuristics-updater` skill remain available for emergencies; anything deployed that way
must be reflected in the manifest afterwards or the next check will report drift.

## Running the harness locally

```bash
export SUPABASE_URL=... SUPABASE_KEY=... GOOGLE_GEMINI_KEY=...
export R2_ENDPOINT_URL=... R2_ACCESS_KEY_ID=... R2_SECRET_ACCESS_KEY=... R2_BUCKET_NAME=...
export SEARXNG_URL=https://verdad-searxng.fly.dev   # Stage 3 web search tool

# Working-tree prompts vs the active version on a committed eval set
PYTHONPATH=.:src python src/scripts/evaluate_prompt.py \
  --candidate-dir prompts \
  --snippet-file prompts/eval/fabricated-content-false-positives-2026-09.json \
  --runs 2 --out eval-report.md --json results.json

# Snippets analysts reacted to since a date, plus 12 seeded random control snippets
PYTHONPATH=.:src python src/scripts/evaluate_prompt.py --from-feedback --since 2026-08-01 --control 12

# Compare two database versions
PYTHONPATH=.:src python src/scripts/evaluate_prompt.py \
  --candidate-version-id <uuid> --baseline-version-id <uuid> --snippet-ids <id> <id>
```

The Stage 3 web provider applies to **both** prompts. For a provider comparison, run the same snippet file
twice with the same model, prompts and run count. Use the default SearXNG settings first, then set
`STAGE3_WEB_PROVIDER=rozio` and supply `ROZIO_API_KEY` for the second run. Save each run to different
`--out` and `--json` files and compare the same prompt across runs. Start with `--concurrency 1` on a
shared account. The cost estimate covers Gemini and excludes Rozio credits.

Useful flags: `--runs K` (default 2), `--model` (default is the Stage 3 main model; both prompts
always use the same model, with no fallback), `--threshold` (default 70) and `--flag-on
overall|category`, `--max-snippets`, `--concurrency` (model calls in flight per snippet, default 2;
the Gemini client retries 429/5xx responses up to 5 times with exponential backoff),
`--fail-on-regression [N]` (exit 1 when more than N control snippets lose their flag). The harness
also exits 1 when every model call failed, since such a report carries no evidence.

The harness is **read-only** against Supabase. It never writes `snippets`, `snippet_labels`,
`stage_1_llm_responses`, `prompt_versions` or anything else; audio clips are downloaded to a
temporary directory and deleted after each snippet. It reuses the Stage 3 building blocks
(`fetch_a_specific_snippet_from_supabase`, `get_metadata`, `Stage3Executor.run_async`), so the
inputs the model sees are exactly what production sends, including the breaking-news notice
computed from the recording date and the web search tools.

## The Stage 3 bar

When using Rozio, start a separate run ID. The bar checks MCP tool availability without issuing a paid
search and keeps the existing Parallel prefetch requirement. All arms use the selected web provider.
The bar runs all arms and repeats of a clip concurrently, even with a low `--max-in-flight`. For a
two-slot account, start with one candidate, `--runs 1` and `--max-in-flight 2` for a smoke test.

`src/scripts/stage3_bar.py` answers one question: does a Stage 3 change (a prompt set) decide like
today's pipeline? It follows production for about 2 days. Every 15 minutes it takes the clips
production has just finished (every clip scored 85+, every second clip below, none older than 3 h,
no near-copy of a clip already taken) and runs the baseline (the active prompt) and each candidate
on them at the same moment: production's entry (`analyze_with_fallback` inside `with_retries`),
production's model and settings, one shared source pre-fetch per clip, 2 runs per arm, standard
tier. It is read-only on Supabase and writes to R2 under `bar/<run id>/`.

It is not the eval-set harness above, and that harness is not a bar. The CI evaluation on a prompt
PR runs old clips without the source pre-fetch and counts a flag at 70: it shows whether a targeted
fix works, not whether volumes at 85+ and at the feed line hold. The bar scores Stage 3 only: a
change to what Stage 4 reads (transcription, context, translation, title, summary, explanation) is
not judged by it.

### Start, watch, resume, report

Each run costs money on the paid Gemini key and raises the load on the shared SearXNG to 2-3 times
production's. The commit must be on GitHub and must hold both the kit and the candidate prompts;
the launcher takes its full 40-character sha, never a branch name.

```bash
# A/A: both arms on the active prompt (commissioning, noise measurement)
scripts/fly_bar_job.sh <git sha> --run-id commission-1 --arm aa=active --hours 24
# A candidate: the prompts/ folder of the commit against the active prompt
scripts/fly_bar_job.sh <git sha> --run-id b2-1 --arm b2=prompts
# A text arm: the commit's prompts/ folder, but the model reads the clip's Stage 1 transcript, no audio
scripts/fly_bar_job.sh <git sha> --run-id text-1 --arm text=prompts --text-arm text
DRY_RUN=1 scripts/fly_bar_job.sh <git sha> --run-id t --arm aa=active   # print the command only

PYTHONPATH=.:src python src/scripts/stage3_bar.py report --run-id b2-1 --store r2 --out bar-report.md
```

The launcher prints the Machine id with the commands to read its logs, start it again and destroy
it. The Machine stops when the run ends and is not removed: destroy it after the report. A report
can be written at any time during a run; with `--store r2` it needs the R2 and Supabase variables
of the harness above. Locally, `--store <folder>` in place of `r2` keeps a run
on disk (`follow` then needs the Stage 3 environment, `STAGE3_PREFETCH_SOURCES=true` and
`PARALLEL_API_KEY`; without them it refuses to start, exit code 2).

A restart with the same run id resumes: clips already stored are never run again, `--hours` counts
from the first start, and the stored header wins (other arms, text arms, prompts, runs, margins or
pause rule are refused; use a new run id). Never run two Machines on one run id: the launcher
refuses a run id that already has one, so resume with `fly machine start <id>`.

Options of `follow`: `--hours` (48), `--runs` per arm and clip (2), `--max-in-flight` analyses (12),
`--max-clips` (stop when the run holds that many), `--margin-high` (6.0), `--margin-feed` (2.5),
`--text-arm NAME` (that arm reads the clip's Stage 1 transcript, no audio; a clip whose Stage 1 row
holds no word times is not run by any arm).

### Read a run back

With the R2 and Supabase variables at hand, `report --store r2` reads the bucket directly. Without
them, a one-off Machine in the `processing-worker` app prints the run to its log and the script
rebuilds it in a local folder:

```bash
scripts/fly_bar_readback.sh <git sha> b2-1 bar-runs      # the run lands in bar-runs/b2-1
PYTHONPATH=.:src python src/scripts/stage3_bar.py report --run-id b2-1 --store bar-runs --out bar-report.md
```

The commit must hold the kit's `dump` command. The Machine runs `stage3_bar.py dump`: the rows as
the report reads them (no answers, no tool results), gzip and base64 in numbered lines under a
checksum, 4 lines a second because Fly drops log lines printed in a burst. A 330-clip run is about
400 lines, under 2 minutes. `load` refuses a log with a missing or changed line; the script then reads
the last 100 lines of the Machine's log once more (all `fly logs --no-tail` gives), and a line lost
before them needs a new start of the script. `load` also refuses a folder that holds a clip the
dump does not: an older copy of the run cannot mix into the report. The Machine removes itself 5
minutes after the dump. It is read-only and can run while the bar run is still going.

### Watch a run

```bash
fly logs -a processing-worker -m <machine id> > follow.log &
scripts/bar_tripwire.sh <machine id> follow.log $!
```

The tripwire prints nothing while the run is healthy. It prints one `TRIP` line and exits on a
`Traceback`, an `Error:` line, a lost clip, a store outage or the run's end (10), on 2 failed polls,
5 failed analyses or 4 paused rounds since its start (11), when the log stream died (12), when the
Machine is not `started` on two reads 10 minutes apart (13), or when the log file is more than 5
minutes behind the Machine's own log (14: the stream hangs, start it again and append). Confirm
a `TRIP stale` line with `fly logs --no-tail` before acting on it. A round with no clip to take
prints nothing: in a 48-hour run the log was silent for up to an hour at a time.

The December 2026 runs stored about 7 clips an hour. A slower run is a fault only when production
has clips to take. Clips the follower can take, per recording hour, under the active prompt:

```sql
with active as (
  select id from prompt_versions where stage = 'stage_3' and is_active and sub_stage is null limit 1
), scored as (
  select s.id, s.recorded_at,
    case when jsonb_typeof(s.previous_analysis::jsonb) = 'object'
      then case when jsonb_typeof(s.previous_analysis::jsonb #> '{confidence_scores,overall}') = 'number'
                then (s.previous_analysis::jsonb #>> '{confidence_scores,overall}')::numeric end
      else case when jsonb_typeof(s.confidence_scores::jsonb -> 'overall') = 'number'
                then (s.confidence_scores::jsonb ->> 'overall')::numeric end
    end as stage3_overall
  from snippets s, active
  where s.recorded_at >= now() - interval '2 days'
    and s.repeat_of is null
    and s.status in ('Processed', 'Ready for review', 'Reviewing')
    and s.stage_3_prompt_version_id = active.id
)
select date_trunc('hour', recorded_at) as recorded_hour_utc, count(*) as analysed,
  count(*) filter (where stage3_overall >= 85
    or get_byte(sha256(convert_to(id::text, 'UTF8')), 31) % 2 = 0) as takeable
from scored where stage3_overall is not null group by 1 order by 1;
```

### Early look and stop rule

Read the run back once at about 100 clips and write the report. It is a look, not a verdict: the
end report decides. Check that the arms carry the prompt hashes you meant to run, that fewer than
5% of an arm's runs fell back to another model, that every arm answers (failed runs and schema
rejections near zero), and that the cost per run is the one you planned for. Decide before the
launch what stops a run early (`fly machine stop <id>`), and write it down with the run: a wrong
prompt hash or model, an arm that answers under 70% of its runs, a cost per clip far above the
plan. A stopped run keeps its rows in the bucket.

### Pool two runs

A run that ends OPEN gets 2 more days once (see Verdicts). Judge both together with `--pool`:

```bash
PYTHONPATH=.:src python src/scripts/stage3_bar.py report --run-id b2-1 --pool b2-2 --store r2 --out pooled.md
```

Both runs sit in the same store. The report takes the arms both runs hold with the same prompt
hash (baseline included) and judges them by the first run's header. It refuses runs that differ in
a rule, the feed line, the model, the runs per arm or the pause rule, and runs that share a clip.

### What must not change during a run

- The Machine runs the pipeline code of the commit it is given, not the code deployed on the workers.
  Start a run only when the worker release is built from that commit's base on `main`; a merge that
  is not deployed yet would make the kit baseline differ from production.
- A tool or worker change (for example a User-Agent fix for page reads) lands before a run starts,
  never during one: the kit baseline would stop matching production.
- A Stage 3 prompt merge activates a new prompt (`prompts-deploy.yml`). The follower only takes
  clips of the prompt that was active at its start, so it ends the run with exit code 3. Hold
  Stage 3 prompt merges for the length of a run.

### Verdicts

The rules are written into `header.json` before the first clip and the report judges by them.
Rates are shares of runs, paired by clip and weighted. A failed run counts as below both lines and
as a failure; so does a run whose output the production schema rejects or that has no numeric
score, since production could not store it. A clip where no run of either arm completed is left
out. Intervals come from a bootstrap over clips.

| Verdict | Meaning |
|---|---|
| VOID | The run cannot judge: the kit baseline's completed runs differ from production's own scores on the same clips at 85+ (98% interval excludes 0, or more than 6 points), or more than 10% of clips ran during a search outage. Fix and rerun. |
| FAIL | The share at 85+ or at the feed line clearly moved (98% interval excludes 0), or the candidate fails more than 3 points more often, or its schema rejections are clearly up (98% interval of the difference in the share of answered runs the schema rejects lies above 0). |
| PASS | No fail, and the 90% interval of both differences lies inside its margin. |
| OPEN | Neither, or fewer than 100 clips (a short run proves nothing either way). Run 2 more days once; if still open, the owners decide with the numbers. |

Margins are a product choice of the project owners, not a statistical one. Defaults until they set
them: ±6 points on the share at 85+ and ±2.5 points at the feed line (`review_threshold`, 90 today).
A 2-day run with two arms sees about ±13% of the 85+ volume and about ±32% of the feed volume; it
cannot resolve smaller moves. Two arms on the same prompt can still end OPEN: read the noise lines
(baseline run 1 against run 0) next to every result.

SearXNG health is read every 15 minutes (`health.jsonl`). The bar runs in production's search state:
Google often denies our egress IP for hours, production analyses clips through that, and so does the
bar. The report names each unresponsive engine with its number of readings. No clip starts in two
cases (`PAUSE_ENGINES`): SearXNG does not answer three probes in a row, or it lists `bing` as
unresponsive. Bing is the one web-search engine that answers our egress (December 2026), so the bar
adds no searches once it stops. A clip is left out of the comparison when the reading before its
start, a reading during it, or the first reading after its end (within 30 minutes) shows one of the
two. A round whose reading cannot be stored starts no clip either. The report counts the readings
that paused a round: a long outage marks few clips but loses those rounds'.

### Cost

Two arms for 2 days are about 1,150 analyses, about 157 USD at the December 2026 list price, and
double from 1 January 2027. A third arm adds half. A 5-clip check (`--max-clips 5`) is about 3 USD.

### Store layout

`header.json` (rules, arms with a hash of each prompt set, the text arms if any, git sha),
`health.jsonl` (one reading per line) and `clips/<snippet id>.jsonl`: one `clip` line (weight,
production's Stage 3 score, recording time, station, language, pre-fetched source count, Stage 1
excerpt, git sha, start and end; in a run with a text arm also the transcript and its engine), then
one `run` line per analysis
(arm, run, ok or error, score after and before the evidence gate, verification status, gate
reasons, schema check, whether the model wrote its own top-level transcription, attempts, seconds,
tokens per turn, cost, the full answer, grounding, every tool call with its result).

## Eval-set format

`prompts/eval/<name>.json`:

```json
{
  "description": "Analyst-reported true claims labelled Fabricated Content (Sep 2026 comment analysis)",
  "reported": ["<snippet uuid>", "..."],
  "control": ["<snippet uuid>", "..."]
}
```

- `reported`: snippets analysts flagged as wrong (false positives). A good candidate stops
  flagging them.
- `control`: snippets we believe are correct detections (for the committed set: status
  `Processed`, no dislikes, no comments, reviewed by the Stage 4 model, created in the last 60
  days). A good candidate keeps flagging them.

`--snippet-file` also accepts a bare JSON list of ids (all treated as reported). Keep eval sets
small (12 + 12 snippets is about 100 model calls at `--runs 2`) and name them after the failure
mode and month they capture; the PR body can select them with `Eval-set: <name>`.

## Metric definitions

Per run the harness reduces the Stage 3 output to: the English `disinformation_categories`,
`confidence_scores.overall`, the per-category scores in `confidence_scores.categories`,
`verification_status` and the English `explanation`.

- **Confidence**: `confidence_scores.overall` by default (what the pipeline uses to route snippets
  to review); `--flag-on category` uses the highest per-category score instead.
- **Flagged**: confidence >= `--threshold` (default 70).
- **Majority vote**: a prompt "flags" a snippet when a strict majority of its K successful runs
  flag it; ties (1 of 2) count as not flagged. Its **majority categories** are those present in a
  strict majority of runs.
- **Flag stability**: share of runs agreeing with the majority flag, averaged over snippets.
  **Category stability**: mean pairwise Jaccard similarity of the category sets across runs.
- **False positives fixed**: reported snippets flagged by the baseline and not by the candidate.
- **True positives lost**: control snippets flagged by the baseline and not by the candidate.
- Also reported per set: still flagged / kept, not flagged by baseline either, newly flagged by
  candidate.
- **Mean confidence shift**: mean over snippets of (candidate mean confidence - baseline mean).
- **Label churn**: mean over snippets of 1 - Jaccard(baseline majority categories, candidate
  majority categories).
- Runs that error (model or parsing failure) are excluded from the votes and counted in
  "Model calls (failed)"; a snippet with no successful run on either side gets verdict `no data`.

## Cost notes

Token counts come from the SDK's `usage_metadata`, summed over every model turn of each Stage 3
call including tool-calling rounds (the executor returns them as `usage`); the separate JSON
coercion call is not included. Prices live in `MODEL_PRICES_PER_M_TOKENS` in
`src/scripts/evaluate_prompt.py`; update them when Google changes pricing. Rough order of
magnitude: one eval set of 24 snippets at `--runs 2` is about 100 Stage 3 calls with audio, web
search and thinking, i.e. tens of dollars on the main model, and 30 to 60 minutes of wall time.
Use `--max-snippets` or `--runs 1` for quick iterations and the full set before merging.

## Secret to add (GitHub repository settings, Actions secrets)

| Secret | Used by | Purpose |
|---|---|---|
| `FLY_API_TOKEN` | `prompt-evaluation.yml`, `prompts-deploy.yml` | Deploy token scoped to the `processing-worker` app: `fly tokens create deploy -a processing-worker -x 8760h` |

The pipeline credentials (`SUPABASE_URL`, `SUPABASE_KEY`, `GOOGLE_GEMINI_KEY`, `R2_*`,
`SEARXNG_URL`) stay as Fly app secrets on `processing-worker`, where they already are. Without the
token, `prompt-evaluation.yml` prints a notice and posts nothing (pull requests from forks never
receive secrets) and `prompts-deploy.yml` fails with a clear error. To require a human click before
each deploy, add `environment: production` to the deploy job and give that GitHub environment
required reviewers.
