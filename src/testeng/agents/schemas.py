"""Structured outputs the agents ask the LLM for."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class GeneratedTests(BaseModel):
    code: str = Field(description="The complete pytest file: imports, any fixtures/helpers, then test functions.")
    notes: str = Field(default="", description="One or two sentences on what the tests cover.")
    equivalent_mutants: list[str] = Field(
        default_factory=list,
        description="Ids of listed surviving mutants that cannot change observable behaviour (equivalent mutants).")


class FixedTests(BaseModel):
    code: str = Field(description="The complete corrected pytest file.")
    changes: list[str] = Field(default_factory=list, description="One line per test changed and why.")


class ClassifiedFailure(BaseModel):
    test: str = Field(description="Name of the failing test function.")
    verdict: Literal["test_bug", "code_bug", "unclear"]
    reasoning: str = Field(description="Short explanation of the evidence.")
    spec_quote: str = Field(default="", description="For code_bug: the exact words, copied verbatim from the "
                                                    "docstring, comments or docs, that state the intended behaviour.")
    expected: str = Field(default="", description="What the spec says should happen.")
    actual: str = Field(default="", description="What the code actually did.")
    confidence: float = Field(ge=0, le=1)


class Classification(BaseModel):
    failures: list[ClassifiedFailure]


class FlakyAdvice(BaseModel):
    explanation: str = Field(description="Why the test is flaky, in two or three sentences.")
    fix: str = Field(description="The smallest change that makes it deterministic (code or a precise instruction).")


class SpecContradiction(BaseModel):
    test: str = Field(description="Name of the test function.")
    call: str = Field(description="The exact call checked, with literal arguments only, e.g. `price(10, 'EU')`.")
    asserted: str = Field(description="What the test expects for that call.")
    spec_expected: str = Field(description="What the spec implies: a Python literal (e.g. `5`, `'x'`, `None`), or an "
                                           "exception class name when `raises` is true.")
    raises: bool = Field(default=False, description="True if the spec says this call raises an exception.")
    spec_quote: str = Field(description="Exact words copied from the docstring/comments/docs that imply spec_expected.")


class SpecAudit(BaseModel):
    contradictions: list[SpecContradiction] = Field(default_factory=list)
