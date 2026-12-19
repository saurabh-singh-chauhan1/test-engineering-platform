import pytest

from testeng.analysis.functions import callers_of, class_outline, cyclomatic_complexity, extract_functions
from testeng.analysis.repo import module_name, profile_repo
from testeng.execution.lint import autofix, lint

SRC = '''
import os

LIMIT = 3


def plain(a):
    return a


def branchy(a, b):
    """Doc."""
    if a and b or a:
        return 1
    for x in range(a):
        if x:
            continue
    try:
        pass
    except ValueError:
        pass
    return [y for y in b if y] if b else None


class Thing:
    size: int = 0

    def grow(self, n: int) -> None:
        self.size += plain(n)
'''


def test_extract_functions_and_complexity():
    fns = {f.qualname: f for f in extract_functions(SRC, "pkg/m.py", "pkg.m")}
    assert set(fns) == {"plain", "branchy", "Thing.grow"}
    assert fns["plain"].complexity == 1
    # if(+1) and/or(+2) for(+1) if(+1) except(+1) comprehension-if(+1) ternary(+1)
    assert fns["branchy"].complexity == 9
    assert fns["branchy"].docstring == "Doc." and fns["branchy"].body_lineno == fns["branchy"].lineno + 2
    assert fns["Thing.grow"].class_name == "Thing" and fns["Thing.grow"].key == "pkg/m.py::Thing.grow"
    assert fns["Thing.grow"].signature == "def grow(self, n: int) -> None"


def test_class_outline_and_callers():
    outline = class_outline(SRC, "Thing")
    assert "size: int = 0" in outline and "def grow(self, n: int) -> None: ..." in outline
    callers = callers_of("plain", {"pkg/m.py": SRC})
    assert len(callers) == 1 and "def grow" in callers[0]
    assert cyclomatic_complexity(__import__("ast").parse("def f():\n    return 1\n").body[0]) == 1


def test_module_names():
    assert module_name("src/shopcart/cart.py", ["src"]) == "shopcart.cart"
    assert module_name("pkg/__init__.py", ["."]) == "pkg"
    assert module_name("scripts/x.py", ["src"]) is None


def test_profile_sample_repo(sample_repo):
    p = profile_repo(sample_repo)
    assert p.source_roots == ["src"] and p.packages == ["shopcart"] and p.pythonpath == ["src"]
    assert p.test_files == ["tests/test_cart.py", "tests/test_pricing.py"]
    assert "src/shopcart/pricing.py" in p.source_files


def test_lint_autofix_and_blocking_rules():
    code = "import os\nimport pytest\n\n\ndef test_a():\n    x = 1\n    x == 2\n\n\ndef test_b():\n" \
           "    with pytest.raises(Exception):\n        int('a')\n"
    fixed = autofix(code, "tests/test_x.py")
    assert "import os" not in fixed
    codes = {i.code for i in lint(fixed, "tests/test_x.py")}
    assert {"B015", "B017"} <= codes and "F841" not in codes
    assert any(i.code in ("E999", "invalid-syntax") or "Syntax" in i.message for i in lint("def (:\n", "t.py"))


@pytest.mark.slow
def test_runner_baseline_on_sample(tmp_path, sample_repo):
    from testeng.adapters.sandbox import LocalSandbox
    from testeng.execution.pytest_runner import PytestRunner
    from testeng.execution.workspace import Workspace

    prof = profile_repo(sample_repo)
    ws = Workspace.create(sample_repo, tmp_path / "ws")
    run = PytestRunner(LocalSandbox(), ws, prof).run([], coverage=True, label="b")
    assert run.exitstatus == 0 and run.by_unit == {"test_add_item_merges_quantities": "passed",
                                                   "test_round_money_half_up": "passed",
                                                   "test_apply_discount_basic": "passed",
                                                   "test_apply_discount_rejects_negative": "passed"}
    cov = run.coverage
    assert 20 < cov.percent < 40
    lt, lc, bt, bc = cov.function_stats("src/shopcart/pricing.py", 17, 19)
    assert (lt, lc, bt, bc) == (3, 3, 2, 2)  # apply_discount fully covered
    assert cov.tests_covering("src/shopcart/pricing.py", 17, 19) == [
        "tests/test_pricing.py::test_apply_discount_basic", "tests/test_pricing.py::test_apply_discount_rejects_negative"]
    ws.write("tests/testeng/test_g.py", "import socket\n\n\ndef test_net():\n    socket.create_connection(('x', 1))\n")
    guarded = PytestRunner(LocalSandbox(), ws, prof).run(["tests/testeng/test_g.py"], guard=True, label="g")
    assert "testeng guard" in guarded.results[0].message


def test_relativize_strips_the_workspace_path():
    from pathlib import Path

    from testeng.execution.pytest_runner import relativize

    root = Path("C:/Users/x/Temp/run-1/ws") if __import__("os").name == "nt" else Path("/tmp/run-1/ws")
    text = f"only run by failing test cases:\n    {root}{__import__('os').sep}tests{__import__('os').sep}t.py:9"
    assert relativize(text, root).endswith("tests/t.py:9")  # "/" on every OS: prompts must match across OSes
    assert str(root) not in relativize(text, root)
    assert relativize("re.compile(r'\\d+\\.py')", root) == "re.compile(r'\\d+\\.py')"  # not a path: unchanged
    assert relativize("/work/tests/t.py:3 in docker", Path("/elsewhere")) == "tests/t.py:3 in docker"
