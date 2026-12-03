"""The agent's proven claims: the only thing it may say about its change in the PR.

A claim is proven only when all of these hold:
  1. it comes with one Python 3 program, run from the repository root;
  2. the program asserts: exit 0 means the claim holds, anything else that it does not;
  3. the runner ran it in the gate and it exited 0, within PROOF_TIMEOUT_S, with no
     credentials, leaving the tree unchanged;
  4. it is the right kind of proof for what it claims:
       unchanged - "this behaves / outputs / exposes the same as before": compares the
                   base and the change, so the program reads QUALITY_BASE_DIR;
       improved  - "this measure got better": measures both sides, so the program
                   reads QUALITY_BASE_DIR too;
       other     - anything else: rules 1 to 3.

What the runner already establishes itself (the findings are gone, the diff stays in
scope, the checks and tests pass) needs no claim. A change with no proven claim, or
with any claim that is not proven, is refused.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from evidence import as_code_block, as_text, scrubbed_env
from procs import run_group

KINDS = ("unchanged", "improved", "other")
COMPARES_WITH_BASE = ("unchanged", "improved")
BASE_ENV = "QUALITY_BASE_DIR"
PROOF_TIMEOUT_S = 300
MAX_CLAIMS = 10
USES_BASE = re.compile(r"\b" + BASE_ENV + r"\b")


@dataclass(frozen=True)
class Claim:
    statement: str
    kind: str
    program: str


@dataclass(frozen=True)
class Proof:
    claim: Claim
    proven: bool
    reason: str

    def to_dict(self) -> dict:
        return {"statement": self.claim.statement, "kind": self.claim.kind,
                "program": self.claim.program, "proven": self.proven, "reason": self.reason}


def load(report: dict | None) -> list[Claim]:
    """The claims in the agent's report, keeping only well-formed entries; a malformed one is unprovable."""
    raw = ((report or {}).get("output") or {}).get("claims") or []
    claims = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            claims.append(Claim(statement=" ".join(str(item.get("statement", "")).split()),
                                kind=str(item.get("kind", "")), program=str(item.get("program", "")).strip()))
    return claims


def shape_problem(claim: Claim) -> str | None:
    """Why this claim's proof cannot count whatever it prints, or None."""
    if not claim.statement:
        return "it states nothing"
    if not claim.program:
        return "it has no program"
    if claim.kind not in KINDS:
        return f"its kind {claim.kind!r} is not one of {', '.join(KINDS)}"
    if claim.kind in COMPARES_WITH_BASE and not USES_BASE.search(claim.program):
        return f"an {claim.kind!r} claim must compare with the base, and its program never reads {BASE_ENV}"
    return None


def _tree_state(repo: Path) -> str:
    return run_group(["git", "status", "--porcelain", "--untracked-files=all"], 60, cwd=repo).stdout


def _run_once(claim: Claim, repo: Path, env: dict[str, str]) -> str | None:
    """Why the runner's own run of this claim's program does not prove it, or None."""
    with tempfile.TemporaryDirectory() as scratch:
        program = Path(scratch, "proof.py")
        program.write_text(claim.program)
        try:
            ran = run_group(["python3", str(program)], PROOF_TIMEOUT_S, cwd=repo, env=env)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return f"it did not finish: {type(exc).__name__}"
    if ran.returncode != 0:
        tail = " | ".join((ran.stdout + ran.stderr).strip().splitlines()[-3:])
        return f"it exited {ran.returncode}: {tail}"[:400]
    return None


def prove(claims: list[Claim], repo: Path, base_dir: Path) -> list[Proof]:
    """Run every claim's program as the runner, and say which are proven."""
    proofs = []
    env = {**scrubbed_env(), BASE_ENV: str(base_dir)}
    for claim in claims[:MAX_CLAIMS]:
        problem = shape_problem(claim)
        if problem is None:
            before = _tree_state(repo)
            problem = _run_once(claim, repo, env)
            if _tree_state(repo) != before:
                run_group(["git", "checkout", "--", "."], 60, cwd=repo)
                run_group(["git", "clean", "-qfd"], 60, cwd=repo)
                problem = "it changed the tree"
        proofs.append(Proof(claim, problem is None, problem or "the runner ran it and it exited 0"))
    proofs += [Proof(c, False, f"more than {MAX_CLAIMS} claims") for c in claims[MAX_CLAIMS:]]
    return proofs


def problems(proofs: list[Proof]) -> list[str]:
    """What refuses the change: no proven claim at all, or any claim that is not proven."""
    if not proofs:
        return ["the agent proved nothing about its change: no claim came with a proof"]
    return [f"the agent's claim is not proven ({p.reason}): {p.claim.statement[:200]}"
            for p in proofs if not p.proven]


def render(proofs: list[dict]) -> str:
    """The PR's account of the change: each proven claim, with the program the runner ran."""
    lines = []
    for p in proofs:
        lines += [f"- **{as_text(p['statement'])}** ({p['kind']})", "",
                  *("  " + line for line in as_code_block(p["program"], "python")), ""]
    return "\n".join(lines).strip()
