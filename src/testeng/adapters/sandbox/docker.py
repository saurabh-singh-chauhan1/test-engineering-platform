"""Docker sandbox: one throwaway container per command, for code you do not trust.

Each run gets: no network, CPU/memory/process limits, a non-root user, all Linux capabilities dropped,
no-new-privileges, a tmpfs /tmp and a wall-clock timeout. The only thing mounted is the run's workspace, which is
itself a disposable copy of the repo (never your checkout), and no host environment variables are passed in.

The image (sandbox-images/python-runner) holds pytest, coverage and Hypothesis. Repos with dependencies get a
derived image built once per dependency set (`ensure_image`), with network access only during that build step.
"""

from __future__ import annotations

import atexit
import hashlib
import os
import subprocess
import time
import uuid
from pathlib import Path

from ...ports import ExecResult

RUNNER_DIR = Path(__file__).resolve().parents[4] / "sandbox-images" / "python-runner"
NODE_RUNNER_DIR = RUNNER_DIR.parent / "node-runner"


class DockerError(RuntimeError):
    pass


def container_user(bind_mount: bool) -> str:
    """The non-root user commands run as. A bind-mounted workspace belongs to the host user: on Linux the container
    must use the same uid to write in it (1000 only matches by luck; CI runners are 1001). Docker Desktop (Windows,
    macOS) maps ownership itself, named-volume mode (compose workers) keeps 1000, and root is never passed on."""
    getuid = getattr(os, "getuid", None)
    if not bind_mount or getuid is None or getuid() == 0:
        return "1000:1000"
    return f"{getuid()}:{os.getgid()}"


class DockerSandbox:
    name = "docker"
    python = "python"
    pathsep = ":"

    def __init__(self, image: str = "testeng-runner:py312", cpus: str = "2", memory: str = "1g", pids: int = 256,
                 docker: str = "docker", runner=subprocess.run, warm: bool = True, volume: str = "",
                 volume_root: Path | None = None):
        self.image = image
        self.base_image = image  # derived dependency images are always built FROM this, never from each other
        self.cpus = cpus
        self.memory = memory
        self.pids = pids
        self.docker = docker
        self._run = runner  # injectable for tests
        # Warm mode: one long-lived, equally locked-down container per workspace, commands run with `docker exec`
        # (~0.3 s instead of ~2.7 s for a fresh container: mutation testing starts pytest dozens of times per target).
        self.warm = warm
        # Inside a worker container the workspace path means nothing to the Docker host, so the sandbox mounts the
        # run's folder from the shared named volume instead (volume-subpath: it sees that run's workspace only).
        self.volume = volume
        self.volume_root = volume_root.resolve() if volume_root else None
        self.user = container_user(bind_mount=not volume)
        self.plugin_args: list[str] = []
        # The bare runner image has no pytest plugins worth loading (Hypothesis works without its plugin, which costs
        # ~0.85 s per start). A derived image with the repo's dependencies keeps autoload for plugins the repo needs.
        self.base_env: dict[str, str] = {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        self._containers: dict[str, str] = {}
        # `none` (default): no network at all. During an integration run with a database service, the name of an
        # `--internal` Docker network holding only that service (no route to the internet or the host).
        self.network = "none"
        atexit.register(self.close)

    def _limits(self, workspace: Path, name: str) -> list[str]:
        return ["--name", name, "--label", "testeng=1", "--network", self.network,
                "--cpus", self.cpus, "--memory", self.memory, "--memory-swap", self.memory,
                "--pids-limit", str(self.pids), "--user", self.user, "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,size=256m",
                *self._mount(workspace), "-w", "/work", "-e", "HOME=/tmp"]

    def _mount(self, workspace: Path) -> list[str]:
        if not self.volume:
            return ["-v", f"{workspace.resolve()}:/work"]
        if self.volume_root is None:
            raise DockerError("TESTENG_DOCKER_VOLUME needs the data folder that holds the volume")
        sub = workspace.resolve().relative_to(self.volume_root).as_posix()
        return ["--mount", f"type=volume,src={self.volume},dst=/work,volume-subpath={sub}"]

    def command(self, workspace: Path, args: list[str], env: dict[str, str], name: str) -> list[str]:
        """Cold mode: one throwaway container for this command."""
        cmd = [self.docker, "run", "--rm", *self._limits(workspace, name)]
        for k, v in sorted(env.items()):
            cmd += ["-e", f"{k}={v}"]
        return cmd + [self.image, *args]

    def _key(self, workspace: Path) -> str:
        return f"{workspace.resolve()}|{self.network}"

    def _container(self, workspace: Path) -> str:
        key = self._key(workspace)
        name = self._containers.get(key)
        if name:
            return name
        name = f"testeng-{uuid.uuid4().hex[:12]}"
        proc = self._run([self.docker, "run", "-d", "--rm", *self._limits(workspace, name), "--init", self.image,
                          "sleep", "infinity"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode != 0:
            raise DockerError(f"could not start the sandbox container: {proc.stderr.strip()[-500:]}")
        self._containers[key] = name
        return name

    def _drop(self, workspace: Path) -> None:
        name = self._containers.pop(self._key(workspace), None)
        if name:
            self._run([self.docker, "rm", "-f", name], capture_output=True, check=False)

    def drop_network(self, network: str) -> None:
        """Remove the warm containers attached to `network` (before the network itself is removed)."""
        for key in [k for k in self._containers if k.endswith(f"|{network}")]:
            self._run([self.docker, "rm", "-f", self._containers.pop(key)], capture_output=True, check=False)

    def close(self) -> None:
        for name in list(self._containers.values()):
            self._run([self.docker, "rm", "-f", name], capture_output=True, check=False)
        self._containers.clear()

    def run(self, workspace: Path, args: list[str], *, env: dict[str, str], timeout: float) -> ExecResult:
        start = time.monotonic()
        try:
            if self.warm:
                name = self._container(workspace)
                cmd = [self.docker, "exec", "-w", "/work"]
                for k, v in sorted(env.items()):
                    cmd += ["-e", f"{k}={v}"]
                cmd += [name, *args]
            else:
                name = f"testeng-{uuid.uuid4().hex[:12]}"
                cmd = self.command(workspace, args, env, name)
            proc = self._run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
            return ExecResult(proc.returncode, proc.stdout, proc.stderr, time.monotonic() - start)
        except subprocess.TimeoutExpired as e:
            # Killing `docker exec` on the host does not stop the process inside: replace the whole container.
            if self.warm:
                self._drop(workspace)
            else:
                self._run([self.docker, "kill", name], capture_output=True, check=False)
            return ExecResult(-9, str(e.stdout or ""), str(e.stderr or ""), time.monotonic() - start, timed_out=True)
        except FileNotFoundError as e:
            raise DockerError("docker is not installed or not on PATH (set TESTENG_SANDBOX=local for trusted "
                              "repos)") from e

    def check(self) -> None:
        proc = self._run([self.docker, "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise DockerError("the Docker daemon is not running (start Docker Desktop, or set TESTENG_SANDBOX=local "
                              "for trusted repos)")

    def ensure_image(self, dependencies: list[str]) -> str:
        """Base runner image, plus a derived image with the repo's dependencies (network only during the build)."""
        base = self.base_image
        if self._run([self.docker, "image", "inspect", base], capture_output=True).returncode != 0:
            build = self._run([self.docker, "build", "-t", base, str(RUNNER_DIR)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
            if build.returncode != 0:
                raise DockerError(f"building {base} failed:\n{build.stderr[-2000:]}")
        if not dependencies:  # also after a repo with dependencies (an eval reuses one sandbox for every case)
            self.image, self.base_env = base, {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
            return base
        self.base_env = {}
        digest = hashlib.sha256("\n".join(sorted(dependencies)).encode()).hexdigest()[:12]
        tag = f"{base.split(':')[0]}-deps:{digest}"
        if self._run([self.docker, "image", "inspect", tag], capture_output=True).returncode == 0:
            self.image = tag
            return tag
        reqs = " ".join(f"'{d}'" for d in dependencies if "'" not in d)
        dockerfile = f"FROM {base}\nUSER root\nRUN pip install --no-cache-dir {reqs}\nUSER 1000:1000\n"
        build = self._run([self.docker, "build", "-t", tag, "-"], input=dockerfile, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if build.returncode != 0:
            raise DockerError(f"installing the repo's dependencies failed:\n{build.stderr[-2000:]}")
        self.image = tag
        return tag


class NodeDockerSandbox(DockerSandbox):
    """The same locked-down container for the JS/TS track, on the official Node image (non-root user 1000)."""

    def __init__(self, image: str = "testeng-node-runner:24", **kwargs):
        super().__init__(image, **kwargs)
        self.python = "node"
        self.base_env = {}

    def ensure_node_image(self) -> None:
        """Build sandbox-images/node-runner once (network only during the build), like the Python runner image."""
        if self._run([self.docker, "image", "inspect", self.image], capture_output=True).returncode == 0:
            return
        build = self._run([self.docker, "build", "-t", self.image, str(NODE_RUNNER_DIR)], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
        if build.returncode != 0:
            raise DockerError(f"building {self.image} failed:\n{build.stderr[-2000:]}")

    def install_node_modules(self, workspace: Path, timeout: float = 900) -> None:
        """`npm ci --ignore-scripts` into the workspace: the only step with network, with no install scripts run,
        in a throwaway container with the same user, capability and memory limits as the test runs."""
        self.ensure_node_image()
        npm = ["npm", "ci" if (workspace / "package-lock.json").exists() else "install", "--ignore-scripts",
               "--no-audit", "--no-fund"]
        cmd = [self.docker, "run", "--rm", "--user", self.user, "--cap-drop", "ALL", "--security-opt",
               "no-new-privileges", "--cpus", self.cpus, "--memory", self.memory, "--pids-limit", str(self.pids),
               *self._mount(workspace), "-w", "/work", "-e", "HOME=/tmp", self.image, *npm]
        try:
            proc = self._run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise DockerError("installing npm dependencies timed out") from e
        if proc.returncode != 0:
            raise DockerError(f"installing npm dependencies failed:\n{(proc.stderr or proc.stdout)[-2000:]}")
