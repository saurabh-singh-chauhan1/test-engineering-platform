"""pytest plugin copied into every workspace and loaded with `-p _testeng_plugin` inside the sandbox.

It only uses the standard library and pytest's hooks, because it runs in the target repo's interpreter.

- TESTENG_RESULTS=<path>     write every test's outcome, duration and failure text as JSON (precise node ids,
                             unlike junit's classname/name pair)
- TESTENG_CONTEXTS=1         label coverage data with the running test's node id, so coverage is known per test
- TESTENG_SHUFFLE_SEED=<n>   run tests in a seeded random order (determinism gate, flaky-test detection)
- TESTENG_GUARD=1            block sockets and new processes: generated unit tests must not use either
- TESTENG_ALLOW_CONNECT=h:p  with the guard: the one address tests may connect to (the run's database service)
- TESTENG_POSTGRES_DSN=<dsn> admin DSN of the run's PostgreSQL service (integration tests)

Fixtures for integration tests:
- testeng_sqlite_path / testeng_sqlite_url   a fresh SQLite database file per test
- testeng_postgres_dsn                       a fresh, empty PostgreSQL database per test (dropped afterwards)
"""

from __future__ import annotations

import json
import os
import random
import uuid

import pytest

_results: dict[str, dict] = {}


class PolicyViolation(RuntimeError):
    pass


def _blocked(what):
    def deny(*args, **kwargs):
        raise PolicyViolation(f"testeng guard: generated tests may not {what}")
    return deny


def pytest_configure(config):
    if os.environ.get("TESTENG_GUARD") == "1":
        import socket
        import subprocess

        allowed = _allowed_addresses(socket)
        if allowed:  # integration run with a database service: that address only
            socket.socket.connect = _only(socket.socket.connect, allowed)
            socket.socket.connect_ex = _only(socket.socket.connect_ex, allowed)
        else:
            socket.socket.connect = _blocked("open network connections")
            socket.socket.connect_ex = _blocked("open network connections")
            socket.create_connection = _blocked("open network connections")
        subprocess.Popen.__init__ = _blocked("start processes")
        os.system = _blocked("start processes")


def _allowed_addresses(socket) -> set[tuple[str, int]]:
    out = set()
    for entry in filter(None, os.environ.get("TESTENG_ALLOW_CONNECT", "").split(",")):
        host, _, port = entry.strip().rpartition(":")
        try:
            out |= {(info[4][0], int(port)) for info in socket.getaddrinfo(host, int(port))}
        except (OSError, ValueError):
            pass
    return out


def _only(connect, allowed):
    def guarded(self, address, *args, **kwargs):
        if isinstance(address, tuple) and (address[0], address[1]) in allowed:
            return connect(self, address, *args, **kwargs)
        raise PolicyViolation(f"testeng guard: generated tests may not open network connections ({address!r})")
    return guarded


def pytest_collection_modifyitems(session, config, items):
    seed = os.environ.get("TESTENG_SHUFFLE_SEED")
    if seed:
        random.Random(int(seed)).shuffle(items)


def _coverage():
    try:
        import coverage
    except ImportError:
        return None
    return coverage.Coverage.current()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    cov = _coverage() if os.environ.get("TESTENG_CONTEXTS") == "1" else None
    if cov is not None:
        cov.switch_context(item.nodeid)
    yield
    if cov is not None:
        cov.switch_context("")


def _text(longrepr) -> str:
    if longrepr is None:
        return ""
    try:
        return str(longrepr)
    except Exception:  # pragma: no cover - defensive
        return repr(longrepr)


def _message(report) -> str:
    crash = getattr(report.longrepr, "reprcrash", None)
    if crash is not None:
        return str(crash.message)
    if isinstance(report.longrepr, tuple) and len(report.longrepr) == 3:  # skips: (file, line, reason)
        return str(report.longrepr[2])
    return _text(report.longrepr).strip().splitlines()[-1] if report.longrepr else ""


def pytest_runtest_logreport(report):
    rec = _results.setdefault(report.nodeid, {"nodeid": report.nodeid, "outcome": "passed", "duration": 0.0,
                                              "message": "", "details": ""})
    rec["duration"] += report.duration
    if report.failed:
        rec["outcome"] = "failed" if report.when == "call" else "error"
        rec["message"] = _message(report)
        rec["details"] = _text(report.longrepr)
    elif report.skipped and rec["outcome"] == "passed":
        rec["outcome"] = "skipped"
        rec["message"] = _message(report)


def pytest_collectreport(report):
    if report.failed:
        _results[report.nodeid or "<collection>"] = {
            "nodeid": report.nodeid or "<collection>", "outcome": "error", "duration": 0.0,
            "message": "collection failed", "details": _text(report.longrepr)}


def pytest_sessionfinish(session, exitstatus):
    path = os.environ.get("TESTENG_RESULTS")
    if path:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"exitstatus": int(exitstatus), "results": list(_results.values())}, fh)


# --------------------------------------------------------------------------------------- integration-test fixtures
@pytest.fixture
def testeng_sqlite_path(tmp_path):
    """Path of a fresh SQLite database file (it does not exist yet)."""
    return str(tmp_path / "testeng.sqlite3")


@pytest.fixture
def testeng_sqlite_url(testeng_sqlite_path):
    """SQLAlchemy URL of a fresh SQLite database file."""
    return "sqlite:///" + testeng_sqlite_path.replace("\\", "/")


def _pg_admin(dsn: str, sql: str) -> None:
    try:
        import psycopg
    except ImportError:
        try:
            import psycopg2
        except ImportError:
            raise RuntimeError("testeng service unavailable: neither psycopg nor psycopg2 is installed") from None
        conn = psycopg2.connect(dsn)
        conn.autocommit = True
        try:
            conn.cursor().execute(sql)
        finally:
            conn.close()
        return
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql)


@pytest.fixture
def testeng_postgres_dsn():
    """DSN (postgresql://user:password@host:port/name) of a fresh, empty PostgreSQL database, dropped afterwards."""
    admin = os.environ.get("TESTENG_POSTGRES_DSN")
    if not admin:
        raise RuntimeError("testeng service unavailable: this run has no PostgreSQL service")
    name = "t_" + uuid.uuid4().hex[:16]
    _pg_admin(admin, f'CREATE DATABASE "{name}"')
    try:
        yield admin.rsplit("/", 1)[0] + "/" + name
    finally:
        _pg_admin(admin, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
