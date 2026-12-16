#!/usr/bin/env bash
# Shell helpers for the in-cluster Claude Code pods (claude-pods namespace).
#
# ── INSTALL (per machine) ───────────────────────────────────────────────────
#   1. Clone the homelab repo to ~/homelab (or anywhere; adjust the path below):
#        git clone https://github.com/ChristopherScot/homelab ~/homelab
#
#   2. Source this file from your shell rc (~/.zshrc or ~/.bashrc):
#        echo 'source "$HOME/homelab/scripts/claude-pods.sh"' >> ~/.zshrc
#        source ~/.zshrc            # or open a new terminal
#
#   3. Make sure `ssh homelab` works (these commands hop through it for kubectl).
#      Add to ~/.ssh/config if needed, e.g.:
#        Host homelab
#          HostName pop-os            # tailnet name / IP of a cluster host
#          User <you>
#      Test:  ssh homelab kubectl get nodes
#
# rclaude-up [0|1|2] starts one persistent workspace for remote access.
# rclaude [0|1|2] [name] [dir] starts it if needed, builds a Rex session
# with neovim, Claude and a shell, then holds the tunnel Rex for Mac
# attaches through. rclaude-tunnel holds that tunnel alone. rclaude-sh
# opens plain zsh. See claude-pods/INTERACTIVE.md for the app setup,
# stopping a workspace and rollback.

rclaude-up() {
  _rclaude_start "${1:-0}" ready
}

_rclaude_start() {
  local n="$1"
  case "$n" in
    0|1|2) ;;
    *) echo "usage: rclaude-up [0|1|2]" >&2; return 2 ;;
  esac
  ssh homelab bash -s -- "$n" "$2" <<'REMOTE'
set -euo pipefail
ns=claude-pods
pod="claude-session-$1"
# A fixed name makes concurrent starts contend for a single pod. Never
# attach to a worker left by a rollback or replace a running session.
existing=$(kubectl -n "$ns" get pod "$pod" --ignore-not-found -o json)
if [ -n "$existing" ]; then
  jq -e '.metadata.labels.app == "claude-interactive" and .metadata.deletionTimestamp == null' <<<"$existing" >/dev/null ||
    { echo "$pod is terminating or belongs to another workload" >&2; exit 1; }
else
  kubectl -n "$ns" get pvc "home-$pod" "workspace-$pod" -o json |
    jq -e '.items | length == 2 and all(.[]; .status.phase == "Bound" and .metadata.deletionTimestamp == null)' >/dev/null ||
    { echo "$pod needs both retained claims" >&2; exit 1; }
  # ReadWriteOnce still allows a second mount on the same node.
  kubectl -n "$ns" get pods -o json |
    jq -e --arg pod "$pod" 'all(.items[].spec.volumes[]?.persistentVolumeClaim.claimName;
      . != ("home-" + $pod) and . != ("workspace-" + $pod))' >/dev/null ||
    { echo "$pod claims are in use or could not be checked" >&2; exit 1; }
  kubectl -n "$ns" get podtemplate claude-interactive -o json |
    jq -e --arg pod "$pod" '
      .template | select(.spec.containers[0].image | test("@sha256:[0-9a-f]{64}$")) |
      .apiVersion = "v1" | .kind = "Pod" | .metadata.name = $pod |
      (.spec.volumes[] | select(.persistentVolumeClaim)) |=
        (.persistentVolumeClaim.claimName = (.name + "-" + $pod))' |
    kubectl -n "$ns" create -f -
fi
# A broken rc session should still be repairable from a plain shell.
condition=condition=Ready
if [ "$2" = shell ]; then condition='jsonpath={.status.phase}=Running'; fi
kubectl -n "$ns" wait --for="$condition" "pod/$pod" --timeout=40m
REMOTE
}

rclaude() {
  local n="${1:-0}"
  rclaude-up "$n" || return
  # ssh joins its arguments into a remote shell command.
  ssh homelab "kubectl exec -n claude-pods claude-session-$n -- /usr/local/bin/rclaude-layout $(printf '%q %q' "${2:-}" "${3:-}")" || return
  rclaude-tunnel "$n"
}

# The Rex app's path to a running workspace: 127.0.0.1:729N on this Mac ->
# ssh homelab -> kubectl port-forward -> the pod's loopback Rex listener.
# Add http://127.0.0.1:729N as a remote host in Rex for Mac once; it
# reconnects whenever the tunnel is up, and `rex -S http://127.0.0.1:729N`
# reaches the same server from this Mac's CLI. Ctrl-C closes the tunnel;
# nothing in the pod notices.
rclaude-tunnel() {
  local n="${1:-0}"
  case "$n" in
    0|1|2) ;;
    *) echo "usage: rclaude-tunnel [0|1|2]" >&2; return 2 ;;
  esac
  local port=$((7290 + n))
  echo "Rex host: http://127.0.0.1:$port  (Ctrl-C closes the tunnel; sessions keep running)"
  ssh -t -L "$port:127.0.0.1:$port" homelab kubectl -n claude-pods port-forward "claude-session-$n" "$port:7297"
}

rclaude-sh() {
  local n="${1:-0}"
  _rclaude_start "$n" shell || return
  ssh -t homelab kubectl exec -it -n claude-pods "claude-session-$n" -- zsh
}
