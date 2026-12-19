"""LLM agents for the JS/TS track: Jest test writer, fixer, failure classifier and spec auditor.

Same rules as the Python agents: repo content is data (never instructions), nothing the model says is trusted, and
every answer goes through the gates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from ..adapters.llm.router import LLMRouter, Tier
from ..agents.agents import DATA_RULE, _fence


class JsGeneratedTests(BaseModel):
    code: str = Field(description="The complete Jest test file: imports, any helpers, then top-level test() calls.")
    notes: str = Field(default="", description="One or two sentences on what the tests cover.")


class JsFixedTests(BaseModel):
    code: str = Field(description="The complete corrected Jest test file.")
    changes: list[str] = Field(default_factory=list, description="One line per test changed and why.")


class JsClassifiedFailure(BaseModel):
    test: str = Field(description="Name (title) of the failing test.")
    verdict: Literal["test_bug", "code_bug", "unclear"]
    reasoning: str = Field(description="Short explanation of the evidence.")
    spec_quote: str = Field(default="", description="For code_bug: the exact words, copied character for character "
                                                    "from the doc comment or docs, that state the intended behaviour.")
    expected: str = Field(default="", description="What the spec says should happen.")
    actual: str = Field(default="", description="What the code actually did.")
    confidence: float = Field(ge=0, le=1)


class JsClassification(BaseModel):
    failures: list[JsClassifiedFailure]


class JsSpecContradiction(BaseModel):
    test: str = Field(description="Name (title) of the test.")
    call: str = Field(description="The exact call checked, a JS expression with literal arguments only, e.g. "
                                  "`price(10, \"EU\")`.")
    asserted: str = Field(description="What the test expects for that call.")
    spec_expected: str = Field(description="What the spec implies, as a JS literal (e.g. `5`, `\"x\"`, `null`), or an "
                                           "error class name when `throws` is true.")
    throws: bool = Field(default=False, description="True if the spec says this call throws.")
    spec_quote: str = Field(description="Exact words copied from the doc comment/docs that imply spec_expected.")


class JsSpecAudit(BaseModel):
    contradictions: list[JsSpecContradiction] = Field(default_factory=list)


WRITER_SYSTEM = f"""You are a senior JavaScript/TypeScript test engineer writing Jest unit tests for one function.

{DATA_RULE}

Your tests are kept only if they (1) pass, (2) pass every time in random order, (3) cover statements or branches
nothing else covers, or catch injected bugs (mutants) that the existing tests miss, and (4) follow the rules below.

Rules:
- Output one complete Jest test file in the language given (TypeScript or JavaScript). Use top-level
  `test("...", () => {{ ... }})` calls only: no describe blocks, no hooks unless a test truly needs setup.
- Import the code under test exactly as shown in IMPORT. Do not import `@jest/globals`; `test` and `expect` are global.
- Take expected values from the doc comment and the function's evident intent. Where the doc is silent, use the
  code. If the doc comment and the code disagree, test what the doc comment says (that is how real bugs are found).
- Assert exact results with toBe / toEqual / toStrictEqual; toBeCloseTo only for floats; for errors
  `expect(() => f(...)).toThrow(SpecificError)` (or with a message). Every test needs at least one expect(...).
  Never assert a constant. Never wrap calls in try/catch.
- Cover boundaries (values on both sides of every comparison), each branch, error paths and edge cases (empty,
  zero, negative, large, unicode). `test.each` tables are fine for boundaries, with a title using %s/%i/%p.
- No network, no child processes, no file system, no real timers or clock (jest.useFakeTimers() if needed), no
  Math.random. Do not mock the module under test.
- Give every test a unique, descriptive title. At most 10 tests.
"""

FIXER_SYSTEM = f"""You are fixing Jest tests that failed because the TEST is wrong (a wrong import, wrong call, wrong
setup, a TypeScript error, or a wrong expected value that contradicts the documented behaviour).

{DATA_RULE}

Rules:
- Change only the failing tests listed (or the imports, for a file that does not compile). Return the complete file;
  keep every other test exactly as it is, with the same title.
- Never weaken a test to make it pass: keep at least as many expect(...) calls, never add .skip/.todo/.failing, never
  catch errors to hide them, never assert a constant.
- Change an expected value only when the doc comment supports the code's actual behaviour.
- If a test cannot be fixed without weakening it, delete it.
"""

CLASSIFIER_SYSTEM = f"""You decide why generated Jest tests failed. For each failing test choose:
- "test_bug": the test is wrong (bad setup, wrong expectation not supported by the spec, misuse of the API).
- "code_bug": the code under test contradicts its own documented behaviour.
- "unclear": the spec does not say enough to decide.

{DATA_RULE}

A "code_bug" verdict REQUIRES `spec_quote`: the exact words, copied character for character from the doc comment or
docs shown, that state the behaviour the code violates. Quotes are checked against the repository; a code_bug with a
missing or altered quote is discarded. The code's current behaviour is NOT the spec. Use confidence above 0.8 only
when the quote states the expected behaviour unambiguously.
"""

AUDIT_SYSTEM = f"""You audit passing Jest tests against the documented behaviour of the function they test. A test
that passes may still assert what the code does instead of what the documentation promises; such a test would lock a
bug in.

{DATA_RULE}

Report ONLY assertions whose expected value contradicts an explicit statement in the doc comment or docs (quote it
exactly, character for character). Give the call with literal arguments (substitute test.each values) and the value
the documentation implies as a JS literal, or the error class name with throws=true. An empty list is the normal
answer.
"""


@dataclass
class JsContext:
    qualname: str
    file: str
    language: str              # "TypeScript" | "JavaScript"
    import_line: str
    test_path: str
    function_source: str       # numbered lines
    doc: str
    module_header: str = ""
    class_outline: str = ""
    existing_tests: list[str] = field(default_factory=list)
    docs: list[str] = field(default_factory=list)
    uncovered_lines: list[int] = field(default_factory=list)
    uncovered_branches: list[str] = field(default_factory=list)
    survivors: list[str] = field(default_factory=list)     # mutant descriptions
    current_file: str = ""                                  # accepted tests (later rounds)


def _context_block(ctx: JsContext) -> str:
    parts = [f"TARGET: `{ctx.qualname}` in {ctx.file} ({ctx.language})",
             f"IMPORT: `{ctx.import_line}`",
             f"TEST FILE PATH: {ctx.test_path}",
             "FUNCTION (line numbers on the left):\n" + _fence(ctx.function_source)]
    if ctx.module_header:
        parts.append("MODULE IMPORTS, TYPES AND CONSTANTS:\n" + _fence(ctx.module_header))
    if ctx.class_outline:
        parts.append("CLASS OUTLINE (build instances like this):\n" + _fence(ctx.class_outline))
    if ctx.docs:
        parts.append("DOCUMENTATION MENTIONING IT:\n" + _fence("\n\n".join(ctx.docs)))
    if ctx.existing_tests:
        parts.append("EXISTING TESTS (match their style; do not duplicate them):\n"
                     + _fence("\n\n".join(ctx.existing_tests)))
    return "\n\n".join(parts)


def _gaps_block(ctx: JsContext) -> str:
    parts = []
    if ctx.uncovered_lines:
        parts.append(f"Lines of the function no test executes yet: {', '.join(map(str, ctx.uncovered_lines))}")
    if ctx.uncovered_branches:
        parts.append(f"Branches never taken: {', '.join(ctx.uncovered_branches[:20])}")
    if ctx.survivors:
        parts.append("SURVIVING MUTANTS: each is a small bug injected into the function that no test detects. "
                     "Write tests that would FAIL if that change were made (assert the exact value or error that "
                     "differs).\n" + "\n".join(f"- {s}" for s in ctx.survivors[:20]))
    return "\n\n".join(parts)


def write_tests(router: LLMRouter, ctx: JsContext, tier: Tier = "bulk") -> JsGeneratedTests:
    gaps = _gaps_block(ctx)
    if ctx.current_file:
        task = ("These tests were already accepted for this function. Return the COMPLETE file: keep them unchanged "
                "and ADD new tests that close the remaining gaps below.\n\nACCEPTED TESTS:\n"
                + _fence(ctx.current_file) + "\n\n" + gaps)
    else:
        task = "Write the Jest test file for this function." + (f"\n\n{gaps}" if gaps else "")
    return router.call(tier, "write", system=WRITER_SYSTEM, prompt=f"{_context_block(ctx)}\n\n{task}",
                       schema=JsGeneratedTests)


def fix_tests(router: LLMRouter, ctx: JsContext, code: str, failures: dict[str, str], static_issues: list[str],
              tier: Tier) -> JsFixedTests:
    problems = []
    if failures:
        problems.append("RUN FAILURES (classified as mistakes in the tests):\n" + _fence(
            "\n\n".join(f"### {name}\n{msg[:1800]}" for name, msg in failures.items())))
    if static_issues:
        problems.append("STATIC CHECK FAILURES:\n" + _fence("\n".join(f"- {s}" for s in static_issues)))
    prompt = (f"{_context_block(ctx)}\n\nCURRENT TEST FILE:\n{_fence(code)}\n\n" + "\n\n".join(problems)
              + "\n\nReturn the corrected complete file.")
    return router.call(tier, "fix", system=FIXER_SYSTEM, prompt=prompt, schema=JsFixedTests)


def classify_failures(router: LLMRouter, ctx: JsContext, tests: dict[str, str], failures: dict[str, str],
                      spec_docs: str) -> JsClassification:
    prompt = (f"{_context_block(ctx)}\n\n"
              + (f"PROJECT DOCS (excerpt):\n{_fence(spec_docs)}\n\n" if spec_docs else "")
              + f"FAILING TESTS:\n{_fence(chr(10).join(tests.values()))}\n\nFAILURES:\n"
              + _fence("\n\n".join(f"### {n}\n{m[:1800]}" for n, m in failures.items()))
              + f"\n\nClassify each failing test: {', '.join(failures)}.")
    return router.call("hard", "classify", system=CLASSIFIER_SYSTEM, prompt=prompt, schema=JsClassification)


def audit_against_spec(router: LLMRouter, ctx: JsContext, tests_code: str, spec_docs: str) -> JsSpecAudit:
    prompt = (f"{_context_block(ctx)}\n\n" + (f"PROJECT DOCS (excerpt):\n{_fence(spec_docs)}\n\n" if spec_docs else "")
              + f"PASSING TESTS:\n{_fence(tests_code)}\n\nList assertions that contradict the documentation.")
    return router.call("hard", "audit", system=AUDIT_SYSTEM, prompt=prompt, schema=JsSpecAudit)
