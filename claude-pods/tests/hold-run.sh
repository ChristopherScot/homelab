#!/usr/bin/env bash
# Exercise manual Desloppify holds without changing the cluster.
set -uo pipefail
fail=0
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
script="$here/../hold-run.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin"
log="$tmp/calls.log"

make_kubectl() {
  cat > "$tmp/bin/kubectl" <<EOF
#!/bin/sh
echo "kubectl \$*" >> "$log"
case "\$1" in
  get)
    if [ "\$2" != scaledobject ]; then echo True; exit 0; fi
    pause=\${FK_PAUSE:-}
    owner=\${FK_OWNER:-}
    if [ -f "$tmp/owner" ]; then pause=1; owner=\$(cat "$tmp/owner"); fi
    jq -n --arg pause "\$pause" --arg owner "\$owner" '
      {metadata:{resourceVersion:"7",annotations:{
        "autoscaling.keda.sh/paused-replicas":\$pause,
        "homelab.chrisscotmartin.com/hold-run":\$owner
      } | with_entries(select(.value != ""))}}' ;;
  annotate)
    case "\$*" in *--resource-version=7*) ;; *) exit 1 ;; esac
    for arg in "\$@"; do
      case "\$arg" in */hold-run=*) echo "\${arg#*=}" > "$tmp/owner" ;; esac
    done
    exit 0 ;;
  exec)
    case "\$*" in *flock*) echo "\${FK_BUSY:-idle}"; exit 0 ;; esac
    exit "\${FK_RC:-0}" ;;
esac
exit 0
EOF
  chmod +x "$tmp/bin/kubectl"
}
make_kubectl

run() { rm -f "$tmp/owner"; : > "$log"; PATH="$tmp/bin:$PATH" bash "$script" "$@" 2>&1; }
count() { grep -c "$1" "$log" 2>/dev/null | head -1; }
unpins() { count 'annotate.*paused-replicas-'; }

check() {
  local what=$1 want=$2 got=$3
  if [ "$want" != "$got" ]; then
    echo "FAIL: $what"
    echo "      want [$want] got [$got]"
    fail=1
  fi
}

# The happy path unpins.
out=$(run desloppify)
check "unpins after a clean run" 1 "$(unpins)"

# A failing run still unpins, and reports the code. Under `set -e` the
#    report line was unreachable, which is the case you most want it.
out=$(FK_RC=7 run desloppify)
check "unpins after a failed run" 1 "$(unpins)"
printf '%s' "$out" | grep -q 'finished rc=7' \
  || { echo "FAIL: a failing run does not report its exit code"; fail=1; }

# A busy pod is refused, and nothing is pinned on the way out. The
#    probe answers with the real comm, claude.exe - an exact match on
#    "claude" never fires.
out=$(FK_BUSY=busy run desloppify)
printf '%s' "$out" | grep -q 'already running something' \
  || { echo "FAIL: a busy pod was not refused"; fail=1; }
check "does not pin when refusing a busy pod" 0 \
  "$(count 'annotate.*paused-replicas=')"

out=$(FK_PAUSE=1 FK_OWNER=previous run --release desloppify)
check "--release unpins" 1 "$(unpins)"

# Neither a manual run nor its recovery command can clear a GitOps pause.
for action in '' --release; do
  if FK_PAUSE=0 run $action desloppify >/dev/null || grep -q annotate "$log"; then
    echo "FAIL: $action overrode a pause at zero"
    fail=1
  fi
done

# Match the actual CLI process name in the probe.
probe=$(sed -n '/flock -n /,/echo idle/p' "$script" \
        | sed -e 's/^ *//' -e '/^#/d')
fakeproc="$tmp/proc"; mkdir -p "$fakeproc/4242"
printf 'claude.exe\n' > "$fakeproc/4242/comm"
verdict=$(cd "$fakeproc" && sh -c "
  for p in ./[0-9]*; do
    [ -r \"\$p/comm\" ] || continue
    read -r c < \"\$p/comm\" 2>/dev/null
    $(printf '%s' "$probe" | sed -n '/case "\$c"/p;/\[ "\$c" = claude \]/p')
  done
  echo idle" 2>/dev/null)
check "the busy probe matches claude.exe" "busy" "$verdict"

out=$(run desloppify TEST=fixture argument)
check "env and args reach Desloppify" 1 \
  "$(count 'env TEST=fixture /usr/local/bin/nightly-desloppify.sh argument')"

if run author CLA-13 app >/dev/null || [ -s "$log" ]; then
  echo "FAIL: retired author pathway still reaches the cluster"
  fail=1
fi
if [ "$fail" -eq 0 ]; then
  echo "PASS: hold-run releases Desloppify, refuses busy pods and cannot start workers"
fi
exit "$fail"
