#!/usr/bin/env bash
# The app's check-eslint job on a pull request: ESLint on the .ts/.tsx/.js files the PR changes.
set -o pipefail
all=$(git diff --name-only --diff-filter=ACMR "${QUALITY_BASE:?the base commit is not set}" HEAD -- projects/webapp/) || exit 75
changed=$(printf '%s\n' "$all" | grep -E '\.(ts|tsx|js)$' | grep -v 'next-env\.d\.ts$' || true)
[ -z "$changed" ] && exit 0
printf '%s\n' "$changed" | xargs yarn lint:eslint --no-error-on-unmatched-pattern
