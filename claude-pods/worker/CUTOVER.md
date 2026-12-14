# Kaneo worker retirement and rollback

CLA-27 is an attended operation. Keep `workflow:manual` and obtain explicit
approval before changing production. Run this procedure from a workstation
or independent controller with access to both repositories and the cluster.
A retiring worker cannot safely finish its own handoff. Deliver deployment
changes through GitOps. Only the admission pause lives in runtime state.

## Validated release sequence

1. [Admission control](https://github.com/ChristopherScot/kaneo-dispatcher/pull/35)
   shipped before [switching the default](https://github.com/ChristopherScot/kaneo-dispatcher/pull/36).
   The operator paused both launch paths and drained existing work. Both old
   StatefulSets and their storage remained available throughout validation.
2. On CLA-49 an interrupted author [pushed a checkpoint](https://github.com/ChristopherScot/scratch-pr61-revert-test/commit/8b8d6408d6df7fe2ce5568daa74f4187093dc788).
   A fresh Job recovered it and [scratch PR #14](https://github.com/ChristopherScot/scratch-pr61-revert-test/pull/14)
   merged. CLA-36 ran through author, test and merge with the default Job
   backend. [Dispatcher PR #37](https://github.com/ChristopherScot/kaneo-dispatcher/pull/37)
   merged and the card reached Done automatically. Loki retained the merge
   logs for command `VBJEVEGQX34UE3XLCKXDQ6FZLG` after cleanup.
3. All six claims were inspected read-only. The one unpublished source commit
   was saved on [recovery/cla27-issue-58](https://github.com/ChristopherScot/homelab/commit/8a0bd030abc44f099d77539ef7f4349c70212fa1).
   The worker key could read all 609 books and 15 reviewer definitions,
   plus the required skills and plugins. The existing home and workspace
   pairs remain available to [on-demand interactive pods](../INTERACTIVE.md).
   No worker files were archived in Garage.
4. [Quota Jobs](https://github.com/ChristopherScot/kaneo-dispatcher/pull/40)
   and the [interactive template](https://github.com/ChristopherScot/homelab/pull/281)
   were deployed and tested independently. [Dispatcher PR #41](https://github.com/ChristopherScot/kaneo-dispatcher/pull/41)
   removed the session execution path. The serving revision was `c38b7eda`
   with digest `3c442981`. All three runtime ConfigMaps kept their UIDs and
   data through the rollout. In a disposable namespace signed webhook and
   reconciliation requests each created one Job. Pausing after reservation
   still allowed that worker to report. The receipts survived Job cleanup.
5. [Homelab PR #280](https://github.com/ChristopherScot/homelab/pull/280)
   retires only the two obsolete StatefulSets, the sleep CronJob, its three
   RBAC resources and the repository-list ExternalSecret. The generated
   Secret goes away with its owner. Keep its Vault source for rollback.

See [the original validation record](VALIDATION.md) for the historical
dual-backend experiments. Record post-deploy evidence on the manual ticket.

## Pause and drain

Confirm the serving dispatcher supports the annotation. Verify the cluster
context and use the same Bash shell throughout. The private snapshot can
contain ticket text. Take a fresh copy after any active commands settle.

```bash
set -euo pipefail
umask 077
ns=claude-pods
snapshot=$(mktemp -d)
kubectl config current-context
kubectl -n argocd get app kaneo-dispatcher claude-pods claude-task
kubectl -n "$ns" get pods -l app=kaneo-dispatcher \
  -o custom-columns=NAME:.metadata.name,UID:.metadata.uid,IMAGE:.spec.containers[0].image
kubectl -n "$ns" get cm kaneo-commands kaneo-workflows kaneo-promotion \
  -o json > "$snapshot/state.json"
kubectl -n "$ns" get pvc -o json > "$snapshot/claims.json"
kubectl -n "$ns" get sts,deploy,podtemplate -o json > "$snapshot/workloads.json"
```

Stop if a different pause exists. The resource version prevents a
concurrent update from being overwritten. Both launch paths reserve work
through `kaneo-commands`. A reservation committed just before the pause
can still launch. Worker fetches, reports and recovery remain available.

```bash
key=kaneo.home/dispatch-paused
rv=$(kubectl -n "$ns" get cm kaneo-commands -o json |
  jq -er --arg k "$key" 'select((.metadata.annotations // {})[$k] == null) | .metadata.resourceVersion')
kubectl -n "$ns" annotate cm kaneo-commands "$key=CLA-27" --resource-version="$rv"
```

Repeat these checks immediately before each switch. Stop on read errors,
invalid identity or recovery fields, open commands or uncertain merges.
This checks the fields used for draining. Also check dispatcher logs for
record errors during a signed reconciliation before reopening.

```bash
kubectl -n "$ns" get cm kaneo-commands -o json | jq -e --arg k "$key" '
  def text: type == "string" and length > 0;
  def count: type == "number" and . >= 0 and . == floor;
  .metadata.annotations[$k] == "CLA-27" and
  (.data | to_entries | all(.[];
    .key as $key | .value | fromjson |
    if $key | startswith("move.") then
      (.task | text) and $key == "move." + .task and
      (.from | text) and (.to | text) and (.visit | text)
    elif $key | startswith("reverted.") then count and . > 0
    else
      (.id | text) and (.stage | text) and .phase == "finished" and
      (.backend == null or .backend == "" or .backend == "session" or .backend == "job") and
      (.mergePR == null or ((.mergePR | count) and
        (.mergePR == 0 or .outcome == "merge-succeeded" or .outcome == "merge-reverted")))
    end))'
kubectl -n "$ns" get jobs,pods -l 'app in (kaneo-worker,kaneo-usage,claude-session,claude-task,claude-interactive)' -o wide
kubectl -n "$ns" get sts,pvc
kubectl -n longhorn-system get volumes.longhorn.io
```

Wait for worker processes and tools to stop. Inspect pending, running and
terminating pods even if their Job has disappeared. A terminal Job can
remain until its 24-hour TTL. Allow authors to finish or checkpoint
gracefully and verify the published SHA on GitHub. Use foreground deletion
if an operator must settle a Job. Confirm its pods have exited. Resolve
ambiguous merges or reverts against GitHub and the [dispatcher records](https://github.com/ChristopherScot/kaneo-dispatcher#recovering-an-uncertain-command).

Before pruning or restoring sets, stop interactive sessions with the
operator's agreement. Check for **all** pods mounting the six claims,
including seed and audit pods. Both old sets must be at zero while
retiring. Check their claim retention policies are `Retain` on deletion
and scale-down. Require the six PVCs to be Bound, free of controller
owners and deletion timestamps, and the backing Longhorn volumes detached.
Never delete these claims. Their PVs can reclaim storage on deletion.

## Check the deployed version

- Confirm healthy, synced Argo applications on the merged revisions.
  Image Updater tracks `latest` separately from Git sync. Match the actual
  digests to successful release builds. Check both CronJob templates and
  `PodTemplate/claude-interactive` for the interactive image and
  `Deployment/claude-task-image-cache` for the task image. Wait for the
  cache rollout. Verify the dispatcher logs its merged revision and any
  replaced pod UIDs are gone. Check ExternalSecret readiness.
- Compare live state with the snapshot. Preserve the ConfigMap UIDs,
  commands, move intents, authorization, revert evidence, workflow and
  promotion records. Investigate unexpected changes. **Never overwrite
  newer state with a snapshot.**
- Verify the seven retired resources are absent after pruning. Compare
  all six PVC UIDs and volume names to the original inventory. Expect
  `home-claude-session-{0,1,2}` and `workspace-claude-session-{0,1,2}`.
  The shared privileged `claude-session` account and its binding stay.
- Test both signed routes while paused with a disposable board. Confirm
  new work waits and accepted work can still report. Check job creation,
  foreground shutdown, Git recovery and TTL cleanup on the new image.

## Roll back if a gate fails

Keep admission paused. If a check fails after reopening, pause and drain
again first. For a worker image regression alone, restore a compatible task
image through GitOps and verify its digest on the **cache Deployment**.
A full return to session execution needs both repositories.

| Last compatible component | Revision or SHA-256 digest |
|---|---|
| Homelab | `c2dff268c0a1d49bafa0cfefa6f8691565ad7dbf` |
| `claude-pod` | `1edce76fb5a44fff5f3ca2cf3cede77d4caa00d7239e92ebcc04860435c026bf` |
| `claude-task` | `7b843b568af920dbca62a6610a33ed388c2604def364fac233fc6050f0daba41` |
| Dual-backend dispatcher | `b68126d6fdc79c662c56d411cf08d1240484b31e` |
| `kaneo-dispatcher` | `9be429bd6bd42cbf901b08418be6d748774cee3ec37c34b663357ba8c1e40b60` |

1. Stop interactive and seed pods and check the same six volumes again.
   Restore the homelab changes from the compatible revision by PR. Set
   `spec.replicas: 0` explicitly on **both** StatefulSets before the first
   sync. The old session manifest omits replicas and can create a pod by
   default. Leave the old claim templates unchanged. The existing 15 Gi
   homes exceed their original 5 Gi request and are reused by name.
2. Wait for the worker-capable images from the table or the successful
   rebuilds of the restored sources. Verify actual digests, the old
   worker and shutdown binaries, the repository-list ExternalSecret and
   the `claude-task` StatefulSet. Avoid starting a session with an
   interactive-only image. Keep the new interactive helpers offline.
3. Restore the compatible dispatcher code, config, Role and ExternalSecret
   together through GitOps. Keep `KANEO_DEFAULT_BACKEND=job`. Verify
   access to the existing `claude-pods/repos` Vault properties, the
   StatefulSet image lookup and the only serving dispatcher revision.
   The Jobs-only dispatcher cannot switch back with a config change.
4. Only if session execution is required, remove the explicit session
   replica count through GitOps so the legacy dispatcher can scale it.
   Watch for a default replica during sync. Keep the task pool at zero.
   Change the default to `session` on the compatible dispatcher and
   repeat rollout checks. Keep interactive pods off the shared claims.

The prior manifests passed server admission. In a disposable namespace,
both sets were recreated at zero with the recorded images. A test replica
mounted pre-existing Longhorn claims including a larger home. Two cycles
of scale-down and deletion preserved the original claim and volume IDs.
The second start read back both files. This rehearsal used fixture data
and left production storage untouched.

## Reopen and finish

Release only this operation's pause once checks pass. A conflict requires
another inspection and a fresh resource version.

```bash
rv=$(kubectl -n "$ns" get cm kaneo-commands -o json |
  jq -er --arg k "$key" 'select(.metadata.annotations[$k] == "CLA-27") | .metadata.resourceVersion')
kubectl -n "$ns" annotate cm kaneo-commands "$key-" --resource-version="$rv"
kubectl -n "$ns" get cm kaneo-commands -o json |
  jq -e --arg k "$key" '((.metadata.annotations // {}) | has($k) | not)'
```

Check the next signed reconciliation, the dry promotion and the
[worker logs](README.md#logs). Confirm zero idle workers. Record the
release and acceptance evidence on CLA-27 from the workstation and mark
it Done manually. Let reconciliation advance its parent.
