#!/usr/bin/env bash
# Keep a manual Desloppify run alive across KEDA's scheduled scale down.
# A lost connection or SIGKILL can leave a hold for --release to remove.
set -euo pipefail

NS=${HOLD_RUN_NS:-claude-pods}
pod=desloppify-0
script=/usr/local/bin/nightly-desloppify.sh

pause=autoscaling.keda.sh/paused-replicas
owner=homelab.chrisscotmartin.com/hold-run
run_id="$$-$RANDOM-$RANDOM"

# An existing pause can be Git-managed, including a deliberate scale to
# zero. Compare the resource version on write so a racing pause wins.
hold_version() {
  kubectl get scaledobject desloppify -n "$NS" -o json |
    jq -er --arg pause "$pause" --arg owner "$owner" --arg id "$run_id" --arg action "$1" '
      .metadata | (.annotations // {}) as $a |
      if $action == "acquire" then
        select($a[$pause] == null and $a[$owner] == null and
          $a["autoscaling.keda.sh/paused"] != "true")
      else
        select($a[$pause] == "1" and ($a[$owner] // "") != "" and
          ($id == "" or $a[$owner] == $id))
      end | .resourceVersion'
}

release() {
  local version
  version=$(hold_version release) || {
    echo "hold-run: cannot verify a matching hold. Leaving KEDA unchanged." >&2
    return 1
  }
  kubectl annotate scaledobject desloppify -n "$NS" --resource-version="$version" \
    "$pause-" "$owner-" >/dev/null
}

wait_ready() {
  local pod=$1 budget=${2:-600} waited=0
  printf 'waiting for %s' "$pod"
  while [ "$waited" -lt "$budget" ]; do
    if [ "$(kubectl get pod "$pod" -n "$NS" \
         -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null)" = True ]; then
      echo " ready (${waited}s)"
      return 0
    fi
    printf '.'
    sleep 5
    waited=$((waited + 5))
  done
  echo " TIMEOUT after ${budget}s"
  return 1
}

if [[ $# == 2 && $1 == --release && $2 == desloppify ]]; then
  run_id=""  # Explicit recovery of an orphaned hold from this helper.
  release
  exit
fi
if [[ ${1:-} != desloppify ]]; then
  echo "usage: hold-run desloppify [ENV=VAL ...] [args ...] | hold-run --release desloppify" >&2
  exit 1
fi
shift

version=$(hold_version acquire) || {
  echo "hold-run: could not verify unpaused Desloppify. Check the ScaledObject first." >&2
  exit 1
}
current=$(kubectl get pod "$pod" -n "$NS" --ignore-not-found -o name)
if [[ -n $current ]]; then
  busy=$(kubectl exec -n "$NS" "$pod" -- sh -c '
    state="${DESLOP_STATE_DIR:-/workspace/.desloppify-state}"
    if [ -d "$state" ]; then
      flock -n "$state/.night.lock" true 2>/dev/null || { echo busy; exit 0; }
    fi
    for p in /proc/[0-9]*; do
      [ -r "$p/comm" ] || continue
      read -r c < "$p/comm" 2>/dev/null
      # claude* not claude: the shipped binary is claude.exe, so comm
      # is `claude.exe` and an exact match never fires. Verified in the
      # pod by running the real binary and reading /proc/PID/comm.
      case "$c" in claude*) echo busy; exit 0 ;; esac
    done
    echo idle')
  if [ "$busy" != idle ]; then
    echo "hold-run: $pod is already running something; refusing to start a second" >&2
    exit 1
  fi
fi

kubectl annotate scaledobject desloppify -n "$NS" \
  --resource-version="$version" "$pause=1" "$owner=$run_id" >/dev/null
trap release EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
wait_ready "$pod" 600 || { echo "hold-run: $pod never became ready" >&2; exit 1; }

envs=()
args=()
for a in "$@"; do
  case "$a" in
    [A-Za-z_]*=*) envs+=("$a") ;;
    *) args+=("$a") ;;
  esac
done

rc=0
kubectl exec -n "$NS" "$pod" -- \
  env "${envs[@]}" "$script" "${args[@]}" || rc=$?
echo "hold-run: desloppify finished rc=$rc"
exit "$rc"
