# Ephemeral workers: state of play

Groundwork for replacing the three role-pinned `claude-session` pods
with disposable workers. Garage is deployed and running, its
credentials are in Vault, and the worker Job is written and has been
run against the live cluster. **Nothing here is launched by the
dispatcher yet**: production dispatch still execs into the session
pods, and teaching the dispatcher to create these Jobs is CLA-25.

## Why this shape

Four constraints drove it:

1. **Roles must scale independently.** Today `claude-session-0/1/2` are
   pinned to author/merge/test by StatefulSet ordinal, and ordinals are
   dense — waking the tester wakes all three, because ordinal 2 cannot
   exist without 0 and 1.
2. **Books must never reach git.** They live only on a home PVC today:
   not in git, not in the image, not in a secret.
3. **No shared writable storage.** A worker must not be able to see or
   edit another's files.
4. **Everything scales to zero when not working.**

(2) rules out ephemeral homes unless the books come from somewhere, and
(3) rules out a shared read-write volume. Object storage satisfies
both: workers pull their own copy over HTTP, so there is no filesystem
to share, and a read-only key makes write isolation structural rather
than behavioural.

## What is running

- **Garage** (`garage` namespace), three nodes, `replication_factor 3`,
  bucket `claude-reference`. One node per k8s node; see garage/README.md
  for what happens when one goes away, and garage/PERMISSIONS.md for how
  a new consumer gets a key.
- **Two keys**: `claude-worker` (read, for pods) and `claude-seed`
  (read-write, for seeding). Verified distinct in `garage bucket info`.

## Credentials

Vault holds both S3 keys (`kv/garage/s3-reference`, `kv/garage/s3-seed`)
and the RPC secret (`kv/garage/rpc`); `bootstrap/vault-policies.sh
--garage-only` declares who may read them, and the ExternalSecrets in
garage/secrets.yaml project them. `bootstrap/garage-init.sh` imports the
two keys from those projected Secrets into any rebuilt cluster, so a
rebuild never changes what the pods hold. Adding a consumer, sharing a
bucket, or rotating a key is walked through in garage/PERMISSIONS.md.
Workers must never mount the seeder Secret.

## Seeding the bucket

```sh
kubectl scale statefulset claude-session -n claude-pods --replicas=0
kubectl apply -f claude-pods/worker/seed-reference-job.yaml
kubectl logs -n claude-pods job/seed-reference -f
```

Run once, and again whenever a book, skill, plugin or agent is added on
the session pod's home. The Job needs the session pods asleep because it
reads their ReadWriteOnce volume. `agents/` joined the list with the
worker Job: the author and merge prompts name the reviewer subagents by
file, and a worker that boots from the bucket has no other copy of them.
The worker Job's init container requires all four directories, so a
bucket seeded before `agents/` was added fails every Job until this is
run again - deliberately: a stage without its reviewers must not look
like one that ran.

## Running one command as a Job

`job.yaml` is the worker Job and `run-job.sh` fills in the one attempt:

```sh
claude-pods/worker/run-job.sh <author|test|merge> <task> <owner/repo> <command>
kubectl logs -n claude-pods job/kaneo-<stage>-<command, lowercased> -f
```

The four arguments are exactly the Go worker's argv. The command ID has
to be one the dispatcher issued for that task - the worker fetches its
frozen prompt by it, and the dispatcher refuses an ID it does not know -
so the launcher cannot start work the board did not ask for, and a
made-up ID is a failed Job, not a stage.

What one attempt looks like:

- **Identity is passed, never derived.** The pod's hostname under a Job
  is `kaneo-author-<cmd>-<random>`; nothing reads it. The Job sets only
  `args`, which the task image's ENTRYPOINT (task/Dockerfile says why
  it owns the entry) hands to its entrypoint script. Given the worker's
  argv, the script trusts the one repository the worker will clone and
  then `exec`s `kaneo-worker`, so the container's PID 1 is the worker and
  SIGTERM lands on its checkpoint path with no preStop hook in between.
  A boot step that fails before that (the skills copy, the trust file)
  ends the attempt with an error, where the pool shape only warns:
  nobody is attached to a Job to answer a trust prompt or notice a
  stage running without its skills. Applied unfilled, the template
  fails on usage in seconds rather than idling as a pool pod.
- **The home is pulled, not mounted.** An init container syncs the
  bucket into an emptyDir with the read-only key, as uid 1000, and fails
  the pod if `books`, `skills`, `plugins` or `agents` did not arrive.
  Measured on the live cluster: 74 MB in 11 seconds. The image's own
  skills are copied over the top on boot, as on the pool pods.
- **The repository is cloned, not carried.** The worker clones the
  commanded repository into a second emptyDir after the dispatcher
  authorizes the start. Its command archive under `/workspace/.nightly`
  is a record of this attempt and dies with the pod; recovery is the
  `stash:` checkpoint the worker pushes, same as on the session pods.
- **The image is the digest the claude-task Application pins.** The
  launcher reads it from the `claude-task` StatefulSet, where
  argocd-image-updater writes it, and refuses to launch on a bare tag.
  A build landing on `:latest` therefore changes only future attempts;
  a running one keeps the image it started on.
- **One attempt per Job.** `backoffLimit: 0` and `restartPolicy: Never`:
  a failed attempt stays failed and visible, and the dispatcher's own
  retry timers (15 minutes unclaimed, 4 hours stale) decide what happens
  next. A second pod on the same branch would overlap the first, so no
  Kubernetes retry may create one. When replacing an old command, the dispatcher
  checks its named Job and waits for a terminal condition. A running Job continues until completion
  or explicit cancellation. Pod termination gives the worker time to checkpoint.
  Finished Jobs keep their log for a day. Inspect and delete a Job that cannot
  start (for example, a permanent image pull failure) before retrying. To cancel
  a single Job, run `kubectl delete job <name> -n claude-pods --cascade=foreground`.
  This keeps the Job visible to reconciliation until its pod finishes checkpointing.
- **Distinct labels, narrow cleanup.** `app=kaneo-worker` plus
  `kaneo/stage`, `kaneo/task` and `kaneo/command`. session-sleep selects
  `app=claude-session` and the pool StatefulSet `app=claude-task`, so
  nothing counts, sleeps or adopts a worker Job. Cleanup is
  `kubectl delete jobs --cascade=foreground -n claude-pods -l app=kaneo-worker`, which
  matches nothing else in the namespace.

The ServiceAccount is the session pods' `claude-session`
(cluster-admin, ../rbac.yaml), for the same reason task/statefulset.yaml
binds to it: the cards include cluster work, and narrowing it is its own
decision. Only the worker mounts the projected API token, cluster CA and
namespace. The reference init container uses its read-only Garage key.

tests/worker-job.sh drives the launcher against a fake kubectl and holds
the invariants above; tests/task-entrypoint.sh covers the entrypoint's
one-command shape; task/image-smoke.sh checks it inside the built image.

## Logs

A worker pod is gone a day after it finishes (`ttlSecondsAfterFinished`),
or at once when its Job is deleted, and `kubectl logs` with it. Its log
outlives it in Loki. The monitoring stack's Alloy collectors
(app-of-apps/apps/monitoring.yaml, `podLogsViaLoki`) tail every
container in `claude-pods`, the `fetch-reference` init container
included, and Loki (monitoring/loki.yaml, `retention_period`) keeps what
they send for 30 days whether the pod still exists or not. The log is
diagnostic history only: the dispatcher never reads it, recovery is the
`stash:` checkpoint and the dispatcher's own records, and nothing
reconstructs a worker's files from it.

What a line is found by:

| Where | Name | Values | Comes from |
|---|---|---|---|
| stream label | `kaneo_stage` | `author`, `test`, `merge` | pod label, run-job.sh |
| stream label | `kaneo_backend` | `job` | pod label, job.yaml |
| structured metadata | `kaneo_task`, `kaneo_command` | one per card, one per attempt | pod labels, run-job.sh |
| structured metadata | `pod` | one per pod | the collector |
| JSON fields, every worker line | `task`, `stage`, `command`, `backend`, `host` | `backend` is `job` here and `session` on a session pod, which carries no label for it; `host` is the pod name | the worker |
| JSON fields, Claude lines | `attempt`, `account`, `model` | `probe`, `work`, `personal`, `login` | the worker |

Why task and command are metadata rather than stream labels is at the
mapping in app-of-apps/apps/monitoring.yaml. The worker itself logs one
`log/slog` JSON line per event: Claude's
session, text, tool calls and clipped tool results as they happen, and
its own progress (checkout ready, each dispatcher report, the author
checkpoint push, verdicts, account and model fallback, every failed
attempt). A Job worker's lines appear once: the worker forwards to the
container's stdout only when that is a different file from its own.

Follow a run while it executes (or `kubectl logs -f job/<name>`):

    {namespace="claude-pods", kaneo_backend="job"} | kaneo_command="<COMMAND>"

Everything about one card, every stage and attempt, in order:

    {namespace="claude-pods", kaneo_backend="job"} | kaneo_task="<task>"

The same card on the session pods, once they run a worker that logs
JSON (the session image is behind the task image on that; see
../task/README.md):

    {namespace="claude-pods", container="claude"} |= "<task>" | json | task="<task>"

Why an attempt failed:

    {namespace="claude-pods", kaneo_backend="job"} | kaneo_command="<COMMAND>" | json | level=~"WARN|ERROR"

The messages to look for, as the worker at the task image's
`KANEO_WORKER_REF` writes them (the dispatcher repository's
`internal/worker` owns these; check there if one stops matching):
`Claude attempt failed` (with `attempt`, `account`, `api_error`),
`Claude probe confirmed work account quota; using personal account` and
`Claude account quota exhausted; retrying frozen prompt on next account`
(failover), `preserving author work` and `author work preserved` (the
checkpoint push, with `sha`), `reported` (each report to the dispatcher,
with its `event`), `command failed`.

The reference pull, before the worker starts:

    {namespace="claude-pods", container="fetch-reference"} | kaneo_command="<COMMAND>"

Two attempts of one command are two pods with the same labels. The `pod`
metadata, and the worker's `host` field, tell them apart:

    {namespace="claude-pods", kaneo_backend="job"} | kaneo_command="<COMMAND>" | pod="<pod name>"

Credentials: the worker replaces its GitHub token, Kaneo key and any
`sk-ant-` token before a line leaves it, and the collector redacts
GitHub and Anthropic token shapes again for the lines the worker did
not write. Tool previews are clipped. Reference contents never reach
the log: the init container prints the size and duration of the pull,
not the files.

What has been verified of this, and what has not, is under "Verified on
the live cluster" below.

## Verified on the live cluster

One run on 2026-11-28, with two deliberate differences from `job.yaml`
as it now stands: the container's command was set to `kaneo-worker`
directly, because the published task image predated the entrypoint's
one-command shape, and the init container's gate was the three
directories of that moment (`agents` joined afterwards and the bucket
has not been reseeded since). The command ID was one the dispatcher had
never issued, so the worker had to stop at its first authenticated call.

- The Job scheduled with only emptyDir and secret volumes and ran the
  digest the claude-task Application pins.
- The init container pulled the bucket with the read-only key as uid
  1000: 74 MB in 11 seconds, books, skills and plugins present.
- The worker started as PID 1, read its mounted credentials, took its
  lock and asked the dispatcher for the command; the dispatcher refused
  the unknown ID with HTTP 409 and the worker exited 1. The Job reached
  Failed (BackoffLimitExceeded, one attempt) with the reason in its
  log, and nothing on the board moved. The log showed the line twice:
  the worker at that pin forwarded to `/proc/1/fd/1` as well as its own
  stdout, which the streaming worker no longer does when they are the
  same file ("Logs").
- The task image's pull took 34 minutes on that node, which was pulling
  the session image at the same time.

Logs, on 2026-12-04, with disposable Jobs (`run-job.sh --render`, task
`disposable-loki-verify`, commands the dispatcher never issued):

- The init container's line reached Loki 11 s after the Job was created,
  while the pod was still running, and the `pod` metadata query still
  returned it 16 s after `kubectl delete job --cascade=foreground` had
  removed Job and pod.
- A second Job, its init gate relaxed to the three directories the
  bucket held that day, ran the worker to its expected HTTP 409 refusal,
  and none of the worker's lines reached Loki: the collector was tailing
  new files from their end. The `onlyGatherNewLogLines` comment in
  app-of-apps/apps/monitoring.yaml has the measurement and the fix.

On 2026-12-06 a disposable Alloy DaemonSet ran the PR's rendered pipeline
on the live cluster. It selected worker pods and sent their logs to live Loki
under a separate stream label. The tester ran the streaming worker binary
from the proposed pin and a fast-exit Job that printed synthetic credentials.
[Integration test and Loki query results](https://github.com/ChristopherScot/homelab/pull/270#issuecomment-7466451760)

- Loki returned all five worker-pod lines and all eight fast-exit lines
  15 seconds after both Jobs and pods were deleted. The startup JSON and
  the documented queries worked. Of the Kaneo fields, only stage and
  backend appeared as stream labels. Task, command and pod were queryable
  as structured metadata.
- All five synthetic credential shapes were redacted. The short lookalikes
  used as controls stayed readable.
- Restarting the disposable collector on the fast-exit Job's node caused
  it to read the finished pod's file again. The query still returned eight
  lines. That count measures query results for one file. It does not measure
  cluster-wide ingest traffic or disk usage.

Argo CD updated the production collector ConfigMap at 23:03 UTC on
2026-12-06. The three collector pods stayed up. Across the hours immediately
before and after that update, the median five-minute log volume returned by
Loki for streams with a namespace label was about 0.79 MB in both windows.
The median number of streams returning lines per five minutes was 136 before
and 132 after. Loki's volume used about 9.4% of its capacity before the
update and again the following day. These queries count stored log data.
Re-sending entries that Loki deduplicates can still consume ingest capacity.

The remaining production checks are the first worker Job's startup JSON
through the deployed collector and ingest traffic during a collector
restart under normal cluster load. The command and pod queries under
"Logs" identify the Job.

Not verified, and why:

- **The entrypoint's one-command shape inside the image and the
  four-directory gate against the live bucket.** Both follow this
  branch: the image CI runs the Job shape with args alone on the next
  build, and the gate needs the seed Job run once more.
- **A real dispatcher-issued command, account failover, and a
  checkpoint resumed from a second pod.** Every command the dispatcher
  issues today is launched into a session pod in the same breath, and a
  rejected launch finishes the command rather than leaving it for
  another backend. There is no authorized way to assign one to a Job
  until CLA-25 teaches the dispatcher to create Jobs, and a hand-made
  command would be exactly the bypass this design refuses. Both are the
  first things CLA-25 should run: a disposable card on a scratch
  repository, moved to To Do with the Job backend selected, then
  `kubectl delete pod` on the running worker to watch the `stash:`
  checkpoint land and the resumed attempt pick it up.
- **SIGTERM against a live Claude run** follows from the above; the
  signal path itself (PID 1 is the worker, 180 s grace, no preStop) is
  held by the tests.

## Known gaps for CLA-25

- **No shared lock between Jobs.** On a session pod the flock keeps two
  stages from overlapping; each Job holds its own `/tmp`, so the only
  guard against two attempts on one branch is the dispatcher's stale
  timeout. The Job backend must delete the previous Job with foreground
  propagation (`propagationPolicy: Foreground`; an API delete of a
  batch/v1 Job without one orphans its pod) and wait for its pod to be
  gone before issuing a replacement. The Job's status is not
  enough: it turns Failed the moment its pod starts terminating, while
  the worker may still have up to 180 s of grace to push its `stash:`
  checkpoint (seen live: Failed at once, with the pod still terminating
  and no retry pod).
- **The worker is PID 1.** Nothing reaps orphans it did not spawn. Its
  tools run in their own process groups and are killed as groups, so
  stragglers are bounded by the pod's life, but a long test run that
  leaks grandchildren leaves zombies until the Job ends.
- **Zero warm cache.** 1.4 GB of go-build cache per session pod, and a
  real cost: the stage scripts do not invoke `go` themselves, but the
  prompts they render do (`author.md` and `review.md` say
  `go test ./...`, `test.md` says build and run it, and
  `prompts/nightly-settings.json` allow-lists `Bash(go:*)` so those calls
  do not stop for an approval nobody is there to give). A Job on a Go
  repo starts cold, every time.
- **Remote Control sessions.** Workers are anonymous, so the
  `pod0-author` naming that tells you which agent is doing what is
  lost. Either name the session after the card, or keep one long-lived
  pod for attaching that never does stage work.
- **Transcripts.** `.claude/projects` is ~79MB of session history on a
  pool pod. A resumed card currently has it; a Job does not.

## What checks out

Verified against the live cluster and the scripts, so the design does
not rest on assumption:

- **The stage scripts do not touch $HOME.** No reference to `$HOME`,
  `~/` or `.claude/` in claude-pods/stage-author.sh,
  stage-merge.sh or stage-test.sh. They need their lib (in the image) and
  `/workspace/<repo>` (which a worker clones). So an ephemeral worker
  with no persistent home can run them unchanged - this was the last
  structural unknown.
- **Workers are interchangeable.** The dispatcher scopes work to the
  configured GitHub owner and the worker clones whatever repository it is
  commanded; the per-ordinal repo lists only prewarm pool pods.
- **Cloning on demand beats carrying clones.** 1s and 3.2MB shallow,
  against 153MB of warm clones per pod.
- **Garage adoption works.** Argo adopted the hand-applied StatefulSet
  rather than fighting it; the pod rolled once on a spec change and the
  layout, bucket and keys survived on their PVCs.
- **The S3 data path works end to end.** Not inferred from "garage is
  running" - a pod in the cluster uploaded an object, listed it,
  downloaded it and diffed it byte-for-byte: upload 632ms, download
  578ms, round trip OK. The worker Job's init container is the same path
  in production shape: 74 MB in 11 s with the read-only key.

Author cleanup commits remaining tracked and untracked, non-ignored changes as
`stash: unfinished work for <task> (<command>)` and pushes the task branch, even
when execution fails or is cancelled. It refuses a changed checkout branch and
never force-pushes. Checkpointed work reports blocked, not successful; failed
pushes retain the local commit for recovery. Test scratch work and review
verdicts are not author checkpoints.

The session pod's preStop hook prevents new worker commands, signals the Go
worker, and waits for its lock. The 180-second termination grace covers the
worker's bounded checkpoint and report cleanup. A worker Job has no hook to
need: its PID 1 is the worker, and the same grace is reserved. Either way
SIGKILL, node loss, or an unavailable remote can still prevent a final push.

### Verify a worker Job

From a clean checkout on a Linux/amd64 Docker host with kind, kubectl, jq and
yq, run `claude-pods/worker/verify-job.sh /tmp/worker-job-evidence.json`.
It builds the checkout, creates its own kind cluster and kubeconfig, and uses
the production launcher's `--render IMAGE STAGE TASK REPO COMMAND` mode.
The check inspects the admitted Pod, reproduces the old token-mount regression,
and probes the mounts from both containers with fixture secrets. It deletes
the cluster on exit. CI publishes the result as `worker-job-evidence`.
Dispatcher command execution and recovery are covered separately by CLA-25/26.
