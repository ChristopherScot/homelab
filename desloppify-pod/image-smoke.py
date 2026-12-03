"""Run inside the built image: every module the pod runs imports, and the quality CLI starts."""

import importlib
import os
import pathlib
import subprocess
import sys

LIB = pathlib.Path(os.environ.get("DESLOP_LIB_DIR", "/usr/local/share/desloppify-pod"))

sys.path.insert(0, str(LIB))
os.chdir(LIB)
modules = sorted(p.stem for p in LIB.glob("*.py"))
for module in modules:
    importlib.import_module(module)
print(f"imported {len(modules)} modules: {', '.join(modules)}")
subprocess.run([sys.executable, str(LIB / "quality.py"), "--help"], check=True, stdout=subprocess.DEVNULL)
print("the quality CLI starts")
