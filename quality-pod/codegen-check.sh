#!/usr/bin/env bash
# The app's "Codegen up to date" step: regenerate, and the generated code must not change.
# Its Hasura codegen config asks localhost:8080; the pod's test Hasura listens on 8078.
# Exits 75 when it could not judge: the bridge or codegen failed, or codegen wrote elsewhere.
set -u
here=$(dirname "$0")
generated=(projects/webapp/src/server/data/generated projects/webapp/src/client/services/hasura/generated)
others_before=$(git status --porcelain -- . ':!projects/webapp/src/server/data/generated' ':!projects/webapp/src/client/services/hasura/generated')
node -e '
const net = require("net")
net.createServer(c => {
  const u = net.connect(8078, "127.0.0.1")
  c.pipe(u); u.pipe(c)
  c.on("error", () => u.destroy()); u.on("error", () => c.destroy())
}).listen(8080, "127.0.0.1")' &
bridge=$!
restore() {
  kill "$bridge" 2>/dev/null
  git checkout -q -- "${generated[@]}" 2>/dev/null
  git clean -qfd -- "${generated[@]}" 2>/dev/null
}
trap restore EXIT
up=
for _ in $(seq 50); do
  kill -0 "$bridge" 2>/dev/null || break
  (exec 3<>/dev/tcp/127.0.0.1/8080) 2>/dev/null && { up=1; break; }
  sleep 0.2
done
if [ -z "$up" ] || ! kill -0 "$bridge" 2>/dev/null; then
  echo "could not bridge :8080 to the test Hasura on :8078"
  exit 75
fi
if ! HASURA_GRAPHQL_ADMIN_SECRET=$(bash "$here/hasura-admin-secret.sh") yarn --cwd projects/webapp codegen >/tmp/codegen-check.log 2>&1; then
  echo "codegen itself failed:"; tail -20 /tmp/codegen-check.log
  exit 75
fi
others_after=$(git status --porcelain -- . ':!projects/webapp/src/server/data/generated' ':!projects/webapp/src/client/services/hasura/generated')
if [ "$others_after" != "$others_before" ]; then
  echo "codegen changed files outside the generated directories; cannot judge:"; echo "$others_after"
  exit 75
fi
stale=$(git status --porcelain -- "${generated[@]}")
if [ -n "$stale" ]; then
  echo "the generated GraphQL code is out of date; run yarn codegen and commit the result:"
  echo "$stale"
  exit 1
fi
