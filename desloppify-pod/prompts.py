"""The agents' prompts, kept as Markdown under prompts/ so they can be edited without touching code.

A prompt marks each value the code supplies as {{name}}. render() fills them in
and refuses a placeholder with no value or a value no placeholder uses, so a
typo in a prompt cannot silently drop text. Values offered to a whole family of
prompts (every category's guidance, say), which a given one may not use, are
passed as `shared` instead.
"""

from __future__ import annotations

import re
from pathlib import Path

DIR = Path(__file__).parent / "prompts"
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def render(prompt: str, shared: dict[str, object] | None = None, /, **values: object) -> str:
    """prompts/<prompt>.md with its placeholders filled; the file's final newline is not part of it.
    The prompt and `shared` are positional, so any placeholder name is free to use."""
    text = (DIR / f"{prompt}.md").read_text().removesuffix("\n")
    wanted = set(PLACEHOLDER.findall(text))
    offered = {**(shared or {}), **values}
    missing, unused = wanted - set(offered), set(values) - wanted
    if missing or unused:
        raise ValueError(f"prompt {prompt}: no value for {sorted(missing)}, nothing uses {sorted(unused)}")
    return PLACEHOLDER.sub(lambda m: str(offered[m.group(1)]), text)


def exists(name: str) -> bool:
    return (DIR / f"{name}.md").is_file()


def names() -> list[str]:
    return sorted(str(p.relative_to(DIR).with_suffix("")) for p in DIR.rglob("*.md"))
