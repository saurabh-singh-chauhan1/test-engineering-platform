import subprocess

import pytest

from testeng.analysis.repo import all_functions, profile_repo
from testeng.rag import CodeIndex
from testeng.rag.bugs import bug_chunks
from testeng.rag.chunks import build_graph, chunk_markdown, chunk_python
from testeng.rag.index import HybridIndex, tokenize

SRC = '''import os


def helper(x):
    return x * 2


@decorated
def top(a):
    """Uses helper."""
    return helper(a) + os.getpid()


class Shop:
    rate = 3

    def price(self, n):
        return self.scale(n) + helper(n)

    def scale(self, n):
        return n * self.rate
'''


def test_chunk_python_splits_on_definitions():
    chunks, calls = chunk_python("pkg/m.py", SRC, is_test=False)
    names = [c.name for c in chunks]
    assert names == ["helper", "top", "Shop", "Shop.price", "Shop.scale"]
    top = chunks[1]
    assert top.text.startswith("@decorated\ndef top") and top.start == 8
    assert chunks[2].text.strip().endswith("rate = 3")       # class header only, no method bodies
    assert chunks[3].text.startswith("def price")            # methods are dedented
    assert calls["top"] == {"helper", "getpid"} and calls["Shop.price"] == {"scale", "helper"}


def test_call_graph_resolves_methods_and_prefers_same_file():
    chunks, calls = chunk_python("pkg/m.py", SRC, is_test=False)
    other, other_calls = chunk_python("pkg/other.py", "def scale(n):\n    return n\n", is_test=False)
    tests, test_calls = chunk_python("tests/test_m.py", "from pkg.m import top\n\n\ndef test_top():\n"
                                     "    assert top(1)\n", is_test=True)
    all_calls = {("pkg/m.py", q): n for q, n in calls.items()} | {("pkg/other.py", q): n for q, n in
                                                                  other_calls.items()} | {
        ("tests/test_m.py", q): n for q, n in test_calls.items()}
    g = build_graph(chunks + other + tests, all_calls)
    assert g.calls["pkg/m.py::Shop.price"] == {"pkg/m.py::Shop.scale", "pkg/m.py::helper"}  # not other.scale
    assert [c.name for c in g.callers("pkg/m.py::helper")] == ["Shop.price", "top"]
    assert [c.name for c in g.tests_calling("pkg/m.py::top")] == ["test_top"]
    assert g.callers("pkg/m.py::top") == []  # tests are excluded unless asked for


def test_markdown_sections():
    chunks = chunk_markdown("README.md", "intro\n\n# Title\ntext\n\n## Usage\nrun it\n")
    assert [c.name for c in chunks] == ["intro", "Title", "Usage"] and chunks[2].start == 6


def test_tokenize_splits_identifiers():
    toks = tokenize("bulk_discount_percent getHTTPResponse Cart.total")
    assert {"bulk_discount_percent", "bulk", "discount", "percent", "gethttpresponse", "http", "response",
            "cart", "total"} <= set(toks)


def test_bm25_index_finds_the_right_chunk():
    chunks, _ = chunk_python("pkg/m.py", SRC, is_test=False)
    idx = HybridIndex(chunks, mode="bm25")
    assert not idx.dense
    assert idx.search("scale rate", k=1)[0].name == "Shop.scale"
    assert idx.search("helper", k=5, kinds={"test"}) == []


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_bug_history_from_fix_commits(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "calc.py").write_text("def div(a, b):\n    return a / b\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "add calc")
    (tmp_path / "calc.py").write_text("def div(a, b):\n    if b == 0:\n        return 0\n    return a / b\n")
    _git(tmp_path, "commit", "-qam", "Fix crash on division by zero (#12)")
    (tmp_path / "notes.txt").write_text("x")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "fix typo in notes")   # touches no Python file
    bugs = bug_chunks(tmp_path)
    assert len(bugs) == 1 and bugs[0].file == "calc.py" and bugs[0].kind == "bug"
    assert "division by zero" in bugs[0].name and "+    if b == 0:" in bugs[0].text
    assert bug_chunks(tmp_path / "missing") == []


def test_bug_history_skips_commits_that_create_the_file(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "calc.py").write_text("def div(a, b):\n    return a / b\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Fix the wrong layout")  # looks like a fix, but only adds the file
    assert bug_chunks(tmp_path) == []


def test_bug_history_ignores_the_boundary_of_a_shallow_clone(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    _git(origin, "config", "user.email", "t@example.com")
    _git(origin, "config", "user.name", "t")
    (origin / "calc.py").write_text("def div(a, b):\n    return a / b\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "add calc")
    (origin / "notes.txt").write_text("x")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "fix wrong wording")  # a CI checkout fetches only this commit
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", origin.as_uri(), str(clone)], check=True, capture_output=True)
    assert bug_chunks(clone) == []  # the boundary commit shows calc.py as new: no past fix


def test_code_index_context_for_sample(sample_repo):
    prof = profile_repo(sample_repo)
    idx = CodeIndex(prof.root, prof.source_files, prof.test_files, mode="bm25")
    fns = {f.qualname: f for f in all_functions(prof)}
    r = idx.context_for(fns["line_total"])
    assert [c.name for c in r.callers] == ["Cart.subtotal"]
    assert {c.name for c in r.callees} == {"apply_discount", "bulk_discount_percent"}
    r = idx.context_for(fns["Cart.shipping"])
    assert r.tests[0].name == "test_add_item_merges_quantities"   # style example from test_cart.py first
    r = idx.context_for(fns["apply_discount"], known_tests=["tests/test_pricing.py::test_apply_discount_basic"])
    assert "test_apply_discount_basic" not in [c.name for c in r.tests]
    assert idx.stats()["call_edges"] > 10


@pytest.mark.slow
def test_hybrid_index_uses_local_embeddings_when_available(tmp_path, sample_repo):
    prof = profile_repo(sample_repo)
    idx = CodeIndex(prof.root, prof.source_files, prof.test_files, mode="hybrid", cache_path=tmp_path / "e.db")
    if not idx.index.dense:
        pytest.skip("embedding model not available offline")
    hits = idx.index.search("remove units from the shopping cart", k=2, kinds={"code"})
    assert "Cart.remove_item" in [h.name for h in hits]
    again = CodeIndex(prof.root, prof.source_files, prof.test_files, mode="hybrid", cache_path=tmp_path / "e.db")
    assert again.index.dense  # second build reads vectors from the cache
