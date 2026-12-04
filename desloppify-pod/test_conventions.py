"""The repository's CLAUDE.md files reach the agent for the files its task changes."""

import tempfile
from pathlib import Path

import conventions

with tempfile.TemporaryDirectory() as tmp:
    repo = Path(tmp, "repo")
    (repo / "projects/webapp/scripts").mkdir(parents=True)
    (repo / "projects/webapp/migrations").mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("Root rules: no index.ts imports.\n")
    (repo / "projects/webapp/CLAUDE.md").write_text("@AGENTS.md\n")
    (repo / "projects/webapp/AGENTS.md").write_text("Next.js has changed; read its docs. Mail me @someone.\n")
    (repo / "projects/webapp/scripts/CLAUDE.md").write_text("Scripts rules.\n")
    (repo / "projects/webapp/migrations/CLAUDE.md").write_text("Migration rules.\n")
    Path(tmp, "outside.md").write_text("SECRET outside the repo\n")
    (repo / "projects/webapp/scripts/loop.md").write_text("@loop.md again\n")
    (repo / "projects/webapp/scripts/CLAUDE.md").write_text("Scripts rules.\n@../../../../outside.md\n@loop.md\n")

    found = conventions.gather(repo, ["projects/webapp/scripts/run.ts", "projects/webapp/src/a.tsx"])
    paths = [p for p, _ in found]
    assert paths == ["CLAUDE.md", "projects/webapp/CLAUDE.md", "projects/webapp/scripts/CLAUDE.md"], \
        "every CLAUDE.md from the root down to each changed file, outermost first, each once"
    text = dict(found)
    assert "Next.js has changed" in text["projects/webapp/CLAUDE.md"], "an @import brings in the file it names"
    assert "@someone" in text["projects/webapp/CLAUDE.md"], "an @ that names no file is left as written"
    assert "SECRET" not in conventions.render(found), "nothing outside the repository is imported"
    assert text["projects/webapp/scripts/CLAUDE.md"].count("again") <= conventions.MAX_DEPTH + 1, \
        "a file that imports itself stops"
    assert "Migration rules" not in conventions.render(found), "a directory the task does not touch is left out"

    rendered = conventions.render(found)
    assert rendered.index("Root rules") < rendered.index("Scripts rules"), rendered
    assert "no CLAUDE.md" in conventions.render(conventions.gather(Path(tmp, "empty"), ["a.go"]))

print("test_conventions: repository instructions pinned")
