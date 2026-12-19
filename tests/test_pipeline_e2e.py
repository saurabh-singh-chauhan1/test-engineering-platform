"""The whole pipeline on the sample repo, offline: a scripted LLM plays writer, fixer and classifier.

The script is adversarial on purpose. Round 1 contains one test of each kind the gates must handle:
  test_bulk_tiers                 good: accepted
  test_bulk_rejects_negative      calls a misspelt name: a test bug the Fixer repairs, then accepted
  test_bulk_ten_units_get_five    follows the docstring: exposes the planted bug -> suspected bug, never "fixed"
  test_bulk_network               opens a socket: policy violation; the Fixer deletes it -> rejected
  test_bulk_duplicate             adds nothing beyond test_bulk_tiers -> rejected as redundant
  test_bulk_hash_seed             passes only under some hash seeds -> rejected as flaky
Round 2 is shown the surviving mutants and adds test_bulk_mid_tier, which kills them.
"""

from __future__ import annotations

import json
import re
import subprocess

import pytest

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.sandbox import DockerError, DockerSandbox, LocalSandbox
from testeng.adapters.store import Store
from testeng.config import Settings
from testeng.service import Platform

pytestmark = pytest.mark.slow

from testeng.demo import FIXED, ROUND1, ROUND2_EXTRA, respond  # noqa: E402,F401  (shared with `testeng demo`)


def _docker_ready() -> bool:
    try:
        DockerSandbox().check()
        return subprocess.run(["docker", "image", "inspect", "testeng-runner:py312"], capture_output=True).returncode == 0
    except (DockerError, FileNotFoundError):
        return False


@pytest.fixture(params=["local", pytest.param("docker", marks=pytest.mark.docker)])
def platform(request, tmp_path):
    if request.param == "docker" and not _docker_ready():
        pytest.skip("Docker daemon or testeng-runner:py312 image not available")
    sandbox = LocalSandbox() if request.param == "local" else DockerSandbox()
    cfg = Settings(data_dir=tmp_path / "data", llm_bulk="scripted", llm_hard="scripted", max_attempts=3,
                   max_rounds=2, determinism_runs=5, max_mutants=30, cache_enabled=False, sandbox=request.param,
                   rag="bm25")
    llm = ScriptedLLM(respond)
    router = LLMRouter(Provider("scripted", llm, cloud=False), None, budget=50)
    p = Platform(cfg, router=router, sandbox=sandbox, store=Store(cfg.database_url))
    p.llm = llm
    yield p
    if isinstance(sandbox, DockerSandbox):
        sandbox.close()


def test_full_run_on_sample_repo(platform, sample_repo):
    run_id = platform.start_run(str(sample_repo), only=["bulk_discount_percent"])
    run = platform.execute(run_id)
    assert run["status"] == "done", run["error"]

    tests = {t["name"]: t for t in platform.store.tests(run_id)}
    status = {n: t["status"] for n, t in tests.items()}
    assert status == {
        "test_bulk_tiers": "accepted",
        "test_bulk_rejects_negative": "accepted",
        "test_bulk_mid_tier": "accepted",
        "test_bulk_ten_units_get_five": "suspected_bug",
        "test_bulk_network": "rejected",
        "test_bulk_duplicate": "rejected",
        "test_bulk_hash_seed": "rejected",
    }
    assert "redundant" in tests["test_bulk_duplicate"]["reason"]
    assert "flaky" in tests["test_bulk_hash_seed"]["reason"]
    assert "dropped by the Fixer" in tests["test_bulk_network"]["reason"]
    assert "network" in tests["test_bulk_network"]["reason"] or "socket" in tests["test_bulk_network"]["reason"]
    assert tests["test_bulk_rejects_negative"]["attempts"] == 2

    # the planted bug is reported with a verified quote and a standalone reproduction
    (bug,) = platform.store.bugs(run_id)
    assert bug["spec_quote"] == "10 or more units get 5%"
    assert "def test_bulk_ten_units_get_five" in bug["repro_code"] and "test_bulk_tiers" not in bug["repro_code"]
    assert "import os" not in bug["repro_code"]  # the reproduction is Ruff-cleaned like accepted tests

    # metrics: the function was untested; now fully covered and nearly every mutant is killed
    (target,) = platform.store.targets(run_id)
    m = target["metrics"]
    assert m["lines_before"] == 0 and m["lines_after"] == m["lines_total"]
    assert m["branches_after"] == m["branches_total"]
    assert m["mutants_killed_before"] == 0 and m["mutants_killed_after"] >= m["mutants_total"] - 2
    metrics = platform.store.metrics(run_id)
    assert metrics["coverage_after"] > metrics["coverage_before"]
    assert metrics["accepted"] == 3 and metrics["bugs"] == 1

    # outputs: the accepted file holds exactly the accepted tests and passes on its own
    out = platform.run_dir(run_id)
    files = list((out / "accepted").rglob("test_*.py"))
    assert len(files) == 1
    code = files[0].read_text(encoding="utf-8")
    assert re.findall(r"^def (test_\w+)", code, re.M) == ["test_bulk_tiers", "test_bulk_rejects_negative",
                                                          "test_bulk_mid_tier"]
    assert "import socket" not in code and "import os" not in code  # unused imports removed
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "Suspected bugs" in report and "10 or more units get 5%" in report
    assert (out / "patch.diff").read_text(encoding="utf-8").startswith("diff --git")
    assert list((out / "bugs").glob("*.py"))

    # the LLM was asked to classify only the ambiguous failure (rules handled the NameError and the guard)
    calls = [c[0] for c in platform.llm.calls]
    assert calls.count("GeneratedTests") == 2 and calls.count("Classification") == 1
    assert calls.count("FixedTests") == 1

    # applying copies the tests into a repo folder and refuses to overwrite
    dest = out / "apply-target"
    written = platform.apply(run_id, str(dest))
    assert [w.name for w in written] == [files[0].name]
    with pytest.raises(Exception, match="already exists"):
        platform.apply(run_id, str(dest))


def test_run_pauses_on_budget_and_resumes(platform, sample_repo):
    from testeng.adapters.llm.errors import BudgetExhausted

    platform.router.budget = 0
    platform.router.hard_provider.cloud = True   # pretend the scripted model is a paid cloud model
    run_id = platform.start_run(str(sample_repo), only=["parse_quantity"])
    with pytest.raises(BudgetExhausted):
        platform.execute(run_id)
    run = platform.store.get_run(run_id)
    assert run["status"] == "paused" and "TESTENG_RUN_BUDGET_CALLS" in run["error"]
    assert (platform.run_dir(run_id) / "baseline.json").exists()   # finished nodes are kept

    def parse_tests(schema, system, prompt):
        if schema == "SpecAudit":
            return {"contradictions": []}
        assert schema == "GeneratedTests"
        return {"code": "from shopcart.textutil import parse_quantity\n\n\ndef test_parse_quantity_count():\n"
                        "    assert parse_quantity('3 x Blue mug') == (3, 'Blue mug')\n"}
    platform.llm.respond = parse_tests
    platform.router.budget = 10
    run = platform.execute(run_id, resume=True)
    assert run["status"] == "done"
    assert [t["status"] for t in platform.store.tests(run_id)] == ["accepted"]
    assert json.loads((platform.run_dir(run_id) / "targets.json").read_text())[0]["function"]["qualname"] == \
        "parse_quantity"
