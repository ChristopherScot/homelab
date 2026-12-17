# Validating the Job backend against the session baseline

> Historical CLA-26 evidence. The session backend has been retired.
> Use [CUTOVER.md](CUTOVER.md) for the current checks and rollback.

The procedure for CLA-26 (card `bsd2vn218up497bmbwsurh8p`, a child of
the ephemeral-workers migration parent), and its results so far. The
question it answers: does a command issued to a `backend:job` card
behave like the same command on a session pod, through the whole
author/test/merge lifecycle and under the failures the session pods
already survive?

Sections 1 to 4 were run on 2026-12-08 from inside the cluster, by the
author command of that card (a session-pod worker, which can read the
cluster but cannot write to the board). Section 5 records the operator-run scratch cards and identifies the
scenarios that still need evidence. "Earlier runs" at the end holds the records from before
this document existed.

## Rules for the attended run

- The card's own stages stay on the session backend. Only designated
  disposable standalone tickets get the `backend:job` label, never a
  child of the migration parent, and production tickets stay on
  sessions throughout.
- Fault injection names its target. A Job is
  `kaneo-<stage>-<command id, lowercased>` and its pod
  `kaneo-<stage>-<command id, lowercased>-<random>`; address those, by
  name, from `kubectl get jobs -n claude-pods -l kaneo/task=<task>`.
  Never `kubectl delete jobs -l app=kaneo-worker` (it matches every
  live attempt on the Job backend), never a `claude-session-*` pod,
  never the dispatcher pod except in 5.11, 5.15 and 5.17, and those
  only when `kaneo-commands` shows no `phase: running` record other
  than the scenario's.
- Evidence goes on the card as a comment (command ID, attempt pod,
  checkpoint SHA, PR number) and into the results tables here: a
  re-run of sections 1 to 4 replaces their recorded results and moves
  the displaced ones to "Earlier runs"; a section 5 scenario replaces
  its `not run` with the date and the card. Loki keeps the lines for
  30 days (`retention_period` in monitoring/loki.yaml); the queries
  under "Logs" in README.md find them after the pod is gone.
- Disposable Jobs with an unissued command ID (section 3) are safe at
  any time: the dispatcher answers HTTP 409, writes no record and moves
  nothing. They are not a substitute for section 5.

## 1. Pre-flight: what is deployed

Run before the baseline, so that every later observation is pinned to
revisions. The `curl` rows run from any pod in the cluster.

| Check | Command | Result 2026-12-08 |
|---|---|---|
| Dispatcher revision | `kubectl logs -n claude-pods deploy/kaneo-dispatcher \| head -1` (`version`), GHCR tag of the deployed digest | `6f5dba19`, the merge of kaneo-dispatcher #32 (Job backend). Image `sha256:eb1c81d9…`, tagged `sha-6f5dba19…`, pod started 08:27:28Z, four minutes after the merge |
| Dispatcher Job RBAC | `kubectl get role kaneo-dispatcher -n claude-pods -o json` | `batch/jobs: create,get,delete`; `statefulsets: get` on `claude-session,claude-task`; `statefulsets/scale` on `claude-session` only |
| Task image | `kubectl get sts claude-task -n claude-pods -o jsonpath='{.spec.template.spec.containers[0].image}'`, GHCR tag | `sha256:103d9b39…`, tagged `sha-34bc779` (homelab main at PR 270's merge). Its `KANEO_WORKER_REF` is `8914c50` (streaming worker with `backend` and `host` fields) |
| Session image | same on `claude-session` | `sha256:9800431b…`, tagged `sha-7a04500`. `KANEO_WORKER_REF` `274dc3b`, two worker commits behind the task image: no `backend` field, no streaming lines (expected; the session image is not rolled by this work) |
| Worker vs dispatcher protocol | `gh api repos/ChristopherScot/kaneo-dispatcher/compare/<worker ref>...<dispatcher ref>` filtered to `internal/worker`, `internal/protocol`, `cmd/kaneo-worker` | Between `8914c50` and `6f5dba19` only `internal/protocol/protocol.go` changed, adding one optional payload field (`allowPrerequisiteProposal`). The older session worker accepted this dispatcher's payload for this card's command; the expectation, not yet shown, is that the newer task worker does too (5.1 shows it) |
| StatefulSet partition | `kubectl get sts claude-session claude-task -n claude-pods -o jsonpath='{.items[*].spec.updateStrategy}'` and `.status.currentRevision` vs `.status.updateRevision` | Both `RollingUpdate` with `partition: 3`. `claude-session`: 3/3 pods, current and update revision both `787cc696c5`, so no in-place roll is pending. `claude-task`: 0 replicas, revisions equal |
| Reference bucket gate | a one-off pod with `envFrom` the `garage-s3-reference` Secret, `runAsUser: 1000`, `HOME=/tmp`, running `aws s3 ls s3://claude-reference/` (the init container of any disposable Job in section 3 is the same check) | `agents/`, `books/`, `plugins/`, `skills/` present; 1818 objects, 71.8 MB. `agents/` was seeded 2026-12-08 03:04Z, so the four-directory gate in job.yaml passes (it would have failed every Job before that reseed) |
| Bucket keys | `kubectl exec -n garage garage-node-0 -- /garage bucket info claude-reference` | `claude-worker` R, `claude-seed` RW. job.yaml mounts only `garage-s3-reference` |
| Job secrets exist | `kubectl get secret -n claude-pods garage-s3-reference ghcr-pull claude-git-creds kaneo-api claude-oauth claude-git-identity kernel-api` | all present (`claude-oauth` carries both the work and the personal token for failover) |
| Worker PVCs | `kubectl get pvc -n claude-pods` | only `home-`/`workspace-` claims for `claude-session-{0,1,2}`, `desloppify-0`, `quality-0`, `quality-go-0`. job.yaml declares none |
| Idle workers | `kubectl get sts claude-task -n claude-pods; kubectl get jobs -n claude-pods -l app=kaneo-worker` | `claude-task` 0/0; no worker Jobs |
| Loki collection | `curl -G http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/label/kaneo_backend/values --data-urlencode since=336h` | `["job"]`; `kaneo_stage` `["author","test"]` from PR 270's disposable Jobs of 2026-12-06. `onlyGatherNewLogLines: false` in app-of-apps/apps/monitoring.yaml |
| Command store | `kubectl get cm kaneo-commands -n claude-pods -o json \| jq '.data \| keys'` | 9 task records, all `finished` except this card's, which is the first record written with a `backend` field (`session`). Older records have none and read as session |

## 2. Session baseline

The baseline is this card's own author command, issued by the new
dispatcher to the session backend. Any unlabelled card moved to To Do
re-runs it; the recorded one was picked up by the reconcile sweep, so
its first line is the sweep's rather than a webhook's. From
`kubectl logs -n claude-pods deploy/kaneo-dispatcher` (times UTC,
2026-12-08):

| Time | Event |
|---|---|
| 08:32 | `session-sleep` Job: `already asleep` (the set was at 0) |
| 08:35:18 | `reconcile: stuck card, re-dispatching` for this card in `to-do` |
| 08:36:53 | `start` with `pod: claude-session-0`, `script: stage-author`; `POST /worker-command` 200; `launched rc=0` |
| 08:37:02 | `POST /worker-events` 200: the start accepted; the card's webhook for `in-progress` answered `noop` |

95 seconds from re-dispatch to launch is the wake: scale to 3, attach
six Longhorn volumes, wait for every pod to be ready; the start report
came nine seconds after the launch. The command record reads
`backend: session`, `phase: running`, `stage: author`. Its test and
merge stages are this card's own PR lifecycle; record their command
IDs on the card as they happen. The same card without a `backend:`
label is therefore the proof that an unlabelled card still lands on a
session pod under the Job-capable dispatcher.

## 3. Job backend without a ticket

Two disposable Jobs on the current pins. The first:

    claude-pods/worker/run-job.sh author disposable-cla26-preflight ChristopherScot/homelab CLA26PREFLIGHTAAAAAAAAAAAA

scheduled where the scheduler chose (pop-os, which holds the image
through `claude-task-image-cache`). The second was the same template
rendered and pinned to another node:

    claude-pods/worker/run-job.sh --render "$IMAGE" author disposable-cla26-coldpull ChristopherScot/homelab CLA26COLDPULLAAAAAAAAAAAAA > coldpull.yaml
    yq -i '.spec.template.spec.nodeName = "node1"' coldpull.yaml
    kubectl create -f coldpull.yaml

with `IMAGE` the digest from the pre-flight. Neither ID was ever
issued.

| Step | pop-os | node1 |
|---|---|---|
| Job created | 08:43:40 | 08:46:26 |
| Pod scheduled | 08:43:40 (same second) | 08:46:27 |
| `fetch-reference` | 08:43:40 to 08:43:50, `pulled 75M in 10s` | 08:46:27 to 08:46:34, `pulled 75M in 7s` |
| Worker image | `already present on machine` | `Pulling` 08:46:34, `Successfully pulled … in 662ms (664ms including waiting). Image size: 575100833 bytes` |
| Worker started (PID 1) | 08:43:51 | 08:46:35 |
| Worker exit | 08:43:51, exit 1 | 08:46:35, exit 1 |
| Job condition | `Failed`, `BackoffLimitExceeded`, `failed: 1`, at 08:43:54 | same shape |

What the two runs showed:

- The pod image is the digest, not the tag, on both Job and pod, and
  the Job carries `kaneo/stage`, `kaneo/task`, `kaneo/command`,
  `kaneo/backend: job`, `app: kaneo-worker` and the `kaneo/repo`
  annotation. `kubectl get pods -l app=kaneo-worker` and
  `kubectl delete jobs -l app=kaneo-worker --dry-run=server` selected
  exactly the one worker Job and pod; the three `claude-session` pods
  carry `app=claude-session` and nothing else that selector matches.
- The published image's entrypoint took the four-argument shape and
  exec'd the worker as PID 1 within a second of the init container's
  exit. The worker's one JSON line names `backend: job` and `host` the
  pod name, then `dispatcher /worker-command refused: HTTP 409`.
- The dispatcher logged `POST /worker-command 409` once per Job, wrote
  no record (`kaneo-commands` has no key for either command) and moved
  nothing.
- Loki, queried from the cluster with the per-command query under
  "Logs" in README.md, returned the init container's line and the
  worker's two lines with `kaneo_stage`, `kaneo_task` and `pod`
  attached, while the pod still existed, and the same three lines,
  with `| json | backend="job"` parsing the worker's, 15 seconds after
  `kubectl delete job … --cascade=foreground` had removed Job and pod.
- Cleanup: both deletes returned within a second and
  `kubectl get jobs,pods -l app=kaneo-worker` was empty afterwards.
  Nothing else in the namespace changed.
- The node1 "pull" moved 575 MB in 0.66 s, which no network path here
  delivers: the layers were already on node1, most likely from an
  earlier pull of the same digest, and the kubelet reports a
  content-addressed check of present layers as a pull (the node's
  `status.images` list is capped and did not show it, which is why it
  looked cold). It says nothing about the Spegel peer path; see
  section 4.

Not shown by these runs, because an unissued command stops at the
first authenticated call: the clone, Claude, failover, the checkpoint,
reports. Those are section 5.

## 4. Startup timing and resource use

| | Session backend | Job backend |
|---|---|---|
| From dispatch to the worker's start report | 104 s: 95 s wake of three pods with six PVC attachments, the exec, then 9 s to `POST /worker-events` | 12.6 s on CLA-43, from dispatcher launch at 21:57:52.268Z to accepted worker start at 21:58:04.873Z |
| From Job creation to the worker as PID 1 | n/a | 11 s on a node with the image (0 s schedule, 10 s reference pull, 1 s to PID 1); 9 s on node1, where the layers were already present. Launched by run-job.sh, no dispatcher in the path |
| Image pull, worst seen | n/a (pods persist) | 34 minutes on 2026-11-28, with the session image pulling on the same node at the same time |
| Image pull on a node without the digest | n/a | not measured: both nodes tried on 2026-12-08 already held it. The measurement is the one ../task/README.md prescribes: the kubelet's pull duration on a node that has never held the digest, with a mirror hit in the Spegel log as the evidence of peer service |
| Reservation per worker | `cpu: 100m`, `memory: 512Mi`; limit `2Gi` (statefulset.yaml) | same (job.yaml copies it) |
| Measured while idle | `kubectl top`: 447Mi, 250Mi, 203Mi across the three pods, 3 to 6m CPU each | nothing exists between attempts |
| Durable storage | six PVCs (home 15Gi, workspace 10Gi per pod, as grown) | none; two emptyDirs with the same size limits, gone with the pod |
| Transcripts and build cache | kept on the home PVC (sizes under "Known gaps" in README.md) | cold every attempt |

The Job's startup cost is the reference pull plus whatever the image
pull is on that node. `claude-task-image-cache` keeps the digest
present on one node so that other nodes can fetch it from a peer; that
path has not been timed yet (the row above).

## 5. Scenarios that need the board

Each needs a disposable standalone card labelled `repo:<scratch repo>`
and `backend:job`, created in Backlog and moved to To Do by hand. One
card can carry a whole lifecycle and be re-labelled and re-queued for
5.16 and 5.15 afterwards; the destructive scenarios (5.6, 5.9, 5.12)
each want a fresh card so their aftermath does not colour the next
one; 5.17 wants its own card too, so that 5.1's record is a clean
lifecycle. The order matters where a row says so: 5.2 before 5.3, 5.1
before 5.13, 5.16 started before 5.15 is injected. Keep every command
ID, Job name, pod name, the pod's node (`kubectl get pod <pod>
-n claude-pods -o wide` while it runs; nothing records it afterwards)
and SHA on the card.

The Loki queries and the worker's message strings are under "Logs" in
README.md; the messages named below are the ones at `KANEO_WORKER_REF`
`8914c50`, the pin of the task image in section 1. Column names, the
timers, caps, holds and recovery are the dispatcher README's
(kaneo-dispatcher `README.md`: "What a delivery goes through",
"Execution backends", "Keeping a PR current with its base",
"Recovering an uncertain command").

One difference from the session pods to keep in mind while reading the
rows: the worker's command archive (`verdict.txt`, `merge-intent.json`,
`merge-completed.json`, the Claude attempt records) is an emptyDir on
a Job and goes with the pod. A completed pod can remain until its
24-hour TTL expires, but kubectl exec and kubectl cp require a running
container. To keep it, `kubectl cp` it out of the
running pod before the worker exits; afterwards the evidence is the
worker's report lines in Loki and GitHub.

| # | Scenario | Setup and action | Evidence to capture | Pass condition | Status |
|---|---|---|---|---|---|
| 5.1 | Happy path | Move the card to To Do. Let author, test and merge run. | Three command IDs, three Job names (`kaneo-author-*`, `kaneo-test-*`, `kaneo-merge-*`); for each, the dispatcher's `start` line and the worker's first `POST /worker-events` 200 with their timestamps (the Job column of section 4); the PR; the merge SHA; the worker's `reported` lines in Loki; `kubectl -n claude-pods get jobs -l app=kaneo-worker` while the merge Job runs | Card reaches Done; one PR, one merge; the author and test Jobs are still present, `Complete`, in the capture taken while the merge Job runs, left to their TTL rather than deleted by the dispatcher (kaneo-dispatcher `README.md`: "Worker Jobs"); their lines still in Loki | CLA-44 passed the automated lifecycle including post-merge CI and Done. CLA-43 separately exercised operator recovery and showed the author and test Jobs still present during merge. |
| 5.2 | Rework | Give the card an acceptance criterion the author will miss on purpose (a named file that must contain a given line). Let test fail it. | The test command's verdict, the rework note on the card, the second author command and Job, `kubectl -n claude-pods get jobs -l app=kaneo-worker` when the second author Job appears | The second author Job is created while the first, reported author Job is still present (it is left to its TTL, as in 5.1); the second attempt resumes the same branch | CLA-45 failed independent fixture CI, returned for rework, and passed on the same PR after a session author corrected it. The second author was a session worker in this combined rollback test, so the Job-presence clause is not yet shown on a Job second author. |
| 5.3 | Human-review routing | Repeat 5.2 until the dispatcher's rework cap holds the card, or push to the scratch repository's default branch one more time than its base-update cap allows during the attempt ("Keeping a PR current with its base") | Column `needs-human-review`, the dispatcher's reason on the card | No Job exists for a held card; moving it back issues a fresh command | Two seeded rework receipts selected a blocked command in each isolated Kubernetes run. Both real workers reported the limit and the fixture card moved to Needs Human Review. CLA-46 separately verified a fresh command on requeue. |
| 5.4 | Duplicate webhook | Move the card to To Do, then in Kaneo's webhook settings redeliver the same payload within seconds | Dispatcher log: one `start`, one command record, one Job; the second delivery finds the issued command and creates nothing | Exactly one Job and one record for the card | CLA-44: two identical signed deliveries accepted at 22:17:26. One issued command, neither delivery launched another Job. |
| 5.5 | Missed dispatch | Create the card directly in To Do, so no status-change webhook is sent | The reconcile sweep's `reconcile: stuck card, re-dispatching` line | The sweep issues the command without a webhook | Passed on CLA-46. Created directly in To Do at 22:48:36, discovered on the 22:50 scheduled sweep. |
| 5.6 | Unclaimed and stale attempts | Unclaimed: delete the Job by name (`--cascade=foreground`) before its worker reaches `POST /worker-events` (the reference pull is the window; the Job name is in the dispatcher's `start` line). Stale: not injected; a running Job is left alone whatever its age, and the stale timer only replaces a command whose Job is gone or terminal | The issued command's unclaimed timer expiring, the replacement command and Job | No replacement before the timer; the replacement Job is created only once the old one is absent | CLA-44 unclaimed retry passed. The old Job was gone at 22:17:31. The 22:20, 22:25 and 22:30 sweeps kept its reservation. The first eligible scheduled sweep launched one replacement at 22:35:07; it started at 22:35:19. Stale-running-job behavior covered by dispatcher tests. |
| 5.7 | Account and model failover | Watch a real attempt's Claude lines | `attempt`, `account`, `model` fields; the probe and fallback messages if quota is hit | Failover lines appear only on quota; the frozen prompt is retried on the next account, never rewritten. Cannot be forced without revoking a token; record what the probe reported | CLA-43 used its work account. Quota replay observed earlier on CNY-1 with a scoped quota injection; see [canary report](https://github.com/ChristopherScot/kaneo-dispatcher/pull/32#issuecomment-7504178165). |
| 5.8 | Claude failure, timeout, exhausted failover | Observe when they occur; the only safe injection is a card whose instructions make Claude exceed its budget | `Claude attempt failed`, `command failed`, the blocked report, `preserving author work`/`author work preserved` with `sha` | Unfinished source is a `stash:` commit on the task branch on GitHub; the card note names branch and SHA; nothing reports success | Both-account exhaustion and deadline expiry passed against a local Git remote at 8914c50. Neither fault was injected into a live Claude account. |
| 5.9 | Pod SIGTERM | During the author stage, `kubectl delete pod <exact worker pod> -n claude-pods` | The checkpoint lines and `sha`, the Job turning `Failed` while the pod is still `Terminating`, the blocked note, then after moving the card to To Do: the new command, the new Job created only after the old Job's pod has exited (the `Failed` Job itself is left to its TTL, as in 5.1), the new worker's checkout at that SHA | The fresh worker resumes from GitHub at the pushed SHA; no second pod exists while the first is terminating | Passed on CLA-46. The worker pushed untracked source as 08b2eb1. A fresh Job checked out that SHA and read the file. |
| 5.10 | Failed push | Not injected live (revoking the token or cutting egress would affect the session pods too). Held by the worker tests in kaneo-dispatcher (`internal/worker`): a failed push is reported as such and the local commit kept | - | - | Passed, including rejected push, at deployed worker revision 8914c50. |
| 5.11 | Lost report around merge | During the merge stage, with no other `phase: running` record in `kaneo-commands`, `kubectl delete pod` the dispatcher pod right after it logs the worker's merge-authorization report (`route: worker-events`, before the worker's completion report). `kubectl cp` the merge pod's command archive out while it still runs if you want the intent files | The worker's report lines in Loki, the record held for recovery, GitHub showing one merge, the archive copy if taken | Exactly one merge on GitHub; the record is recovered per "Recovering an uncertain command", never replayed. If the recovery steps there need the archive files, that is a gap in them for the Job backend: note it on the card | CLA-43: worker stopped after GitHub merge, before completion report. Operator recovered from matching records, CI and GitHub. In a separate Kubernetes fixture, deleting the dispatcher after authorization preserved the intent and prevented re-dispatch. |
| 5.12 | Immediate kill | `kubectl delete pod <exact worker pod> --grace-period=0 --force` during the author stage. The kubelet still sends SIGTERM and allows a short grace, so `preserving author work` may appear | The Job `Failed`, no `author work preserved` (no `sha`), the unclaimed or stale timer, the replacement | Nothing reports success; work since the last push is lost and the card note says so | Force-deleted the active CLA-47 author pod. It still received SIGTERM, pushed a checkpoint and reported blocked. The Job failed without a retry pod. Abrupt node loss was not simulated. |
| 5.13 | Logs through a collector restart | After 5.1's Jobs finish, `kubectl delete pod -n monitoring <the alloy-logs pod on the node that ran one>`; this interrupts every namespace's logs on that node for the restart. Count that command's lines with the per-command query before and after | The two counts | The count does not grow (no re-ingest) and the lines stay queryable | Isolated collector replacement replayed six lines from the scratch test pod. Loki returned six before and after. The shared collector stayed up. |
| 5.14 | New image publication under a running attempt | While a Job runs, `gh workflow run claude-task-image.yml` (publishes `:latest` from main) | The running pod's `.spec.containers[0].image` before and after; the `claude-task` StatefulSet pin after the updater runs; `claude-session` revisions | The running pod keeps its digest; the next attempt's Job uses the new pin; the session pods do not roll (partition 3) | Passed on CLA-43 and CLA-44. The running merge kept 103d9b39, the next author Job used 7b843b56, and session revisions stayed equal. |
| 5.15 | Dispatcher rollout under an active session worker | Start 5.16 (the disposable card, label removed, on a session pod). With that attempt running and no other `phase: running` record in `kaneo-commands`, `kubectl rollout restart deploy/kaneo-dispatcher -n claude-pods` | The worker's later `POST /worker-events` 200 in the new pod's log; the card moving | Reports after the rollout are accepted and the command finishes normally | Passed with the deployed images in an isolated namespace. After the rollout and sweep, the original session worker reported and the fixture card reached Needs Human Review as expected. |
| 5.16 | Rollback selection | After 5.1 has reached Done (or any attempt has finished: its record `finished`, its Job `Complete` or `Failed`), remove `backend:job` (or set `backend:session`) and move the card to To Do | `start` with `pod: claude-session-N`; the record's `backend: session` | The next attempt lands in a session pod. Then the reverse: add the label back, move to To Do, and the next attempt is a Job. The first attempt (section 2) already shows an unlabelled card on a session pod | Passed on CLA-45. Removing the label selected a session author. Restoring it selected a Job tester and Job merger on the same PR. |
| 5.17 | Dispatcher rollout under a running Job | On its own card, during the author stage, with no other `phase: running` record in `kaneo-commands`, `kubectl rollout restart deploy/kaneo-dispatcher -n claude-pods` | The Job unchanged across the restart; the next sweep's lines for the card; the worker's later `POST /worker-events` 200 | The sweep does not re-dispatch the card (the Job's existence is the lock); the attempt's reports are accepted and it finishes normally | Passed with the deployed images in an isolated namespace. One worker pod and one Job persisted through rollout and reconciliation. The replacement dispatcher accepted the original command’s terminal report. |

### Attended run, 2026-12-08 (UTC)

The production dispatcher issued these commands for standalone CLA-43
against `ChristopherScot/scratch-pr61-revert-test`. The session set
was at zero. All three Job pods ran on pop-os with image digest
`103d9b39…`. The Job name is the pod name without the final suffix.

| Stage | Command | Pod | Accepted start |
|---|---|---|---|
| Author | HM6FVBVEOUGFWQ2M5APQCJN7U7 | kaneo-author-hm6fvbveougfwq2m5apqcjn7u7-gb8kg | 21:58:04.873 |
| Test | ZXURV2BBRSLBGE4LVWHHK46ADK | kaneo-test-zxurv2bbrslbge4lvwhhk46adk-5wnbz | 22:01:59.857 |
| Merge | 33I2MKNYN4PXA7JB75M7H3HRIT | kaneo-merge-33i2mknyn4pxa7jb75m7h3hrit-g8fdh | 22:04:12.067 |

- The author started 12.6 seconds after the dispatcher's 21:57:52.268
  launch. Its work account probe succeeded on claude-fable-5-1. The
  tester passed head `0a2f57f`. [Scratch PR #7](https://github.com/ChristopherScot/scratch-pr61-revert-test/pull/7)
  merged once at `123d8a3`. The scratch CI initially had only a
  pull-request trigger, so the merge worker correctly continued waiting
  for a run on main. Push CI is now installed on the scratch default branch.
- The operator verified the intent and completion receipts from the
  merge pod, [fixture CI on the merge SHA](https://github.com/ChristopherScot/scratch-pr61-revert-test/actions/runs/48173407029),
  and the absence of a revert. Then the operator stopped the exact
  merge pod before its final report. The Job failed, the record retained
  its merge authorization, and the card stayed Mergeable. After confirming
  the worker had exited, the operator backed up the command store,
  conditionally updated only its matching record to finished/merge-succeeded,
  and moved the card to Done. No second merge was attempted.
- The author and test pods had exited but their Job objects were still
  present during merge. Normal reported stages use Kubernetes' 24-hour
  TTL. The 5.1 pass condition originally required the dispatcher to
  delete each finished Job before the next stage's Job appeared; that
  did not occur. Unreported attempts have a separate foreground-deletion
  gate before retry. Loki returned 222 author lines
  and 96 tester lines after both had exited. On the completed scratch
  author Job alone, the operator shortened the 86,400-second TTL to one
  second. Kubernetes removed the Job and its pod, and the same query
  still returned all 222 author lines.
- The [new task image publication](https://github.com/ChristopherScot/homelab/actions/runs/48173201717)
  advanced the task StatefulSet to digest `7b843b56…`. The running
  merge pod stayed on `103d9b39…`, and the session StatefulSet stayed
  at revision `claude-session-787cc696c5`.
- At worker revision `8914c50`, the race-enabled worker tests passed
  for rejected checkpoint pushes, cancellation, quota retry and model
  fallback, merge receipts and revert authorization. At dispatcher
  revision `6f5dba19`, the command reservation, duplicate delivery,
  stale Job, lost create response, lost revert outcome and backend
  switching tests passed. These are local fault-injection results.
- An additional local run used the deployed worker's author and checkpoint
  code with a bare Git remote and the existing fake dispatcher. Two injected
  account-quota responses exhausted both accounts. A separate run let the
  caller's deadline expire during Claude execution. Both returned errors,
  pushed their uncommitted fixtures in a `stash:` commit, and reported the
  branch and SHA with `author-blocked`. No live account quota was consumed
  for these two faults.

To test log replay without interrupting other workloads, the operator ran
the deployed Alloy v1.15.0 and Loki 3.2.1 on an isolated Docker network.
The source file contained six original timestamps and event names from the
CLA-43 tester. Alloy used the production CRI parser, file source,
`tail_from_end=false` and an ephemeral positions directory. Replacing
the collector caused it to send all six entries again. Loki returned six
both times. The observable query count stayed stable despite retransmission.

CLA-44 ran the unclaimed retry with command
`TKOWN3BG3ZY52D5GML23S6ULZO` (pod
`kaneo-author-tkown3bg3zy52d5gml23s6ulzo-6rss2`, pop-os).
It was issued at 22:17:16 UTC. Both duplicate webhook deliveries
returned 202 after its Job was removed, and neither started another
attempt. The replacement `YZI4JI34WYLG3JIC3KEUSEJOK4` ran in
`kaneo-author-yzi4ji34wylg3jic3keusejok4-mjrzz` on pop-os using
the new image digest. The 17m51s delay includes the five-minute
scheduler cadence.

The CLA-44 replacement completed all three stages without operator
intervention. The test command was `XZBPDLHR5PAPNHM6EACK5AX2RI` and
the merge command was `IEZ44E6AA7SDSQILXPFWEGVUDQ`.
[Scratch PR #9](https://github.com/ChristopherScot/scratch-pr61-revert-test/pull/9)
merged once at `2deace0`. The worker confirmed
[main-branch CI on the merge SHA](https://github.com/ChristopherScot/scratch-pr61-revert-test/actions/runs/48180191019)
and reported merge-succeeded. Kaneo moved the card to Done.

CLA-46 was created directly in To Do at 22:48:36. The 22:50 sweep
issued `CJ6UC2UCACBTSNHKJB3RYO4AL5` without a status-change webhook.
At 22:50:42 the operator confirmed that `fixtures/cla26/checkpoint.txt`
was still untracked and sent SIGTERM to the exact author pod
`kaneo-author-cj6uc2ucacbtsnhkjb3ryo4al5-pztgr`. The worker pushed
[stash commit 08b2eb1](https://github.com/ChristopherScot/scratch-pr61-revert-test/commit/08b2eb156ac0675ced68bef024603352c260c211)
and reported author-blocked with the branch and SHA. On requeue, the
dispatcher issued `A5YYYQ5QP6W7LHGI7IUZE5SSZW` in resume mode. The
old pod had exited. In `kaneo-author-a5yyyq5qp6w7lhgi7iuze5sszw-rqj8b`
the operator read the marker and verified that Git HEAD was exactly
the checkpoint SHA. Both pods ran on pop-os.

The scoped dispatcher restart fixture used two independent dispatcher
instances at 6f5dba19 with the same external command store, Job client,
board and GitHub test doubles. For both a started session command and a
started Job command, the new instance retained the original reservation
through a reconcile and accepted the original worker's success report.
Kubernetes control-plane availability during rollout is outside that fixture.

CLA-45 began with a deliberately incorrect fixture on
[scratch PR #11](https://github.com/ChristopherScot/scratch-pr61-revert-test/pull/11).
The Job tester reported failure at 23:09:40Z. After removing the Job
label, the dispatcher started a session author on `claude-session-0` at
23:11:02Z. It corrected the existing PR at `0ca1536`. Restoring the label
selected a Job tester at 23:20:07Z, followed by a Job merger at 23:22:26Z.
Kaneo moved the card to Done after the merge at `1dfaeb2`.

CLA-46 also finished automatically after its checkpoint recovery. The
replacement worker's changes merged on
[scratch PR #10](https://github.com/ChristopherScot/scratch-pr61-revert-test/pull/10)
at `56f30e1`.

CLA-47 tested immediate pod deletion with untracked work. Kubernetes
delivered SIGTERM during forced deletion. The author pushed
[checkpoint a93766c](https://github.com/ChristopherScot/scratch-pr61-revert-test/commit/a93766ce4b8745c816447cdbdbffba4d97a45641)
and reported blocked. The Job failed without starting another pod.
After requeue, [scratch PR #13](https://github.com/ChristopherScot/scratch-pr61-revert-test/pull/13)
merged once at `8a86d10`. Its final acknowledgment failed as described below.

### Isolated Kubernetes rollouts, 2026-12-09 (UTC)

Each run used the deployed dispatcher and worker images in a dedicated
namespace with fixture Kaneo and GitHub APIs, synthetic credentials and
a real Kubernetes ConfigMap command store. Two seeded rework receipts
produced a real dispatcher-issued blocked author command. The worker
started and reported the limit on the card. The fixture held delivery of
its terminal report while Kubernetes replaced the dispatcher Deployment.
A signed reconcile against the replacement kept the original reservation.
After the terminal report was released, the replacement accepted it,
marked the command finished and moved the fixture card to Needs Human
Review. Each worker retained its original pod UID.

| Worker | Command | Worker pod UID |
|---|---|---|
| Session StatefulSet | `GACWBHYJXBWYNXTH5PW3LMYJRJ` | `55c664af-0029-4c6e-a1ff-f2770c3b205a` |
| Job | `YUBTZXGNWUXKCBSH7T4WJ6WDAL` | `ebad15bb-b7fb-4962-af8f-367a568cd0ea` |

These runs used an HTTP gate to deliver the report after the replacement
Service was reachable. They establish that the reservation and worker
survive. They do not exercise a single POST arriving during the endpoint
switch. During fixture setup one such connection timed out before it
reached the dispatcher.

For the lost-merge-report scenario, a protocol client obtained merge
authorization for fixture command `HEALYTLBSFGAZB5PCWCXKCCHOL`. The
operator deleted that namespace’s dispatcher pod and set the fixture PR
to merged. No completion report was sent. The replacement dispatcher’s
sweep checked one card, skipped it, reported zero errors and neither
completed nor re-dispatched it. The command retained the authorized PR
and head, and the fixture card stayed Mergeable. This covers dispatcher
loss at authorization alongside CLA-43’s real merge and recovery.

## 6. Found on 2026-12-08

Resolved:

- **Bucket not reseeded** with `agents/`. Every Job would have failed at
  the init gate until the seed Job ran. It ran on 2026-12-08 03:04Z;
  section 3 is the proof. README.md "Seeding the bucket" has the
  standing rule.

Open:

- **A completed merge can reserve the merge stage indefinitely.**
  On CLA-47 the worker observed [passing CI on the exact merge](https://github.com/ChristopherScot/scratch-pr61-revert-test/actions/runs/48190612570)
  at 23:51:42.800Z. Kaneo recorded Done at 23:51:43.839Z. At
  23:51:43.975Z the worker received HTTP 409 on its completion report.
  The Job failed, leaving command `C7XJMVAESS44HLHWCQOP7TJXAG` in
  `reporting`. Scheduled reconciliation skipped the Done card and the
  command continued to hold the merge stage. The reason for the 409
  was absent from the logs. After verifying the intended merge, main CI,
  absence of a revert and exited worker, the operator backed up the command
  store and conditionally finalized that one record. All five scratch
  cards were Done, with no active reservations. [CLA-48](https://kaneo.home.chrisscotmartin.com/dashboard/workspace/T35NW0wCz2RoFE7UvKLqqMAdNyjRtjRY/project/pwz0urubiajnchag39tcbjkl/task/hqsgzae4wncklerwf69f7mg7)
  tracks safe automatic recovery and diagnostics before cutover.

- **job.yaml's comments predate the dispatcher.** The header says
  `run-job.sh` fills the template and that a finished Job keeps its
  pod for a day; the step-3 comment states the unclaimed and stale
  timers as "15 minutes" and "4 hours", figures the dispatcher owns
  (replace with "the dispatcher's unclaimed and stale timers", as
  README.md now says); the label comment offers
  `kubectl delete jobs -l app=kaneo-worker` as cleanup without saying
  that it now matches live attempts; and nothing in the file says that
  editing it is two back-to-back merges. README.md ("Running one
  command as a Job") says why; these four comments, plus a header line
  pointing there, are the pending edit.

## Earlier runs

One run on 2026-11-28, with two deliberate differences from `job.yaml`
as it now stands: the container's command was set to `kaneo-worker`
directly, because the published task image predated the entrypoint's
one-command shape, and the init container's gate was the three
directories of that moment (`agents` joined afterwards; the bucket was
reseeded on 2026-12-08). The command ID was one the dispatcher had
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
  same file (README.md, "Logs").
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

Logs again, on 2026-12-06 after the collector change landed (PR 270's
own test, disposable Jobs with unissued commands, tasks
`disposable-pr270-test` and `disposable-pr270c`): the `kaneo_*` labels
arrived end to end on both containers' lines, and the worker's JSON
`command failed` line carried `backend: job`. Still in Loki on
2026-12-08 under `kaneo_backend="job"`.
