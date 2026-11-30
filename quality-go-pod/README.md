# quality-go pod

Runs the `quality` work source nightly against ChristopherScot's Go repos,
one draft PR at most per repo, each stacked on that repo's `quality-eval`
trunk. Nothing merges; the stacks are reviewed in a batch about once a month.

This directory is only the deployment. The runner, the agent harness and the
quality source live in `desloppify-pod/` and ship in the same image; the
multi-repo loop is `desloppify-pod/quality-repos.sh`. This pod has its own
StatefulSet, PVCs, clones, state, CronJob, KEDA window and secrets, separate
from the schoolhouse `quality` pod.

| | |
|---|---|
| Status | the CronJob ships `suspend: true` until a GitHub credential exists; unsuspend it in `quality-go-cronjob.yaml` |
| Schedule | 07:00 America/New_York (KEDA wakes the pod at 06:55, releases it at 11:15) |
| Repos | the `DESLOP_QUALITY_REPOS` list in `quality-go-cronjob.yaml`; the starting repo rotates daily and the 3.5 h night is shared among the repos still to run |
| Guard | a repo whose `main` has no ruleset requiring a pull request is skipped |
| Credentials | `quality-go-git` (a fine-grained PAT for the listed repos: Contents + Pull requests write, no Administration) at `kv/claude-pods/quality-go` `github_token`, and `quality-go-claude` |
| Modules | `GOPROXY` is the cluster's Athens cache |
| State | `/workspace/.quality-state/<repo>/` holds that repo's logs and reports; its ledger is in `quality-<repo>/` inside it |
| Reject a PR | add the `quality-rejected` label |

The window starts after the schoolhouse quality pod's ends at 06:30, so the
two never hold memory at the same time.

Manifest tests are shared with desloppify-pod and run with
`POD=quality-go POD_DIR=quality-go-pod`.
