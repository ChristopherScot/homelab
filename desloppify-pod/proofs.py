"""The agent's proven claims: the only thing it may say about its change in the PR.

rules() is what counts as proven, rendered from the constants the gate enforces;
the agent's prompt embeds it, so the agent is told exactly what the gate checks.
A change with no claim, or with any claim that is not proven, gets no PR.

Known limits: a proof program runs as the runner, so it can read what the runner
can (the mounted secrets included) and reach the network; the tree check sees
tracked and untracked files, HEAD, the branch and the stash, but not files git
ignores, such as node_modules or build caches.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from procs import run_group, scrubbed_env
from untrusted import as_code_block, as_text

KINDS = ("unchanged", "improved", "other")
BASE_ENV = "QUALITY_BASE_DIR"
PROOF_TIMEOUT_S = 300
MAX_CLAIMS = 10
PROVEN, UNPROVEN, INCONCLUSIVE = "proven", "unproven", "inconclusive"


@dataclass(frozen=True)
class Claim:
    statement: str
    kind: str
    program: str


@dataclass(frozen=True)
class Proof:
    claim: Claim
    status: str
    reason: str

    @property
    def proven(self) -> bool:
        return self.status == PROVEN

    def to_dict(self) -> dict:
        return {"statement": self.claim.statement, "kind": self.claim.kind,
                "program": self.claim.program, "status": self.status, "reason": self.reason}


def rules() -> str:
    """What counts as proven, as the agent is told it and the gate below enforces it."""
    return f"""\
A claim is proven only when all of these hold:
1. it comes with one Python 3 program, which the runner writes to a file and
   runs with `python3` from the repository root;
2. the runner's own run of it, in its gate, exits 0 within {PROOF_TIMEOUT_S} seconds, with
   no credentials, and leaves the repository exactly as it found it: the same
   files, the same HEAD, branch and stash (write scratch files under /tmp).
   Exit 0 is all the runner can see, so make the program exit non-zero
   whenever the claim does not hold;
3. it is the right kind, which the runner tests by running it again:
   - `unchanged`: this behaves, outputs or exposes the same as before. A
     checkout of the base is at the path in the `{BASE_ENV}` environment
     variable; compare it with the change. The runner also runs the program
     with `{BASE_ENV}` pointing at an empty directory, and it must fail there;
   - `improved`: a measure got better. Measure it on `{BASE_ENV}` and on the
     change, and assert the change is better. The runner also runs it with
     `{BASE_ENV}` pointing at the change itself, and it must fail there;
   - `other`: anything else, held to rules 1 and 2;
4. there are at most {MAX_CLAIMS} claims.

Advice, which the runner does not check: use the highest-fidelity check there
is, running the real thing rather than reading the source. A program may run
anything through `subprocess`: the project's test runner, the build, `go run`,
`node`, `diff`. Both sides use the change's installed dependencies (node_modules,
the module cache), so a comparison says nothing about a dependency change.

Do not claim what the runner already checks: that the findings are gone,
that the diff stays in scope, that the checks and tests pass. If any claim is not proven, or there is none, there is no PR."""


def load(report: dict | None) -> list[Claim]:
    """The claims in the agent's report; a malformed entry becomes an empty claim, which is unprovable."""
    raw = ((report or {}).get("output") or {}).get("claims") or []
    if not isinstance(raw, list):
        return [Claim("", "", "")]
    claims = []
    for item in raw:
        item = item if isinstance(item, dict) else {}
        claims.append(Claim(statement=" ".join(str(item.get("statement", "")).split()),
                            kind=str(item.get("kind", "")), program=str(item.get("program", "")).strip()))
    return claims


def shape_problem(claim: Claim) -> str | None:
    """Why this claim cannot be proven whatever its program does, or None."""
    if not claim.statement:
        return "it states nothing"
    if not claim.program:
        return "it has no program"
    if claim.kind not in KINDS:
        return f"its kind {claim.kind!r} is not one of {', '.join(KINDS)}"
    return None


@dataclass(frozen=True)
class _RepoState:
    head: str
    branch: str
    stashes: int
    files: str


def _state(repo: Path) -> _RepoState:
    def git(*args: str) -> str:
        return run_group(["git", *args], 60, cwd=repo).stdout.strip()
    return _RepoState(head=git("rev-parse", "HEAD"), branch=git("symbolic-ref", "-q", "HEAD"),
                      stashes=len(git("stash", "list").splitlines()),
                      files=git("status", "--porcelain", "--untracked-files=all"))


def _restore(repo: Path, before: _RepoState, after: _RepoState) -> None:
    def git(*args: str) -> None:
        run_group(["git", *args], 60, cwd=repo)
    for _ in range(max(after.stashes - before.stashes, 0)):
        git("stash", "drop", "-q")
    if before.branch:
        git("checkout", "-qf", before.branch.removeprefix("refs/heads/"))
    git("reset", "-q", "--hard", before.head)
    git("clean", "-qfd")


def _run(claim: Claim, repo: Path, base: Path) -> tuple[int | None, str]:
    """(exit code, last lines of output), or (None, why) when it did not finish."""
    with tempfile.TemporaryDirectory() as scratch:
        program = Path(scratch, "proof.py")
        program.write_text(claim.program)
        try:
            ran = run_group(["python3", str(program)], PROOF_TIMEOUT_S, cwd=repo,
                            env={**scrubbed_env(), BASE_ENV: str(base)})
        except (subprocess.TimeoutExpired, OSError) as exc:
            return None, f"it did not finish: {type(exc).__name__}"
    return ran.returncode, " | ".join((ran.stdout + ran.stderr).strip().splitlines()[-3:])[:300]


def _saboteur_base(claim: Claim, repo: Path, empty: Path) -> tuple[Path, str] | None:
    """The wrong base a claim of this kind must fail against, and what it means if it does not."""
    if claim.kind == "unchanged":
        return empty, "it passes with an empty directory as the base, so it never compared with the base"
    if claim.kind == "improved":
        return repo, "it passes with the change itself as the base, so it never compared with the base"
    return None


def _prove_one(claim: Claim, repo: Path, base: Path, empty: Path) -> Proof:
    problem = shape_problem(claim)
    if problem:
        return Proof(claim, UNPROVEN, problem)
    runs: list[tuple[Path, str | None]] = [(base, None)]
    saboteur = _saboteur_base(claim, repo, empty)
    if saboteur:
        runs.append(saboteur)
    for side, if_it_passes in runs:
        before = _state(repo)
        code, output = _run(claim, repo, side)
        after = _state(repo)
        if after != before:
            _restore(repo, before, after)
            return Proof(claim, UNPROVEN, "it changed the repository")
        if code is None:
            return Proof(claim, INCONCLUSIVE, output)
        if if_it_passes is None and code != 0:
            return Proof(claim, UNPROVEN, f"it exited {code}: {output}")
        if if_it_passes is not None and code == 0:
            return Proof(claim, UNPROVEN, if_it_passes)
    return Proof(claim, PROVEN, "the runner ran it against this change and it exited 0"
                 + ("; against the wrong base it failed" if saboteur else ""))


def prove(claims: list[Claim], repo: Path, base_dir: Path) -> list[Proof]:
    """Run every claim's program as the runner, and say which are proven."""
    with tempfile.TemporaryDirectory() as empty:
        proofs = [_prove_one(claim, repo, base_dir, Path(empty)) for claim in claims[:MAX_CLAIMS]]
    return proofs + [Proof(c, UNPROVEN, f"more than {MAX_CLAIMS} claims") for c in claims[MAX_CLAIMS:]]


def inconclusive(proofs: list[Proof]) -> str | None:
    """Why the proofs say nothing either way, as when one never finished, or None."""
    stuck = [p for p in proofs if p.status == INCONCLUSIVE]
    return f"a proof did not finish ({stuck[0].reason}): {stuck[0].claim.statement[:200]}" if stuck else None


def unproven(proofs: list[Proof]) -> list[str]:
    """Why there is no PR: no claim at all, or a claim that is not proven."""
    if not proofs:
        return ["the agent proved nothing about its change: no claim came with a proof"]
    return [f"the agent's claim is not proven ({p.reason}): {p.claim.statement[:200]}"
            for p in proofs if p.status == UNPROVEN]


def render(proofs: list[dict]) -> str:
    """The PR's account of the change: each proven claim, with the program the runner ran."""
    if not proofs:
        return "Nothing."
    lines = ["Each claim below is backed by a program the runner ran against this change: it exited 0, "
             "and for `unchanged` and `improved` claims it also failed against the wrong base.", ""]
    for p in proofs:
        lines += [f"- **{as_text(p['statement'])}** ({p['kind']})", "",
                  *("  " + line for line in as_code_block(p["program"], "python")), ""]
    return "\n".join(lines).strip()
