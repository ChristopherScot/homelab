# Task image

Each [Kaneo worker Job](../worker/README.md) runs `claude-task` once.
The dispatcher reads the digest from the `claude-task-image-cache`
Deployment. Its single cache container runs `/bin/sleep infinity`
without a service account token or workspace. It keeps image layers
available without running a worker. The quota probe uses this same
digest with its own command, credentials and short TTL.

[Dockerfile](Dockerfile) builds `kaneo-worker` from the reviewed dispatcher
commit in `KANEO_WORKER_REF`. Update that reference when shipping a worker
change. Verify the protocol against the serving dispatcher before rollout.
Keep the image build context at `claude-pods/` and include every copied
file in both path filters in [the image workflow](../../.github/workflows/claude-task-image.yml).

The image includes Claude Code, Git, gh, the Go and Node toolchains,
build tools, Kubernetes and infrastructure CLIs, browser skills and the
local tool permission settings. [Interactive workspaces](../INTERACTIVE.md)
use a separate image and persistent storage.

## Startup

Kubernetes supplies just the [four command arguments](../COMMANDS.md).
The entrypoint installs image-managed skills alongside the private
references and prepares project trust in the empty home. Missing skills
or an unwritable trust file stop startup. It then replaces itself with
the worker so Kubernetes can signal the worker directly. The worker
selects the subscription and supplies `GH_TOKEN` to Git tools.

## Build and check

From the repository root on a Linux amd64 Docker host, run

```sh
docker build -f claude-pods/task/Dockerfile -t claude-task:smoke claude-pods
docker run --rm --network=none --read-only \
  --tmpfs /tmp --tmpfs /home/node:uid=1000,gid=1000 \
  --tmpfs /workspace:uid=1000,gid=1000 \
  -v "$PWD/claude-pods/task/image-smoke.sh:/image-smoke.sh:ro" \
  --entrypoint bash claude-task:smoke /image-smoke.sh
```

Pull requests build and smoke-test the image, including the Kubernetes
argument convention, and report its uncompressed size. Main publishes
the tested image. Argo CD Image Updater records its digest on the
`claude-task` Application. New attempts use the new digest. Existing Jobs
retain their original image. See [worker verification](../worker/README.md#verify-a-worker-job)
for the separate kind check.
