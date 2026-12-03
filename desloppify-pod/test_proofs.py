"""Proven work: what counts as a proof, and that the runner, not the agent, decides."""

import subprocess
import tempfile
from pathlib import Path

import proofs


def claim(statement="output unchanged", kind="other", program="raise SystemExit(0)"):
    return proofs.Claim(statement, kind, program)


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                          cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


READS_BASE = 'import os, pathlib, sys\nbase = pathlib.Path(os.environ["QUALITY_BASE_DIR"])\n'
SAME_AS_BASE = READS_BASE + ('sys.exit(0 if (base / "out.txt").exists() and '
                             '(base / "out.txt").read_text() == pathlib.Path("out.txt").read_text() else 1)')

assert proofs.shape_problem(claim(program="")) == "it has no program"
assert proofs.shape_problem(claim(statement="")) == "it states nothing"
assert "not one of" in proofs.shape_problem(claim(kind="vibes"))

[loaded, malformed] = proofs.load({"output": {"claims": [
    {"statement": "  same   output ", "kind": "unchanged", "program": " x = 1 "}, "not an object"]}})
assert loaded == proofs.Claim("same output", "unchanged", "x = 1")
assert proofs.shape_problem(malformed) == "it states nothing", "a malformed entry is unprovable, not dropped"
assert proofs.load(None) == [] and proofs.load({"output": {"claims": "x"}}) == [proofs.Claim("", "", "")]

with tempfile.TemporaryDirectory() as tmp:
    repo, base = Path(tmp, "repo"), Path(tmp, "base")
    for d in (repo, base):
        d.mkdir()
        git(d, "init", "-q", "-b", "work")
    (base / "out.txt").write_text("same")
    (repo / "out.txt").write_text("same")
    (base / "size.txt").write_text("longer before the change")
    (repo / "size.txt").write_text("shorter")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "x")
    head = git(repo, "rev-parse", "HEAD")

    results = proofs.prove([
        claim("holds", program='import pathlib, sys\nsys.exit(0 if pathlib.Path("out.txt").exists() else 1)'),
        claim("false", program='import sys\nsys.exit(1)'),
        claim("same as base", kind="unchanged", program=SAME_AS_BASE),
        claim("never compares", kind="unchanged", program=READS_BASE + "sys.exit(0)"),
        claim("better than itself", kind="improved", program=READS_BASE + "sys.exit(0)"),
        claim("shorter than before", kind="improved",
              program=READS_BASE + 'sys.exit(0 if len(pathlib.Path("size.txt").read_text()) < '
                                   'len((base / "size.txt").read_text()) else 1)'),
        claim("scribbles", program='open("out.txt", "a").write("x")'),
        claim("amends", program='import subprocess\nsubprocess.run(["git", "-c", "user.email=a@b.invalid", '
                                '"-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "sneaky"], check=True)'),
        claim("stashes", program='import subprocess\nopen("new.txt", "w").write("x")\n'
                                 'subprocess.run(["git", "stash", "-q", "-u"], check=True)'),
        claim("needs a token", program='import os, sys\nsys.exit(0 if os.environ.get("GH_TOKEN") else 1)'),
    ], repo, base)
    by = {p.claim.statement: p for p in results}
    assert by["holds"].status == proofs.PROVEN
    assert by["false"].status == proofs.UNPROVEN and "exited 1" in by["false"].reason, \
        "the runner's run decides, not the agent's report"
    assert by["same as base"].proven, "a real comparison passes on the base and fails on an empty one"
    assert not by["never compares"].proven and "empty directory" in by["never compares"].reason, \
        "an unchanged claim that passes without the base never compared with it"
    assert not by["better than itself"].proven and "change itself" in by["better than itself"].reason
    assert by["shorter than before"].proven, "a real improvement passes on the base and fails against itself"
    for sneaky in ("scribbles", "amends", "stashes"):
        assert not by[sneaky].proven and by[sneaky].reason == "it changed the repository", sneaky
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "stash", "list") == "" \
        and git(repo, "status", "--porcelain") == "" and git(repo, "symbolic-ref", "HEAD") == "refs/heads/work", \
        "whatever a proof did to the repository is undone"
    assert not by["needs a token"].proven, "proofs run without the runner's credentials"

    saved = proofs.PROOF_TIMEOUT_S
    proofs.PROOF_TIMEOUT_S = 1
    try:
        [slow] = proofs.prove([claim("slow", program="import time\ntime.sleep(5)")], repo, base)
    finally:
        proofs.PROOF_TIMEOUT_S = saved
    assert slow.status == proofs.INCONCLUSIVE, "a proof that never finishes says nothing about the change"
    assert "did not finish" in proofs.inconclusive([slow]) and proofs.unproven([slow]) == []

    many = proofs.prove([claim(f"c{i}") for i in range(proofs.MAX_CLAIMS + 1)], repo, base)
    assert sum(p.proven for p in many) == proofs.MAX_CLAIMS and not many[-1].proven

assert proofs.unproven([]) == ["the agent proved nothing about its change: no claim came with a proof"], \
    "no proof, no PR"
mixed = [proofs.Proof(claim("a"), proofs.PROVEN, "ok"), proofs.Proof(claim("b"), proofs.UNPROVEN, "it exited 1")]
assert len(proofs.unproven(mixed)) == 1 and "b" in proofs.unproven(mixed)[0], "one unproven claim is enough"
assert proofs.unproven(mixed[:1]) == [] and proofs.inconclusive(mixed) is None

shown = proofs.render([{"statement": "**3 of 3** @someone", "kind": "other", "program": "print('```')"}])
assert "- **\\*\\*3 of 3\\*\\*" in shown and "@someone" not in shown, \
    "the agent's statement cannot render as markup or mention anyone"
assert "````python" in shown, "the program's own backticks cannot close its code block"
assert proofs.render([]) == "Nothing."
told = proofs.rules()
assert str(proofs.MAX_CLAIMS) in told and proofs.BASE_ENV in told and str(proofs.PROOF_TIMEOUT_S) in told \
    and all(f"`{k}`" in told for k in proofs.KINDS), "the agent is told every limit the gate enforces"

print("test_proofs: proven work pinned")
