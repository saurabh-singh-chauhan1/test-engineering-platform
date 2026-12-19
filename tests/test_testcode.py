from testeng.domain.testcode import (
    append_round,
    count_checks,
    merge_fix,
    parse_test_file,
    spec_probe_from_test,
    stabilise_hypothesis,
    unit_at_line,
    unit_repro,
    weakening_issues,
)

FILE = '''import pytest

from pkg import f


@pytest.fixture
def value():
    return 3


def test_one(value):
    assert f(value) == 9


@pytest.mark.parametrize("x", [1, 2])
def test_two(x):
    assert f(x) > 0
'''


def test_parse_splits_header_and_units():
    tf = parse_test_file(FILE)
    assert list(tf.units) == ["test_one", "test_two"]
    assert "def value" in tf.header_code() and "import pytest" in tf.header_code()
    assert tf.units["test_two"].decorators == ['pytest.mark.parametrize("x", [1, 2])'.replace('"', "'")]
    assert unit_at_line(tf, tf.units["test_one"].start) == "test_one"
    assert unit_at_line(tf, 1) is None


def test_render_keeps_only_selected_units():
    out = parse_test_file(FILE).render(keep={"test_two"})
    assert "test_two" in out and "test_one" not in out and "def value" in out
    compile(out, "x", "exec")


def test_duplicate_names_and_test_classes_are_problems():
    tf = parse_test_file("def test_a():\n    assert 1 == 1\n\n\ndef test_a():\n    assert 2 == 2\n\n\n"
                         "class TestX:\n    def test_b(self):\n        assert True\n")
    assert any("defined twice" in p for p in tf.problems)
    assert any("class TestX" in p for p in tf.problems)
    assert list(tf.units) == ["test_a"]


def test_count_checks():
    code = ("def test_x(m):\n    assert a == 1\n    assert True\n    with pytest.raises(ValueError):\n        g()\n"
            "    m.assert_called_once_with(2)\n    assert b == pytest.approx(0.1)\n")
    assert count_checks(code) == 4  # assert True does not count, approx is part of an assert


def test_weakening_is_detected():
    before = "def test_x():\n    with pytest.raises(ValueError):\n        f(-1)\n    assert f(2) == 4\n"
    assert weakening_issues(before, before) == []
    assert "has fewer checks (1 vs 2)" in weakening_issues(before, "def test_x():\n    assert f(2) == 4\n")
    assert any("broadens" in i for i in weakening_issues(
        before, "def test_x():\n    with pytest.raises(Exception):\n        f(-1)\n    assert f(2) == 4\n"))
    assert any("skip" in i for i in weakening_issues(
        before, "@pytest.mark.skip\ndef test_x():\n    with pytest.raises(ValueError):\n        f(-1)\n"
                "    assert f(2) == 4\n"))
    assert any("swallows" in i for i in weakening_issues(
        before, "def test_x():\n    with pytest.raises(ValueError):\n        f(-1)\n    try:\n"
                "        assert f(2) == 4\n    except AssertionError:\n        pass\n"))


def test_correcting_an_expected_value_is_allowed():
    assert weakening_issues("def test_x():\n    assert f(2) == 5\n", "def test_x():\n    assert f(2) == 4\n") == []


def test_merge_fix_only_takes_failing_units_and_refuses_weakened_fixes():
    prev = parse_test_file(FILE)
    fixed = parse_test_file(FILE.replace("f(value) == 9", "f(value) == 10").replace("assert f(x) > 0", "pass")
                            .replace("from pkg import f", "from pkg import f, g"))
    merged, notes = merge_fix(prev, fixed, failing={"test_one"})
    assert "f(value) == 10" in merged and "assert f(x) > 0" in merged  # test_two was passing: untouched
    assert "from pkg import f, g" in merged  # header comes from the fix
    weak = parse_test_file(FILE.replace("assert f(value) == 9", "assert True"))
    merged2, notes2 = merge_fix(prev, weak, failing={"test_one"})
    assert "f(value) == 9" in merged2 and notes2 and "refused" in notes2[0]


def test_merge_fix_records_dropped_units():
    prev = parse_test_file(FILE)
    fixed = parse_test_file(FILE.split("\n\n\n@pytest.mark")[0] + "\n")
    _merged, notes = merge_fix(prev, fixed, failing={"test_two"})
    assert notes == ["test_two: dropped by the Fixer"]


def test_stabilise_hypothesis_adds_derandomized_settings():
    code = ("from hypothesis import given, strategies as st\n\n\n@given(st.integers())\ndef test_p(x):\n"
            "    assert x == x\n")
    out = stabilise_hypothesis(code)
    assert "@settings(derandomize=True" in out and "from hypothesis import settings" in out
    compile(out, "x", "exec")
    assert stabilise_hypothesis(out) == out  # idempotent
    replaced = stabilise_hypothesis(code.replace("@given", "@settings(max_examples=5)\n@given"))
    assert replaced.count("@settings") == 1 and "derandomize=True" in replaced


def test_append_round_keeps_accepted_tests_and_header():
    accepted = parse_test_file(FILE)
    new = parse_test_file(FILE.replace("return 3", "return 4").replace("def test_two", "def test_three")
                          .replace("from pkg import f", "from pkg import f, h"))
    merged, notes = append_round(accepted, new)
    tf = parse_test_file(merged)
    assert list(tf.units) == ["test_one", "test_two", "test_three"]
    assert "return 3" in merged and "return 4" not in merged  # accepted fixture wins
    assert "from pkg import h" in merged and merged.count("import f") == 1   # only the new name is added
    assert any("value" in n for n in notes)


def test_a_later_round_never_imports_a_name_twice():
    """Live run: round 2 re-imported `reserve` alongside `OutOfStock`; ruff's F811 then rejected every new test."""
    from testeng.execution.lint import lint

    accepted = parse_test_file("import sqlite3\n\nimport pytest\nfrom shop.catalog import reserve\n\n\n"
                               "@pytest.fixture\ndef conn():\n    return sqlite3.connect(':memory:')\n\n\n"
                               "def test_one(conn):\n    assert reserve(conn, 1) == 0\n")
    new = parse_test_file("import sqlite3\n\nimport pytest\nfrom shop.catalog import OutOfStock, reserve\n\n\n"
                          "def test_two(conn):\n    with pytest.raises(OutOfStock):\n        reserve(conn, 9)\n")
    merged, _ = append_round(accepted, new)
    assert "from shop.catalog import OutOfStock\n" in merged
    assert merged.index("import OutOfStock") < merged.index("@pytest.fixture")   # with the imports
    assert list(parse_test_file(merged).units) == ["test_one", "test_two"]
    assert lint(merged, "tests/test_x.py") == []


def test_unit_repro_is_standalone():
    repro = unit_repro(parse_test_file(FILE), "test_one")
    assert "test_two" not in repro and "def value" in repro


def test_dropping_a_bug_case_is_allowed_only_when_asked():
    before = "def test_x():\n    assert f(1) == 1\n    assert f(10) == 5\n"
    after = "def test_x():\n    assert f(1) == 1\n"
    assert weakening_issues(before, after) == ["has fewer checks (1 vs 2)"]
    assert weakening_issues(before, after, allow_fewer=True) == []
    assert weakening_issues(before, "def test_x():\n    assert True\n", allow_fewer=True) == ["asserts a constant"]


LEAP = '''@pytest.mark.parametrize(
    "year, expected",
    [(1900, False), (2000, False), (2024, True)],
    ids=["c1900", "c2000", "y2024"],
)
def test_centuries(year, expected):
    assert is_leap_year(year) is expected
'''


def test_expectations_expand_parametrize_rows():
    from testeng.domain.testcode import expectations

    assert expectations(LEAP, "test_centuries", "is_leap_year") == [
        (0, "is_leap_year(1900)", "False"), (1, "is_leap_year(2000)", "False"), (2, "is_leap_year(2024)", "True")]
    plain = "def test_p():\n    assert 5 == f(10)\n    with pytest.raises(ValueError):\n        f(0)\n    assert f(x) == 1\n"
    assert expectations(plain, "test_p", "f") == [(None, "f(10)", "5"), (None, "f(0)", "raises ValueError")]


def test_drop_param_rows_keeps_the_rest():
    from testeng.domain.testcode import drop_param_rows, expectations

    out = drop_param_rows(LEAP, "test_centuries", {1})
    assert "2000" not in out and "c2000" not in out and "(1900, False)" in out and "def test_centuries" in out
    compile(out, "x", "exec")
    assert [e[1] for e in expectations(out, "test_centuries", "is_leap_year")] == ["is_leap_year(1900)",
                                                                                     "is_leap_year(2024)"]
    assert drop_param_rows(LEAP, "test_centuries", {0, 1, 2}) is None


def test_expectations_skip_non_literal_expected_values():
    from testeng.domain.testcode import expectations

    code = ("def test_ship():\n    cart = Cart()\n    assert cart.shipping() == Decimal('40')\n"
            "    assert cart.shipping() is not None\n    assert total(1) == 2\n")
    assert expectations(code, "test_ship", "shipping") == []          # found in the live platform run
    assert expectations(code, "test_ship", "total") == [(None, "total(1)", "2")]


RESERVE_TESTS = """import pytest
from shop.catalog import OutOfStock, reserve
from shop.db import connect


@pytest.fixture
def conn(testeng_sqlite_path):
    return connect(testeng_sqlite_path)


def test_exact_stock(conn):
    conn.execute("INSERT INTO books VALUES ('b1', 5)")
    with pytest.raises(OutOfStock, match="5 in stock"):
        reserve(conn, "b1", 5)
    assert conn.total_changes == 1


def test_left(conn):
    conn.execute("INSERT INTO books VALUES ('b1', 5)")
    left = reserve(conn, "b1", 2)
    assert left == 3
"""


def test_spec_probe_from_a_test_keeps_its_setup_and_swaps_only_the_contradicting_check():
    """Live run: `reserve(conn, ...)` needs the test's own connection, so a probe from literals alone was impossible
    and a bug-locking test passed the spec audit."""
    tf = parse_test_file(RESERVE_TESTS)
    probe = spec_probe_from_test(tf, "test_exact_stock", "reserve", 'reserve(conn, "b1", 5)', "0", False)
    assert probe is not None and probe.startswith("import pytest\nfrom shop.catalog")
    assert "def conn(testeng_sqlite_path)" in probe                       # the file's fixtures come along
    body = probe.split("def test_spec_probe(conn):\n", 1)[1]
    assert [ln.strip() for ln in body.strip().splitlines()] == ["conn.execute(\"INSERT INTO books VALUES ('b1', 5)\")",
                                         "assert reserve(conn, 'b1', 5) == 0"]  # cut after the check
    swapped = spec_probe_from_test(tf, "test_left", "reserve", "reserve(conn, 'b1', 2)", "OutOfStock", True)
    assert swapped.rstrip().endswith("with pytest.raises(OutOfStock):\n        reserve(conn, 'b1', 2)")


def test_spec_probe_from_a_test_refuses_what_it_cannot_check_safely():
    tf = parse_test_file(RESERVE_TESTS)
    probe = spec_probe_from_test
    assert probe(tf, "test_exact_stock", "reserve", 'reserve(conn, "b1", 4)', "1", False) is None  # call not in test
    assert probe(tf, "test_exact_stock", "reserve", 'reserve(conn, "b1", 5)', "left", False) is None  # not a literal
    assert probe(tf, "test_exact_stock", "reserve", 'reserve(conn, "b1", 5)', "NoSuchError", True) is None
    assert probe(tf, "test_exact_stock", "release", 'reserve(conn, "b1", 5)', "0", False) is None  # other function
    assert probe(tf, "test_missing", "reserve", 'reserve(conn, "b1", 5)', "0", False) is None
    assert probe(tf, "test_exact_stock", "reserve", 'reserve(conn, "b1", 5)', "ValueError", True) is not None
