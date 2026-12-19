"""Flaky-test classification rules (pure).

Root causes are decided by experiment first (order, hash seed, isolation) and by static signals only when the test
fails even when run alone with a fixed seed. Static signals also mark *at-risk* tests: currently stable, but reading
the real clock, unseeded randomness or the network, so they can start failing at any time.
"""

from __future__ import annotations

import re
from enum import StrEnum


class RootCause(StrEnum):
    ORDER_DEPENDENT = "order-dependent"   # passes alone, fails after a specific other test (shared state)
    HASH_ORDER = "hash-order"             # outcome follows PYTHONHASHSEED (set/dict-of-set iteration order)
    RANDOMNESS = "randomness"
    TIME = "time"
    CONCURRENCY = "concurrency"
    NETWORK = "network"
    FILESYSTEM = "filesystem"
    ENVIRONMENT = "environment"
    UNKNOWN = "unknown"


# (cause, pattern, mitigated-by pattern)
SIGNALS: list[tuple[RootCause, str, str]] = [
    (RootCause.RANDOMNESS, r"\brandom\.(random|choice|choices|randint|shuffle|sample|uniform|randrange)\b|"
                           r"\buuid\.uuid[14]\(|\bsecrets\.", r"random\.seed\(|Random\(\d|monkeypatch.*random"),
    (RootCause.TIME, r"\b(datetime|date)\.(now|today|utcnow)\(|\btime\.(time|monotonic|perf_counter)\(",
     r"freeze_?time|freezegun|time_machine|monkeypatch.*(datetime|time)"),
    (RootCause.CONCURRENCY, r"\b(asyncio|threading|concurrent\.futures|multiprocessing)\b|\btime\.sleep\(", ""),
    (RootCause.NETWORK, r"\b(socket|requests|httpx|urllib\.request|aiohttp|http\.client)\b", r"respx|responses|"
                                                                                               r"mock"),
    (RootCause.FILESYSTEM, r"\bopen\(|\.write_text\(|\.write_bytes\(|\bos\.(remove|unlink|listdir|scandir)\(|"
                           r"\bglob\.glob\(|\btempfile\.", r"tmp_path|tmpdir"),
    (RootCause.ENVIRONMENT, r"\bos\.environ\b|\bos\.getenv\(", r"monkeypatch\.(setenv|delenv)"),
    (RootCause.HASH_ORDER, r"\bset\(|\bfrozenset\(|\{[^:{}]+,[^:{}]+\}", r"sorted\("),
]

RISKY = {RootCause.RANDOMNESS, RootCause.TIME, RootCause.NETWORK, RootCause.CONCURRENCY}


def static_signals(texts: list[str]) -> list[RootCause]:
    """Causes suggested by the code of a test and the functions it calls, in SIGNALS order."""
    joined = "\n".join(texts)
    found = []
    for cause, pattern, mitigation in SIGNALS:
        if re.search(pattern, joined) and not (mitigation and re.search(mitigation, joined)):
            found.append(cause)
    return found


def summarize(runs: list[dict[str, str]]) -> dict[str, tuple[int, int]]:
    """test id -> (failures, runs it took part in). Skips are ignored."""
    out: dict[str, list[int]] = {}
    for run in runs:
        for test, outcome in run.items():
            if outcome == "skipped":
                continue
            f, n = out.setdefault(test, [0, 0])
            out[test] = [f + (outcome in ("failed", "error")), n + 1]
    return {t: (f, n) for t, (f, n) in out.items()}


def classify(*, alone_with_fail_seeds: list[str], alone_with_pass_seeds: list[str], alone_repeated: list[str],
             signals: list[RootCause]) -> RootCause:
    """Decide the root cause of a test seen both passing and failing in shuffled full-suite runs.

    - Passes alone, even with the hash seeds of the failing runs -> another test changes shared state.
    - Alone, fails with the failing runs' seeds and passes with the passing runs' -> hash ordering.
    - Mixed when repeated alone with one fixed seed -> intrinsic nondeterminism; static signals name it.
    """
    failed = {"failed", "error"}
    if alone_with_fail_seeds and all(o == "passed" for o in alone_with_fail_seeds) and \
            all(o == "passed" for o in alone_repeated):
        return RootCause.ORDER_DEPENDENT
    if alone_with_fail_seeds and alone_with_pass_seeds and all(o in failed for o in alone_with_fail_seeds) and \
            all(o == "passed" for o in alone_with_pass_seeds) and len(set(alone_repeated)) <= 1:
        return RootCause.HASH_ORDER
    intrinsic = [s for s in signals if s not in (RootCause.HASH_ORDER,)]
    return intrinsic[0] if intrinsic else RootCause.UNKNOWN
