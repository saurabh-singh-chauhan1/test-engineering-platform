"""Phase 9: integration-test writer. Signals, policy, triage, the sandbox guard's database exception, the database
fixtures and the PostgreSQL service (faked docker here; a real one in test_integration_pipeline.py)."""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import pytest

from testeng.adapters.sandbox import DockerSandbox, LocalSandbox
from testeng.analysis.integration import describe, integration_signals, needs_services
from testeng.analysis.repo import all_functions, module_name, profile_repo
from testeng.domain.models import TestCaseResult, Verdict
from testeng.domain.policy import check_policy
from testeng.domain.triage import classify_by_rules
from testeng.execution.pytest_runner import PytestRunner
from testeng.execution.workspace import Workspace
from testeng.services import PostgresService

ROOT = Path(__file__).resolve().parents[1]
BOOKSTORE = ROOT / "samples" / "bookstore"


def _signals(repo: Path) -> dict[str, list[str]]:
    p = profile_repo(repo)
    mods = {module_name(f, p.source_roots) for f in p.source_files} - {None}
    return {fn.qualname: integration_signals((p.root / fn.file).read_text(), fn, mods) for fn in all_functions(p)}


def test_signals_find_databases_http_and_other_modules():
    s = _signals(BOOKSTORE)
    assert s["reserve"] == ["sqlite"] and s["fetch_rates"] == ["http"]
    assert s["checkout"] == ["module:bookstore.catalog", "module:bookstore.rates", "sqlite"]
    assert s["convert"] == []                                  # pure: a unit-test target, not an integration one
    assert describe(s["checkout"]) == "database (sqlite), calls bookstore.catalog, bookstore.rates"


def test_writer_is_told_to_build_the_database_with_the_repos_own_setup_code():
    """Live run: tests made a raw sqlite3 connection without the repo's row factory and failed 3 times over."""
    from testeng.agents.context import build_context
    from testeng.domain.models import Target

    p = profile_repo(BOOKSTORE)
    mods = {module_name(f, p.source_roots) for f in p.source_files} - {None}
    fn = next(f for f in all_functions(p) if f.qualname == "reserve")
    src = (p.root / fn.file).read_text()
    target = Target(function=fn, risk=1.0, churn=0, lines_total=5, lines_covered=0,
                    signals=integration_signals(src, fn, mods))
    sources = {f: (p.root / f).read_text() for f in p.source_files}
    ctx = build_context(target, module_source=src, repo_sources=sources, test_sources={}, test_path="t.py",
                        uncovered=set(), mutants=[], kind="integration")
    assert any("`connect` (`from bookstore.db import connect`)" in r for r in ctx.resources)
    assert "def connect(path: str)" in ctx.helpers[0] and "row_factory" in ctx.helpers[0]
    unit = build_context(target, module_source=src, repo_sources=sources, test_sources={}, test_path="t.py",
                         uncovered=set(), mutants=[])
    assert not unit.resources and not any("def connect" in h for h in unit.helpers)


def test_signals_resolve_imports(tmp_path):
    pkg = tmp_path / "src" / "app"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "sub" / "__init__.py").write_text("")
    (pkg / "store.py").write_text("def save(x):\n    return x\n")
    (pkg / "sub" / "jobs.py").write_text(
        "import psycopg\nimport requests as rq\nfrom ..store import save\nfrom app import store\n\n"
        "def run(dsn):\n    psycopg.connect(dsn)\n    rq.get('https://x')\n    return save(1)\n\n"
        "def plain(conn):\n    return conn.execute('SELECT 1')\n\n"
        "def other():\n    return store.save(2)\n")
    s = _signals(tmp_path)
    assert s["run"] == ["http", "module:app.store", "postgres"] and needs_services(s["run"]) == {"postgres"}
    assert s["plain"] == ["database"] and s["other"] == ["module:app.store"]


def test_integration_policy_allows_http_clients_only():
    code = "import requests\nimport subprocess\n\n\ndef test_a(monkeypatch):\n    assert requests\n"
    unit = {v.message for v in check_policy(code)}
    integ = {v.message for v in check_policy(code, integration=True)}
    assert any("requests" in m for m in unit) and not any("requests" in m for m in integ)
    assert any("subprocess" in m for m in integ)              # processes stay banned


def test_missing_database_service_is_an_environment_failure():
    r = TestCaseResult("t.py::test_a", "test_a", "error", message="RuntimeError: testeng service unavailable: "
                       "this run has no PostgreSQL service")
    v = classify_by_rules(r, test_file="t.py", repo_packages={"app"})
    assert v.verdict == Verdict.ENVIRONMENT and "PostgreSQL" in v.reason


def _workspace(tmp_path, tests: str) -> tuple[Workspace, PytestRunner]:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_x.py").write_text(tests)
    ws = Workspace.create(repo, tmp_path / "ws")
    return ws, PytestRunner(LocalSandbox(), ws, profile_repo(repo), timeout=120)


def test_guard_allows_only_the_service_address_and_sqlite_fixtures_work(tmp_path):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    threading.Thread(target=lambda: server.accept(), daemon=True).start()
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        other = spare.getsockname()[1]
    tests = (
        "import socket\nimport sqlite3\n\n\n"
        f"def test_service_address():\n    socket.create_connection(('127.0.0.1', {port}), timeout=5).close()\n\n\n"
        f"def test_other_address():\n    socket.create_connection(('127.0.0.1', {other}), timeout=5)\n\n\n"
        "def test_sqlite(testeng_sqlite_path, testeng_sqlite_url):\n"
        "    sqlite3.connect(testeng_sqlite_path).execute('CREATE TABLE t (x)')\n"
        "    assert testeng_sqlite_url.startswith('sqlite:///') and testeng_sqlite_url.endswith('testeng.sqlite3')\n\n\n"
        "def test_no_postgres(testeng_postgres_dsn):\n    pass\n")
    ws, runner = _workspace(tmp_path, tests)
    runner.service_env = {"TESTENG_ALLOW_CONNECT": f"127.0.0.1:{port}"}
    run = runner.run(["tests/test_x.py"], guard=True)
    server.close()
    by = {r.unit: r for r in run.results}
    assert by["test_service_address"].outcome == "passed" and by["test_sqlite"].outcome == "passed"
    assert by["test_other_address"].outcome == "failed" and "testeng guard" in by["test_other_address"].message
    assert by["test_no_postgres"].outcome == "error" and "testeng service unavailable" in by["test_no_postgres"].details


class _FakeDocker:
    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **_kw):
        import subprocess

        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "127.0.0.1:49999\n" if cmd[1] == "port" else "", "")


def test_postgres_service_on_a_private_network_for_the_docker_sandbox(tmp_path):
    fake = _FakeDocker()
    sandbox = DockerSandbox(runner=fake)
    svc = PostgresService(runner=fake)
    env = svc.start(sandbox)
    create, run = fake.calls[0], fake.calls[1]
    assert create[1:4] == ["network", "create", "--internal"] and sandbox.network == svc.network
    assert ["--network", svc.network, "--network-alias", "db"] == run[run.index("--network"):run.index("--network") + 4]
    assert "-p" not in run and any(a.startswith("/var/lib/postgresql/data") for a in run)
    assert env["TESTENG_ALLOW_CONNECT"] == "db:5432" and env["TESTENG_POSTGRES_DSN"].endswith("@db:5432/postgres")
    assert "--network" in sandbox._limits(tmp_path, "x") and svc.network in sandbox._limits(tmp_path, "x")
    net = svc.network
    svc.stop()
    assert sandbox.network == "none" and ["docker", "network", "rm", net] in fake.calls


def test_postgres_service_on_localhost_for_the_local_sandbox():
    fake = _FakeDocker()
    env = PostgresService(runner=fake).start(LocalSandbox())
    run = fake.calls[0]
    assert run[run.index("-p") + 1] == "127.0.0.1::5432" and "--network" not in run
    assert env["TESTENG_ALLOW_CONNECT"] == "127.0.0.1:49999"
    assert env["TESTENG_POSTGRES_DSN"].endswith("@127.0.0.1:49999/postgres")


def test_postgres_service_cleans_up_when_it_never_gets_ready():
    from testeng.services import ServiceError

    class NeverReady(_FakeDocker):
        def __call__(self, cmd, **kw):
            res = super().__call__(cmd, **kw)
            if cmd[1] == "exec":
                res.returncode = 2
            return res

    fake = NeverReady()
    sandbox = DockerSandbox(runner=fake)
    with pytest.raises(ServiceError, match="ready"):
        PostgresService(runner=fake, ready_timeout=0.2).start(sandbox)
    assert any(c[1:3] == ["rm", "-f"] for c in fake.calls) and any(c[1:3] == ["network", "rm"] for c in fake.calls)
    assert sandbox.network == "none"


def test_platform_starts_postgres_only_for_targets_that_need_it(tmp_path, monkeypatch):
    import testeng.services as services
    from testeng.adapters.store import Store
    from testeng.config import Settings
    from testeng.domain.models import FunctionInfo, Target
    from testeng.service import Platform

    events: list[str] = []

    class FakeService:
        network = ""

        def __init__(self, image):
            events.append(f"init {image}")

        def start(self, sandbox):
            events.append("start")
            if fail:
                raise services.ServiceError("docker is not installed")
            return {"TESTENG_POSTGRES_DSN": "postgresql://u:p@127.0.0.1:1/postgres"}

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(services, "PostgresService", FakeService)
    p = Platform(Settings(data_dir=tmp_path / "d", rag="off"), sandbox=LocalSandbox(), store=Store("sqlite:///:memory:"))
    fn = FunctionInfo("a.py", "f", 1, 2, 2, 1, 1, module="a")
    sqlite, pg = Target(fn, 1, 0, 1, 0, signals=["sqlite"]), Target(fn, 1, 0, 1, 0, signals=["postgres"])
    fail = False
    with p._services("r1", [sqlite]) as env:
        assert env == {} and events == []
    with p._services("r1", [sqlite, pg]) as env:
        assert "TESTENG_POSTGRES_DSN" in env and events == ["init postgres:17-alpine", "start"]
    assert events[-1] == "stop"
    fail, events[:] = True, []
    with p._services("r1", [pg]) as env:                       # no Docker: the run goes on without the service
        assert env == {} and events == ["init postgres:17-alpine", "start"]
    assert (p.run_dir("r1") / "events.log").read_text().count("No PostgreSQL service") == 1
