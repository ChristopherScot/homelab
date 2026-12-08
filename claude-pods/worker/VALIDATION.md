# Validating the Job backend against the session baseline

The procedure for CLA-26, and its results so far. The question it
answers: does a command issued to a `backend:job` card behave like the
same command on a session pod, through the whole author/test/merge
lifecycle and under the failures the session pods already survive?
Sections 1 to 4 were run on 2026-12-08 by the card's own session-backend
author command (the "coordinator"), which can read the cluster but
cannot write to the board. Section 5 needs a hand on the board and has
not been run; each scenario says exactly what to do and what to keep.

## Rules for the attended run

- The coordinator stays on the session backend. Only designated
  disposable standalone tickets get the `backend:job` label, never a
  child of the migration parent, and production tickets stay on
  sessions throughout.
- Fault injection names its target. A Job is
  `kaneo-<stage>-<command id, lowercased>` and its pod
  `kaneo-<stage>-<command id, lowercased>-<random>`; address those, by
  name, from `kubectl get jobs -n claude-pods -l kaneo/task=<task>`.
  Never `kubectl delete jobs -l app=kaneo-worker` while anything else
  runs, never a `claude-session-*` pod, never the dispatcher pod except
  where a scenario says so.
- Evidence goes on the card as a comment (command ID, attempt pod,
  checkpoint SHA, PR number) and into the results tables here. Loki
  keeps the lines for 30 days (`retention_period: 720h` in
  monitoring/loki.yaml); the queries below find them after the pod is
  gone.
- Disposable Jobs with an unissued command ID (sections 3 and 4) are
  safe at any time: the dispatcher answers HTTP 409, writes no record
  and moves nothing. They are not a substitute for section 5.

## 1. Pre-flight: what is deployed

Run before the baseline, so that every later observation is pinned to
revisions.

| Check | Command | Result 2026-12-08 |
|---|---|---|
| Dispatcher revision | `kubectl logs -n claude-pods deploy/kaneo-dispatcher \| head -1` (`version`), GHCR tag of the deployed digest | `6f5dba19`, the merge of kaneo-dispatcher #32 (Job backend). Image `sha256:eb1c81d9…`, tagged `sha-6f5dba19…`, pod started 08:27:28Z, four minutes after the merge |
| Dispatcher Job RBAC | `kubectl get role kaneo-dispatcher -n claude-pods -o json` | `batch/jobs: create,get,delete`; `statefulsets: get` on `claude-session,claude-task`; `statefulsets/scale` on `claude-session` only |
| Task image | `kubectl get sts claude-task -n claude-pods -o jsonpath='{.spec.template.spec.containers[0].image}'`, GHCR tag | `sha256:103d9b39…`, tagged `sha-34bc779` (homelab main at PR 270's merge). Its `KANEO_WORKER_REF` is `8914c50` (streaming worker with `backend` and `host` fields) |
| Session image | same on `claude-session` | `sha256:9800431b…`, tagged `sha-7a04500`. `KANEO_WORKER_REF` `274dc3b`, two worker commits behind the task image: no `backend` field, no streaming lines (expected; the session image is not rolled by this work) |
| Worker vs dispatcher protocol | `gh api repos/ChristopherScot/kaneo-dispatcher/compare/<worker ref>...<dispatcher ref>` filtered to `internal/worker`, `internal/protocol`, `cmd/kaneo-worker` | Between `8914c50` and `6f5dba19` only `internal/protocol/protocol.go` changed: one optional payload field (`allowPrerequisiteProposal`). The older session worker accepted this dispatcher's payload for this card's command, so the newer task worker will too |
| StatefulSet partition | `kubectl get sts claude-session claude-task -n claude-pods -o jsonpath='{.items[*].spec.updateStrategy}'` and `.status.currentRevision` vs `.status.updateRevision` | Both `RollingUpdate` with `partition: 3`. `claude-session`: 3/3 pods, current and update revision both `787cc696c5`, so no in-place roll is pending. `claude-task`: 0 replicas, revisions equal |
| Reference bucket gate | a pod with the `garage-s3-reference` key running `aws s3 ls s3://claude-reference/` | `agents/`, `books/`, `plugins/`, `skills/` present; 1818 objects, 71.8 MB. `agents/` was seeded 2026-12-08 03:04Z, so the four-directory gate in job.yaml passes (it would have failed every Job before that reseed) |
| Bucket keys | `kubectl exec -n garage garage-node-0 -- /garage bucket info claude-reference` | `claude-worker` R, `claude-seed` RW. job.yaml mounts only `garage-s3-reference` |
| Job secrets exist | `kubectl get secret -n claude-pods garage-s3-reference ghcr-pull claude-git-creds kaneo-api claude-oauth claude-git-identity kernel-api` | all present (`claude-oauth` carries both the work and the personal token for failover) |
| Worker PVCs | `kubectl get pvc -n claude-pods` | only `home-`/`workspace-` claims for `claude-session-{0,1,2}`, `desloppify-0`, `quality-0`, `quality-go-0`. job.yaml declares none |
| Idle workers | `kubectl get sts claude-task -n claude-pods; kubectl get jobs -n claude-pods -l app=kaneo-worker` | `claude-task` 0/0; no worker Jobs |
| Loki collection | `curl -G http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/label/kaneo_backend/values --data-urlencode since=336h` | `["job"]`; `kaneo_stage` `["author","test"]` from PR 270's disposable Jobs of 2026-12-06. `onlyGatherNewLogLines: false` in app-of-apps/apps/monitoring.yaml |
| Command store | `kubectl get cm kaneo-commands -n claude-pods -o json \| jq '.data \| keys'` | 9 task records, all `finished` except this card's, which is the first record written with a `backend` field (`session`). Older records have none and read as session |

## 2. Session baseline

The baseline is this card's own author command, issued by the new
dispatcher to the session backend. From `kubectl logs -n claude-pods
deploy/kaneo-dispatcher` (times UTC, 2026-12-08):

| Time | Event |
|---|---|
| 08:32 | `session-sleep` Job: `already asleep` (the set was at 0) |
| 08:35:18 | `reconcile: stuck card, re-dispatching` for this card in `to-do` |
| 08:36:53 | `start` with `pod: claude-session-0`, `script: stage-author`; `POST /worker-command` 200; `launched rc=0` |
| 08:37:02 | `POST /worker-events` 200: the start accepted; the card's webhook for `in-progress` answered `noop` |

95 seconds from re-dispatch to launch is the wake: scale to 3, attach
six Longhorn volumes, wait for every pod to be ready. The command
record reads `backend: session`, `phase: running`, `stage: author`.
Its test and merge stages are this card's own PR lifecycle; record
their command IDs on the card as they happen. The same card without a
`backend:` label is therefore the proof that an unlabelled card still
lands on a session pod under the Job-capable dispatcher.

## 3. Job backend without a ticket

Two disposable Jobs on the current pins, launched with
`run-job.sh author disposable-cla26-preflight ChristopherScot/homelab
CLA26PREFLIGHTAAAAAAAAAAAA` (scheduler's choice of node: pop-os, which
holds the image through `claude-task-image-cache`) and a `--render` of
the same filled template with `nodeName: node1` added (command
`CLA26COLDPULLAAAAAAAAAAAAA`). Neither ID was ever issued.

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
- Loki, queried from the cluster:

      {namespace="claude-pods", kaneo_backend="job"} | kaneo_command="CLA26PREFLIGHTAAAAAAAAAAAA"

  returned the init container's line and the worker's two lines with
  `kaneo_stage`, `kaneo_task` and `pod` attached, while the pod still
  existed, and the same three lines, with `| json | backend="job"`
  parsing the worker's, 15 seconds after
  `kubectl delete job … --cascade=foreground` had removed Job and pod.
- Cleanup: both deletes returned within a second and
  `kubectl get jobs,pods -l app=kaneo-worker` was empty afterwards.
  Nothing else in the namespace changed.

Not shown by these runs, because an unissued command stops at the
first authenticated call: the clone, Claude, failover, the checkpoint,
reports. Those are section 5.

## 4. Startup timing and resource use

| | Session backend | Job backend |
|---|---|---|
| From dispatch to a worker holding the command | 95 s (wake of three pods with six PVC attachments), then the exec | 11 s on a node with the image (0 s schedule, 10 s reference pull, 1 s to PID 1); 9 s on node1, where the 575 MB image pull took 0.7 s |
| Image pull, worst seen | n/a (pods persist) | 34 minutes on 2026-11-28, with the session image pulling on the same node at the same time; sub-second on 2026-12-08 |
| Reservation per worker | `cpu: 100m`, `memory: 512Mi`; limit `2Gi` (statefulset.yaml) | same (job.yaml copies it) |
| Measured while idle | `kubectl top`: 447Mi, 250Mi, 203Mi across the three pods, 3 to 6m CPU each | nothing exists between attempts |
| Durable storage | six PVCs (home 15Gi, workspace 10Gi per pod, as grown) | none; two emptyDirs with the same size limits, gone with the pod |
| Transcripts and build cache | kept on the home PVC (~79MB `.claude/projects`, 1.4GB go-build per pod) | cold every attempt |

The Job's startup cost is the reference pull plus whatever the image
pull is on that node. `claude-task-image-cache` keeps the digest
present on one node; the node1 pull of the same digest completed in
under a second, which is the Spegel peer path working. The measurement
to repeat after a new image lands is that pull on a node other than
the cache's.

## 5. Scenarios that need the board

Each needs a disposable standalone card labelled `repo:<scratch repo>`
and `backend:job`, created in Backlog and moved to To Do by hand. Keep
every command ID, Job name, pod name and SHA on the card. The Loki
query for one attempt is

    {namespace="claude-pods", kaneo_backend="job"} | kaneo_command="<COMMAND>"

and for everything about the card

    {namespace="claude-pods", kaneo_backend="job"} | kaneo_task="<task>"

The worker messages to look for, at `KANEO_WORKER_REF` `8914c50`:
`preserving author work` and `author work preserved` (with `sha`),
`Claude attempt failed`, `Claude probe confirmed work account quota;
using personal account`, `Claude account quota exhausted; retrying
frozen prompt on next account`, `reported` (with `event`), `command
failed`.

| # | Scenario | Setup and action | Evidence to capture | Pass condition | Status |
|---|---|---|---|---|---|
| 5.1 | Happy path | Move the card to To Do. Let author, test and merge run. | Three command IDs, three Job names (`kaneo-author-*`, `kaneo-test-*`, `kaneo-merge-*`), each `POST /worker-events` 200 in the dispatcher log, the PR, the merge SHA, `merge-completed.json` in the record | Card reaches Done; one PR, one merge; each finished Job deleted by the dispatcher before the next stage's Job appears (`settleJob`), its lines still in Loki | not run |
| 5.2 | Rework | Give the card an acceptance criterion the author will miss on purpose (a named file that must contain a given line). Let test fail it. | The test command's verdict, the rework note on the card, the second author command and Job | The second author Job is created only after the first author Job is gone; the second attempt resumes the same branch | not run |
| 5.3 | Human-review routing | Let a scenario produce a hold (a stale base past the two automatic base updates, or the rework cap) | Column `needs-human-review`, the dispatcher's reason on the card | No Job exists for a held card; moving it back issues a fresh command | not run |
| 5.4 | Duplicate webhook | Move the card to To Do, then in Kaneo's webhook settings redeliver the same payload within seconds | Dispatcher log: one `start`, one command record, one Job; the second delivery finds the issued command and creates nothing | Exactly one Job and one record for the card | not run |
| 5.5 | Missed dispatch | Create the card directly in To Do (no status-change webhook), or move it while the dispatcher is restarting | The five-minute sweep's `reconcile: stuck card, re-dispatching` line | The sweep issues the command without a webhook | not run |
| 5.6 | Unclaimed and stale attempts | Unclaimed: delete the Job by name (`--cascade=foreground`) before its worker reaches `POST /worker-events` (during the reference pull is the window). Stale: let a Job run past `RECONCILE_STALE` (4h) only if a scenario naturally does; do not inject | The issued command's 15-minute unclaimed timer expiring, the replacement command and Job | No replacement before the timer; the replacement Job is created only once the old one is absent | not run |
| 5.7 | Account and model failover | Watch a real attempt's Claude lines | `attempt`, `account`, `model` fields; the probe and fallback messages if quota is hit | Failover lines appear only on quota; the frozen prompt is retried on the next account, never rewritten. Cannot be forced without revoking a token; record what the probe reported | not run |
| 5.8 | Claude failure, timeout, exhausted failover | Observe when they occur; the only safe injection is a card whose instructions make Claude exceed its budget | `Claude attempt failed`, `command failed`, the blocked report, `preserving author work`/`author work preserved` with `sha` | Unfinished source is a `stash:` commit on the task branch on GitHub; the card note names branch and SHA; nothing reports success | not run |
| 5.9 | Pod SIGTERM | During the author stage, `kubectl delete pod <exact worker pod> -n claude-pods` | The checkpoint lines and `sha`, the Job turning `Failed` while the pod is still `Terminating`, the blocked note, then after moving the card to To Do: the new command, the new Job created only after the old Job is gone, the new worker's checkout at that SHA | The fresh worker resumes from GitHub at the pushed SHA; no second pod exists while the first is terminating | not run |
| 5.10 | Failed push | Not injected live (revoking the token or cutting egress would affect the session pods too). Held by the worker tests in kaneo-dispatcher (`internal/worker`): a failed push is reported as such and the local commit kept | - | - | covered by unit tests |
| 5.11 | Lost report around merge | During the merge stage, `kubectl delete pod` the dispatcher pod right after it logs the worker's merge-authorization report (`route: worker-events`, before the worker's completion report) | `merge-intent.json`/`merge-completed.json` in the command archive (Loki has the worker's report lines), the record held for recovery, GitHub showing one merge | Exactly one merge on GitHub; the record is recovered per the dispatcher README ("Recovering an uncertain command"), never replayed | not run |
| 5.12 | Immediate kill | `kubectl delete pod <exact worker pod> --grace-period=0 --force` during the author stage | The Job `Failed`, no checkpoint line, the unclaimed/stale timer, the replacement | Nothing reports success; work since the last push is lost and said so | not run |
| 5.13 | Logs through a collector restart | After 5.1's Jobs finish, `kubectl delete pod` the `alloy-logs` pod on the node that ran one, then count that command's lines before and after | The two counts | The count does not grow (no re-ingest) and the lines stay queryable | not run |
| 5.14 | New image publication under a running attempt | While a Job runs, `gh workflow run claude-task-image.yml` (publishes `:latest` from main) | The running pod's `.spec.containers[0].image` before and after; the `claude-task` StatefulSet pin after the updater runs; `claude-session` revisions | The running pod keeps its digest; the next attempt's Job uses the new pin; the session pods do not roll (partition 3) | not run |
| 5.15 | Dispatcher rollout under an active session worker | While a session-backend attempt runs, `kubectl rollout restart deploy/kaneo-dispatcher -n claude-pods` | The worker's later `POST /worker-events` 200 in the new pod's log; the card moving | Reports after the rollout are accepted and the command finishes normally | not run |
| 5.16 | Rollback selection | After the test attempt has settled, remove `backend:job` (or set `backend:session`) and move the card to To Do | `start` with `pod: claude-session-N`; the record's `backend: session` | The next attempt lands in a session pod. Then the reverse: add the label back, move to To Do, and the next attempt is a Job. The first attempt (section 2) already shows an unlabelled card on a session pod | not run |

## 6. Blockers found

- **Bucket not reseeded** with `agents/`. Every Job would have failed at
  the init gate until the seed Job ran. It ran on 2026-12-08 03:04Z;
  section 3 is the proof. The seed Job needs the session pods asleep
  (it reads `home-claude-session-0`), so it is a hand-run step after
  any change to books, skills, plugins or agents on the session home.
- **job.yaml's header still says `run-job.sh` fills the template and
  that a finished Job keeps its pod for a day.** Both predate the
  dispatcher, which fills the same template from its byte-for-byte
  copy and deletes a finished Job when it settles it. Left as is here:
  kaneo-dispatcher's `TestWorkerJobTemplateMatchesHomelab` compares
  the two files byte for byte against homelab main in CI, so a
  comment-only edit on this side turns that CI red until the copy is
  refreshed. Change both in one step, dispatcher first.
- **The task image is cached on one node.** Not a blocker: node1
  pulled the 575 MB digest in under a second (section 3). The 34-minute
  pull of 2026-11-28 was two images pulling on one node at once.
