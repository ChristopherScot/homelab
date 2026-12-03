"""The prompt renderer: a typo in a prompt fails loudly instead of dropping text."""

import tempfile
from pathlib import Path

import prompts

with tempfile.TemporaryDirectory() as tmp:
    prompts.DIR = Path(tmp)
    Path(tmp, "p.md").write_text('Hello {{name}}, {"json": 1} and $HOME stay as written.\n')
    assert prompts.render("p", name="you") == 'Hello you, {"json": 1} and $HOME stay as written.', \
        "only {{name}} is a placeholder; braces and dollar signs are text"
    for values, why in (({}, "a placeholder with no value"), ({"name": "x", "nmae": "y"}, "a value nothing uses")):
        try:
            prompts.render("p", **values)
            raise AssertionError(f"{why} was accepted")
        except ValueError:
            pass
    assert prompts.render("p", {"name": "all", "project": "p"}) == \
        'Hello all, {"json": 1} and $HOME stay as written.', "a family's shared values may go unused"
    Path(tmp, "guidance").mkdir()
    Path(tmp, "guidance", "x.md").write_text("g")
    assert prompts.exists("guidance/x") and not prompts.exists("guidance/y")
    assert prompts.names() == ["guidance/x", "p"]

print("test_prompts: prompt rendering pinned")
