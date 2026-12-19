"""Phase 9 end to end: an integration run on samples/bookstore with a scripted LLM, and a real PostgreSQL service
(both sandboxes) giving every test a fresh database on a network that reaches nothing else."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.sandbox import DockerError, DockerSandbox, LocalSandbox
from testeng.adapters.store import Store
from testeng.agents.agents import INTEGRATION_WRITER_SYSTEM
from testeng.analysis.repo import profile_repo
from testeng.config import Settings
from testeng.execution.pytest_runner import PytestRunner
from testeng.execution.workspace import Workspace
from testeng.service import Platform
from testeng.services import PostgresService

pytestmark = pytest.mark.slow
BOOKSTORE = Path(__file__).resolve().parents[1] / "samples" / "bookstore"
LAST_COPIES = "An order may take the last copies: reserving exactly the number in stock leaves 0 in stock."

RESERVE_TESTS = '''import pytest

from bookstore.catalog import OutOfStock, add_book, get_book, reserve
from bookstore.db import connect


def _shop(path):
    conn = connect(path)
    add_book(conn, "111", "Dune", 1500, stock=3)
    return conn


def test_reserve_takes_copies_out_of_stock(testeng_sqlite_path):
    conn = _shop(testeng_sqlite_path)
    assert reserve(conn, "111", 2) == 1
    assert get_book(conn, "111").stock == 1


def test_reserve_last_copies(testeng_sqlite_path):
    conn = _shop(testeng_sqlite_path)
    assert reserve(conn, "111", 3) == 0


def test_reserve_rejects_bad_requests(testeng_sqlite_path):
    conn = _shop(testeng_sqlite_path)
    with pytest.raises(ValueError, match="positive"):
        reserve(conn, "111", 0)
    with pytest.raises(KeyError):
        reserve(conn, "999", 1)
    with pytest.raises(OutOfStock, match="3 in stock"):
        reserve(conn, "111", 5)
    assert get_book(conn, "111").stock == 3
'''

CHECKOUT_TESTS = '''import json
import urllib.request

import pytest

from bookstore.catalog import add_book, get_book
from bookstore.checkout import checkout
from bookstore.db import connect


def _shop(path):
    conn = connect(path)
    add_book(conn, "111", "Dune", 1500, stock=5)
    add_book(conn, "222", "Emma", 1000, stock=4)
    return conn


class _Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.body).encode()


def test_checkout_stores_the_order_and_takes_stock(testeng_sqlite_path):
    conn = _shop(testeng_sqlite_path)
    order = checkout(conn, {"111": 2, "222": 1})
    assert tuple(conn.execute("SELECT currency, total FROM orders WHERE id = ?", (order,)).fetchone()) == ("USD", 40.0)
    lines = conn.execute("SELECT isbn, quantity FROM order_lines WHERE order_id = ? ORDER BY isbn", (order,))
    assert [tuple(r) for r in lines] == [("111", 2), ("222", 1)]
    assert (get_book(conn, "111").stock, get_book(conn, "222").stock) == (3, 3)


def test_checkout_is_all_or_nothing(testeng_sqlite_path):
    conn = _shop(testeng_sqlite_path)
    with pytest.raises(KeyError):
        checkout(conn, {"111": 2, "999": 1})
    assert get_book(conn, "111").stock == 5
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_checkout_converts_with_the_rate_service(testeng_sqlite_path, monkeypatch):
    conn = _shop(testeng_sqlite_path)
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: _Response({"rates": {"eur": 0.5}}))
    order = checkout(conn, {"111": 1}, currency="eur")
    assert tuple(conn.execute("SELECT currency, total FROM orders WHERE id = ?", (order,)).fetchone()) == ("EUR", 7.5)


def test_checkout_rejects_an_empty_order(testeng_sqlite_path):
    with pytest.raises(ValueError, match="at least one item"):
        checkout(_shop(testeng_sqlite_path), {})
'''


def respond(schema: str, system: str, prompt: str) -> dict:
    if schema == "GeneratedTests":
        assert system == INTEGRATION_WRITER_SYSTEM and "RESOURCES (integration tests)" in prompt
        return {"code": RESERVE_TESTS if "TARGET: `reserve`" in prompt else CHECKOUT_TESTS}
    if schema == "Classification":
        names = re.search(r"Classify each failing test: (.+)\.$", prompt, re.M).group(1).split(", ")
        return {"failures": [
            {"test": n, "verdict": "code_bug", "reasoning": "reserving every copy must be allowed",
             "spec_quote": LAST_COPIES, "expected": "0", "actual": "OutOfStock", "confidence": 0.9}
            if n == "test_reserve_last_copies" else
            {"test": n, "verdict": "test_bug", "reasoning": "?", "confidence": 0.5} for n in names]}
    if schema == "SpecAudit":
        return {"contradictions": []}
    raise AssertionError(f"unexpected {schema} call")


def test_integration_run_on_the_bookstore(tmp_path):
    cfg = Settings(data_dir=tmp_path / "data", llm_bulk="scripted", llm_hard="scripted", max_attempts=3,
                   max_rounds=1, determinism_runs=3, max_mutants=20, cache_enabled=False, rag="bm25")
    llm = ScriptedLLM(respond)
    p = Platform(cfg, router=LLMRouter(Provider("scripted", llm, cloud=False), None, budget=50), sandbox=LocalSandbox(),
                 store=Store(cfg.database_url))
    run_id = p.start_run(str(BOOKSTORE), only=["reserve", "checkout"], kind="integration")
    assert p.execute(run_id)["status"] == "done"

    targets = {t["symbol"]: t for t in p.store.targets(run_id)}
    assert set(targets) == {"reserve", "checkout"}
    assert all(t["test_path"].startswith("tests/testeng/integration/") for t in targets.values())
    prompts = [pr for schema, pr in llm.calls if schema == "GeneratedTests"]
    checkout_prompt = next(pr for pr in prompts if "TARGET: `checkout`" in pr)
    assert "def reserve(" in checkout_prompt and "def fetch_rates(" in checkout_prompt  # real collaborators shown
    assert "testeng_sqlite_path" in checkout_prompt

    tests = {t["name"]: t for t in p.store.tests(run_id)}
    accepted = {n for n, t in tests.items() if t["status"] == "accepted"}
    assert {"test_reserve_takes_copies_out_of_stock", "test_checkout_stores_the_order_and_takes_stock",
            "test_checkout_is_all_or_nothing", "test_checkout_converts_with_the_rate_service"} <= accepted
    assert tests["test_reserve_last_copies"]["status"] == "suspected_bug"
    bugs = p.store.bugs(run_id)
    assert len(bugs) == 1 and bugs[0]["spec_quote"] == LAST_COPIES
    m = p.store.metrics(run_id)
    assert m["mutation_after"] > m["mutation_before"] and m["coverage_after"] > m["coverage_before"]
    patch = (p.run_dir(run_id) / "patch.diff").read_text()
    assert "tests/testeng/integration/test_checkout_checkout.py" in patch
    assert "Tests:** integration" in (p.run_dir(run_id) / "report.md").read_text()


def test_spec_audit_catches_a_bug_locking_integration_test(tmp_path):
    """Live run: a passing test expected OutOfStock for `reserve(conn, isbn, <all copies>)`. Its call needs the
    test's own connection, so no probe could be built from literals and the audit claim was dropped. Now the probe
    is the test itself with the documented check swapped in: it fails, the bug is reported, the case removed."""
    locking = RESERVE_TESTS.replace(
        '    assert reserve(conn, "111", 3) == 0\n',
        '    with pytest.raises(OutOfStock):\n        reserve(conn, "111", 3)\n')
    without = locking.split("def test_reserve_last_copies", 1)[0].rstrip() + "\n\n\n" + \
        "def test_reserve_rejects_bad_requests" + locking.split("def test_reserve_rejects_bad_requests", 1)[1]
    audits = []

    def answer(schema: str, system: str, prompt: str) -> dict:
        if schema == "GeneratedTests":
            return {"code": locking if "TARGET: `reserve`" in prompt else CHECKOUT_TESTS}
        if schema == "SpecAudit":
            audits.append(prompt)
            if len(audits) > 1 or "test_reserve_last_copies" not in prompt:
                return {"contradictions": []}
            return {"contradictions": [{"test": "test_reserve_last_copies", "call": 'reserve(conn, "111", 3)',
                                        "asserted": "raises OutOfStock", "spec_expected": "0", "raises": False,
                                        "spec_quote": LAST_COPIES}]}
        if schema == "FixedTests":
            return {"code": without}
        return respond(schema, system, prompt)

    cfg = Settings(data_dir=tmp_path / "data", llm_bulk="scripted", llm_hard="scripted", max_attempts=3,
                   max_rounds=1, determinism_runs=3, max_mutants=20, cache_enabled=False, rag="bm25")
    p = Platform(cfg, router=LLMRouter(Provider("scripted", ScriptedLLM(answer), cloud=False), None, budget=50),
                 sandbox=LocalSandbox(), store=Store(cfg.database_url))
    run_id = p.start_run(str(BOOKSTORE), only=["reserve"], kind="integration")
    assert p.execute(run_id)["status"] == "done"
    bugs = p.store.bugs(run_id)
    assert len(bugs) == 1 and bugs[0]["spec_quote"] == LAST_COPIES
    assert "def _shop(path)" in bugs[0]["repro_code"]                     # the probe kept the test's own setup
    tests = {t["name"]: t["status"] for t in p.store.tests(run_id)}
    assert tests.get("test_reserve_last_copies") != "accepted"           # the bug-locking test is not kept
    assert tests["test_reserve_takes_copies_out_of_stock"] == "accepted"


# ------------------------------------------------------------------------------------------------ real PostgreSQL
PG_TESTS = '''import socket

import psycopg


def _roundtrip(dsn):
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE TABLE books (isbn text PRIMARY KEY)")   # fails if the database is not fresh
        conn.execute("INSERT INTO books VALUES ('111')")
        return conn.execute("SELECT count(*) FROM books").fetchone()[0]


def test_first(testeng_postgres_dsn):
    assert _roundtrip(testeng_postgres_dsn) == 1


def test_second(testeng_postgres_dsn):
    assert _roundtrip(testeng_postgres_dsn) == 1


def test_internet_is_unreachable():
    socket.create_connection(("1.1.1.1", 80), timeout=3)
'''


def _docker_ready() -> bool:
    try:
        DockerSandbox().check()
        return subprocess.run(["docker", "image", "inspect", "testeng-runner:py312"], capture_output=True).returncode == 0
    except (DockerError, FileNotFoundError):
        return False


@pytest.mark.docker
@pytest.mark.parametrize("kind", ["local", "docker"])
def test_real_postgres_service_gives_each_test_a_fresh_database(tmp_path, kind):
    if not _docker_ready():
        pytest.skip("Docker daemon or testeng-runner:py312 image not available")
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_pg.py").write_text(PG_TESTS)
    ws = Workspace.create(repo, tmp_path / "ws")
    sandbox = LocalSandbox() if kind == "local" else DockerSandbox()
    if kind == "docker":
        sandbox.ensure_image(["psycopg[binary]>=3.2"])   # the repo's own driver, baked in like any dependency
    svc = PostgresService()
    try:
        runner = PytestRunner(sandbox, ws, profile_repo(repo), timeout=300)
        runner.service_env = svc.start(sandbox)
        run = runner.run(["tests/test_pg.py"], guard=True, seed=7)
    finally:
        svc.stop()
        if isinstance(sandbox, DockerSandbox):
            sandbox.close()
    by = {r.unit: r for r in run.results}
    assert by["test_first"].outcome == "passed" and by["test_second"].outcome == "passed", run.summary()
    assert by["test_internet_is_unreachable"].outcome == "failed"
    assert svc.container == "" and svc.network == ""
