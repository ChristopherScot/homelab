"""One desloppify session against projects/webapp.

The pod runs the desloppify loop - scan, next, fix, resolve - on a work
branch, opens a PR against the integration branch, and merges it there.
main is never a valid target; see policy.py for how that is enforced.

Every tool call goes through a PreToolUse hook. ``can_use_tool`` is not
used: it is consulted only for calls the CLI has not already auto-approved,
which measured as five of five read-only commands bypassing it entirely.

Auth is CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`. The API-key
variables are cleared at import - either one takes precedence and bills
per-token against the API account instead of the subscription.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

for _var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
    os.environ.pop(_var, None)

sys.path.insert(0, str(Path(__file__).parent))

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
)

import evidence  # noqa: E402
import gate  # noqa: E402
import repo_profile  # noqa: E402
import policy  # noqa: E402
import proofs  # noqa: E402
import report as report_mod  # noqa: E402

PROJECT_PATH = os.environ.get("DESLOP_PROJECT_PATH", "projects/webapp")

REPORT_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "required": ["outcome", "findings_resolved", "pr_numbers"],
        "additionalProperties": False,
        "properties": {
            "outcome": {
                "type": "string",
                "enum": ["PROGRESS", "NOTHING_TO_DO", "BLOCKED"],
                "description": (
                    "PROGRESS: you resolved findings and opened a PR. "
                    "NOTHING_TO_DO: the queue was empty. "
                    "BLOCKED: you could not run the loop."
                ),
            },
            # No pr_number here on purpose: the report carries one, but
            # report.py derives it from pr_numbers for the logfmt line
            # and the lockfile check. Declaring it invited a null scalar
            # beside a populated list, and additionalProperties:False
            # now makes that shape unsendable rather than discouraged.
            "pr_numbers": {
                "type": "array",
                "items": {"type": "integer"},
                "description": (
                    "Every PR you opened, one per cluster, bottom first. "
                    "Empty if you opened none."
                ),
            },
            "findings_resolved": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Each finding you resolved, as the id and a short label.",
            },
            "score_before": {"type": ["number", "null"]},
            "score_after": {"type": ["number", "null"]},
            "files_changed": {"type": "array", "items": {"type": "string"}},
            "deferred": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Findings you deliberately left, and why.",
            },
            "summary": {"type": "string"},
            "claims": {
                "type": "array",
                "description": (
                    "What you claim about your change, each proven by a command the runner "
                    "re-runs in its gate."
                ),
                "items": {
                    "type": "object",
                    "required": ["statement", "kind", "program"],
                    "additionalProperties": False,
                    "properties": {
                        "statement": {"type": "string"},
                        "kind": {"type": "string", "enum": ["unchanged", "improved", "other"]},
                        "program": {"type": "string", "description": "a Python 3 program; exit 0 means proven"},
                    },
                },
            },
        },
    },
}


class Audit:
    """Every tool decision, as JSONL. The denials are the interesting half:
    a denied push to main is the signal the policy is doing its job."""

    def __init__(self, path: Path | None):
        self.path = path
        self.allowed = 0
        self.denied: list[tuple[str, str, str]] = []
        # The call a stalled run stopped after: without it a timeout
        # reports that the run wedged but not where.
        self.last: tuple[float, str, str, bool] | None = None
        self._fh = path.open("a") if path else None

    def record(self, tool: str, detail: str, allow: bool, reason: str) -> None:
        self.last = (time.time(), tool, detail[:300], allow)
        if allow:
            self.allowed += 1
        else:
            self.denied.append((tool, detail, reason))
        if self._fh:
            self._fh.write(json.dumps({
                "ts": time.time(), "tool": tool, "detail": detail[:400],
                "allow": allow, "reason": reason,
            }) + "\n")
            self._fh.flush()

    def close(self) -> None:
        if self._fh:
            self._fh.close()


def make_hook(audit: Audit, *, runner_publishes: bool = False):
    async def pre_tool_use(input_data, tool_use_id, context):
        name = input_data.get("tool_name", "")
        payload = input_data.get("tool_input", {}) or {}
        decision = policy.check_tool(name, payload, runner_publishes=runner_publishes)
        detail = (
            str(payload.get("command", ""))
            if name == "Bash"
            else json.dumps({k: v for k, v in payload.items()
                             if k in ("file_path", "pattern", "url")})
        )
        audit.record(name, detail, decision.allow, decision.reason)
        if decision.allow:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"Refused by the pod's tool policy: {decision.reason}. "
                    "This is a hard boundary, not an obstacle to route "
                    "around. Continue within it, or report BLOCKED."
                ),
            }
        }

    return pre_tool_use


def build_prompt(args: argparse.Namespace) -> str:
    if args.source == "quality":
        return build_quality_prompt(args)
    return build_desloppify_prompt(args)


TS_GUIDANCE = {
    "dead-exports": (
        "Each finding is an export nothing imports. Remove the `export` keyword when the "
        "symbol is used inside its own file, and delete the declaration when it is not "
        "used at all. A dead re-export in a barrel is deleted from the barrel. Confirm one "
        "you doubt with `fallow dead-code --trace <file>:<export>` from `{project}`."
    ),
    "dead-files": (
        "Each finding is a file nothing reachable imports. Confirm with "
        "`fallow dead-code --trace <file>` from `{project}`, then delete it. Anything it was "
        "the only importer of may become dead too; leave that for a later night."
    ),
    "import-cycles": (
        "Break the one cycle listed, at its real edge: usually a type or constant that "
        "belongs in a module of its own, or an import that should point at a leaf rather "
        "than a barrel. Do not introduce a new cycle elsewhere to do it."
    ),
    "duplication": (
        "The listed block is duplicated across the files named. Extract it once, where the "
        "repo's conventions put shared logic (`src/client/services/` or "
        "`src/server/services/`), and call it from each copy. Do not merge code that only "
        "looks alike but means different things; if that is what you find, report BLOCKED "
        "and say so."
    ),
    "complexity": (
        "Reduce the complexity of the one function listed: extract well-named helpers, "
        "flatten nesting with early returns, replace branching on a type with a lookup. "
        "Behaviour must not change. The extracted helpers must not themselves be complex."
    ),
}

GO_GUIDANCE = {
    "dead-code": (
        "Each finding is code nothing uses: an unused function, method, type, field or "
        "constant, or a function unreachable from any `main` or test. The detectors only see "
        "this platform's default build, so first search the repository for the name: if a "
        "file with a `//go:build` line, a platform suffix (`_windows.go`, `_darwin.go`, ...), "
        "a `//go:linkname` or an `//export` mentions it, it is not dead; report BLOCKED. "
        "Otherwise delete it, and delete tests that exist only to exercise it. When you delete "
        "a whole file, keep any `init` function or package-level registration it holds. "
        "Anything it was the only user of may become dead too; delete that only if it is in a "
        "file you are already changing."
    ),
    "static-analysis": (
        "Each finding is a staticcheck report. Fix what it reports with the smallest change "
        "that keeps behaviour. If you are sure a finding is wrong, report BLOCKED and say "
        "why rather than working around it."
    ),
    "error-handling": (
        "`errorlint` findings: compare errors with `errors.Is` instead of `==`, and use "
        "`errors.As` instead of a type assertion or type switch on an error. Pass a pointer "
        "to `errors.As`. Do not change how errors are formatted with `fmt.Errorf`. "
        "`nilerr` findings return nil after an error was found. Read the callers and tests "
        "to decide what was intended: return the error when the function is plainly meant "
        "to fail. If ignoring the error is deliberate, report BLOCKED and say why rather "
        "than restructuring the code to hide it from the linter. If you cannot tell which "
        "was intended, report BLOCKED."
    ),
    "modernize": (
        "Each finding is an older idiom with a direct modern replacement (the `min`/`max` "
        "builtins, `slices` and `maps`, `range` over an int, `strings.Cut`, and so on). "
        "Apply the replacement the finding names. Do not change the `go` line in go.mod."
    ),
    "duplication": (
        "The listed block is duplicated across the files named. Extract it once, in the "
        "package that already owns that responsibility, and call it from each copy. Do not "
        "create a `util`, `common` or `helper` package for it, and do not export an "
        "identifier only so another package can share it. Do not merge code that only looks "
        "alike but means different things; if that is what you find, report BLOCKED and say "
        "so."
    ),
    "complexity": (
        "Reduce the complexity of the one function or block listed: return early instead "
        "of nesting, extract well-named helpers, and replace long `if`/`else` chains with a "
        "`switch` or a table. Behaviour must not change: a `break` that ends a loop from "
        "inside an `if` ends only the `switch` once that `if` becomes a `case`, and a `defer` "
        "moved into an extracted helper runs when the helper returns. The extracted helpers "
        "must not themselves be complex."
    ),
}


def _ts_verification(profile: repo_profile.Profile) -> str:
    where = profile.project_dir or "the repo root"
    checks = "\n".join(f"    {c}" for c in profile.checks) or "    (no checks configured)"
    setup = "".join(f"    {c:<44} # from {where}, once\n" for c in profile.setup)
    return _commit_first(
        f"these checks pass, run one at a time from the repo root:\n\n{checks}",
        f"""\
{setup}    yarn vitest related --run <changed files>    # from {where}""",
        profile.agent_notes + _evidence_section(profile))


def _evidence_section(profile: repo_profile.Profile) -> str:
    config = evidence.EvidenceConfig.from_profile(profile.evidence)
    if not config:
        return ""
    where = config.path(profile.project_dir)
    defaults = " and ".join(f"{v['name']} {v['width']}x{v['height']}" for v in evidence.DEFAULT_VIEWPORTS)
    ui = ", ".join(f"`{suffix}`" for suffix in evidence.UI_SUFFIXES)
    return f"""

## Before/after evidence

If your change touches anything a user sees, show it. In `{where}/` write:

- `seed.test.ts`: a test that creates exactly the data your change's pages need,
  run with `{config.seed_line()}`. It writes the users it made, as
  {{"name": id}}, to the file `${evidence.USERS_ENV}` names;
- `scenarios.json`: the pages to show and as whom, e.g.
  `[{{"name": "tutor-dashboard", "path": "/tutor", "user": "tutor"}}]`
  ({defaults} unless you list `viewports`).

If your change touches UI files ({ui}) but nothing a user sees, such as
removing unused exports or types, write only `scenarios.json` as
`{{"not_visible": "<why nothing a user sees changes>"}}`. Your reason goes in the
PR for a reviewer to check, so make it specific. A UI change with neither
scenarios nor a reason is marked unverified in the PR.

Run `quality-evidence-preview` to seed and render them on your change, then
look at the screenshots it lists. Refine the seed until each page shows the
state your change affects, not an empty page, an onboarding screen or a
modal. Render every page your change touches. The runner seeds and renders
the same scenarios without your change and with it: a page your change
breaks, or a console error or failed request it adds, is refused. The PR
shows the before, after and diff images, and lists the UI files you changed
beside the pages you rendered.

That directory is never committed: it is ignored, the runner moves it out
before its checks, and a commit that includes it is refused. Your own type
and lint checks do see it, so keep the seed type-correct rather than changing
app code to satisfy it.
{chr(10) + config.agent_notes if config.agent_notes else ""}"""


def _go_verification(profile: repo_profile.Profile) -> str:
    where = f"`{profile.project_dir}`" if profile.project_dir else "the repo root"
    checks = "".join(f"    {c:<44} # from the repo root\n" for c in profile.checks)
    setup = "".join(f"    {c:<44} # once, before the tests\n" for c in profile.setup)
    notes = f"""\
The Go commands run from {where}. golangci-lint is the detector that reported
the findings, so it also tells you whether they are gone."""
    if profile.agent_notes:
        notes += "\n\n" + profile.agent_notes
    return _commit_first(
        f"""\
these pass:

{checks}    gofmt -d <changed files>             # must change nothing you wrote
    go build ./... && go vet ./...
    golangci-lint run -c {gate.GOLANGCI_CONFIG} ./...""",
        f"{setup}    go test -vet=off -race ./...",
        notes)


def _commit_first(before_commit: str, tests: str, notes: str) -> str:
    return f"""\
Commit as soon as the change is made and {before_commit}

Then run the tests and fix what they find, folding each fix into the same
commit with `git commit --amend --no-edit`:

{tests}

Your run has a time limit. When it ends, the runner judges whatever is
committed, and an uncommitted change is thrown away however close it was.
The runner also runs the related tests itself, so a commit you could not
finish testing is still checked.

{notes}"""


GUIDANCE = {"ts": TS_GUIDANCE, "go": GO_GUIDANCE}
VERIFICATION = {"ts": _ts_verification, "go": _go_verification}


def build_quality_prompt(args: argparse.Namespace) -> str:
    task = json.loads(Path(args.task).read_text())
    listing = "\n".join(
        f"- `{f['path']}{':' + str(f['line']) if f.get('line') else ''}` - {f['message']}"
        for f in task["findings"])
    profile = repo_profile.load()
    guidance = GUIDANCE[profile.lang].get(task["category"], "").format(project=profile.project)
    rules = "\n".join(f"- {rule}" for rule in gate.describe_rules(profile.project, profile.lang,
                                                                    profile.checks))
    return f"""\
You are fixing a specific set of findings in {args.repo}, checked out at
{args.dir} on branch `{args.branch}`.

## The task

Category: `{task["category"]}`. A detector reported each of these, and
fixing exactly these is the whole job:

{listing}

{guidance}

Do not fix anything else you notice, however tempting. Unrelated changes
make this PR harder to judge and are rejected.

## Rules that the runner checks after you

When you finish, the runner checks your commit and discards it unless:

{rules}

Do not add comments explaining the change; the PR body does that.

Follow the repository's own CLAUDE.md conventions.

## Commit first, then verify

{VERIFICATION[profile.lang](profile)}

## Shell calls

{policy.SHELL_CONTRACT}

## Finishing

Leave exactly one commit on `{args.branch}`, with a one-line message
saying what changed. Do not push, and do not use `gh` at all: the runner opens the PR
after its checks pass. Leave `pr_numbers` empty in your report.

Report PROGRESS when the commit is made, BLOCKED if you could not fix the
findings without breaking the rules above (say which), and NOTHING_TO_DO
if they turn out already fixed.

## Prove your work

The PR says only what you prove. List each thing you claim about your change in
`claims`: a statement, a kind, and a Python 3 program that proves it. The
runner writes each program to a file and runs it with `python3` from the
repository root, in its gate. If any claim is not proven, or you prove nothing,
there is no PR.

A claim is proven only when:
1. its program asserts: exit 0 means the claim holds, any other exit that it
   does not. A program that only prints something proves nothing;
2. the runner's own run of it exits 0, within {proofs.PROOF_TIMEOUT_S} seconds,
   with no credentials, and leaves the tree exactly as it found it (write
   scratch files under /tmp). The program may run anything through
   `subprocess`: the build, a test, `go run`, `node`, `diff`;
3. it is the right kind:
   - `unchanged`: this behaves, outputs or exposes the same as before. Compare
     the base with your change: a checkout of the base is at the path in the
     `{proofs.BASE_ENV}` environment variable (set for you now, and by the
     runner in its gate);
   - `improved`: a measure got better. Measure it on both `{proofs.BASE_ENV}`
     and your change, and assert yours is better;
   - `other`: anything else, held to rules 1 and 2.

Do not claim what the runner already checks: that the findings are gone,
that the diff stays in scope, that the checks and tests pass. Write each
program to a file under /tmp and run it with `python3` yourself before you
finish; claim nothing you have not seen pass.
"""


def build_desloppify_prompt(args: argparse.Namespace) -> str:
    return f"""\
You are running desloppify against `{PROJECT_PATH}` in {args.repo}, checked
out at {args.dir} on branch `{args.branch}`.

This is a monorepo. Scan ONLY `{PROJECT_PATH}` — scanning the repository
root mixes state across unrelated projects and produces unreliable results.

## State

desloppify's state lives at {args.state_dir}, symlinked into the clone as
`.desloppify`. It persists across runs, so the queue you see is a
continuation of previous sessions, not a fresh start. Do not delete it.

## The loop

    desloppify scan --path {PROJECT_PATH}    # only if the queue is empty or stale
    desloppify next                          # what to fix now
    # ... fix it in code ...
    desloppify resolve <id> ...              # exactly as `next` prints it
    desloppify next                          # again

Follow the scan output's INSTRUCTIONS FOR AGENTS. Don't substitute your own
analysis for the queue, and don't rescan mid-queue.

Do large refactors and small fixes with equal energy. Fix things properly,
not minimally. But stop when you have a coherent batch — you have a budget,
and a reviewable PR beats an exhaustive one.

## Shell calls

{policy.SHELL_CONTRACT}

Denied calls still consume turns, and turns are the budget that runs out
first: the 2026-11-10 run spent 34 turns on refused compounds and was
then killed by max_turns six seconds before finishing.

## Committing

You are on `{args.branch}`, the top of a gh-stack whose trunk is
`{args.integration_branch}`. Open one PR per cluster rather than one for
everything: a cluster is one systemic change, which is the unit a reviewer
can hold in their head. Twenty mixed fixes in one diff is not.

    desloppify plan cluster list          # what clusters exist
    desloppify plan queue --cluster NAME  # the findings in one

Work a cluster to completion, then commit it alone. For the next cluster:

    gh stack add {args.branch}-<cluster-slug>

which branches from the one you are on, so the chain stays in order.
Keep that exact prefix: the runner verifies your PRs by searching for
branches that extend `{args.branch}`, and a branch named anything else
is invisible to it. A run killed before its bookkeeping then reports
work it actually did as lost.
When you are done with all of them, once:

    gh stack submit

That pushes every branch and opens or updates every PR in one call. Do
not use `gh pr create` -- a PR made that way is not part of the stack,
so nothing retargets it when the PR below it merges, and GitHub will not
let it merge once its base closes.

If you amend or add commits after submitting, push them with:

    gh stack sync

which fetches, cascade-rebases the stack onto its updated parents, and
pushes every branch atomically. `git push` is not available to you --
these two are the only ways work reaches the remote.

If `gh stack sync` hits a rebase conflict it restores every branch and
stops. You cannot resolve that yourself: `gh stack rebase` and
`git rebase --continue` are both refused, deliberately. Report BLOCKED
and name the branches that conflicted, so a human can untangle it.

These open as drafts, deliberately. A non-interactive terminal -- which
this pod is -- makes `gh stack submit` behave as `--auto`, and with
`--auto` new PRs are created as drafts unless `--open` is passed. Do not
pass `--open`; the policy refuses it. A reviewer marks each one ready,
and nothing merges from a draft, which is the point: overnight work
waits for a human to read it.

Title each PR after its cluster. The body should say what findings it
resolved, what the score did, and anything deliberately deferred.
The runner adds the scorecard after you finish; do not edit its marked section.

A cluster of hundreds of items is not reviewable. Carve off a coherent
subset, say in the body which part you took, and leave the rest queued.

## Tests

Postgres, Redis and Hasura run beside you in this pod, on the ports
`src/tests/.envs/.env.test.local` names.

Do not run `yarn test`. It is `test:setup && vitest`, and `test:setup`
begins with `test:containers-up`, which calls `docker compose` - there is
no Docker here, so the chain short-circuits before vitest ever starts.
Run the two steps that work, skipping only the compose one:

    yarn test:db:migrate    # sequelize, against the Postgres beside you
    yarn vitest --run

The migration is not optional: the database starts empty, and a suite run
against an unmigrated one fails in a way that reads as a broken refactor.

A refactor verified only by typecheck and lint has not been verified:
neither catches a behavioural regression, which is most of what a
refactor can break.

## Dependencies

If you change `package.json`, run `yarn install` afterwards and commit the
resulting `yarn.lock`. CI runs `yarn --immutable`, which fails the whole
build - before any linting or typechecking - if the lockfile does not
match. Verifying with a `node_modules` installed before your edit proves
nothing about it.

Treat a "zero importers" finding on a dependency with suspicion: a
package with no imports in `src` may still be a peer dependency that
something else requires. `grep <name> yarn.lock` before removing it.

## Boundaries

`{args.integration_branch}` is the ONLY branch you may target. main is off
limits — not by convention, by policy: pushes to it, PRs against it, and
changes to its protection are all refused before they execute. Do not try
to work around a refusal. If something genuinely requires crossing that
line, stop and report BLOCKED with the reason.

Do not merge your own PR. The runner decides that after its own checks.

Report your result as the structured output you have been given.
"""


async def run(args: argparse.Namespace) -> int:
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        print("FATAL: CLAUDE_CODE_OAUTH_TOKEN is not set "
              "(generate one with `claude setup-token`)", file=sys.stderr)
        return 2
    if not os.environ.get("GH_TOKEN"):
        print("FATAL: GH_TOKEN is not set", file=sys.stderr)
        return 2

    audit = Audit(Path(args.audit) if args.audit else None)

    options = ClaudeAgentOptions(
        model=args.model,
        fallback_model=args.fallback_model,
        cwd=args.dir,
        # desloppify's state lives outside the clone so it survives the
        # reset between runs, and the agent reads it through a symlink.
        add_dirs=[args.dir, args.state_dir],
        # The PreToolUse hook decides every call, so the CLI's approval
        # prompt is a second gate with no approver behind it: three runs
        # died on "This command requires approval" for commands the
        # policy had already allowed. acceptEdits does not help, because
        # it auto-approves edits and still prompts for Bash.
        #
        # This turns off that prompt, not the boundary. Measured under
        # bypassPermissions: the hook saw every call, and a command the
        # policy refuses was still refused.
        permission_mode="bypassPermissions",
        setting_sources=[],
        hooks={"PreToolUse": [HookMatcher(
            matcher=None,
            hooks=[make_hook(audit, runner_publishes=args.source == "quality")])]},
        output_format=REPORT_SCHEMA,
        max_budget_usd=args.max_cost,
        max_turns=args.max_turns,
        env={"GH_TOKEN": os.environ["GH_TOKEN"]},
    )

    started = time.monotonic()
    result: ResultMessage | None = None
    rate_limit = None
    timed_out = False

    async def drive(client):
        nonlocal result, rate_limit
        await client.query(build_prompt(args))
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage) and args.verbose:
                for block in message.content:
                    if isinstance(block, TextBlock):
                        print(block.text, flush=True)
                    elif isinstance(block, ToolUseBlock):
                        detail = block.input.get("command", "") if block.name == "Bash" else ""
                        print(f"  [{block.name}] {str(detail)[:120]}", flush=True)
            elif isinstance(message, SystemMessage):
                if "rate_limit" in str(getattr(message, "subtype", "")):
                    rate_limit = getattr(message, "data", None)
            elif isinstance(message, ResultMessage):
                result = message

    # A run that is blocked rather than working hits neither max_turns nor
    # max_budget_usd: the first one to stall sat idle for eleven hours
    # with no further tool calls. This is the only bound on wall clock.
    async with ClaudeSDKClient(options=options) as client:
        try:
            await asyncio.wait_for(drive(client), timeout=args.timeout)
        except asyncio.TimeoutError:
            timed_out = True
            print(f"TIMEOUT after {args.timeout}s - no result", file=sys.stderr)

    audit.close()
    payload = (result.structured_output if result and result.structured_output else {}) or {}

    # Why it stalled, not just that it did. The last decision the hook
    # recorded is the call the run stopped after, and the gap between
    # that and the timeout is how long it sat there.
    stalled_after = None
    if audit.last is not None:
        ts, tool, detail, allowed = audit.last
        stalled_after = {
            "tool": tool,
            "detail": detail,
            "allowed": allowed,
            "idle_s": round(time.time() - ts, 1),
            "at": time.strftime("%H:%M:%S", time.localtime(ts)),
        }

    if timed_out:
        where = ""
        if stalled_after:
            where = (f" - last tool call was {stalled_after['tool']} at "
                     f"{stalled_after['at']}, idle {stalled_after['idle_s']}s "
                     f"since: {stalled_after['detail'][:120]}")
        payload = {**payload, "outcome": "BLOCKED",
                   "summary": f"timed out after {args.timeout}s{where}"}
        print(f"TIMEOUT{where}", file=sys.stderr)

    # When the run ends without a PR in its own report — killed, timed
    # out, or errored — ask GitHub before believing it. One listing call
    # separates "did no work" from "did the work and died before the
    # bookkeeping", which need opposite responses from whoever reads the
    # morning report. The wiring lives in report.py where the tests
    # reach it without the SDK.
    # Normalize before asking whether a PR is named: a raw truthiness
    # test on pr_numbers treated a list of nulls as work reported and
    # skipped the GitHub lookup entirely.
    payload = report_mod.normalize_pr_fields(payload)
    found: list[int] = []
    if not payload.get("pr_numbers"):
        found = report_mod.prs_for_run(args.repo, args.branch)
    payload, pr_verified = report_mod.apply_pr_verification(payload, found)
    if pr_verified:
        listed = ", ".join(f"#{n}" for n in found)
        noun = "PR" if len(found) == 1 else "PRs"
        print(f"VERIFIED: {noun} {listed} open on GitHub for "
              f"{args.branch}; overriding the self-reported outcome",
              file=sys.stderr)

    report = {
        "repo": args.repo,
        "timed_out": timed_out,
        # One of: completed, timeout, max_turns, budget, api_error,
        # no_result. A BLOCKED run is not self-explaining otherwise.
        "stop_reason": (
            "timeout" if timed_out
            else (result.terminal_reason or "completed") if result and not result.is_error
            else f"api_error_{result.api_error_status}" if result and result.api_error_status
            else "error" if result
            else "no_result"
        ),
        "stalled_after": stalled_after,
        "project": PROJECT_PATH,
        "branch": args.branch,
        "outcome": payload.get("outcome", "BLOCKED"),
        "pr_number": payload.get("pr_number"),
        "pr_numbers": payload.get("pr_numbers", []),
        "elapsed_s": round(time.monotonic() - started, 1),
        "cost_usd": result.total_cost_usd if result else None,
        "turns": result.num_turns if result else None,
        "is_error": result.is_error if result else True,
        "terminal_reason": result.terminal_reason if result else None,
        "tools_allowed": audit.allowed,
        "tools_denied": len(audit.denied),
        "denials": [{"tool": t, "detail": d[:200], "reason": r}
                    for t, d, r in audit.denied],
        "pr_verified": pr_verified,
        "rate_limit": rate_limit,
        "output": payload,
    }
    print(json.dumps(report, indent=2))
    # A verified PR is a successful run whatever killed the agent after
    # the create: the work the pipeline exists for is on GitHub.
    return 0 if (result and not result.is_error) or pr_verified else 1


def main() -> int:
    p = argparse.ArgumentParser(description="Run one agent session on projects/webapp.")
    p.add_argument("--source", choices=("desloppify", "quality"),
                   default=os.environ.get("DESLOP_SOURCE", "desloppify"))
    p.add_argument("--task", help="the quality source's task.json")
    p.add_argument("--repo", default=os.environ.get("DESLOP_REPO", "schoolhouse-world/app"))
    p.add_argument("--dir", required=True)
    p.add_argument("--branch", required=True)
    p.add_argument("--integration-branch",
                   default=os.environ.get("DESLOP_INTEGRATION_BRANCH",
                                          "chris-agentic-looping"))
    p.add_argument("--state-dir", required=True)
    p.add_argument("--model", default=os.environ.get("DESLOP_MODEL", "claude-opus-5"))
    p.add_argument("--fallback-model", default=os.environ.get("DESLOP_MODEL_FALLBACK", "sonnet"))
    p.add_argument("--max-cost", type=float,
                   default=float(os.environ.get("DESLOP_MAX_COST_USD", "25.0")))
    p.add_argument("--max-turns", type=int,
                   default=int(os.environ.get("DESLOP_MAX_TURNS", "400")))
    p.add_argument("--timeout", type=float,
                   default=float(os.environ.get("DESLOP_TIMEOUT_S", "7200")),
                   help="wall-clock limit for the whole run, in seconds")
    p.add_argument("--audit", default=os.environ.get("DESLOP_AUDIT_LOG"))
    p.add_argument("--verbose", action="store_true")
    return asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
