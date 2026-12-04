"""The repository's own instructions for agents, gathered as Claude Code would for the files a task touches.

The agent runs with no setting sources, so the SDK loads no CLAUDE.md, and loading
the project's settings to get them would also load its permissions and hooks.
Instead the prompt carries them: the CLAUDE.md in every directory from the
repository root down to each file the task changes, with their @imports.

They are read from the reviewed history (origin/main), never from the clone the
agent works in, which carries the night's unreviewed changes: an agent that
edited a CLAUDE.md must not thereby rewrite the rules the next agent is given.
As in Claude Code, an @path inside a code block or span is an example, not an import.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
from pathlib import Path
from typing import Callable

import prompts
from procs import run_group

NAME = "CLAUDE.md"
REVIEWED = "origin/main"
IMPORT = re.compile(r"(?<![\w`])@([\w.~/-]+)")
FENCE = re.compile(r"^\s*(```|~~~)")
MAX_DEPTH = 5
MAX_CHARS = 30_000

Reader = Callable[[str], "str | None"]


def reviewed(repo: Path, ref: str = REVIEWED) -> Reader:
    """Read a repository path as it is at `ref`; None for anything that is not a plain file there.
    Any other failure raises, so a broken or slow git is never mistaken for a repository without rules."""
    def read(path: str) -> str | None:
        try:
            listed = run_group(["git", "ls-tree", ref, "--", path], 60, cwd=repo)
            if listed.returncode != 0:
                raise OSError(f"cannot list {path} at {ref}: {listed.stderr.strip()[-300:]}")
            if not listed.stdout.startswith("100"):
                return None
            shown = run_group(["git", "show", f"{ref}:{path}"], 60, cwd=repo)
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"reading {path} at {ref} timed out") from exc
        if shown.returncode != 0:
            raise OSError(f"cannot read {path} at {ref}: {shown.stderr.strip()[-300:]}")
        return shown.stdout
    return read


def gather(read: Reader, files: list[str]) -> list[tuple[str, str]]:
    """(path, instructions) for each CLAUDE.md that governs the files, outermost first."""
    found: dict[str, str] = {}
    for file in files:
        parts = Path(file).parent.parts
        for depth in range(len(parts) + 1):
            here = posixpath.join(*parts[:depth], NAME) if depth else NAME
            if here in found or _outside(here):
                continue
            text = read(here)
            if text is not None:
                found[here] = _expand(here, text, read, 0, {here})
    return sorted(found.items(), key=lambda item: item[0].count("/"))


def render(sections: list[tuple[str, str]], limit: int = MAX_CHARS) -> str:
    if not sections:
        return prompts.render("conventions-none")
    shown, left, used = [], [], 0
    for path, text in sections:
        block = f"### `{path}`\n\n{text.strip()}"
        if used + len(block) > limit:
            if shown:
                left.append(path)
                continue
            block = _cut(block, limit) + "\n\n" + prompts.render("conventions-cut", path=path,
                                                                    reviewed=REVIEWED)
        shown.append(block)
        used += len(block)
    if left:
        shown.append(prompts.render("conventions-more", paths=", ".join(f"`{p}`" for p in left), reviewed=REVIEWED))
    return "\n\n".join(shown)


def _cut(block: str, limit: int) -> str:
    """The block cut at the last whole line within the limit, with any code fence it leaves open closed."""
    kept = block[:limit].rsplit("\n", 1)[0]
    fence = None
    for line in kept.split("\n"):
        marker = FENCE.match(line)
        if marker and fence in (None, marker.group(1)):
            fence = None if fence else marker.group(1)
    return kept + (f"\n{fence}" if fence else "")


def _expand(path: str, text: str, read: Reader, depth: int, seen: set[str]) -> str:
    if depth >= MAX_DEPTH:
        return text

    def imported(match: re.Match) -> str:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(path), match.group(1)))
        if target in seen or _outside(target):
            return match.group(0)
        content = read(target)
        if content is None:
            return match.group(0)
        return _expand(target, content, read, depth + 1, seen | {target})

    lines, fence = [], None
    for line in text.split("\n"):
        marker = FENCE.match(line)
        if marker and fence in (None, marker.group(1)):
            fence = None if fence else marker.group(1)
            lines.append(line)
            continue
        lines.append(line if fence else _outside_code_spans(line, imported))
    return "\n".join(lines)


def _outside_code_spans(line: str, replace: Callable[[re.Match], str]) -> str:
    pieces = line.split("`")
    return "`".join(IMPORT.sub(replace, piece) if i % 2 == 0 else piece for i, piece in enumerate(pieces))


def _outside(path: str) -> bool:
    normal = posixpath.normpath(path)
    return normal.startswith("/") or normal == ".." or normal.startswith("../")
