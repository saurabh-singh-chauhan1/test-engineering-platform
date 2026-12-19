"""Core domain types. Plain dataclasses: no framework, database or LLM imports (hexagonal core)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum


class Verdict(StrEnum):
    TEST_BUG = "test_bug"        # the generated test is wrong: send it to the Fixer
    CODE_BUG = "code_bug"        # the code under test contradicts its own spec: report, never "fix" the test
    ENVIRONMENT = "environment"  # missing dependency, sandbox limit: drop the test, report the cause
    UNCLEAR = "unclear"          # not enough evidence either way: treated as a test bug


class UnitStatus(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUSPECTED_BUG = "suspected_bug"


class MutantStatus(StrEnum):
    KILLED = "killed"
    SURVIVED = "survived"
    TIMEOUT = "timeout"          # counted as killed (the mutant made the code hang)
    NO_COVERAGE = "no_coverage"  # no test runs the mutated function at all


@dataclass(frozen=True)
class FunctionInfo:
    """A function or method found in the target repo."""

    file: str              # repo-relative, forward slashes
    qualname: str          # "Cart.add_item" or "slugify"
    lineno: int
    end_lineno: int
    body_lineno: int       # first line after the docstring
    complexity: int
    statements: int
    class_name: str | None = None
    is_async: bool = False
    docstring: str = ""
    signature: str = ""
    module: str | None = None  # import path, e.g. "shopcart.cart" (None if not importable)

    @property
    def key(self) -> str:
        return f"{self.file}::{self.qualname}"

    @property
    def name(self) -> str:
        return self.qualname.rsplit(".", 1)[-1]

    def contains(self, line: int) -> bool:
        return self.lineno <= line <= self.end_lineno


@dataclass
class Target:
    """A function chosen for test generation, with the evidence for choosing it."""

    function: FunctionInfo
    risk: float
    churn: int
    lines_total: int
    lines_covered: int
    branches_total: int = 0
    branches_covered: int = 0
    covering_tests: list[str] = field(default_factory=list)  # existing test node ids that run this function
    reasons: list[str] = field(default_factory=list)
    # Integration runs (Phase 9): what it talks to, from analysis.integration ("sqlite", "http", "module:x.y", ...)
    signals: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return self.function.key

    @property
    def line_coverage(self) -> float:
        return self.lines_covered / self.lines_total if self.lines_total else 1.0

    @property
    def branch_coverage(self) -> float:
        return self.branches_covered / self.branches_total if self.branches_total else 1.0


@dataclass(frozen=True)
class Mutant:
    id: str          # stable within a target: "<qualname>#<index>"
    file: str
    qualname: str
    index: int       # position in the engine's deterministic mutation list
    lineno: int
    operator: str
    original: str    # source snippet before
    mutated: str     # source snippet after

    def describe(self) -> str:
        return f"line {self.lineno}: `{self.original}` -> `{self.mutated}` ({self.operator})"


@dataclass
class TestCaseResult:
    __test__ = False  # not a pytest test class

    """One pytest test case (a parametrised case is one result) from the junit report."""

    nodeid: str
    unit: str            # top-level test function name ("test_x" for "test_x[1-2]")
    outcome: str         # passed | failed | error | skipped
    duration: float = 0.0
    message: str = ""
    details: str = ""    # traceback text


@dataclass
class GateResult:
    gate: str
    passed: bool
    detail: str = ""


@dataclass
class FailureVerdict:
    unit: str
    verdict: Verdict
    reason: str
    confidence: float = 0.5
    spec_quote: str = ""
    expected: str = ""
    actual: str = ""
    source: str = "rules"   # rules | llm


@dataclass
class UnitReport:
    """Final outcome of one generated test function."""

    name: str
    status: UnitStatus
    reason: str = ""
    gates: list[GateResult] = field(default_factory=list)
    new_lines: int = 0
    new_branches: int = 0
    killed: list[str] = field(default_factory=list)
    attempts: int = 1

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        return d


@dataclass
class SuspectedBug:
    target: str
    unit: str
    repro_code: str
    explanation: str
    spec_quote: str
    expected: str
    actual: str
    confidence: float
    failure: str = ""
