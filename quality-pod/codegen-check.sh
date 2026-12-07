#!/usr/bin/env bash
set -u
node -e '
const net = require("net")
net.createServer(c => {
  const u = net.connect(8078, "127.0.0.1")
  c.pipe(u); u.pipe(c)
  c.on("error", () => u.destroy()); u.on("error", () => c.destroy())
}).listen(8080, "127.0.0.1")' &
bridge=$!
trap 'kill "$bridge" 2>/dev/null' EXIT
for _ in $(seq 50); do (exec 3<>/dev/tcp/127.0.0.1/8080) 2>/dev/null && break; sleep 0.2; done
generated=(projects/webapp/src/server/data/generated projects/webapp/src/client/services/hasura/generated)
HASURA_GRAPHQL_ADMIN_SECRET=myadminsecretkey yarn --cwd projects/webapp codegen >/dev/null || exit 1
stale=$(git status --porcelain -- "${generated[@]}")
git checkout -q -- "${generated[@]}"
git clean -qfd -- "${generated[@]}"
if [ -n "$stale" ]; then
  echo "the generated GraphQL code is out of date; run yarn codegen and commit the result:"
  echo "$stale"
  exit 1
fi
