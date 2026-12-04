"""The repository's own instructions for agents, gathered as Claude Code would for the files a task touches.

The agent runs with no setting sources, so the SDK loads no CLAUDE.md, and loading
the project's settings to get them would also load its permissions and hooks.
Instead the prompt carries them: the CLAUDE.md in every directory from the
repository root down to each file the task changes, with their @imports.
"""

from __future__ import annotations

import re
from pathlib import Path

NAME = "CLAUDE.md"
IMPORT = re.compile(r"(?<![\w`])@([\w.~/-]+)")
MAX_DEPTH = 5


def gather(repo: Path, files: list[str]) -> list[tuple[str, str]]:
    """(path, instructions) for each CLAUDE.md that governs the files, outermost first."""
    root = repo.resolve()
    found: dict[str, str] = {}
    for file in files:
        parts = Path(file).parent.parts
        for depth in range(len(parts) + 1):
            here = Path(*parts[:depth]) / NAME if depth else Path(NAME)
            if here.as_posix() not in found and (root / here).is_file() and _inside(root, root / here):
                found[here.as_posix()] = _expand(root / here, root, 0, {(root / here).resolve()})
    return list(found.items())


def render(sections: list[tuple[str, str]]) -> str:
    if not sections:
        return "The repository has no CLAUDE.md for the files in this task."
    return "\n\n".join(f"### `{path}`\n\n{text.strip()}" for path, text in sections)


def _expand(file: Path, root: Path, depth: int, seen: set[Path]) -> str:
    text = file.read_text(errors="replace")
    if depth >= MAX_DEPTH:
        return text

    def imported(match: re.Match) -> str:
        target = (file.parent / match.group(1)).resolve()
        if target in seen or not target.is_file() or not _inside(root, target):
            return match.group(0)
        return _expand(target, root, depth + 1, seen | {target})

    return IMPORT.sub(imported, text)


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root)
        return True
    except ValueError:
        return False
