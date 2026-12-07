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

import conventions  # noqa: E402
import evidence  # noqa: E402
import gate  # noqa: E402
import repo_profile  # noqa: E402
import policy  # noqa: E402
import prompts  # noqa: E402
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
            "screens": {
                "type": "array",
                "description": "For each page you rendered, what you saw in its before, after and diff images.",
                "items": {
                    "type": "object",
                    "required": ["shot", "changed", "saw"],
                    "additionalProperties": False,
                    "properties": {
                        "shot": {"type": "string", "description": "the shot id the preview lists"},
                        "changed": {"type": "boolean", "description": "whether the page visibly changed"},
                        "saw": {"type": "string", "description": "what the page shows, and what changed"},
                    },
                },
            },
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
                        "kind": {"type": "string", "enum": list(proofs.KINDS)},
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


def _sections(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


def _ts_verification(profile: repo_profile.Profile) -> str:
    where = profile.project_dir or "the repo root"
    checks = [(c, "") for c in profile.checks] or [("(no checks configured)", "")]
    selection = (f"yarn vitest {gate.command(gate.VITEST_CHANGED)} {profile.tests_changed_since}"
                 if profile.tests_changed_since
                 else f"yarn vitest {gate.command(gate.VITEST_RELATED)} <changed files>")
    tests = [(c, f"from {where}, once") for c in profile.setup] + \
        ([("quality-ci-checks", "the rest of what CI checks on the pull request")]
         if profile.checks_after_setup else []) + \
        [(selection, f"from {where}")]
    return _sections(
        prompts.render("commit-first", checks_note=prompts.render("notes-ts"),
                       checks=prompts.commands(checks), tests=prompts.commands(tests)),
        profile.agent_notes, *_evidence_sections(profile))


def _evidence_sections(profile: repo_profile.Profile) -> list[str]:
    config = evidence.EvidenceConfig.from_profile(profile.evidence)
    if not config:
        return []
    return [prompts.render(
        "evidence", where=config.path(profile.project_dir), seed=config.seed_line(),
        users_env=evidence.USERS_ENV,
        defaults=" and ".join(f"{v['name']} {v['width']}x{v['height']}" for v in evidence.DEFAULT_VIEWPORTS),
        ui=", ".join(f"`{suffix}`" for suffix in evidence.UI_SUFFIXES)), config.agent_notes]


def _go_verification(profile: repo_profile.Profile) -> str:
    where = f"`{profile.project_dir}`" if profile.project_dir else "the repo root"
    checks = [(c, "from the repo root") for c in profile.checks] + [
        ("gofmt -d <changed files>", "must change nothing you wrote"),
        (" && ".join(gate.command(check) for check in gate.GO_CHECKS), ""),
        (f"golangci-lint run -c {gate.GOLANGCI_CONFIG} ./...", "")]
    tests = [(c, "once, before the tests") for c in profile.setup] + [(f"{gate.command(gate.GO_TEST)} ./...", "")]
    return _sections(
        prompts.render("commit-first", checks_note=prompts.render("notes-go", where=where),
                       checks=prompts.commands(checks), tests=prompts.commands(tests)),
        prompts.render("detector-go"), profile.agent_notes)


VERIFICATION = {"ts": _ts_verification, "go": _go_verification}


def _guidance(lang: str, category: str, project: str) -> str:
    return prompts.render(f"guidance/{lang}/{category}", {"project": project})


def build_quality_prompt(args: argparse.Namespace) -> str:
    task = json.loads(Path(args.task).read_text())
    listing = "\n".join(
        f"- `{f['path']}{':' + str(f['line']) if f.get('line') else ''}` - {f['message']}"
        for f in task["findings"])
    profile = repo_profile.load()
    rules = "\n".join(f"- {rule}" for rule in gate.describe_rules(profile.project, profile.lang,
                                                                    profile.checks))
    files = task.get("files") or [f["path"] for f in task["findings"]]
    return prompts.render(
        "quality", repo=args.repo, dir=args.dir, branch=args.branch, category=task["category"],
        listing=listing,
        conventions=conventions.render(conventions.gather(conventions.reviewed(Path(args.dir)), files)),
        reviewed=conventions.REVIEWED,
        guidance=_guidance(profile.lang, task["category"], profile.project),
        rules=rules, verification=VERIFICATION[profile.lang](profile),
        shell_contract=policy.SHELL_CONTRACT, base_env=proofs.BASE_ENV, proof_rules=proofs.rules())


def build_desloppify_prompt(args: argparse.Namespace) -> str:
    return prompts.render(
        "desloppify", project=PROJECT_PATH, repo=args.repo, dir=args.dir, branch=args.branch,
        state_dir=args.state_dir, shell_contract=policy.SHELL_CONTRACT,
        integration_branch=args.integration_branch)


async def run(args: argparse.Namespace) -> int:
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        print("FATAL: CLAUDE_CODE_OAUTH_TOKEN is not set "
              "(generate one with `claude setup-token`)", file=sys.stderr)
        return 2
    if not os.environ.get("GH_TOKEN"):
        print("FATAL: GH_TOKEN is not set", file=sys.stderr)
        return 2

    try:
        prompt = build_prompt(args)
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"repo": args.repo, "branch": args.branch, "outcome": "BLOCKED",
                          "stop_reason": "prompt_error", "error": f"{type(exc).__name__}: {exc}",
                          "cost_usd": 0, "turns": 0, "elapsed_s": 0, "output": {}}, indent=2))
        return 1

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
        await client.query(prompt)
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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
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
    return p.parse_args(argv)


def main() -> int:
    return asyncio.run(run(parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
