# quality pod

Runs the detector-driven `quality` work source nightly against
`projects/webapp` in `schoolhouse-world/app`, as draft PRs stacked on the
`quality-eval` trunk. Nothing merges; the stack is reviewed in a batch about
once a month.

This directory is only the deployment. The runner, the agent harness and the
quality source itself live in `desloppify-pod/` and ship in the same image
(`ghcr.io/christopherscot/desloppify-pod`); see `desloppify-pod/README.md`
for how a night works. This pod has its own StatefulSet, PVCs, clone, state
(`/workspace/.quality-state`), CronJob, KEDA window and secrets, so it never
touches desloppify's stack or checkout.

| | |
|---|---|
| Schedule | 03:00 America/New_York. KEDA wakes the pod at 02:55; the running job holds it until the night ends, and an idle pod is released after 06:30 |
| Trigger | `nightly-quality` CronJob, which waits for `readyReplicas=1` before exec |
| Credentials | `quality-git` (same PAT as desloppify) and `quality-claude` |
| Reject a PR | add the `quality-rejected` label |

The node has 16Gi and this pod requests 7Gi, as does `desloppify-0`, so the
two cannot run at the same time. desloppify is paused; give it a different
window before unpausing it.

Manifest tests are shared with desloppify-pod and run with
`POD=quality POD_DIR=quality-pod`.
