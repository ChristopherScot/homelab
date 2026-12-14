# Kaneo worker commands

The [dispatcher](https://github.com/ChristopherScot/kaneo-dispatcher) receives
signed board events and reconciles the queue every five minutes. It owns the
board transitions, repository authorization, prompts, dependency order and
rework policy. Each eligible stage gets one [Job](worker/README.md) with
four arguments.

```text
<author|test|merge> <task-id> <owner/repository> <command-id>
```

The raw task ID identifies the card and its `fix/<task-id>` branch.
`ticketId` is for display. A dispatched card needs one `repo:<name>`
under the configured owner. A parent can group cards across repositories.

## Before work starts

The dispatcher reserves the stage and persists the command before creating
the Job. The worker fetches `POST /worker-command`, checks the v1 identity,
SHA-256 payload digest and result contract, and reports that digest to
`POST /worker-events`. The mounted Kaneo key authenticates worker requests
to the dispatcher. Only a matching HTTP 200 acknowledgment authorizes work.
The worker neither scans the board nor falls back to direct Kaneo writes.

The dispatcher selects the instructions, task and comment snapshot, PR,
base and branch revisions, and fresh, resume or rework mode. The worker
substitutes local paths and appends ticket data literally. It clones the
authorized repository with the mounted GitHub credential and verifies
the assigned remote revisions. A changed input needs a fresh command.
A test or review cannot submit a verdict for a changed checkout head.

## Execution and recovery

The Go worker owns the lock, subprocess groups, account selection, tool
execution and reporting. A bounded probe checks the model. Authoring, tests,
specialist review and final verification run until completion or cancellation.
The worker records the frozen command, prompt, hashes, verdict and attempt
files under `/workspace/.nightly/commands/<command-id>/`. They disappear
with the pod. Only published Git work survives for a new Job.

Merge and revert each require fresh dispatcher authorization. The worker
records its intent before the GitHub write and the result before reporting.
The dispatcher retains command, move and revert records outside the pod.
Merge success requires green CI for the exact merge commit and base branch.
For an uncertain result, inspect the PR, commits, checks and dispatcher
records before acting. Follow [command recovery](https://github.com/ChristopherScot/kaneo-dispatcher#recovering-an-uncertain-command).
Never replay a merge or revert solely because a pod disappeared.

See the [cutover and rollback procedure](worker/CUTOVER.md) for the
admission pause, drain checks and compatible release pair.
