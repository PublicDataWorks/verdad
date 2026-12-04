#!/usr/bin/env bash
# Start the Stage 3 bar follower on a one-off Fly Machine in the processing-worker app: the Stage 3
# machine's image and region, the app's secrets, the repo tree at <git sha>. Does not wait.
# DRY_RUN=1 prints the command and starts nothing. See docs/PROMPT_EVALUATION.md, "The Stage 3 bar".
set -euo pipefail

SHA="${1:?usage: fly_bar_job.sh <git sha> --run-id ID --arm NAME=DIR [follow options]}"
shift
# A branch name would resolve to another commit on a resume.
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "error: give the full 40-character commit sha, not '$SHA'" >&2; exit 1; }
FLY_APP="${FLY_APP:-processing-worker}"
GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-PublicDataWorks/verdad}"
SOURCE_GROUP="${SOURCE_GROUP:-in_depth_analysis}"
tarball="https://codeload.github.com/${GITHUB_REPOSITORY}/tar.gz/${SHA}"

args=("$@")
run_id=""
for i in "${!args[@]}"; do
  case "${args[$i]}" in
    --run-id) run_id="${args[$((i + 1))]:-}" ;;
    --run-id=*) run_id="${args[$i]#--run-id=}" ;;
  esac
done
: "${run_id:?--run-id is required}"
# The run id names the Machine: Fly allows one Machine per name, so two launches cannot both create one.
[[ "$run_id" =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "error: --run-id takes lowercase letters, digits and hyphens, not '$run_id'" >&2; exit 1; }

if [ -n "${DRY_RUN:-}" ]; then
  image="<image of $SOURCE_GROUP>"
  region="<region of $SOURCE_GROUP>"
else
  # The Machine fetches the tree from GitHub: an unpushed sha would only fail there, unseen.
  curl -fsSL -r 0-0 -o /dev/null "$tarball" || { echo "error: $SHA is not on GitHub ($GITHUB_REPOSITORY)" >&2; exit 1; }
  read -r image region running < <(fly machines list -a "$FLY_APP" --json | python3 -c '
import json, sys
group, run_id = sys.argv[1:]
machines = [(m, m["config"].get("metadata") or {}) for m in json.load(sys.stdin)]
source = next(m for m, meta in machines if meta.get("fly_process_group") == group)
print(source["config"]["image"], source["region"], next((m["id"] for m, meta in machines if meta.get("bar_job") == run_id), "-"))
' "$SOURCE_GROUP" "$run_id") || true
  : "${image:?no $SOURCE_GROUP machine found in $FLY_APP}" "${region:?}"
  if [ "$running" != "-" ]; then
    echo "error: run $run_id already has Machine $running; resume it (fly machine start $running -a $FLY_APP) or destroy it first" >&2
    exit 1
  fi
fi

bootstrap='set -eo pipefail
mkdir -p /tmp/src
curl -fsSL "https://codeload.github.com/${GITHUB_REPOSITORY}/tar.gz/${VERDAD_SHA}" | tar -xz -C /tmp/src --strip-components=1
cd /tmp/src
export PYTHONPATH=.:src PYTHONUNBUFFERED=1
exec python src/scripts/stage3_bar.py follow "$@" --store r2'

# No --rm: a stopped Machine keeps its exit code and `fly machine start` resumes the run.
cmd=(fly machine run "$image" -a "$FLY_APP" -r "$region" --name "bar-$run_id" --detach --restart no
  --vm-cpu-kind shared --vm-cpus 2 --vm-memory 4096 --metadata "bar_job=$run_id"
  -e "VERDAD_SHA=$SHA" -e "GITHUB_REPOSITORY=$GITHUB_REPOSITORY"
  --entrypoint bash -- -c "$bootstrap" bar "${args[@]}")

if [ -n "${DRY_RUN:-}" ]; then
  printf '%q ' "${cmd[@]}"
  echo
  exit 0
fi

# flyctl can exit non-zero although the Machine exists; the id is still printed.
out=$("${cmd[@]}" 2>&1) || true
echo "$out"
id=$(echo "$out" | sed -n 's/.*Machine ID: *\([0-9a-f]*\).*/\1/p' | head -1)
if [ -z "$id" ]; then
  id=$(fly machines list -a "$FLY_APP" --json | python3 -c '
import json, sys
tag = sys.argv[1]
print(next((m["id"] for m in json.load(sys.stdin) if (m["config"].get("metadata") or {}).get("bar_job") == tag), ""))
' "$run_id")
fi
: "${id:?could not find the machine id; look for metadata bar_job=$run_id in: fly machines list -a $FLY_APP}"

cat <<EOF
Machine: $id (run $run_id)
Logs:    fly logs -a $FLY_APP -m $id
State:   fly machine status $id -a $FLY_APP
Resume:  fly machine start $id -a $FLY_APP
Destroy: fly machine destroy $id -a $FLY_APP --force
EOF
