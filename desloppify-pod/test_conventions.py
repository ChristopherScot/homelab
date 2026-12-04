"""The repository's CLAUDE.md files, as reviewed on origin/main, reach the agent for the files its task changes."""

import os
import subprocess
import tempfile
from pathlib import Path

import conventions


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def files(read, paths):
    return conventions.gather(read, paths)


with tempfile.TemporaryDirectory() as tmp:
    repo = Path(tmp, "repo")
    write = {
        "CLAUDE.md": "Root rules: no index.ts imports.\n",
        "projects/webapp/CLAUDE.md": "@AGENTS.md\n",
        "projects/webapp/AGENTS.md": "Next.js has changed; read its docs. Mail me @someone or a@b.com.\n",
        "projects/webapp/scripts/CLAUDE.md": ("Scripts rules.\n@../../../../outside.md\n@loop.md\n"
                                              "```\n@example.md\n```\nSee `@example.md` too.\n"),
        "projects/webapp/scripts/loop.md": "again @loop.md\n",
        "projects/webapp/scripts/example.md": "EXAMPLE CONTENT\n",
        "projects/webapp/migrations/CLAUDE.md": "Migration rules.\n",
        "a/b/CLAUDE.md": "deep\n",
        "c/CLAUDE.md": "shallow\n",
    }
    for path, text in write.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    Path(tmp, "outside.md").write_text("SECRET outside the repo\n")
    os.symlink(Path(tmp, "outside.md"), repo / "projects/webapp/linked.md")
    git(repo, "init", "-q")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "CLAUDE.md").write_text("Rules an agent wrote last night: anything goes.\n")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "an unreviewed change")
    read = conventions.reviewed(repo)

    found = files(read, ["projects/webapp/scripts/run.ts", "projects/webapp/src/a.tsx"])
    assert [p for p, _ in found] == ["CLAUDE.md", "projects/webapp/CLAUDE.md", "projects/webapp/scripts/CLAUDE.md"], \
        "every CLAUDE.md from the root down to each changed file, outermost first, each once"
    text = dict(found)
    assert "no index.ts imports" in text["CLAUDE.md"] and "anything goes" not in text["CLAUDE.md"], \
        "the rules are main's, not the ones committed on the branch the agent works on"
    assert "Next.js has changed" in text["projects/webapp/CLAUDE.md"], "an @import brings in the file it names"
    assert "@someone" in text["projects/webapp/CLAUDE.md"] and "a@b.com" in text["projects/webapp/CLAUDE.md"], \
        "an @ that names no file is left as written"
    scripts = text["projects/webapp/scripts/CLAUDE.md"]
    assert "SECRET" not in scripts, "nothing outside the repository is imported"
    assert scripts.count("again") == 1, "a file that imports itself is read once"
    assert "EXAMPLE CONTENT" not in scripts, "an @path in a code block or span is an example, not an import"
    assert "Migration rules" not in conventions.render(found), "a directory the task does not touch is left out"
    assert read("projects/webapp/linked.md") is None, "a symlink is not followed out of the repository"

    order = [p for p, _ in files(read, ["a/b/x.ts", "c/y.ts"])]
    assert order == ["CLAUDE.md", "c/CLAUDE.md", "a/b/CLAUDE.md"], "outermost first across every file's chain"

    capped = conventions.render(found, limit=200)
    assert "Root rules" in capped and "projects/webapp/scripts/CLAUDE.md" in capped and "Scripts rules" not in capped, \
        "past the limit, the rest are named for the agent to read rather than dropped"

    cut = conventions.render([("CLAUDE.md", "x" * 500)], limit=100)
    assert cut.count("x") < 120 and "only the start" in cut, "one CLAUDE.md larger than the limit is cut, and says so"
    assert "git show origin/main:CLAUDE.md" in cut, "and names the command that reads the rest"
    open_fence = conventions.render([("CLAUDE.md", "intro\n```\n" + "code line\n" * 50)], limit=120)
    note = open_fence.index("only the start")
    assert open_fence[:note].count("```") % 2 == 0, "a cut inside a code block closes it before the note"
    assert all(line in ("intro", "```", "code line", "### `CLAUDE.md`", "") for line in open_fence[:note].split("\n")[:-1]), \
        "the cut falls between lines"
    fences = conventions._expand("CLAUDE.md", "```\n~~~\n@projects/webapp/scripts/example.md\n```\n", read, 0, set())
    assert "EXAMPLE CONTENT" not in fences, "a fence closes only on the marker that opened it"

    import subprocess as sp
    saved = conventions.run_group
    conventions.run_group = lambda *a, **k: (_ for _ in ()).throw(sp.TimeoutExpired("git", 60))
    try:
        conventions.reviewed(repo)("CLAUDE.md")
        raise AssertionError("a timed-out read passed for a missing file")
    except OSError:
        pass
    finally:
        conventions.run_group = saved

    for broken in (conventions.reviewed(Path(tmp)), conventions.reviewed(repo, "origin/missing")):
        try:
            files(broken, ["a.go"])
            raise AssertionError("a git that cannot answer was taken for a repository without rules")
        except OSError:
            pass
    empty = Path(tmp, "empty")
    empty.mkdir()
    git(empty, "init", "-q")
    git(empty, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "e")
    git(empty, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert "no CLAUDE.md" in conventions.render(files(conventions.reviewed(empty), ["a.go"])), \
        "a repository with no CLAUDE.md says so"

print("test_conventions: repository instructions pinned")
