"""Failure Classifier, deterministic part.

Most failures of a generated test are obviously the test's fault (bad import, wrong call signature, unknown
fixture) or the environment's (a missing third-party package), and need no LLM. Only assertion failures, missing
expected exceptions and exceptions raised inside the code under test are ambiguous; those go to the LLM, whose
"code bug" verdict is accepted only with a quote of the spec it relies on that is found verbatim in the repo
(`verify_quote`).
"""

from __future__ import annotations

import re

from .models import FailureVerdict, TestCaseResult, Verdict

_SIGNATURE = re.compile(r"(missing \d+ required (positional|keyword-only) argument|unexpected keyword argument|"
                        r"takes \d+ positional argument|takes from \d+ to \d+ positional|got multiple values for)")
_TEST_ERRORS = ("NameError", "SyntaxError", "IndentationError", "UnboundLocalError", "fixture '")
_FRAME = re.compile(r"^([^\s:][^:\n]*\.py):(\d+): (?:in \S+|(\w+(?:\.\w+)*))", re.M)


def raised_in(details: str) -> str | None:
    """File (forward slashes) of the innermost frame in a pytest traceback."""
    frames = _FRAME.findall(details or "")
    return frames[-1][0].replace("\\", "/") if frames else None


def classify_by_rules(result: TestCaseResult, *, test_file: str, repo_packages: set[str]) -> FailureVerdict | None:
    """A verdict when the evidence is unambiguous, else None (ask the LLM)."""
    text = f"{result.message}\n{result.details}"
    unit = result.unit

    if "testeng service unavailable" in text:  # the run has no database service (integration tests)
        reason = text.split("testeng service unavailable:", 1)[-1].strip().splitlines()[0][:200]
        return FailureVerdict(unit, Verdict.ENVIRONMENT, f"no database service: {reason}", 0.95)
    missing = re.search(r"No module named '([\w.]+)'", text)
    if missing:
        top = missing.group(1).split(".")[0]
        if top in repo_packages:
            return FailureVerdict(unit, Verdict.TEST_BUG, f"imports a module path that does not exist: "
                                                         f"{missing.group(1)}", 0.95)
        return FailureVerdict(unit, Verdict.ENVIRONMENT, f"package '{top}' is not installed in the sandbox", 0.9)
    if "cannot import name" in text:
        return FailureVerdict(unit, Verdict.TEST_BUG, "imports a name that does not exist", 0.95)
    if any(e in text for e in _TEST_ERRORS):
        kind = next(e for e in _TEST_ERRORS if e in text).strip("' ")
        return FailureVerdict(unit, Verdict.TEST_BUG, f"{kind} in the test", 0.9)
    if "TypeError" in text and _SIGNATURE.search(text):
        return FailureVerdict(unit, Verdict.TEST_BUG, "calls the function with the wrong arguments", 0.9)
    if "PolicyViolation" in text or "testeng guard" in text:
        return FailureVerdict(unit, Verdict.TEST_BUG, "tried to use the network or start a process", 0.95)
    if result.outcome == "error" and "collect" in text.lower():
        return FailureVerdict(unit, Verdict.TEST_BUG, "the test file failed to load", 0.9)
    where = raised_in(result.details)
    if where and where.endswith(test_file.split("/")[-1]) and "AssertionError" not in text and \
            "DID NOT RAISE" not in text and "assert " not in result.message:
        return FailureVerdict(unit, Verdict.TEST_BUG, "error raised by the test's own code", 0.8)
    return None


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower().strip("\"'`. ")


def verify_quote(quote: str, sources: list[str], min_len: int = 12) -> bool:
    """True if `quote` appears (whitespace and case insensitive) in one of the spec sources."""
    q = _norm(quote)
    if len(q) < min_len:
        return False
    return any(q in _norm(s) for s in sources)
