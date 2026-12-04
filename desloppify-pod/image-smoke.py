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
quality = importlib.import_module("quality")
rendered = []
with tempfile.TemporaryDirectory() as tmp:
    task, profile = pathlib.Path(tmp, "task.json"), pathlib.Path(tmp, "profile.json")
    checkout = pathlib.Path(tmp, "checkout")
    (checkout / "app").mkdir(parents=True)
    (checkout / "CLAUDE.md").write_text("Import directly, never through index.ts.\n")
    for step in (["init", "-q"], ["add", "-A"], ["-c", "user.email=s@s", "-c", "user.name=s", "commit", "-qm", "s"],
                 ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *step], cwd=checkout, check=True, capture_output=True)
    evidence_section = {"dir": "e", "seed": "s {dir}", "server": "x {port}", "act_as": {"env": "U"},
                        "agent_notes": "notes"}
    for lang, categories in quality.ENABLED_BY_LANG.items():
        profile.write_text(json.dumps({"project": "app", "lang": lang, "checks": ["check"], "setup": ["setup"],
                                       "agent_notes": "notes",
                                       **({"evidence": evidence_section} if lang == "ts" else {})}))
        os.environ["DESLOP_PROFILE"] = str(profile)
        for category in categories:
            task.write_text(json.dumps({"category": category, "findings": [{"path": "app/a", "message": "m"}]}))
            prompt = run.build_prompt(argparse.Namespace(
                source="quality", repo="o/r", dir=str(checkout), branch="b", task=str(task), state_dir="/s",
                integration_branch="t"))
            assert "Before/after evidence" in prompt or lang != "ts", "the app's prompt carries the evidence section"
            assert "Import directly, never through index.ts." in prompt, "the repository's CLAUDE.md reaches the agent"
            rendered.append(f"{lang}/{category}")
    told = run.build_prompt(argparse.Namespace(source="desloppify", repo="o/r", dir="/w",
                                               branch="desloppify/webapp-1", state_dir="/s",
                                               integration_branch="t"))
    assert "gh stack add desloppify/webapp-1-" in told, \
        "the agent's cluster branches extend the run branch, or the runner cannot find their PRs"
print(f"rendered the quality prompt for {', '.join(rendered)}, and the desloppify prompt")

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import io  # noqa: E402

import claude_agent_sdk  # noqa: E402
import jsonschema  # noqa: E402

schema = run.REPORT_SCHEMA["schema"]
jsonschema.validate({"outcome": "PROGRESS", "findings_resolved": ["f1"], "pr_numbers": [3]}, schema)
for refused, why in (({"outcome": "PROGRESS", "findings_resolved": ["f1"], "pr_numbers": [3], "pr_number": 3},
                      "pr_number is derived from pr_numbers, so the agent cannot send one to contradict it"),
                     ({"outcome": "PROGRESS", "findings_resolved": ["f1"]}, "the agent must name its PRs, if none")):
    try:
        jsonschema.validate(refused, schema)
        raise AssertionError(why)
    except jsonschema.ValidationError:
        pass


class FakeSession:
    """The agent session, ending with the structured output a run reports."""

    def __init__(self, output, is_error=True):
        self.output, self.is_error = output, is_error

    def __call__(self, options):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        yield claude_agent_sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=self.is_error,
                                             num_turns=1, session_id="s", structured_output=self.output)


asked = []
run.report_mod.prs_for_run = lambda repo, branch: asked.append(branch) or [17]
os.environ.update(CLAUDE_CODE_OAUTH_TOKEN="x", GH_TOKEN="x")
run.ClaudeSDKClient = FakeSession({"outcome": "BLOCKED", "findings_resolved": [], "pr_numbers": [None, None]})
args = run.parse_args(["--source", "desloppify", "--repo", "o/r", "--dir", "/w", "--branch", "desloppify/webapp-1",
                       "--state-dir", "/s", "--integration-branch", "t"])
out = io.StringIO()
with contextlib.redirect_stdout(out):
    code = asyncio.run(run.run(args))
written = json.loads(out.getvalue())
assert asked == ["desloppify/webapp-1"], \
    "a report naming only null PRs is no PR: the run asks GitHub what its branch opened"
assert written["pr_numbers"] == [17] and written["pr_number"] == 17 and written["pr_verified"] and code == 0, written
print("a run that dies naming no real PR asks GitHub, and reports the PR it finds")

asked.clear()
run.ClaudeSDKClient = FakeSession({"outcome": "PROGRESS", "findings_resolved": ["f1"], "pr_numbers": [5]},
                                  is_error=False)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    code = asyncio.run(run.run(args))
written = json.loads(out.getvalue())
assert asked == [], "a run that names its PR is believed without asking GitHub"
assert written["pr_numbers"] == [5] and written["pr_number"] == 5 and not written["pr_verified"] and code == 0, written
print("a run that names its PR reports it as given")
