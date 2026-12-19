"""Risk Prioritizer: where should test-writing effort go first?

    risk = gap x log2(1 + complexity) x (1 + log2(1 + churn)) x size

- gap: how untested the function is, 0.15 + 0.85 x (1 - coverage). The floor keeps complex, fully covered
  functions on the list (coverage says a line ran, not that a test checked its result; the mutation gate
  finds out which).
- complexity: McCabe cyclomatic complexity, log-scaled so one giant function does not crowd out the rest.
- churn: commits touching the file in the last TESTENG_CHURN_DAYS days (bugs cluster in code that changes).
- size: functions with one or two statements are rarely worth a generated test (min(1, statements / 3)).
"""

from __future__ import annotations

import math


def risk_score(*, complexity: int, churn: int, line_cov: float, branch_cov: float | None,
               statements: int) -> tuple[float, list[str]]:
    coverage = line_cov if branch_cov is None else 0.5 * line_cov + 0.5 * branch_cov
    gap = 0.15 + 0.85 * (1.0 - coverage)
    score = gap * math.log2(1 + complexity) * (1 + math.log2(1 + churn)) * min(1.0, statements / 3)
    reasons = []
    if line_cov < 1.0:
        reasons.append(f"{line_cov:.0%} of lines covered")
    if branch_cov is not None and branch_cov < 1.0:
        reasons.append(f"{branch_cov:.0%} of branches covered")
    if complexity >= 4:
        reasons.append(f"complexity {complexity}")
    if churn:
        reasons.append(f"{churn} recent commit{'s' if churn != 1 else ''}")
    if not reasons:
        reasons.append("fully covered: checking assertion strength with mutants")
    return round(score, 4), reasons
