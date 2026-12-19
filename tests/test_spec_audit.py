"""The spec audit, reproducing a failure seen in the first live Gemini run: the model wrote `(10, 0)` for
bulk_discount_percent, copying the code instead of the docstring ("10 or more units get 5%"). The test passed,
killed mutants and was accepted, locking the planted bug in. Now the audit catches it, a probe confirms the code
violates its spec, the bug is reported and the Fixer drops only that case."""

from __future__ import annotations

from pathlib import Path

import pytest

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.sandbox import LocalSandbox
from testeng.adapters.store import Store
from testeng.config import Settings
from testeng.pipeline.engine import TargetProcessor
from testeng.service import Platform

pytestmark = pytest.mark.slow

LIVE_LIKE = '''import pytest
from shopcart.pricing import bulk_discount_percent


@pytest.mark.parametrize("quantity,expected", [(1, 0), (9, 0), (10, 0), (11, 5), (49, 5), (50, 10), (99, 10),
                                               (100, 15), (200, 15)])
def test_bulk_discount_percent_tiers(quantity, expected):
    assert bulk_discount_percent(quantity) == expected


@pytest.mark.parametrize("quantity", [0, -1])
def test_bulk_discount_percent_invalid_quantity(quantity):
    with pytest.raises(ValueError, match="at least 1"):
        bulk_discount_percent(quantity)
'''
FIXED = LIVE_LIKE.replace("(9, 0), (10, 0), (11, 5)", "(9, 0), (11, 5)")


def respond(schema, system, prompt):
    if schema == "GeneratedTests":
        if "ACCEPTED TESTS:" in prompt:
            return {"code": prompt.split("ACCEPTED TESTS:\n<repo_data>\n", 1)[1].split("\n</repo_data>", 1)[0]}
        return {"code": LIVE_LIKE}
    if schema == "SpecAudit":
        return {"contradictions": [
            {"test": "test_bulk_discount_percent_tiers", "call": "bulk_discount_percent(10)", "asserted": "0",
             "spec_expected": "5", "spec_quote": "10 or more units get 5%"},
            # a wrong claim: the code does give 15% at 100 units, so the probe passes and the claim is dropped
            {"test": "test_bulk_discount_percent_tiers", "call": "bulk_discount_percent(100)", "asserted": "15",
             "spec_expected": "15", "spec_quote": "100 or more units get 15% off"},
            # not verifiable: the quote is not in the repo
            {"test": "test_bulk_discount_percent_invalid_quantity", "call": "bulk_discount_percent(0)",
             "asserted": "ValueError", "spec_expected": "0", "spec_quote": "zero quantities are free"},
        ]}
    if schema == "FixedTests":
        assert "asserts bulk_discount_percent(10) == 0" in prompt
        return {"code": FIXED}
    raise AssertionError(schema)


def test_spec_audit_catches_a_bug_locking_test(tmp_path, sample_repo):
    cfg = Settings(data_dir=tmp_path, rag="bm25", cache_enabled=False, max_rounds=1, determinism_runs=2)
    llm = ScriptedLLM(respond)
    p = Platform(cfg, router=LLMRouter(Provider("scripted", llm, cloud=False), None, budget=20),
                 sandbox=LocalSandbox(), store=Store(cfg.database_url))
    run_id = p.start_run(str(sample_repo), only=["bulk_discount_percent"])
    assert p.execute(run_id)["status"] == "done"

    (bug,) = p.store.bugs(run_id)
    assert bug["spec_quote"] == "10 or more units get 5%" and "assert bulk_discount_percent(10) == 5" in bug["repro_code"]
    tests = {t["name"]: t for t in p.store.tests(run_id)}
    assert tests["test_bulk_discount_percent_tiers"]["status"] == "accepted"
    assert "(10, 0)" not in tests["test_bulk_discount_percent_tiers"]["code"]          # only that case was dropped
    assert "(11, 5)" in tests["test_bulk_discount_percent_tiers"]["code"]
    assert tests["test_bulk_discount_percent_invalid_quantity"]["status"] == "accepted"  # unverifiable claim ignored
    assert [c[0] for c in llm.calls].count("SpecAudit") == 1


def test_probe_is_built_from_literals_only():
    from types import SimpleNamespace as C

    probe = TargetProcessor._probe
    assert probe("f", C(call="f(10)", spec_expected="5", raises=False)) == \
        "def test_spec_probe():\n    assert f(10) == 5\n"
    assert "pytest.raises(ValueError)" in probe("f", C(call="f(0)", spec_expected="ValueError", raises=True))
    assert probe("f", C(call="f(x)", spec_expected="5", raises=False)) is None                 # not a literal
    assert probe("f", C(call="g(1)", spec_expected="5", raises=False)) is None                 # another function
    assert probe("f", C(call="f(1)", spec_expected="__import__('os')", raises=False)) is None  # not a literal
    assert probe("f", C(call="f(1)", spec_expected="os.system('x')", raises=True)) is None     # not a class name


SPEC_TABLE = LIVE_LIKE.replace("(10, 0)", "(10, 5)")   # follows the docstring, so case 10 fails on the buggy code


def test_bug_case_is_split_out_of_a_parametrized_test(tmp_path, sample_repo):
    def respond2(schema, system, prompt):
        if schema == "GeneratedTests":
            if "ACCEPTED TESTS:" in prompt:
                return {"code": prompt.split("ACCEPTED TESTS:\n<repo_data>\n", 1)[1].split("\n</repo_data>", 1)[0]}
            return {"code": SPEC_TABLE}
        if schema == "Classification":
            return {"failures": [{"test": "test_bulk_discount_percent_tiers", "verdict": "code_bug", "confidence": 0.9,
                                  "reasoning": "docstring: 10 units get 5%", "spec_quote": "10 or more units get 5%",
                                  "expected": "5", "actual": "0"}]}
        if schema == "FixedTests":
            assert "Remove only the failing case" in prompt
            return {"code": FIXED}
        if schema == "SpecAudit":
            return {"contradictions": []}
        raise AssertionError(schema)

    cfg = Settings(data_dir=tmp_path, rag="bm25", cache_enabled=False, max_rounds=1, determinism_runs=2)
    p = Platform(cfg, router=LLMRouter(Provider("scripted", ScriptedLLM(respond2), cloud=False), None, budget=20),
                 sandbox=LocalSandbox(), store=Store(cfg.database_url))
    run_id = p.start_run(str(sample_repo), only=["bulk_discount_percent"])
    assert p.execute(run_id)["status"] == "done"
    (bug,) = p.store.bugs(run_id)                                   # reported once, with the original table as repro
    assert "(10, 5)" in bug["repro_code"]
    tests = {t["name"]: t for t in p.store.tests(run_id)}
    assert tests["test_bulk_discount_percent_tiers"]["status"] == "accepted"   # the other 8 cases are kept
    assert "(10, 5)" not in tests["test_bulk_discount_percent_tiers"]["code"]


LEAP_TABLE = '''import pytest
from leap_year_pkg.dates import is_leap_year


@pytest.mark.parametrize("year, expected", [(2024, True), (2023, False), (2000, True), (1900, False)],
                         ids=["y2024", "y2023", "y2000", "y1900"])
def test_known_values(year, expected):
    assert is_leap_year(year) is expected
'''


def test_fixer_that_flips_the_expectation_is_caught_deterministically(tmp_path):
    """Seen in the live eval: told to drop the failing case, the Fixer instead flipped (2000, True) to
    (2000, False), and the audit did not object. The final check compares expectations per parametrize row with the
    bug reproduction and removes that row mechanically."""
    def respond3(schema, system, prompt):
        if schema == "GeneratedTests":
            if "ACCEPTED TESTS:" in prompt:
                return {"code": prompt.split("ACCEPTED TESTS:\n<repo_data>\n", 1)[1].split("\n</repo_data>", 1)[0]}
            return {"code": LEAP_TABLE}
        if schema == "Classification":
            return {"failures": [{"test": "test_known_values", "verdict": "code_bug", "confidence": 0.95,
                                  "reasoning": "2000 is divisible by 400",
                                  "spec_quote": "century years, which must be divisible by 400",
                                  "expected": "True", "actual": "False"}]}
        if schema == "FixedTests":
            return {"code": LEAP_TABLE.replace("(2000, True)", "(2000, False)")}   # the flip
        if schema == "SpecAudit":
            return {"contradictions": []}                                          # the audit misses it
        raise AssertionError(schema)

    repo = Path(__file__).resolve().parents[1] / "benchmarks" / "known_bugs" / "leap_year" / "buggy"
    cfg = Settings(data_dir=tmp_path, rag="bm25", cache_enabled=False, max_rounds=1, determinism_runs=2)
    p = Platform(cfg, router=LLMRouter(Provider("scripted", ScriptedLLM(respond3), cloud=False), None, budget=20),
                 sandbox=LocalSandbox(), store=Store(cfg.database_url))
    run_id = p.start_run(str(repo), only=["is_leap_year"])
    assert p.execute(run_id)["status"] == "done"
    (bug,) = p.store.bugs(run_id)
    (test,) = [t for t in p.store.tests(run_id) if t["name"] == "test_known_values"]
    assert test["status"] == "accepted"
    assert "2000" not in test["code"] and "(1900, False)" in test["code"] and "y2000" not in test["code"]
    assert any(g["gate"] == "not bug-locking" and g["passed"] for g in test["gate_results"])
    accepted = (p.run_dir(run_id) / "accepted" / "tests" / "testeng").glob("*.py")
    assert all("2000" not in f.read_text() for f in accepted)
