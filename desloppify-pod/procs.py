"""How the harness runs a command: in its own process group, which never outlives the call."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess

RUNNER_SECRETS = ("GH_TOKEN", "GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def scrubbed_env() -> dict[str, str]:
    """The runner's environment without its credentials: nothing it runs on the agent's behalf needs them."""
    return {k: v for k, v in os.environ.items() if k not in RUNNER_SECRETS}


def run_group(cmd: list[str], timeout: float, **kwargs) -> subprocess.CompletedProcess:
    """Run a command in its own process group; if it times out or is interrupted, kill the whole group, so nothing it started outlives it."""
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True, **kwargs)
    try:
        out, err = process.communicate(timeout=timeout)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            for pipe in (process.stdout, process.stderr):
                pipe.close()
            process.wait()
        raise
    return subprocess.CompletedProcess(cmd, process.returncode, out, err)
