# On-demand Claude workspaces

Argo CD manages the `claude-interactive` PodTemplate. It starts no pods.
Each workspace uses one pair of retained claims, independent of Kaneo.
The numbers 0, 1 and 2 select your files. Any one can run alone.

Sessions run in [Rex](https://www.superlogical.com/rex/docs). The pod's
main process is a Rex server; Rex for Mac or iOS attaches to it to watch
or drive what runs there, and detaches without stopping anything. The
`rc` session keeps `claude --remote-control` up for claude.ai/code and the
phone with nothing attached at all.

## Start or attach

Source the current checkout's helpers from Bash or zsh. The SSH host
`homelab` needs `kubectl`, `jq` and access to the cluster. The Mac needs
Rex for Mac.

```sh
source scripts/claude-pods.sh
rclaude-up 2                 # remote control only
rclaude 2                    # build the work layout, then hold the tunnel open
rclaude 2 docs homelab       # a second session, work-docs, in /workspace/homelab
rclaude-tunnel 2             # the tunnel alone, for sessions that already exist
rclaude-sh 2                 # a plain zsh shell
```

`rclaude` and `rclaude-tunnel` forward a local port per workspace to the
pod's loopback Rex listener through `ssh homelab` and `kubectl
port-forward`, and print the URL. Add it as a remote host in Rex for Mac
once (**Add Remote Host…**). The app reconnects whenever the tunnel is up,
and the `rex` CLI on the Mac reaches the same server with `rex -S <url>
ls`. Ctrl-C closes the tunnel; the pod notices nothing. The listener
admits every connection with a full shell as the pod user, which is why
it binds loopback only and is reachable only through cluster access.

The work layout is one Rex session per `rclaude` name: neovim on the left
(`editor`), `claude --remote-control` top right (`claude`) and a shell
below it (`term`). It is built once; an existing session, including one
Rex restored from the previous pod, is left alone. A link a program
prints in the pod opens on the Mac through Rex with its localhost port
forwarded, and **Show listening ports…** in the app forwards a dev server
from the pod to the Mac.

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

Rex restores every session, tab and pane from the home claim when a pod
starts, and resumes Claude Code in the same conversation; other programs
come back as a shell in their directory. Whether a resumed Claude Code
keeps Remote Control depends on Rex's rule for its flags; if the `claude`
block shows a conversation the phone cannot see, run `/remote-control`
in it. The `rc` session is recreated on every boot. To start a layout
over, run `rex kill work` in the pod and `rclaude` again.

If Remote Control stops responding, `rclaude-sh 2` waits only for the
container to run. Inspect `rex ls` and `rex capture -s rc` there and save
work before restarting. The readiness probe waits for the `rc` session.
The server log is the pod log.

## Stop or recover

Detaching the app leaves everything running. Interactive pods stay up
until the operator stops them. Before stopping, check `rex client ls` for
attached clients, `rex ls` for sessions with work in them, phone activity
in the `rc` session, and plain shells. Save work and exit active tools. A
standalone pod restarts its container in place on failure but does not
reschedule itself after node loss. Verify the old node and volume
attachments are fenced before replacing a lost pod. Never force deletion
while it could still be writing.

```sh
ssh homelab kubectl -n claude-pods exec claude-session-2 -- rex ls
ssh homelab kubectl -n claude-pods delete pod -l app=claude-interactive --field-selector=metadata.name=claude-session-2
```

Only the selected interactive pod is removed. The next start reuses
`home-claude-session-2` and `workspace-claude-session-2` with the latest
pinned image. The launcher never creates or deletes claims.

Before restoring the old session StatefulSet, stop all interactive pods
and verify their volumes have detached. Both setups use the same pod names
and storage. During rollback use the helpers from the rollback revision.
