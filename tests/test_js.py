"""JS/TS track (Phase 9b): analysis, test-file units, policy, Stryker parsing, and the pipeline end to end on
samples/jscart with a scripted, adversarial LLM (local and Docker sandboxes)."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from js_script import QUOTE, respond

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.config import settings
from testeng.js.analysis import find_functions, load_project
from testeng.js.pipeline import JsPipeline, _doc_start, import_line
from testeng.js.runner import parse_stryker
from testeng.js.testfile import check_policy, parse_test_file, prune_preamble, unit_of

ROOT = Path(__file__).resolve().parents[1]
JSCART = ROOT / "samples" / "jscart"

TS_SOURCE = '''import { helper } from "./helper";

/** Adds two numbers. Throws for NaN. */
export function add(a: number, b: number): number {
  if (Number.isNaN(a) || Number.isNaN(b)) throw new RangeError("NaN");
  return a + b;
}

function internal(x: number) { return x > 1 ? x : 0; }

/**
 * Doubles a value.
 */
export const double = (x: number): number => x * 2;

export class Cart {
  constructor(private items: number[] = []) {}
  /** Sum of the items. */
  total(): number {
    let t = 0;
    for (const i of this.items) { if (i > 0) t += i; }
    return t;
  }
  private secret() { return 1; }
}
'''


def test_find_functions_typescript():
    fns = {f.info.qualname: f for f in find_functions("src/math.ts", TS_SOURCE)}
    assert set(fns) == {"add", "internal", "double", "Cart.constructor", "Cart.total"}
    assert fns["add"].exported and not fns["internal"].exported and fns["Cart.total"].exported
    assert fns["add"].info.docstring == "Adds two numbers. Throws for NaN."
    assert fns["double"].info.docstring == "Doubles a value."
    assert fns["add"].info.complexity == 3          # if + ||
    assert fns["Cart.total"].info.complexity == 3   # for + if
    assert fns["Cart.total"].info.class_name == "Cart"
    assert fns["add"].module_path == "src/math"
    assert _doc_start(TS_SOURCE, fns["double"].info.lineno) == fns["double"].info.lineno - 3


def test_find_functions_javascript_commonjs():
    src = "/** Squares. */\nfunction sq(x) { return x * x; }\nmodule.exports = { sq };\n"
    (fn,) = find_functions("lib/sq.js", src)
    assert fn.info.qualname == "sq" and fn.info.docstring == "Squares."


def test_load_project_and_import_lines(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.js").write_text("/** x */\nexport function f(x) { return x; }\n", encoding="utf-8")
    (tmp_path / "src" / "a.test.js").write_text("test('x', () => {});\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(json.dumps({"name": "p", "devDependencies": {"jest": "30"}}),
                                           encoding="utf-8")
    proj = load_project(tmp_path)
    assert proj.source_files == ["src/a.js"] and proj.test_files == ["src/a.test.js"]
    assert proj.has_jest and not proj.typescript
    (fn,) = find_functions("src/a.js", (tmp_path / "src" / "a.js").read_text(encoding="utf-8"))
    assert import_line(proj, fn, "tests/testeng/a.f.test.js") == 'const { f } = require("../../src/a");'
    (tmp_path / "package.json").write_text(json.dumps({"name": "p", "type": "module"}), encoding="utf-8")
    assert import_line(load_project(tmp_path), fn, "tests/testeng/a.f.test.js") == \
        'import { f } from "../../src/a.js";'


def test_test_file_units_flatten_and_each():
    code = '''import { f } from "../src/f";

describe("f", () => {
  it("works", () => {
    expect(f(1)).toBe(1);
  });
});

test.each([[1, 1], [2, 2]])("f(%i) is %i", (a, b) => {
  expect(f(a)).toBe(b);
});
'''
    tf = parse_test_file(code)
    assert tf.issues == []
    assert list(tf.tests) == ["f works", "f(%i) is %i"]
    assert tf.tests["f works"].startswith('it("f works"')
    assert unit_of("f(2) is 2", tf) == "f(%i) is %i" and unit_of("f works", tf) == "f works"
    assert unit_of("other", tf) is None
    assert parse_test_file(code).render(["f works"]).count("test.each") == 0


def test_test_file_issues():
    assert parse_test_file("test('a', () => { expect(1).toBe(").issues[0].startswith("syntax error")
    dup = parse_test_file("test('a', () => { expect(f()).toBe(1); });\ntest('a', () => { expect(f()).toBe(2); });")
    assert any("two tests are named 'a'" in i for i in dup.issues)
    hooks = parse_test_file("describe('d', () => { beforeEach(() => {}); test('a', () => {}); });")
    assert any("describe block" in i for i in hooks.issues)


def test_policy():
    code = '''import { f } from "../../src/f";
import { execSync } from "child_process";
jest.mock("../../src/f");

test("constant", () => { expect(true).toBe(true); });
test("no assert", () => { f(1); });
test("network", async () => { await fetch("http://x"); expect(f(1)).toBe(1); });
test("clock", () => { expect(f(Date.now())).toBe(1); });
test("timers ok with fakes", () => { jest.useFakeTimers(); setTimeout(() => {}, 10); expect(f(1)).toBe(1); });
test.skip("skipped", () => { expect(f(1)).toBe(1); });
test("fine", () => { expect(f(2)).toBe(2); });
'''
    tf = parse_test_file(code)
    problems = check_policy(tf, module_paths={"../../src/f"})
    assert any("child_process" in p for p in problems[""])
    assert any("mocks the code under test" in p for p in problems[""])
    assert any("constant" in p for p in problems["constant"])
    assert any("no expect" in p for p in problems["no assert"])
    assert any("fetch" in p for p in problems["network"])
    assert any("real clock" in p for p in problems["clock"])
    assert "timers ok with fakes" not in problems and "fine" not in problems
    assert "skipped" not in tf.tests or any(".skip" in p for p in problems.get("skipped", []))


def test_prune_preamble_keeps_what_is_used():
    pre = ['import { f } from "x";', "const seen: number[] = [];", "const mk = () => base;", "const base = 1;"]
    assert prune_preamble(pre, ['test("a", () => { expect(mk()).toBe(1); });']) == [pre[0], pre[2], pre[3]]
    assert prune_preamble(pre, ['test("a", () => { expect(f()).toBe(1); });']) == [pre[0]]


def test_parse_stryker_report():
    report = {
        "files": {"src/a.ts": {"mutants": [
            {"id": "1", "mutatorName": "EqualityOperator", "replacement": "x >= 10", "status": "Survived",
             "location": {"start": {"line": 2, "column": 7}, "end": {"line": 2, "column": 13}}},
            {"id": "2", "mutatorName": "ConditionalExpression", "replacement": "true", "status": "Killed",
             "killedBy": ["0", "1"], "location": {"start": {"line": 2, "column": 7}, "end": {"line": 2, "column": 13}}},
        ]}},
        "testFiles": {"t.test.ts": {"tests": [{"id": "0", "name": "first"}, {"id": "1", "name": "second"}]}},
    }
    m1, m2 = parse_stryker(report, "function f(x) {\n  if (x > 10) return 1;\n}\n")
    assert m1.original == "x > 10" and not m1.killed and m1.describe().startswith("line 2: `x > 10` -> `x >= 10`")
    assert m2.killed and m2.killed_by == ["first", "second"]
    assert m1.key != m2.key and m1.key.startswith("src/a.ts:2:7:")


# ------------------------------------------------------------------------------------------------ end to end
def _node_ready() -> bool:
    return shutil.which("node") is not None and (JSCART / "node_modules" / "jest").is_dir() and \
        (JSCART / "node_modules" / "@stryker-mutator" / "core").is_dir()


def _docker_node_ready() -> bool:
    """A Docker daemon that runs Linux containers (GitHub's Windows runners only run Windows containers)."""
    try:
        info = subprocess.run(["docker", "info", "--format", "{{.OSType}}"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return info.returncode == 0 and info.stdout.strip() == "linux"


@pytest.fixture(params=["local", pytest.param("docker", marks=pytest.mark.docker)])
def js_sandbox(request):
    if request.param == "local":
        if not _node_ready():
            pytest.skip("node or samples/jscart/node_modules missing (run `npm ci` in samples/jscart)")
        from testeng.adapters.sandbox import LocalSandbox

        return LocalSandbox()
    if not _docker_node_ready():
        pytest.skip("Docker daemon with Linux containers not available")
    from testeng.adapters.sandbox.docker import NodeDockerSandbox

    return NodeDockerSandbox(memory="2g")


@pytest.mark.slow
def test_js_pipeline_end_to_end(tmp_path: Path, js_sandbox):
    cfg = replace(settings, data_dir=tmp_path, determinism_runs=3, max_rounds=2, max_attempts=3, spec_audit=True)
    llm = ScriptedLLM(respond)
    router = LLMRouter(Provider("scripted", llm, cloud=False))
    res = JsPipeline(cfg, router, js_sandbox, emit=lambda m: None).run(JSCART, only=["bulkDiscountPercent"])
    (t,) = res.targets
    status = {u.name: (u.status, u.reason) for u in t.units}

    # the planted bug: reported with the verified quote and a repro, never accepted
    assert status["10 items get 5%"][0] == "suspected_bug"
    (bug,) = t.bugs
    assert bug.spec_quote == QUOTE and "bulkDiscountPercent(10)" in bug.repro and "const seen" not in bug.repro
    # gate 7: a passing test that asserts the buggy value is dropped (spec audit + probe)
    assert status["ten items get no discount"][0] == "rejected" and "bug-locking" in status[
        "ten items get no discount"][1]
    # gate 3: the order-dependent pair is flaky under --randomize
    assert {status["records first call"][0], status["records second call"][0]} == {"rejected"}
    assert "flaky" in status["records second call"][1]
    # gate 5: the static policy sends Math.random to the fixer, which removes the test
    assert status["random quantity"][0] == "rejected" and "Math.random" in status["random quantity"][1]
    # gate 1/2: the misspelt name is fixed and the test kept; gate 6: an equivalent test is redundant
    assert status["negative quantity throws"][0] == "accepted"
    assert status["eleven items get 5%"] == ("rejected", status["eleven items get 5%"][1])
    assert "redundant" in status["eleven items get 5%"][1]
    assert status["%i items get %i%%"][0] == "accepted"
    # gates 4 + mutation: coverage of the function is complete and StrykerJS kills went up
    assert t.lines_after == t.lines_total and t.branches_after == t.branches_total
    assert t.mutants_total > 0 and t.killed_after > t.killed_before
    assert any("`quantity > 10` -> `quantity >= 10`" in s for s in t.survivors)   # the bug's own fix survives
    # the final check passed, and the accepted file holds only accepted tests, without unused helpers
    assert res.final_check == "all accepted tests pass with the full suite"
    accepted = (res.out_dir / "accepted" / t.test_path).read_text(encoding="utf-8")
    assert "records first call" not in accepted and "const seen" not in accepted
    assert "Suspected bugs" in (res.out_dir / "report.md").read_text(encoding="utf-8")
    assert not (res.out_dir / "work").exists()
