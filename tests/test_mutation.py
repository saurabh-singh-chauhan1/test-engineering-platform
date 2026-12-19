import ast

import pytest

from testeng.domain.mutation import MutationEngine, mutation_score

SRC = '''
def grade(score: int, bonus: int = 0) -> str:
    """Docstring must never be mutated."""
    total = score + bonus
    if total >= 90 and score > 0:
        return "A"
    for i in range(3):
        if i == 2:
            break
    return "B" if not total < 50 else "F"


class Box:
    def size(self) -> int:
        return 3 * 2
'''


def test_mutants_cover_every_operator_kind():
    ops = {m.operator for m in MutationEngine(SRC, "m.py", "grade").mutants()}
    assert {"arithmetic", "comparison", "boolean", "constant", "return-none", "break-continue",
            "negate-condition", "remove-not"} <= ops


def test_each_mutant_changes_exactly_the_target_function_and_still_parses():
    engine = MutationEngine(SRC, "m.py", "grade")
    original = ast.dump(ast.parse(SRC))
    for m in engine.mutants():
        mutated = engine.apply(m)
        tree = ast.parse(mutated)  # still valid Python
        assert ast.dump(tree) != original
        box = next(n for n in tree.body if isinstance(n, ast.ClassDef))
        assert ast.unparse(box) == ast.unparse(ast.parse(SRC).body[1])  # other code untouched


def test_docstrings_annotations_and_defaults_types_are_not_mutated():
    for m in MutationEngine(SRC, "m.py", "grade").mutants():
        assert "Docstring" not in m.original
        assert m.original not in ("int", "str")


def test_methods_are_addressed_by_qualname():
    muts = MutationEngine(SRC, "m.py", "Box.size").mutants()
    assert {m.mutated for m in muts} >= {"3 / 2", "return None"}


def test_mutants_are_deterministic_and_rebuildable_from_index():
    a = MutationEngine(SRC, "m.py", "grade").mutants()
    b = MutationEngine(SRC, "m.py", "grade").mutants()
    assert [m.id for m in a] == [m.id for m in b]
    engine = MutationEngine(SRC, "m.py", "grade")
    assert engine.apply(a[3]) == engine.apply(b[3])


def test_limit_spreads_the_sample():
    all_m = MutationEngine(SRC, "m.py", "grade").mutants()
    some = MutationEngine(SRC, "m.py", "grade").mutants(limit=4)
    assert len(some) == 4 and some[0].id == all_m[0].id and some[-1].lineno >= all_m[len(all_m) // 2].lineno


def test_apply_rejects_a_mutant_from_different_source():
    muts = MutationEngine(SRC, "m.py", "grade").mutants()
    other = MutationEngine("def grade(score, bonus=0):\n    return score + bonus\n", "m.py", "grade")
    assert other.apply(muts[0])  # same default-argument mutant at the same index: still valid
    for m in muts[1:]:
        with pytest.raises(ValueError):
            other.apply(m)


def test_unknown_function_raises():
    with pytest.raises(KeyError):
        MutationEngine(SRC, "m.py", "nope")


def test_mutation_score():
    assert mutation_score(3, 4) == 0.75 and mutation_score(0, 0) == 0.0
