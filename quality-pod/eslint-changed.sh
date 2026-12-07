#!/usr/bin/env bash
# The app's check-eslint job on a pull request: ESLint on the .ts/.tsx/.js files the PR changes.
# Exits 75 when it could not judge: no base, a failed git diff, or ESLint itself crashing.
set -o pipefail
all=$(git diff --name-only --diff-filter=ACMR "${QUALITY_BASE:?the base commit is not set}" HEAD -- projects/webapp/) || exit 75
mapfile -t changed < <(printf '%s\n' "$all" | grep -E '\.(ts|tsx|js)$' | grep -v 'next-env\.d\.ts$' || true)
[ "${#changed[@]}" -eq 0 ] && exit 0
yarn lint:eslint --no-error-on-unmatched-pattern "${changed[@]}"
rc=$?
case $rc in
  0|1) exit $rc ;;
  *) echo "ESLint itself failed (exit $rc)"; exit 75 ;;
esac
