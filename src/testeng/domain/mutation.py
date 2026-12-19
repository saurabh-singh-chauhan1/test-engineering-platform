"""AST mutation engine, scoped to one function.

Why our own engine instead of mutmut (docs/adr/0003-own-mutation-engine.md): mutmut 3 needs fork() and so does not
run on Windows, and it mutates whole files. Here mutants are generated only inside the target function, so a test
can be judged on whether it catches bugs *in the code it was written for*, and each mutant runs only the tests that
cover that function.

Each mutation changes one AST node; the mutated module is produced with `ast.unparse` (semantics preserved,
formatting is irrelevant because the file is only executed). Mutants are listed in a deterministic order so a mutant
can be rebuilt from its index alone.
"""

from __future__ import annotations

import ast
import copy
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from .models import Mutant

_BINOP_SWAP: dict[type, type] = {
    ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult,
    ast.FloorDiv: ast.Div, ast.Mod: ast.Mult, ast.Pow: ast.Mult,
}
_CMP_SWAP: dict[type, type] = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Is: ast.IsNot, ast.IsNot: ast.Is,
    ast.In: ast.NotIn, ast.NotIn: ast.In,
}
_BOOL_SWAP: dict[type, type] = {ast.And: ast.Or, ast.Or: ast.And}


@dataclass(frozen=True)
class _Site:
    operator: str
    path: tuple            # path of (field, index) steps from the function node to the mutated node
    apply: Callable[[ast.AST], ast.AST | None]  # returns the replacement node (None = delete statement)


def _find_function(tree: ast.Module, qualname: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    parts = qualname.split(".")
    scope: list[ast.stmt] = tree.body
    node = None
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        wanted = (ast.FunctionDef, ast.AsyncFunctionDef) if last else (ast.ClassDef, ast.FunctionDef,
                                                                       ast.AsyncFunctionDef)
        node = next((n for n in scope if isinstance(n, wanted) and n.name == part), None)
        if node is None:
            raise KeyError(f"{qualname} not found")
        scope = node.body
    assert isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    return node


def _children(node: ast.AST) -> Iterator[tuple[tuple, ast.AST]]:
    for name, value in ast.iter_fields(node):
        if isinstance(value, ast.AST):
            yield (name, None), value
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, ast.AST):
                    yield (name, i), item


_SKIP_FIELDS = {"annotation", "returns", "decorator_list", "type_comment", "type_params"}


def _is_docstring(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)


def _const_mutation(node: ast.Constant) -> ast.Constant | None:
    v = node.value
    if isinstance(v, bool):
        return ast.Constant(value=not v)
    if isinstance(v, int):
        return ast.Constant(value=0 if v == 1 else (1 if v == 0 else v + 1))
    if isinstance(v, float):
        return ast.Constant(value=v + 1.0)
    return None  # strings, bytes, None: rarely meaningful, often equivalent


def _sites(func: ast.AST) -> list[_Site]:
    sites: list[_Site] = []

    def visit(node: ast.AST, path: tuple, in_fstring: bool) -> None:
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOP_SWAP:
            new_op = _BINOP_SWAP[type(node.op)]
            sites.append(_Site("arithmetic", path, lambda n, o=new_op: ast.BinOp(n.left, o(), n.right)))
        elif isinstance(node, ast.AugAssign) and type(node.op) in _BINOP_SWAP:
            new_op = _BINOP_SWAP[type(node.op)]
            sites.append(_Site("arithmetic", path, lambda n, o=new_op: ast.AugAssign(n.target, o(), n.value)))
        elif isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                if type(op) in _CMP_SWAP:
                    def swap(n, i=i, o=_CMP_SWAP[type(op)]):  # noqa: B008 - binds the loop value
                        ops = list(n.ops)
                        ops[i] = o()
                        return ast.Compare(n.left, ops, n.comparators)
                    sites.append(_Site("comparison", path, swap))
        elif isinstance(node, ast.BoolOp):
            new_op = _BOOL_SWAP[type(node.op)]
            sites.append(_Site("boolean", path, lambda n, o=new_op: ast.BoolOp(o(), n.values)))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            sites.append(_Site("remove-not", path, lambda n: n.operand))
        elif isinstance(node, ast.Constant) and not in_fstring and _const_mutation(node) is not None:
            sites.append(_Site("constant", path, lambda n: _const_mutation(n)))
        elif isinstance(node, ast.Return) and node.value is not None and not (
                isinstance(node.value, ast.Constant) and node.value.value is None):
            sites.append(_Site("return-none", path, lambda n: ast.Return(ast.Constant(value=None))))
        elif isinstance(node, ast.Break):
            sites.append(_Site("break-continue", path, lambda n: ast.Continue()))
        elif isinstance(node, ast.Continue):
            sites.append(_Site("break-continue", path, lambda n: ast.Break()))
        elif isinstance(node, ast.If):
            sites.append(_Site("negate-condition", path,
                               lambda n: ast.If(ast.UnaryOp(ast.Not(), n.test), n.body, n.orelse)))

        for (name, idx), child in _children(node):
            if name in _SKIP_FIELDS:
                continue
            if name == "body" and idx == 0 and node is func and _is_docstring(child):  # type: ignore[arg-type]
                continue
            visit(child, path + ((name, idx),), in_fstring or isinstance(node, ast.JoinedStr))

    visit(func, (), False)
    return sites


def _get(node: ast.AST, path: tuple) -> ast.AST:
    for name, idx in path:
        node = getattr(node, name) if idx is None else getattr(node, name)[idx]
    return node


def _replace(root: ast.AST, path: tuple, new: ast.AST) -> None:
    parent = _get(root, path[:-1])
    name, idx = path[-1]
    if idx is None:
        setattr(parent, name, new)
    else:
        getattr(parent, name)[idx] = new


def _snippet(node: ast.AST) -> str:
    text = ast.unparse(node).strip().splitlines()
    first = text[0] if text else ""
    return first if len(first) <= 80 else first[:77] + "..."


class MutationEngine:
    """Generates and applies mutants for one function of one module."""

    def __init__(self, source: str, file: str, qualname: str):
        self.source = source
        self.file = file
        self.qualname = qualname
        self._tree = ast.parse(source)
        self._func = _find_function(self._tree, qualname)
        self._sites = _sites(self._func)

    def mutants(self, limit: int | None = None) -> list[Mutant]:
        """All mutants (or an evenly spread sample of `limit`), each one rebuildable from its index."""
        out: list[Mutant] = []
        for i, site in enumerate(self._sites):
            node = _get(self._func, site.path)
            new = site.apply(copy.deepcopy(node))
            if new is None:
                continue
            out.append(Mutant(
                id=f"{self.qualname}#{i}", file=self.file, qualname=self.qualname, index=i,
                lineno=getattr(node, "lineno", self._func.lineno), operator=site.operator,
                original=_snippet(node), mutated=_snippet(ast.fix_missing_locations(new)),
            ))
        if limit is not None and len(out) > limit:
            # Evenly spaced sample, so every part of the function keeps some mutants.
            step = len(out) / limit
            out = [out[int(i * step)] for i in range(limit)]
        return out

    def apply(self, mutant: Mutant) -> str:
        """Source of the whole module with `mutant` applied."""
        if mutant.index >= len(self._sites):
            raise ValueError(f"mutant {mutant.id} does not match this source (was the file changed?)")
        site = self._sites[mutant.index]
        tree = copy.deepcopy(self._tree)
        func = _find_function(tree, self.qualname)
        node = _get(func, site.path)
        if site.operator != mutant.operator or _snippet(node) != mutant.original:
            raise ValueError(f"mutant {mutant.id} does not match this source (was the file changed?)")
        new = site.apply(copy.deepcopy(node))
        if new is None:
            raise ValueError(f"mutant {mutant.id} cannot be applied")
        ast.copy_location(new, node)
        _replace(func, site.path, new)
        return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


def mutation_score(killed: int, total: int) -> float:
    return killed / total if total else 0.0
