"""Phase 8: the eval harness scores against ground truth (buggy vs fixed repos), not against the model's claims."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.sandbox import LocalSandbox
from testeng.adapters.store import Store
from testeng.config import Settings
from testeng.evals import evaluate_case, gate, load_cases, report_markdown, summarize
from testeng.service import Platform

BENCH = Path(__file__).resolve().parents[1] / "benchmarks" / "known_bugs"

LEAP = '''from leap_year_pkg.dates import is_leap_year


def test_leap_regular_years():
    assert is_leap_year(2024) is True
    assert is_leap_year(2023) is False


def test_leap_2000_is_leap():
    assert is_leap_year(2000) is True


def test_leap_2000_not_leap():
    assert is_leap_year(2000) is False
'''
TITLE = '''from control_titlecase_pkg.text import title_case


def test_title_case_basic():
    assert title_case("hello wORLD") == "Hello World"


def test_title_case_collapses_spaces():
    assert title_case("hello   world") == "Hello World"
'''


def respond(schema, system, prompt):
    if schema == "GeneratedTests":
        if "ACCEPTED TESTS:" in prompt:
            return {"code": prompt.split("ACCEPTED TESTS:\n<repo_data>\n", 1)[1].split("\n</repo_data>", 1)[0]}
        return {"code": LEAP if "is_leap_year" in prompt else TITLE}
    if schema == "Classification":
        names = re.findall(r"^def (test_\w+)", prompt.split("FAILING TESTS:", 1)[1], re.M)
        out = []
        for n in names:
            if n == "test_leap_2000_is_leap":
                out.append({"test": n, "verdict": "code_bug", "confidence": 0.9, "reasoning": "2000 is divisible by 400",
                            "spec_quote": "except century years, which must be divisible by 400",
                            "expected": "True", "actual": "False"})
            elif n == "test_title_case_collapses_spaces":   # a confident but wrong claim: the code is fine
                out.append({"test": n, "verdict": "code_bug", "confidence": 0.8, "reasoning": "spaces not collapsed",
                            "spec_quote": "words are split on single spaces", "expected": "Hello World",
                            "actual": "Hello   World"})
            else:
                out.append({"test": n, "verdict": "test_bug", "confidence": 0.6, "reasoning": "wrong"})
        return {"failures": out}
    if schema == "SpecAudit":
        return {"contradictions": []}
    if schema == "FixedTests":
        raise AssertionError("no fixes expected in this scenario")
    raise AssertionError(schema)


@pytest.mark.slow
def test_harness_scores_against_ground_truth(tmp_path):
    base = Settings(data_dir=tmp_path, rag="bm25", cache_enabled=False, max_rounds=1, determinism_runs=2)

    def make(case_dir):
        cfg = replace(base, data_dir=tmp_path / case_dir.name)
        router = LLMRouter(Provider("scripted", ScriptedLLM(respond), cloud=False), None, budget=20)
        return Platform(cfg, router=router, sandbox=LocalSandbox(), store=Store(cfg.database_url))

    cases = load_cases(BENCH, ["leap_year", "control_titlecase"])
    results = {r.case: r for r in (evaluate_case(c, make) for c in cases)}
    leap, control = results["leap_year"], results["control_titlecase"]
    assert not leap.error and not control.error, (leap.error, control.error)
    # the 2000 test fails on the buggy code, passes on the fixed: a confirmed detection
    assert leap.detected and leap.true_reports == 1 and leap.false_reports == 0
    # "2000 is not a leap year" passes on the buggy code; it checks the same call the bug report disputes, so the
    # pipeline rejects it instead of accepting a test that would block the fix (found by this eval, then fixed)
    assert leap.bug_locking == 0 and leap.accepted == 1
    # the control has no bug: the classifier's confident claim is counted as a false report
    assert control.kind == "control" and control.false_reports == 1 and not control.detected

    summary = summarize(list(results.values()))
    assert summary["detection_rate"] == 1.0 and summary["false_report_rate"] == 0.5
    assert summary["bug_locking_rate"] == 0
    assert "| leap_year | bug | yes |" in report_markdown(list(results.values()), summary)
    assert gate(summary, summary) == []
    worse = gate(summary | {"detection_rate": 0.5, "false_report_rate": 0.75}, summary)
    assert len(worse) == 2


def test_gate_tolerances():
    base = {"detection_rate": 0.5, "acceptance_rate": 0.6, "false_report_rate": 0.1}
    assert gate({"detection_rate": 0.5, "acceptance_rate": 0.55, "false_report_rate": 0.1}, base) == []
    assert gate({"detection_rate": 0.5, "acceptance_rate": 0.45, "false_report_rate": 0.1}, base) == [
        "acceptance_rate: 0.45 vs baseline 0.6 (allowed drop 0.1)"]
    assert gate({"errors": 1, **base}, base) == ["1 case(s) errored"]


def test_replay_mode_never_calls_the_model(tmp_path):
    from pydantic import BaseModel

    from testeng.adapters.llm.cache import CachedLLM
    from testeng.adapters.llm.errors import LLMError

    class A(BaseModel):
        x: int
    live = CachedLLM(ScriptedLLM(lambda *a: {"x": 1}), tmp_path, "ns")
    assert live.structured(system="s", prompt="p", schema=A).x == 1          # recorded
    inner = ScriptedLLM(lambda *a: {"x": 2})
    replay = CachedLLM(inner, tmp_path, "ns", replay_only=True)
    assert replay.structured(system="s", prompt="p", schema=A).x == 1        # replayed
    with pytest.raises(LLMError, match="replay mode"):
        replay.structured(system="s", prompt="other", schema=A)
    assert inner.calls == []
