# On-demand Claude workspaces

Argo CD manages the `claude-interactive` PodTemplate. It starts no pods.
Each workspace uses one pair of retained claims, independent of Kaneo.
The numbers 0, 1 and 2 select your files. Any one can run alone.

## Start or attach

Source the current checkout's helpers from Bash or zsh. The SSH host
`homelab` needs `kubectl`, `jq` and access to the cluster.

```sh
source scripts/claude-pods.sh
rclaude-up 2                 # remote control only
rclaude 2                    # open or reattach the work layout
rclaude 2 docs homelab       # a second tmux session in /workspace/homelab
rclaude-sh 2                 # a plain zsh shell
```

Each command starts the selected pod if needed. With no arguments the
helpers select workspace 0. The launcher checks for bound claims and other
pod mounts before starting a pod. Wait for any recovery or seed operation
to finish and its pod to disappear before starting a workspace. A completed
[seed Job](worker/README.md#seeding-the-bucket) can hold workspace 0 for
24 hours until cleanup. ReadWriteOnce allows two consumers on the same
node, so avoid racing those operations.

The interactive pod uses the existing `claude-session` service account
with cluster-admin privileges. It mounts Git, Claude and optional deployment
credentials. Keep this setup restricted to trusted operators. The pod does
not mount the Kaneo API key or an automatic repository list.

The image is pinned when the pod starts. A new image cannot replace an open
session. The home at `/home/node` and source at `/workspace` survive pod
replacement. To change the initial directory, put an absolute directory
path in `/workspace/.primary-repo`. New repositories can be cloned directly
in `/workspace`.

If Remote Control stops responding, `rclaude-sh 2` waits only for the
container to run. Inspect `tmux list-sessions` there and save work before
restarting. The layout helper waits for the `rc` session at boot.

## Stop or recover

Detaching leaves tmux running. Interactive pods stay up until the operator
stops them. Before stopping, check for attached clients, detached work,
phone activity in the `rc` session, and plain shells. Save work and exit
active tools. A standalone pod restarts its container in place on failure
but does not reschedule itself after node loss. Verify the old node and
volume attachments are fenced before replacing a lost pod. Never force
deletion while it could still be writing.

```sh
ssh homelab kubectl -n claude-pods exec claude-session-2 -- tmux list-sessions
ssh homelab kubectl -n claude-pods delete pod -l app=claude-interactive --field-selector=metadata.name=claude-session-2
```

Only the selected interactive pod is removed. The next start reuses
`home-claude-session-2` and `workspace-claude-session-2` with the latest
pinned image. The launcher never creates or deletes claims.

Before restoring the old session StatefulSet, stop all interactive pods
and verify their volumes have detached. Both setups use the same pod names
and storage. During rollback use the helpers from the rollback revision.
