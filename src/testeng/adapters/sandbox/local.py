"""Local sandbox: a subprocess in a throwaway copy of the repo. For repos you trust (your own code).

What it does protect: the run happens in a copy (your checkout is never modified), secrets are stripped from the
environment, the whole process tree is killed on timeout, and generated tests run with the socket/subprocess guard.
What it cannot do: stop malicious code from reading your files. Use the Docker sandbox for code you do not trust.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from ...ports import ExecResult

# Kept from the host environment; everything else (API keys, tokens, cloud credentials) is dropped.
_KEEP = {"PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "HOME",
         "USERPROFILE", "LANG", "LC_ALL", "APPDATA", "LOCALAPPDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH", re.I)


def clean_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _KEEP and not _SECRET.search(k)}
    env.update(extra)
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.kill()


class LocalSandbox:
    name = "local"
    pathsep = os.pathsep

    def __init__(self, python: str = ""):
        self.python = python or sys.executable
        # With the platform's own venv, pytest would auto-load plugins of the platform's dependencies (langsmith's
        # costs ~6 s per start) and none are needed: Hypothesis works without its plugin. A repo's own venv
        # (TESTENG_PYTHON) keeps autoload, since its tests may rely on plugins such as pytest-asyncio.
        self.plugin_args: list[str] = []
        self.base_env: dict[str, str] = {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"} if not python else {}

    def run(self, workspace: Path, args: list[str], *, env: dict[str, str], timeout: float) -> ExecResult:
        start = time.monotonic()
        kwargs: dict = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        proc = subprocess.Popen(args, cwd=workspace, env=clean_env(env), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                errors="replace", **kwargs)
        try:
            out, err = proc.communicate(timeout=timeout)
            return ExecResult(proc.returncode, out, err, time.monotonic() - start)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            out, err = proc.communicate()
            return ExecResult(-9, out or "", err or "", time.monotonic() - start, timed_out=True)
