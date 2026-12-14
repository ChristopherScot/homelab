# Ephemeral Kaneo workers

Each [dispatcher command](../COMMANDS.md) runs as a single Kubernetes Job.
Webhook and reconciliation use the same queue. Leave the backend label
unset or choose `backend:job`. The dispatcher holds unsupported labels.
There are zero idle workers. The [image cache](../task/README.md) just
sleeps. [Interactive workspaces](../INTERACTIVE.md) start independently.

The dispatcher reads the pinned task digest from
`Deployment/claude-task-image-cache`. It names the Job
`kaneo-<stage>-<lowercase-command-id>` and sets the stage, task, command
and backend labels. Its Go tests compare the typed Job spec with
[job.yaml](job.yaml) and compare the rendered Job with the operator helper.
Run `make test HOMELAB_CHECKOUT=/path/to/homelab` in the dispatcher checkout.

## How an attempt runs

1. The init container pulls `books`, `skills`, `plugins` and `agents` from
   `s3://claude-reference` into the temporary home. A failed sync or
   missing directory stops the attempt before the worker starts.
2. The [task image](../task/README.md) runs the Go worker in the foreground.
   Its home and workspace are emptyDir volumes. The worker fetches and
   acknowledges the frozen command before cloning one authorized repository.
3. The worker sends events to the dispatcher. The Job has no Kubernetes
   retries. The dispatcher checks unclaimed attempts after 15 minutes and
   started attempts after four hours. A live or terminating Job holds the
   reservation even after those windows. A failed lookup also holds it.
   Investigate a stuck image pull before retrying. The dispatcher uses
   foreground deletion when settling an old Job and waits for it to disappear.
   Finished Jobs otherwise expire after 24 hours.

The dispatcher runs under its own account. The worker shares the
`claude-session` cluster-admin identity with interactive pods. Automatic
token mounting is off and only the worker container mounts the projected
token. The reference init container uses the read-only Garage key. This
separates mounts within the pod. A worker with cluster-admin privileges
can still read cluster resources.

## Recovery

GitHub holds the source, checkpoints, PRs and checks. The dispatcher keeps
the command, workflow, promotion and recovery records. Garage holds only
reference material. Nothing needs a worker archive or Loki to resume.

A graceful SIGTERM reaches the worker as PID 1. The pod allows 180 seconds
for subprocess cleanup, the author checkpoint and the final report. The
author commits remaining non-ignored changes as `stash: unfinished work
for <task> (<command>)` and pushes the task branch without forcing it.
An interrupted author reports blocked. Confirm the SHA on GitHub before
retrying. A new Job can resume the pushed branch. Review scratch and test
verdicts stay local.

The worker refuses protected paths and an unexpected checkout branch.
A failed push, forced termination or node loss can leave changes unpublished.
A local commit in emptyDir is lost when the pod disappears. If the pod is
still accessible, secure the source before deleting it. For uncertain
merges or reverts, use [the dispatcher recovery procedure](https://github.com/ChristopherScot/kaneo-dispatcher#recovering-an-uncertain-command).
See [CUTOVER.md](CUTOVER.md) for the deployment checks and rollback.

## Credentials

[Garage](../../garage/README.md) supplies separate keys for `claude-worker`
(read) and `claude-seed` (read-write). Vault stores them in
`kv/garage/s3-reference` and `kv/garage/s3-seed`. The ExternalSecrets
in `garage/secrets.yaml` project the keys. See [Garage permissions](../../garage/PERMISSIONS.md)
for provisioning and rotation. Never mount the seeder Secret in a worker.

## Seeding the bucket

The seed Job mirrors four reference directories from `home-claude-session-0`
with `--delete`. Verify this copy is authoritative before running it. A stale
home can overwrite newer references or delete files only present in Garage.
Save work and [stop interactive workspace 0](../INTERACTIVE.md#stop-or-recover)
first. Keep it stopped throughout seeding. Check for **all** pods referencing
the claim, including audit pods. ReadWriteOnce allows
concurrent mounts on the same node.

```bash
set -euo pipefail
kubectl -n claude-pods get pods -o json |
  jq -e 'all(.items[].spec.volumes[]?.persistentVolumeClaim.claimName;
    . != "home-claude-session-0")'
kubectl create -f claude-pods/worker/seed-reference-job.yaml
kubectl -n claude-pods wait --for=condition=complete job/seed-reference --timeout=40m
kubectl -n claude-pods logs job/seed-reference
```

Verify the upload and read it back using the read-only worker key. Let the
24-hour TTL remove the Job or remove the verified completed Job sooner
with `kubectl -n claude-pods delete job seed-reference --cascade=foreground`.
Wait for its pod to disappear before reopening workspace 0.

The init container requires all four directories, including the reviewer
definitions in `agents/`.

## Inspecting a command

```sh
kubectl -n claude-pods get jobs,pods -l app=kaneo-worker -o wide
kubectl -n claude-pods logs -f "job/$job" -c worker
```

[run-job.sh](run-job.sh) can render the equivalent Job offline. Use the
raw task ID and the command ID issued for that task.

```sh
claude-pods/worker/run-job.sh --render "$image" "$stage" "$task" "$repo" "$command"
```

Without `--render IMAGE` the helper reads the live digest and creates a Job.
It bypasses queue admission. Leave dispatch to the dispatcher during a
pause or recovery. Never start a second copy while a worker or its tools
may still be running.

## Logs

Alloy collects the reference fetch and worker stdout. [Loki](../../monitoring/loki.yaml)
retains these logs for 30 days. The worker writes one JSON line per event,
including reports, model and account selection, failures and checkpoint
SHAs. Treat tool output as private even with credential redaction.

Use `kaneo_backend` and `kaneo_stage` as stream labels and `kaneo_task`,
`kaneo_command` and `pod` as structured metadata. The worker's `host` field
also identifies the pod. In Grafana Explore, use these LogQL queries.

```logql
{namespace="claude-pods", kaneo_backend="job"} | kaneo_task="<raw task ID>"
{namespace="claude-pods", kaneo_backend="job"} | kaneo_command="<command ID>"
{namespace="claude-pods", container="fetch-reference"} | kaneo_command="<command ID>"
{namespace="claude-pods", kaneo_backend="job"} | kaneo_command="<command ID>" | json | level=~"WARN|ERROR"
```

## Verify a worker Job

From a clean checkout on a Linux/amd64 Docker host with kind, kubectl, jq and
yq, run `claude-pods/worker/verify-job.sh /tmp/worker-job-evidence.json`.
It builds the checkout, creates its own kind cluster and kubeconfig, and uses
the operator helper's `--render IMAGE STAGE TASK REPO COMMAND` mode.
The check inspects the admitted Pod, reproduces the old token-mount regression,
and probes the mounts from both containers with fixture secrets. It deletes
the cluster on exit. CI publishes the result as `worker-job-evidence`.
Dispatcher command execution and recovery are covered in VALIDATION.md.
