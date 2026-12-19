import pytest

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.sandbox import LocalSandbox
from testeng.adapters.store import Store
from testeng.config import Settings
from testeng.domain.flakiness import RootCause, classify, static_signals, summarize
from testeng.service import Platform


def test_summarize_ignores_skips():
    runs = [{"a": "passed", "b": "failed", "c": "skipped"}, {"a": "failed", "b": "failed", "c": "passed"}]
    assert summarize(runs) == {"a": (1, 2), "b": (2, 2), "c": (0, 1)}


def test_static_signals_and_mitigations():
    assert static_signals(["x = random.choice(names)"]) == [RootCause.RANDOMNESS]
    assert static_signals(["random.seed(1)\nx = random.choice(names)"]) == []
    assert static_signals(["h = datetime.now().hour"]) == [RootCause.TIME]
    assert static_signals(["@freeze_time('2020-01-01')\ndef t():\n    datetime.now()"]) == []
    assert static_signals(["return list(set(tags))"]) == [RootCause.HASH_ORDER]
    assert static_signals(["return sorted(set(tags))"]) == []
    assert static_signals(["os.environ['A'] = '1'"]) == [RootCause.ENVIRONMENT]
    assert static_signals(["def f(tmp_path):\n    open(tmp_path / 'x', 'w')"]) == []


def test_classify_by_experiment():
    p, f = "passed", "failed"
    assert classify(alone_with_fail_seeds=[p, p], alone_with_pass_seeds=[p], alone_repeated=[p, p],
                    signals=[RootCause.RANDOMNESS]) == RootCause.ORDER_DEPENDENT
    assert classify(alone_with_fail_seeds=[f, f], alone_with_pass_seeds=[p, p], alone_repeated=[f, f],
                    signals=[]) == RootCause.HASH_ORDER
    assert classify(alone_with_fail_seeds=[f, p], alone_with_pass_seeds=[f, p], alone_repeated=[f, p],
                    signals=[RootCause.HASH_ORDER, RootCause.TIME]) == RootCause.TIME
    assert classify(alone_with_fail_seeds=[f], alone_with_pass_seeds=[p], alone_repeated=[p, f],
                    signals=[]) == RootCause.UNKNOWN


@pytest.mark.slow
def test_flaky_scan_on_sample(tmp_path, flaky_repo):
    def advice(schema, system, prompt):
        assert schema == "FlakyAdvice" and "MEASURED ROOT CAUSE" in prompt
        return {"explanation": "shared module cache", "fix": "clear the cache in a fixture"}
    cfg = Settings(data_dir=tmp_path / "data", rag="bm25", cache_enabled=False)
    router = LLMRouter(Provider("scripted", ScriptedLLM(advice), cloud=False), None, budget=10)
    p = Platform(cfg, router=router, sandbox=LocalSandbox(), store=Store(cfg.database_url))
    repo_id, rep = p.flaky_scan(str(flaky_repo), runs=10, explain=True)

    found = {f.test_id: f for f in rep.flaky}
    cache = found["tests/test_cache.py::test_lookup_missing_key"]
    assert cache.root_cause == RootCause.ORDER_DEPENDENT
    assert cache.polluter == "tests/test_cache.py::test_remember_stores_value"
    assert cache.fix == "clear the cache in a fixture"
    assert found["tests/test_tags.py::test_unique_tags_keeps_order"].root_cause == RootCause.HASH_ORDER
    ids = found.get("tests/test_ids.py::test_winner_is_not_last")   # random: usually, not always, caught
    if ids is not None:
        assert ids.root_cause == RootCause.RANDOMNESS
    assert set(found) <= {"tests/test_cache.py::test_lookup_missing_key", "tests/test_ids.py::test_winner_is_not_last",
                          "tests/test_tags.py::test_unique_tags_keeps_order"}
    assert rep.at_risk == [("tests/test_clock.py::test_greeting_is_known", ["time"])]
    assert rep.broken == [] and rep.tests == 8

    stored = {r["test_id"]: r for r in p.store.flaky_tests(repo_id)}
    assert stored["tests/test_cache.py::test_lookup_missing_key"]["root_cause"] == "order-dependent"
    # a later scan where a previously flaky test passed every run marks it fixed, keeping first_seen
    first_seen = stored["tests/test_cache.py::test_lookup_missing_key"]["first_seen"]
    p.store.save_flaky_scan(repo_id, [], {"tests/test_cache.py::test_lookup_missing_key"})
    again = {r["test_id"]: r for r in p.store.flaky_tests(repo_id)}
    assert again["tests/test_cache.py::test_lookup_missing_key"]["status"] == "fixed"
    assert again["tests/test_cache.py::test_lookup_missing_key"]["first_seen"] == first_seen
