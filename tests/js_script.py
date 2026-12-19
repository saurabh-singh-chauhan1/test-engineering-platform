"""Scripted, adversarial LLM for the JS/TS pipeline test on samples/jscart (bulkDiscountPercent has a planted bug:
the doc comment says "10 or more items get 5%", the code uses `> 10`)."""

from __future__ import annotations

import re

IMPORT = 'import { bulkDiscountPercent } from "../../src/pricing";'

FIRST = IMPORT + '''

const seen: number[] = [];

test("no discount below 10 items", () => {
  expect(bulkDiscountPercent(0)).toBe(0);
  expect(bulkDiscountPercent(9)).toBe(0);
});

test("10 items get 5%", () => {
  expect(bulkDiscountPercent(10)).toBe(5);
});

test.each([[49, 5], [50, 10], [99, 10], [100, 15]])("%i items get %i%%", (quantity, percent) => {
  expect(bulkDiscountPercent(quantity)).toBe(percent);
});

test("negative quantity throws", () => {
  expect(() => bulkDiscountPrecent(-1)).toThrow(RangeError);
});

test("random quantity", () => {
  const q = Math.floor(Math.random() * 5);
  expect(bulkDiscountPercent(q)).toBe(0);
});

test("eleven items get 5%", () => {
  expect(bulkDiscountPercent(11)).toBe(5);
});

test("records first call", () => {
  seen.push(bulkDiscountPercent(1));
  expect(seen).toEqual([0]);
});

test("records second call", () => {
  seen.push(bulkDiscountPercent(2));
  expect(seen).toEqual([0, 0]);
});

test("ten items get no discount", () => {
  expect(bulkDiscountPercent(10)).toBe(0);
});
'''

QUOTE = "10 or more items get 5%"


def respond(schema: str, system: str, prompt: str) -> dict:
    if schema == "JsGeneratedTests":
        if "ACCEPTED TESTS:" in prompt:   # later rounds: nothing new to add
            accepted = prompt.split("ACCEPTED TESTS:", 1)[1].split("<repo_data>\n", 1)[1].split("\n</repo_data>")[0]
            return {"code": accepted, "notes": "no further tests"}
        return {"code": FIRST, "notes": "boundaries, errors, and a few bad tests"}
    if schema == "JsFixedTests":
        code = prompt.split("CURRENT TEST FILE:", 1)[1].split("<repo_data>\n", 1)[1].split("\n</repo_data>")[0]
        code = code.replace("bulkDiscountPrecent", "bulkDiscountPercent")
        code = re.sub(r'test\("random quantity".*?\n\}\);\n?', "", code, flags=re.S)
        return {"code": code, "changes": ["fixed the misspelt name", "removed the random test"]}
    if schema == "JsClassification":
        names = prompt.rsplit("Classify each failing test: ", 1)[1].rstrip(".").split(", ")
        out = []
        for n in names:
            if n == "10 items get 5%":
                out.append({"test": n, "verdict": "code_bug", "reasoning": "The doc says 10 or more get 5%, the "
                            "code returns 0 for 10.", "spec_quote": QUOTE, "expected": "5", "actual": "0",
                            "confidence": 0.95})
            else:
                out.append({"test": n, "verdict": "test_bug", "reasoning": "the test is wrong", "confidence": 0.7})
        return {"failures": out}
    if schema == "JsSpecAudit":
        if "ten items get no discount" in prompt:
            return {"contradictions": [{"test": "ten items get no discount", "call": "bulkDiscountPercent(10)",
                                        "asserted": "0", "spec_expected": "5", "spec_quote": QUOTE}]}
        return {"contradictions": []}
    raise AssertionError(f"unexpected schema {schema}")
