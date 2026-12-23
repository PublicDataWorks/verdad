#!/usr/bin/env bash
# Watch a Stage 3 bar run's log file, read-only: silent while healthy, one TRIP line and an exit on a
# failure sign or the run's end. Usage and exit codes: docs/PROMPT_EVALUATION.md, "Watch a run".
set -uo pipefail

ID="${1:?usage: bar_tripwire.sh <machine id> <log file> [pid of fly logs]}"
LOG="${2:?log file}"
STREAM_PID="${3:-0}"
FLY_APP="${FLY_APP:-processing-worker}"
STAMP='20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z'

plain() { sed -E 's/\x1b\[[0-9;]*m//g'; }
seconds() { python3 -c 'import sys; from datetime import datetime, timezone; print(int(datetime.strptime(sys.argv[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()))' "$1"; }
# flyctl can hang on a network change: capped <seconds> <command...> ends it.
capped() { python3 -c 'import subprocess, sys
try:
    sys.exit(subprocess.run(sys.argv[2:], timeout=int(sys.argv[1])).returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)' "$@"; }

start=$(wc -l < "$LOG")
begin=$(date -u +%Y-%m-%dT%H:%M:%SZ)
stopped=0
round=0
while true; do
  new=$(tail -n +$((start + 1)) "$LOG" | plain)
  hard=$(echo "$new" | grep -m1 -E 'Traceback|\]Error: |run ends here|store is down, reading lost|lost, not stored|Main child exited|Out of memory|oom-kill')
  [ -n "$hard" ] && { echo "TRIP log: ${hard:0:220}"; exit 10; }
  polls=$(echo "$new" | grep -c '\[bar\] poll failed')
  runs=$(echo "$new" | grep -cE '\[bar\] .* run [0-9]+ failed')
  paused=$(echo "$new" | grep -c 'no new clip this round')
  if [ "$polls" -ge 2 ] || [ "$runs" -ge 5 ] || [ "$paused" -ge 4 ]; then
    echo "TRIP counts: poll_failed=$polls run_failed=$runs paused_rounds=$paused"
    exit 11
  fi
  if [ "$STREAM_PID" -gt 0 ] && ! kill -0 "$STREAM_PID" 2>/dev/null; then
    echo "TRIP stream: fly logs pid $STREAM_PID is gone"
    exit 12
  fi
  if [ $((round % 10)) -eq 0 ]; then
    state=$(capped 40 fly machine status "$ID" -a "$FLY_APP" 2>/dev/null | plain | awk '/^State:/{print $2; exit}')
    # An empty state is a failed read, not a stopped Machine.
    if [ -n "$state" ] && [ "$state" != started ]; then stopped=$((stopped + 1)); else stopped=0; fi
    [ "$stopped" -ge 2 ] && { echo "TRIP machine: state $state on two reads 10 min apart"; exit 13; }
    # A live pid can still be a dead stream (network change): compare with the Machine's own last line.
    # A stream that never wrote a line counts from the tripwire's start.
    here=$(tail -n 20 "$LOG" | grep -oE "$STAMP" | tail -1)
    here="${here:-$begin}"
    there=$(capped 60 fly logs -a "$FLY_APP" -m "$ID" --no-tail 2>/dev/null | grep -oE "$STAMP" | tail -1)
    if [ -n "$there" ]; then
      lag=$(($(seconds "$there") - $(seconds "$here")))
      [ "$lag" -gt 300 ] && { echo "TRIP stale: log file ends $here, Machine at $there (${lag}s behind)"; exit 14; }
    fi
  fi
  round=$((round + 1))
  sleep 60
done
