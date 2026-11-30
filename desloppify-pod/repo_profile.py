"""What one repository needs for the quality source to work on it.

The harness knows how to judge a change in each language; a profile says what
this repository needs for that: where the project is, how to install its
dependencies, which checks must pass, what to set up before its tests, and
anything the agent should know about the services beside it. It is the
repository's own CI setup, restated for the pod. A deployment mounts it and
points DESLOP_PROFILE at it; without one, the language's defaults apply.

    {
      "project": "projects/webapp",
      "lang": "ts",
      "install": ["yarn install --immutable"],
      "checks": ["yarn lint:typecheck"],
      "setup": ["cd projects/webapp && yarn test:db:migrate"],
      "agent_notes": "Postgres listens on 5430."
    }

Every command runs with bash from the repository root.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

LANGS = ("ts", "go")


@dataclass(frozen=True)
class Profile:
    project: str
    lang: str
    install: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    setup: tuple[str, ...] = ()
    agent_notes: str = ""
    source: str = field(default="defaults", compare=False)

    @property
    def project_dir(self) -> str:
        return "" if self.project in ("", ".") else self.project.rstrip("/")


def _defaults(lang: str, project: str) -> dict:
    where = "." if project in ("", ".") else project
    if lang == "go":
        return {"install": [f"cd {where} && go mod download"]}
    return {"install": ["yarn install --immutable"]}


def load(path: str | None = None) -> Profile:
    """The profile at `path` (default: $DESLOP_PROFILE), else the defaults for $DESLOP_LANG."""
    path = path if path is not None else os.environ.get("DESLOP_PROFILE", "")
    data: dict = json.loads(Path(path).read_text()) if path else {}
    unknown = set(data) - {"project", "lang", "install", "checks", "setup", "agent_notes"}
    if unknown:
        raise ValueError(f"unknown profile fields: {', '.join(sorted(unknown))}")
    lang = data.get("lang") or os.environ.get("DESLOP_LANG") or "ts"
    if lang not in LANGS:
        raise ValueError(f"unknown language {lang!r}; expected one of {', '.join(LANGS)}")
    project = data.get("project") or os.environ.get("DESLOP_PROJECT_PATH") or "."
    merged = {**_defaults(lang, project), **data}
    for key in ("install", "checks", "setup"):
        value = merged.get(key, [])
        if not isinstance(value, list) or not all(isinstance(c, str) and c.strip() for c in value):
            raise ValueError(f"profile field {key!r} must be a list of commands")
    return Profile(project=project, lang=lang, install=tuple(merged.get("install", [])),
                   checks=tuple(merged.get("checks", [])), setup=tuple(merged.get("setup", [])),
                   agent_notes=str(merged.get("agent_notes", "")), source=path or "defaults")
