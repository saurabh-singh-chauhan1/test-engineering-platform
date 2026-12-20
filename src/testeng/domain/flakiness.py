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


# Plain-language reason and usual fix per cause, shown when no LLM explanation was asked for (no API call needed).
CAUSE_HELP: dict[RootCause, tuple[str, str]] = {
    RootCause.ORDER_DEPENDENT: (
        "It shares state with another test (a module-level cache, a global, a singleton): it passes alone and fails "
        "when that test runs first, so a shuffled order breaks it about as often as not.",
        "Reset the shared state between tests (a fixture that clears it, or monkeypatch), or stop keeping it in a "
        "module-level variable."),
    RootCause.HASH_ORDER: (
        "Its result depends on the iteration order of a set (or a dict built from one), which changes with Python's "
        "hash seed on every run.",
        "Do not rely on set order: sort the result, or use dict.fromkeys(items) to drop duplicates while keeping "
        "the original order."),
    RootCause.RANDOMNESS: (
        "The code uses random numbers without a fixed seed, so some runs take the path the test does not expect.",
        "Seed the generator in the test (random.seed or an injected random.Random(0)), or assert on what holds for "
        "every possible result."),
    RootCause.TIME: (
        "It reads the real clock, so the result depends on when it runs (time of day, date, slow machines).",
        "Pass the time in as a parameter or freeze it in the test (monkeypatch the clock)."),
    RootCause.CONCURRENCY: (
        "It depends on how threads, tasks or sleeps are scheduled, which differs from run to run.",
        "Wait for the actual condition (join, an event, a timeout loop) instead of sleeping, and avoid shared "
        "mutable state across threads."),
    RootCause.NETWORK: (
        "It talks to the network, so timeouts, outages or changing data make it fail now and then.",
        "Fake the network call in unit tests (monkeypatch or a local stub server)."),
    RootCause.FILESYSTEM: (
        "It depends on files left behind by earlier runs or tests, or on file system timing.",
        "Use tmp_path for every file the test writes, and never rely on what another test created."),
    RootCause.ENVIRONMENT: (
        "It depends on environment variables, the working folder or other machine settings that vary between runs.",
        "Set what the test needs explicitly with monkeypatch.setenv / monkeypatch.chdir."),
    RootCause.UNKNOWN: (
        "It flips between pass and fail, but the experiments could not pin down one cause.",
        "Run it alone and in the full suite with the failing seeds from the evidence, and look for shared state."),
}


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
