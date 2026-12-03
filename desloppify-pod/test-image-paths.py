"""Every file the Dockerfile copies is under a path that rebuilds the image when it changes."""

import fnmatch
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
dockerfile = (ROOT / "desloppify-pod/Dockerfile").read_text().replace("\\\n", " ")
workflow = (ROOT / ".github/workflows/desloppify-image.yml").read_text()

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
            if not any(fnmatch.fnmatch(f, p) for p in patterns):
                print(f"FAIL: {f} is copied into the image, but changing it does not rebuild it ({trigger})")
                failed = True
if failed:
    sys.exit(1)
print(f"test-image-paths: all {len(sources)} copied sources rebuild the image on push and pull_request")
