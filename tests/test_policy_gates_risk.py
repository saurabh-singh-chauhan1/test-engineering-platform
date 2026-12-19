from testeng.domain.gates import branch_item, flaky_units, line_item, mutant_item, select_units
from testeng.domain.policy import check_policy
from testeng.domain.risk import risk_score


def _msgs(code):
    return {(v.unit, v.message) for v in check_policy(code)}


def test_policy_flags_network_processes_and_sleep():
    out = _msgs("import socket\nimport time\n\n\ndef test_a():\n    import subprocess\n    time.sleep(1)\n"
                "    assert 1\n")
    units = {u for u, _ in out}
    assert ("<module>", "imports socket, which opens network connections") in out
    assert "test_a" in units and any("sleep" in m for _, m in out) and any("subprocess" in m for _, m in out)


def test_policy_allows_tmp_path_writes_but_not_others():
    ok = "def test_w(tmp_path):\n    p = tmp_path / 'x.txt'\n    p.write_text('a')\n    with open(p, 'w') as fh:\n" \
         "        fh.write('b')\n    assert p.read_text() == 'b'\n"
    assert _msgs(ok) == set()
    bad = "from pathlib import Path\n\n\ndef test_w():\n    Path('out.txt').write_text('a')\n" \
          "    open('log.txt', 'a').write('x')\n    assert True\n"
    msgs = {m for _, m in _msgs(bad)}
    assert ".write_text() outside tmp_path" in msgs and "open() for writing outside tmp_path" in msgs


def test_policy_flags_environment_mutation():
    assert any("os.environ" in m for _, m in _msgs("import os\n\n\ndef test_e():\n    os.environ['A'] = '1'\n"))


def test_select_units_prefers_bigger_gain_and_marks_redundant():
    a = {line_item("f.py", 1), line_item("f.py", 2), mutant_item("m#1")}
    b = {line_item("f.py", 1)}                    # subset of a
    c = {branch_item("f.py", 2, 3)}               # new branch
    d = {line_item("f.py", 9)}                    # already covered by the existing suite
    sel = select_units({"a": a, "b": b, "c": c, "d": d}, already={line_item("f.py", 9)})
    assert list(sel.accepted) == ["a", "c"]
    assert sorted(sel.redundant) == ["b", "d"]
    assert sel.accepted["a"] == a


def test_mutant_kills_outweigh_lines():
    sel = select_units({"lines": {line_item("f", 1)}, "kills": {mutant_item("m"), line_item("f", 1)}}, set())
    assert list(sel.accepted) == ["kills"]


def test_flaky_units():
    runs = [{"a": "passed", "b": "passed"}, {"a": "failed", "b": "passed"}, {"b": "passed"}]
    assert flaky_units(runs) == {"a": ["passed", "failed"]}


def test_risk_prefers_untested_complex_changing_code():
    def score(**kw):
        base = {"complexity": 5, "churn": 3, "line_cov": 0.0, "branch_cov": 0.0, "statements": 10}
        return risk_score(**(base | kw))[0]
    assert score() > score(line_cov=1.0, branch_cov=1.0) > 0      # covered code keeps a floor
    assert score() > score(complexity=1)
    assert score() > score(churn=0)
    assert score(statements=1) < score()
    _s, reasons = risk_score(complexity=5, churn=2, line_cov=0.5, branch_cov=None, statements=4)
    assert reasons == ["50% of lines covered", "complexity 5", "2 recent commits"]
