#!/usr/bin/env bash
# Regression test for issue #58: a nightly script whose repo list is
# missing, empty or unreadable must exit non-zero and say so. It used to
# run `for repo in $(tr ... < /run/secrets/repos/podN)`, which on a file
# it cannot read iterates zero times, so the night completed with nothing
# done and the Job reported success.
#
# Each script runs for real, end to end, against a fake PATH:
#   kubectl  exits 0              the credential preflight passes
#   claude   prints OK            the model probe passes
#   gh       prints nothing       no issues and no PRs, so the main loop
#                                 has nothing to do and the run completes
#   git      exits 1              never reached; a guard so a fake gh that
#                                 ever did return a PR cannot lead to the
#                                 real /workspace clone being reset
#   tee      writes the log file only. The scripts tee their output to
#            /proc/1/fd/1, which on a session pod is the container log and
#            therefore Loki — where the alert that matches FATAL lives.
#            This test's deliberate FATALs must not trip it.
# NIGHTLY_SECRETS_DIR points the token and the repo list at a temp dir.
#
# Run: claude-pods/tests/nightly-repo-list.sh
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/bin" "$tmp/secrets/git" "$tmp/secrets/repos" "$tmp/state"
printf 'not-a-real-token\n' > "$tmp/secrets/git/token"

printf '#!/usr/bin/env bash\nexit 0\n' > "$tmp/bin/kubectl"
printf '#!/usr/bin/env bash\necho OK\n' > "$tmp/bin/claude"
printf '#!/usr/bin/env bash\nexit 0\n' > "$tmp/bin/gh"
printf '#!/usr/bin/env bash\necho "fake git: reached git with nothing to work on" >&2\nexit 1\n' > "$tmp/bin/git"
# tee -a FILE: append stdin to FILE and write nothing to stdout.
printf '#!/usr/bin/env bash\nexec cat >> "${@: -1}"\n' > "$tmp/bin/tee"
chmod +x "$tmp"/bin/*

export PATH="$tmp/bin:$PATH"
export NIGHTLY_SECRETS_DIR="$tmp/secrets"
export NIGHTLY_STATE_DIR="$tmp/state"
# The scripts skip repos outside this owner; the control case needs one in.
export NIGHTLY_OWNER=example

fail() {
  echo "FAIL: $*"
  echo "--- log:"
  cat "$tmp"/state/*.log 2>/dev/null
  exit 1
}

# run <script-basename> <pod-ordinal>: runs the script, sets $rc, leaves
# its log in $tmp/state. The scripts write through a process substitution
# that can outlive them by a moment, so log_has polls briefly.
run() {
  rm -f "$tmp"/state/*.log
  bash "$here/../$1" >/dev/null 2>&1
  rc=$?
}
log_has() {
  local i
  for i in $(seq 1 50); do
    grep -q -- "$1" "$tmp"/state/*.log 2>/dev/null && return 0
    sleep 0.1
  done
  return 1
}

for entry in "nightly-author.sh 0 nothing to do" \
             "nightly-test.sh 2 nightly-test complete" \
             "nightly-merge.sh 1 nightly-merge complete"; do
  read -r script ordinal done_line <<<"$entry"
  list="$tmp/secrets/repos/pod$ordinal"

  # Missing.
  rm -f "$list"
  run "$script"
  [ "$rc" -ne 0 ] || fail "$script: exit 0 with no repo list at $list"
  log_has "FATAL: repo list" || fail "$script: no FATAL about the repo list in the log"

  # Present but empty.
  : > "$list"
  run "$script"
  [ "$rc" -ne 0 ] || fail "$script: exit 0 with an empty repo list"
  log_has "FATAL: repo list" || fail "$script: no FATAL about the empty repo list"

  # Present but unreadable. Root can read anything, so only as a user.
  if [ "$(id -u)" -ne 0 ]; then
    printf 'example/no-such-repo\n' > "$list"
    chmod 000 "$list"
    run "$script"
    chmod 600 "$list"
    [ "$rc" -ne 0 ] || fail "$script: exit 0 with an unreadable repo list"
    log_has "FATAL: repo list" || fail "$script: no FATAL about the unreadable repo list"
  fi

  # Control: a readable list with a repo in it, and nothing on GitHub to
  # do. The script must get past the check and complete normally, or the
  # check is just a new way to fail every night.
  printf 'example/no-such-repo\n' > "$list"
  run "$script"
  [ "$rc" -eq 0 ] || fail "$script: exit $rc with a valid repo list and nothing to do"
  log_has "$done_line" || fail "$script: did not reach '$done_line' with a valid repo list"
  echo "ok: $script"
done

echo "PASS"
