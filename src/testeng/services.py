"""Services for integration tests (Phase 9): a throwaway PostgreSQL server per run, started by the platform.

Tests never start containers themselves (Testcontainers inside the sandbox would need the Docker socket, which is
full control of the host). The platform starts the database, the sandbox reaches only that database, and the
`testeng_postgres_dsn` fixture of the pytest plugin gives every test a fresh, empty database on it.

- Docker sandbox: the database and the sandbox containers share an `--internal` network created for this run: no
  route to the internet or the host. The database is reachable as `db:5432`.
- Local sandbox: the database port is published on 127.0.0.1 only.

The data lives on a tmpfs (fast, and gone with the container).
"""

from __future__ import annotations

import secrets
import subprocess
import time
import uuid


class ServiceError(RuntimeError):
    pass


class PostgresService:
    def __init__(self, image: str = "postgres:17-alpine", *, docker: str = "docker", runner=subprocess.run,
                 ready_timeout: float = 120.0):
        self.image = image
        self.docker = docker
        self._run = runner  # injectable for tests
        self.ready_timeout = ready_timeout
        self.container = ""
        self.network = ""
        self._sandbox = None

    def _docker(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        try:
            proc = self._run([self.docker, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        except FileNotFoundError as e:
            raise ServiceError("docker is not installed: integration tests that need PostgreSQL cannot run") from e
        if check and proc.returncode != 0:
            raise ServiceError(f"docker {args[0]} failed: {(proc.stderr or proc.stdout).strip()[-500:]}")
        return proc

    def start(self, sandbox) -> dict[str, str]:
        """Start the server; returns the environment the tests get (admin DSN and the one address they may reach)."""
        password = secrets.token_hex(16)
        self.container = f"testeng-pg-{uuid.uuid4().hex[:12]}"
        docker_sandbox = getattr(sandbox, "name", "") == "docker"
        try:
            if docker_sandbox:
                self.network = f"testeng-net-{uuid.uuid4().hex[:12]}"
                self._docker("network", "create", "--internal", "--label", "testeng=1", self.network)
                where = ["--network", self.network, "--network-alias", "db"]
            else:
                where = ["-p", "127.0.0.1::5432"]
            self._docker("run", "-d", "--rm", "--name", self.container, "--label", "testeng=1", *where,
                         "--memory", "512m", "--tmpfs", "/var/lib/postgresql/data:rw,size=512m",
                         "-e", f"POSTGRES_PASSWORD={password}", self.image)
            self._wait_ready()
            if docker_sandbox:
                host, port = "db", "5432"
                sandbox.network = self.network
                self._sandbox = sandbox
            else:
                mapped = self._docker("port", self.container, "5432/tcp").stdout.strip().splitlines()[0]
                host, port = "127.0.0.1", mapped.rsplit(":", 1)[1]
        except Exception:
            self.stop()
            raise
        return {"TESTENG_POSTGRES_DSN": f"postgresql://postgres:{password}@{host}:{port}/postgres",
                "TESTENG_ALLOW_CONNECT": f"{host}:{port}"}

    def _wait_ready(self) -> None:
        # During first start the image initialises the data folder with a server that listens on a Unix socket
        # only; a TCP check succeeds once the real server is up.
        deadline = time.monotonic() + self.ready_timeout
        while time.monotonic() < deadline:
            if self._docker("exec", self.container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres",
                            check=False).returncode == 0:
                return
            time.sleep(0.5)
        raise ServiceError(f"PostgreSQL did not become ready within {self.ready_timeout:.0f}s")

    def stop(self) -> None:
        if self.container:
            self._docker("rm", "-f", self.container, check=False)
            self.container = ""
        if self.network:
            if self._sandbox is not None:
                self._sandbox.drop_network(self.network)
                self._sandbox.network = "none"
                self._sandbox = None
            self._docker("network", "rm", self.network, check=False)
            self.network = ""
