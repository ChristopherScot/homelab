"""Every file the Dockerfile copies is under a path that rebuilds the image when it changes."""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
dockerfile = (ROOT / "desloppify-pod/Dockerfile").read_text().replace("\\\n", " ")
workflow = (ROOT / ".github/workflows/desloppify-image.yml").read_text()

def github_glob(pattern: str) -> re.Pattern:
    """A path filter as GitHub reads it: `**` crosses directories, `*` and `?` do not."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out)


assert github_glob("desloppify-pod/*.py").fullmatch("desloppify-pod/run.py")
assert not github_glob("desloppify-pod/*.py").fullmatch("desloppify-pod/lib/x.py"), \
    "GitHub's `*` stops at `/`, so a nested file needs its own `/**` pattern"
assert github_glob("desloppify-pod/prompts/**").fullmatch("desloppify-pod/prompts/guidance/ts/x.md")

sources = []
for line in dockerfile.splitlines():
    if line.startswith("COPY "):
        args = [a for a in line.split()[1:] if not a.startswith("--")]
        sources += args[:-1]


def section(name: str) -> list[str]:
    block = workflow.split(f"  {name}:", 1)[1]
    paths = block.split("paths:", 1)[1]
    found = []
    for line in paths.splitlines()[1:]:
        match = re.match(r"\s+- '([^']+)'", line)
        if not match:
            break
        found.append(match.group(1))
    return found


failed = False
for trigger in ("push", "pull_request"):
    patterns = section(trigger)
    for source in sources:
        files = [p.relative_to(ROOT).as_posix() for p in (ROOT / source).rglob("*") if p.is_file()] \
            if (ROOT / source).is_dir() else [source]
        for f in files:
            if not any(github_glob(p).fullmatch(f) for p in patterns):
                print(f"FAIL: {f} is copied into the image, but changing it does not rebuild it ({trigger})")
                failed = True
if failed:
    sys.exit(1)
print(f"test-image-paths: all {len(sources)} copied sources rebuild the image on push and pull_request")
