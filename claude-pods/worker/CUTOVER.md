# Switching Kaneo task workers to Jobs (CLA-27)

Run this handoff from the operator workstation. Keep CLA-27 labelled
`workflow:manual`. The [validation record](VALIDATION.md) covers the two
backends. Dispatcher PR #34 subsequently fixed the lost Done acknowledgment
found on CLA-47. Record approval, deployed revisions, the validation ticket
and the rollback decision on CLA-27. The dispatcher changes are
[admission controls](https://github.com/ChristopherScot/kaneo-dispatcher/pull/35)
and [GitOps activation](https://github.com/ChristopherScot/kaneo-dispatcher/pull/36).

Preparation verified that a pause racing a new reservation won the Kubernetes
resource-version check while an existing session command could still report.
In a disposable namespace, the same API server stored the command records
and a suspended Job. The test selected Jobs after reopening and sessions
after rollback. Session execution, Kaneo, GitHub and worker reports were
simulated in that test. CLA-26 provides the live worker evidence. The first
real unlabelled ticket after approval is the production acceptance check.

## Before the change

1. Deploy the dispatcher admission controls **with sessions still the default**.
   Confirm that Argo CD reports Synced and Healthy for `kaneo-dispatcher`, that
   the running pod logs the controls commit or a descendant, and that every
   previous dispatcher pod has exited. An older binary ignores the pause.
2. Choose one real, repository-labelled ticket with working PR and main CI.
   Leave its backend label unset. Check the board for other eligible tickets
   and the daily promotion schedule before opening the validation window.
   Account for any `backend:session` labels. Job mode holds those cards.
3. From a trusted workstation using the intended Kubernetes context, save the
   current dispatcher and both StatefulSet image digests. Record the GitOps
   revision to restore. Capture dispatcher pod UIDs before each rollout so
   terminating replicas can be identified by UID. Save private copies of the
   runtime state in a
   mode-0700 directory outside Git. The command store can contain ticket text.

```sh
ns=claude-pods
kubectl config current-context
kubectl -n argocd get app kaneo-dispatcher claude-task claude-pods
kubectl -n "$ns" get pods -l app=kaneo-dispatcher -o custom-columns=NAME:.metadata.name,UID:.metadata.uid
kubectl -n "$ns" get deploy/kaneo-dispatcher sts/claude-session sts/claude-task \
  -o custom-columns='NAME:.metadata.name,IMAGE:.spec.template.spec.containers[*].image'
umask 077
snapshot=$(mktemp -d)
kubectl -n "$ns" get cm kaneo-commands kaneo-workflows kaneo-promotion -o json > "$snapshot/kaneo-state.json"
kubectl -n "$ns" get pvc -o wide > "$snapshot/claims.txt"
```

## Pause and drain

Add the runtime annotation after the controls are live. Both webhook and
scheduled dispatch reserve new commands through this ConfigMap. A reservation
that committed just before the annotation can still launch and must drain.
Worker prompt fetches, reports and reconciliation of existing commands remain
available while admission is paused.

```bash
set -euo pipefail
kubectl -n "$ns" annotate cm kaneo-commands kaneo.home/dispatch-paused=CLA-27
kubectl -n "$ns" get cm kaneo-commands -o json | jq -e '.metadata.annotations | has("kaneo.home/dispatch-paused")'
# A failed read or malformed record stops the drain check.
kubectl -n "$ns" get cm kaneo-commands -o json | jq -e '
  [.data | to_entries[] | select(.key | test("^(move|reverted)\\.") | not)
  | .key as $task | .value | fromjson
  | if ((.id // "") == "" or (.stage // "") == "" or (.phase // "") == "") then error("invalid command for " + $task) else . end
  | select(.phase != "finished" or
      ((.mergePR // 0) > 0 and .outcome != "merge-succeeded" and .outcome != "merge-reverted"))
  | [$task,.id,.stage,.phase,.outcome]] | if length == 0 then true else ., false end'
kubectl -n "$ns" get jobs,pods -l app=kaneo-worker -o wide
kubectl -n "$ns" get pods -l app=claude-session -o wide
```

Wait for the command query to return `true` and exit successfully. Verify
each existing session worker has released its stage lock
(`flock -n /tmp/nightly.lock true`). Leave session scale-down to the
`session-sleep` CronJob. It protects detached sessions, attached clients,
recent activity, young pods and unreachable pods. Preserve interactive
sessions whenever the controller keeps them awake. Check
the Job pods for Pending, Running and Terminating attempts. A terminal Job
object can remain for 24 hours. For a stuck attempt, use the dispatcher's
“Recovering an uncertain command” procedure and verify its GitHub and Kaneo
evidence. If checkpointing is needed, use the worker's graceful termination
path and verify the reported branch and commit on GitHub before proceeding.
Repeat the drain checks immediately before the switch. Keep the live command,
workflow, promotion and revert records intact.

## Activate and verify

After the controls land, update the activation branch from dispatcher main
and rerun CI on the combined revision. Verify that every dispatcher pod is
running the admission controls before relying on the pause.

Obtain explicit approval before merging the dispatcher configuration change
that sets `KANEO_DEFAULT_BACKEND: job` in `config.yaml` and its rendered
Deployment. Keep the pause in place through Argo sync, image publication and
rollout. Confirm the expected deployed revision, environment **on every
serving dispatcher pod**, and the absence of old or terminating replicas.
The backend is read at process startup.

```sh
kubectl -n "$ns" rollout status deployment/kaneo-dispatcher
kubectl -n "$ns" get pods -l app=kaneo-dispatcher -o json | jq -r '
  .items[] | [.metadata.name,.metadata.uid,.metadata.deletionTimestamp,
    ([.spec.containers[].env[]? | select(.name=="KANEO_DEFAULT_BACKEND") | .value][0] // "session")] | @tsv'
kubectl -n "$ns" get cm kaneo-commands -o json | jq -e '.metadata.annotations | has("kaneo.home/dispatch-paused")'
```

With the rollout and drain verified, remove the annotation, move the selected
ticket to To Do and follow it through author, test, merge and Done. An
unlabelled card should produce a `backend: job` command record and a
digest-pinned `kaneo-<stage>-<command>` Job for each attempt. Record the
single PR, merge SHA, main CI and terminal command receipt. Verify the
command's Loki lines after the pod exits using the queries under
[Logs](README.md#logs). Check graceful checkpoint and resume on a designated
disposable author attempt during this window. Verify the pushed SHA from a
fresh worker, outside the interrupted pod. Keep production work on its normal
lifecycle; the disposable card is the fault-injection target.

```sh
kubectl -n "$ns" annotate cm kaneo-commands kaneo.home/dispatch-paused-
kubectl -n "$ns" get jobs,pods -l app=kaneo-worker -o wide
kubectl -n "$ns" get sts claude-session claude-task
```

Confirm eligible finished Jobs and pods disappear after their TTL, retained
logs remain queryable, the task StatefulSet is at zero, and no idle worker
pods are running. The image-cache workload warms node caches. Keep the old
session manifests, pinned image, service account and PVCs through validation.

## Roll back

1. Add the pause annotation again and repeat the drain checks. An issued Job
   keeps its recorded backend. Let it finish or verify its checkpoint.
2. Revert the **configuration change** through GitOps. Keep the admission-
   capable dispatcher binary. Wait for Argo sync and rollout. Check every
   serving pod has the session default (unset or `session`) and all former
   pod UIDs have exited. Keep the pause on if the rollout or drain is uncertain.
3. Remove the pause annotation. Use an unlabelled ticket for the rollback
   check. Verify its new command records `backend: session`, a session worker
   accepts it, and the prior Job's branch, logs and receipts remain available.
   A card explicitly labelled `backend:job` retains its opt-in on rollback.

## Retire only after the validation window

Inspect each `workspace-claude-session-{0,1,2}` and
`home-claude-session-{0,1,2}` claim. Use the owning pod or an exclusive
read-only mount after it is stopped; respect ReadWriteOnce attachment.
Inventory Git worktrees, local branches ahead of their remotes, untracked
source and stashes. Review and push recoverable source to its intended
repository. Migrate needed private references with the separate Garage seed
credentials and verify read-only retrieval. Preserve interactive data and
verify the reusable interactive setup. Keep credentials and private reference
content out of Git, tickets and logs.

Daily backlog promotion still wakes the session set to probe work-account
quota. Its availability and the interactive setup must be preserved before
removing the session wake path. The worker Job also uses the existing
`claude-session` service account. Make retirement a separate reviewed GitOps
change after these consumers, the inventory, rollback and the real ticket
have been verified. Record the results on CLA-27 before completing the parent.
