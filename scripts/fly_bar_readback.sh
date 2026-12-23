#!/usr/bin/env bash
# Copy a Stage 3 bar run into a local folder without the R2 keys: a one-off Fly Machine prints it with
# `stage3_bar.py dump`, `load` rebuilds it from the Machine's log. Read-only; the Machine removes itself.
# DRY_RUN=1 prints the command and starts nothing. See docs/PROMPT_EVALUATION.md, "Read a run back".
set -euo pipefail

SHA="${1:?usage: fly_bar_readback.sh <git sha> <run id> <folder>}"
RUN_ID="${2:?run id}"
FOLDER="${3:?local folder; the run lands in <folder>/<run id>}"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "error: give the full 40-character commit sha, not '$SHA'" >&2; exit 1; }
[[ "$RUN_ID" =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "error: a run id takes lowercase letters, digits and hyphens, not '$RUN_ID'" >&2; exit 1; }
FLY_APP="${FLY_APP:-processing-worker}"
GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-PublicDataWorks/verdad}"
SOURCE_GROUP="${SOURCE_GROUP:-in_depth_analysis}"
WAIT_S="${WAIT_S:-1500}"
tarball="https://codeload.github.com/${GITHUB_REPOSITORY}/tar.gz/${SHA}"

if [ -n "${DRY_RUN:-}" ]; then
  image="<image of $SOURCE_GROUP>"
  region="<region of $SOURCE_GROUP>"
else
  curl -fsSL -r 0-0 -o /dev/null "$tarball" || { echo "error: $SHA is not on GitHub ($GITHUB_REPOSITORY)" >&2; exit 1; }
  read -r image region < <(fly machines list -a "$FLY_APP" --json | python3 -c '
import json, sys
source = next(m for m in json.load(sys.stdin) if (m["config"].get("metadata") or {}).get("fly_process_group") == sys.argv[1])
print(source["config"]["image"], source["region"])
' "$SOURCE_GROUP") || true
  : "${image:?no $SOURCE_GROUP machine found in $FLY_APP}" "${region:?}"
fi

# The first sleep lets the log stream attach before the dump; the last keeps the Machine up while the log is read.
bootstrap='set -eo pipefail
mkdir -p /tmp/src
curl -fsSL "https://codeload.github.com/${GITHUB_REPOSITORY}/tar.gz/${VERDAD_SHA}" | tar -xz -C /tmp/src --strip-components=1
cd /tmp/src
export PYTHONPATH=.:src PYTHONUNBUFFERED=1
sleep 25
python src/scripts/stage3_bar.py dump --run-id "$1" --store r2
sleep 300'

cmd=(fly machine run "$image" -a "$FLY_APP" -r "$region" --name "bar-readback-$RUN_ID-$(date +%s)" --rm --detach
  --restart no --vm-cpu-kind shared --vm-cpus 2 --vm-memory 2048 --metadata "bar_readback=$RUN_ID"
  -e "VERDAD_SHA=$SHA" -e "GITHUB_REPOSITORY=$GITHUB_REPOSITORY"
  --entrypoint bash -- -c "$bootstrap" readback "$RUN_ID")

if [ -n "${DRY_RUN:-}" ]; then
  printf '%q ' "${cmd[@]}"
  echo
  exit 0
fi

# flyctl can exit non-zero although the Machine exists; the id is still printed.
out=$("${cmd[@]}" 2>&1) || true
echo "$out"
id=$(echo "$out" | sed -n 's/.*Machine ID: *\([0-9a-f]*\).*/\1/p' | head -1)
: "${id:?could not find the machine id; look for metadata bar_readback=$RUN_ID in: fly machines list -a $FLY_APP}"

mkdir -p "$FOLDER"
log="$FOLDER/$RUN_ID.readback.log"
fly logs -a "$FLY_APP" -m "$id" > "$log" 2>&1 &
stream=$!
trap 'kill "$stream" 2>/dev/null || true' EXIT
waited=0
# "Main child exited" before the end line is a dump that failed.
until grep -qE "RB1 END|Main child exited" "$log" || [ "$waited" -ge "$WAIT_S" ]; do
  sleep 5
  waited=$((waited + 5))
done
kill "$stream" 2>/dev/null || true

load() { PYTHONPATH=.:src python src/scripts/stage3_bar.py load --run-id "$RUN_ID" --store "$FOLDER" --log "$log"; }
# A live stream can lose lines; `fly logs --no-tail` gives the Machine's last 100 lines again, no more.
if ! load; then
  echo "reading the end of the Machine's log again" >&2
  fly logs -a "$FLY_APP" -m "$id" --no-tail >> "$log" 2>&1 || true
  load || { echo "error: the run could not be rebuilt from $log; start the script again" >&2; exit 2; }
fi
