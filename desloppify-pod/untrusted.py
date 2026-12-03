"""Text someone else wrote, made safe to put in a PR: it renders as written and mentions no one."""

from __future__ import annotations

import re

MARKDOWN = re.compile(r"([\\`*_{}\[\]()#+\-.!<>|~])")


def as_text(text: str) -> str:
    """Text someone else wrote, safe to put in a PR: no markup, no links or images, no mentions."""
    return MARKDOWN.sub(r"\\\1", text).replace("@", "@\u200d")


def _longest_backtick_run(text: str) -> int:
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def as_code(text: str) -> str:
    """Text someone else wrote, on one line as inline code: nothing in it renders, nor mentions anyone."""
    text = " ".join(text.split())
    ticks = "`" * (_longest_backtick_run(text) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def as_code_block(text: str, language: str) -> list[str]:
    """A file someone else wrote, as a code block its own backticks cannot close."""
    fence = "`" * max(3, _longest_backtick_run(text) + 1)
    return [f"{fence}{language}", text.rstrip(), fence]
