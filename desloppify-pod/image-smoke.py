"""Run inside the built image: every module the pod runs imports, and the quality CLI starts."""

import argparse
import importlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

LIB = pathlib.Path(os.environ.get("DESLOP_LIB_DIR", "/usr/local/share/desloppify-pod"))

sys.path.insert(0, str(LIB))
os.chdir(LIB)
modules = sorted(p.stem for p in LIB.glob("*.py"))
for module in modules:
    importlib.import_module(module)
print(f"imported {len(modules)} modules: {', '.join(modules)}")
subprocess.run([sys.executable, str(LIB / "quality.py"), "--help"], check=True, stdout=subprocess.DEVNULL)
print("the quality CLI starts")

run = importlib.import_module("run")
rendered = []
with tempfile.TemporaryDirectory() as tmp:
    task, profile = pathlib.Path(tmp, "task.json"), pathlib.Path(tmp, "profile.json")
    for lang, categories in (("ts", ["dead-exports", "dead-files", "import-cycles", "duplication", "complexity"]),
                             ("go", ["dead-code", "static-analysis", "error-handling", "modernize", "complexity"])):
        profile.write_text(json.dumps({"project": "app", "lang": lang, "checks": ["check"], "setup": ["setup"]}))
        os.environ["DESLOP_PROFILE"] = str(profile)
        for category in categories:
            task.write_text(json.dumps({"category": category, "findings": [{"path": "app/a", "message": "m"}]}))
            assert run.build_prompt(argparse.Namespace(
                source="quality", repo="o/r", dir="/w", branch="b", task=str(task), state_dir="/s",
                integration_branch="t"))
            rendered.append(f"{lang}/{category}")
    assert run.build_prompt(argparse.Namespace(source="desloppify", repo="o/r", dir="/w", branch="b",
                                               state_dir="/s", integration_branch="t"))
print(f"rendered the quality prompt for {', '.join(rendered)}, and the desloppify prompt")
