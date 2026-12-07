#!/usr/bin/env bash
f="$(git rev-parse --show-toplevel)/projects/webapp/src/tests/.envs/.env.test.local"
s=$(sed -n 's/^HASURA_GRAPHQL_ADMIN_SECRET=//p' "$f" 2>/dev/null | head -1 | tr -d "'\"")
printf '%s' "${s:-myadminsecretkey}"
