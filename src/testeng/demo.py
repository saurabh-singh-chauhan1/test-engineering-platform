"""`testeng demo`: the real pipeline on the bundled sample repos, with a scripted LLM instead of a model.

For trying the platform (and its dashboard) without an API key. Everything except the LLM is real: sandbox runs,
coverage, mutants, gates, triage, set cover, flaky-test experiments. The scripted "model" is deliberately
adversarial (a test with a typo, a network call, a duplicate, an order-sensitive test, and one that exposes the
sample's planted bug), so every gate has something to do. Runs are labelled `demo:scripted-llm`.
"""

from __future__ import annotations

import re
from pathlib import Path

SAMPLES = Path(__file__).resolve().parents[2] / "samples"

ROUND1 = '''import os
import socket

import pytest

from shopcart.pricing import bulk_discount_percent


@pytest.mark.parametrize("qty, pct", [(1, 0), (9, 0), (50, 10), (99, 10), (100, 15), (500, 15)])
def test_bulk_tiers(qty, pct):
    assert bulk_discount_percent(qty) == pct


def test_bulk_rejects_negative():
    with pytest.raises(ValueError):
        bulk_discount(-5)


def test_bulk_ten_units_get_five():
    assert bulk_discount_percent(10) == 5


def test_bulk_network():
    socket.create_connection(("example.com", 80))
    assert bulk_discount_percent(5) == 0


def test_bulk_duplicate():
    assert bulk_discount_percent(60) == 10


def test_bulk_hash_seed():
    assert bulk_discount_percent(2) == 0
    assert os.environ.get("PYTHONHASHSEED") in ("0", "1")
'''

FIXED = ROUND1.replace("        bulk_discount(-5)", "        bulk_discount_percent(-5)").replace(
    '''def test_bulk_network():
    socket.create_connection(("example.com", 80))
    assert bulk_discount_percent(5) == 0


''', "").replace("import socket\n", "")

ROUND2_EXTRA = '''

def test_bulk_mid_tier():
    assert bulk_discount_percent(11) == 5
    assert bulk_discount_percent(49) == 5
'''


def respond(schema: str, system: str, prompt: str) -> dict:
    if schema == "GeneratedTests":
        if "ACCEPTED TESTS:" in prompt:
            current = prompt.split("ACCEPTED TESTS:\n<repo_data>\n", 1)[1].split("\n</repo_data>", 1)[0]
            return {"code": current + ROUND2_EXTRA, "notes": "mid tier", "equivalent_mutants": []}
        return {"code": ROUND1, "notes": "tiers, errors, boundaries"}
    if schema == "SpecAudit":
        return {"contradictions": []}
    if schema == "FixedTests":
        return {"code": FIXED, "changes": ["fixed the function name", "removed the network test"]}
    if schema == "Classification":
        names = re.findall(r"^def (test_\w+)", prompt.split("FAILING TESTS:", 1)[1], re.M)
        out = []
        for n in names:
            if n == "test_bulk_ten_units_get_five":
                out.append({"test": n, "verdict": "code_bug", "confidence": 0.9,
                            "reasoning": "The docstring promises 5% from 10 units; the code uses > 10.",
                            "spec_quote": "10 or more units get 5%", "expected": "5", "actual": "0"})
            else:
                out.append({"test": n, "verdict": "test_bug", "confidence": 0.7, "reasoning": "wrong test"})
        return {"failures": out}
    raise AssertionError(schema)


PARSE = (
    "import pytest\n\nfrom shopcart.textutil import parse_quantity\n\n\n"
    "@pytest.mark.parametrize(\"line, expected\", [(\"3 x Blue mug\", (3, \"Blue mug\")), (\"2*tea\", (2, \"tea\")),\n"
    "                                            (\"Kettle\", (1, \"Kettle\"))])\n"
    "def test_parse_quantity_counts(line, expected):\n    assert parse_quantity(line) == expected\n\n\n"
    "def test_parse_quantity_rejects_empty_and_zero():\n    with pytest.raises(ValueError, match=\"empty\"):\n"
    "        parse_quantity(\"   \")\n    with pytest.raises(ValueError, match=\"at least 1\"):\n"
    "        parse_quantity(\"0 x mug\")\n"
)


def demo_respond(schema: str, system: str, prompt: str) -> dict:
    """Route by target: the adversarial bulk-discount script, or clean tests for parse_quantity."""
    if "TARGET: `parse_quantity`" in prompt and schema == "GeneratedTests":
        if "ACCEPTED TESTS:" in prompt:
            return {"code": prompt.split("ACCEPTED TESTS:\n<repo_data>\n", 1)[1].split("\n</repo_data>", 1)[0]}
        return {"code": PARSE}
    return respond(schema, system, prompt)


def seed(platform, emit=print, samples: Path = SAMPLES) -> list[str]:
    """Two runs on samples/shopcart and a flaky scan of samples/flakylab.

    `samples`: the checkout's samples folder. The default works when testeng runs from the source tree; an installed
    copy (pip install .) lives in site-packages, so callers there pass the folder."""
    runs = []
    for targets in (["bulk_discount_percent"], ["parse_quantity"]):
        run_id = platform.start_run(str(samples / "shopcart"), only=targets, trigger="demo:scripted-llm")
        emit(f"demo run {run_id}: {targets[0]}")
        platform.execute(run_id)
        runs.append(run_id)
    platform.flaky_scan(str(samples / "flakylab"), runs=8)
    return runs
