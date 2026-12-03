"""Proven work: what counts as a proof, and that the runner, not the agent, decides."""

import subprocess
import tempfile
from pathlib import Path

import proofs


def claim(statement="output unchanged", kind="other", program="raise SystemExit(0)"):
    return proofs.Claim(statement, kind, program)


BASE_FILE = 'import os, pathlib, sys\nbase = pathlib.Path(os.environ["QUALITY_BASE_DIR"])\n'

assert proofs.shape_problem(claim(program="")) == "it has no program"
assert proofs.shape_problem(claim(statement="")) == "it states nothing"
assert "not one of" in proofs.shape_problem(claim(kind="vibes"))
assert "must compare with the base" in proofs.shape_problem(claim(kind="unchanged", program="import sys")), \
    "an unchanged claim that never looks at the base proves nothing about 'before'"
assert proofs.shape_problem(claim(kind="unchanged", program=BASE_FILE)) is None
assert proofs.shape_problem(claim(kind="improved", program=BASE_FILE)) is None

report = {"output": {"claims": [{"statement": "  same   output ", "kind": "unchanged", "program": " x = 1 "},
                                "not an object"]}}
[loaded] = proofs.load(report)
assert loaded == proofs.Claim("same output", "unchanged", "x = 1")
assert proofs.load(None) == [] and proofs.load({"output": {"claims": "x"}}) == []

with tempfile.TemporaryDirectory() as tmp:
    repo, base = Path(tmp, "repo"), Path(tmp, "base")
    for d in (repo, base):
        d.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    (base / "out.txt").write_text("old")
    (repo / "out.txt").write_text("new")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "x"],
                   cwd=repo, check=True)

    results = proofs.prove([
        claim("holds", program='import pathlib, sys\nsys.exit(0 if pathlib.Path("out.txt").exists() else 1)'),
        claim("false", program='import pathlib, sys\nsys.exit(0 if pathlib.Path("out.txt").read_text() == "old" else 1)'),
        claim("same as base", kind="unchanged",
              program=BASE_FILE + 'sys.exit(0 if (base / "out.txt").read_text() == pathlib.Path("out.txt").read_text() else 1)'),
        claim("base is there", kind="unchanged", program=BASE_FILE + 'sys.exit(0 if (base / "out.txt").exists() else 1)'),
        claim("scribbles", program='open("out.txt", "a").write("x")'),
        claim("needs a token", program='import os, sys\nsys.exit(0 if os.environ.get("GH_TOKEN") else 1)'),
        claim("crashes", program="raise RuntimeError('boom')"),
    ], repo, base)
    by = {p.claim.statement: p for p in results}
    assert by["holds"].proven
    assert not by["false"].proven and "exited 1" in by["false"].reason, \
        "the runner's run decides, not the agent's report"
    assert not by["same as base"].proven, "a comparison with the base that differs disproves the claim"
    assert by["base is there"].proven, "the runner gives the proof the base checkout"
    assert not by["scribbles"].proven and by["scribbles"].reason == "it changed the tree"
    assert (repo / "out.txt").read_text() == "new", "a proof that changes the tree is undone"
    assert not by["needs a token"].proven, "proofs run without the runner's credentials"
    assert not by["crashes"].proven and "boom" in by["crashes"].reason

    saved = proofs.PROOF_TIMEOUT_S
    proofs.PROOF_TIMEOUT_S = 1
    try:
        [slow] = proofs.prove([claim("slow", program='open("out.txt", "a").write("x")\nimport time\ntime.sleep(5)')],
                              repo, base)
    finally:
        proofs.PROOF_TIMEOUT_S = saved
    assert not slow.proven and slow.reason == "it changed the tree", \
        "a proof that changes the tree and then hangs is still caught, and undone"
    assert (repo / "out.txt").read_text() == "new"

    many = proofs.prove([claim(f"c{i}") for i in range(proofs.MAX_CLAIMS + 1)], repo, base)
    assert sum(p.proven for p in many) == proofs.MAX_CLAIMS and not many[-1].proven

assert proofs.problems([]) == ["the agent proved nothing about its change: no claim came with a proof"], \
    "no proof, no PR"
mixed = [proofs.Proof(claim("a"), True, "ok"), proofs.Proof(claim("b"), False, "it exited 1")]
assert len(proofs.problems(mixed)) == 1 and "b" in proofs.problems(mixed)[0], \
    "one unproven claim is enough to refuse"
assert proofs.problems(mixed[:1]) == []

shown = proofs.render([{"statement": "**3 of 3** @someone", "kind": "other",
                        "program": "print('```')", "proven": True, "reason": "ok"}])
assert "- **\\*\\*3 of 3\\*\\*" in shown and "@someone" not in shown, \
    "the agent's statement cannot render as markup or mention anyone"
assert "````python" in shown, "the program's own backticks cannot close its code block"

print("test_proofs: proven work pinned")
