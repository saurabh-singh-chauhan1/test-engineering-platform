"""Repo Analyzer: layout, source roots, test folders and the functions worth testing."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ..domain.models import FunctionInfo
from .functions import extract_functions

SKIP_DIRS = {".git", ".venv", "venv", "env", "node_modules", "__pycache__", ".tox", ".nox", "build", "dist",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", ".testeng", "site-packages", ".eggs", "data"}


@dataclass
class RepoProfile:
    root: Path
    language: str
    source_roots: list[str]       # "src" for src-layout, "." for flat layout
    packages: list[str]           # top-level importable packages/modules
    test_dirs: list[str]
    test_files: list[str]
    source_files: list[str]       # repo-relative, forward slashes
    framework: str = "pytest"
    dependencies: list[str] = field(default_factory=list)
    pythonpath: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {k: (str(v) if isinstance(v, Path) else v) for k, v in self.__dict__.items()}


def is_inside(root: Path, path: Path) -> bool:
    """True if `path`, with every symlink followed, stays inside `root`.

    A repo is untrusted: a link such as `README.md -> /run/secrets/key` must never make the platform read, copy into
    a sandbox or send to an LLM a file from outside the repo. Broken and looping links count as outside."""
    try:
        return path.resolve(strict=True).is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def safe_link(root: Path, link: Path) -> bool:
    """A link that may be followed: a link to a file inside `root`. Links to folders are never followed: two of them
    pointing at each other would make a recursive copy loop forever."""
    return is_inside(root, link) and not link.resolve().is_dir()


def drop_unsafe_links(root: Path) -> list[str]:
    """Delete the links of a private clone that point outside it (or loop). Never use on a user's own checkout."""
    root = root.resolve()
    removed: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):  # does not descend into linked folders
        for name in [*dirnames, *filenames]:
            p = Path(dirpath) / name
            if _is_link(p) and not safe_link(root, p):
                try:
                    p.unlink()
                except (IsADirectoryError, PermissionError):  # Windows: a directory link is removed with rmdir
                    os.rmdir(p)
                removed.append(p.relative_to(root).as_posix())
        dirnames[:] = [d for d in dirnames if not _is_link(Path(dirpath) / d)]
    return removed


def _walk(root: Path):
    """Python files of the repo, in sorted path order. Skipped folders are never entered, and neither are linked
    folders (they can point outside the repo, or loop back into it forever)."""
    paths: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".") and not _is_link(here / d)]
        paths += [here / f for f in filenames if f.endswith(".py") and is_inside(root, here / f)]
    for path in sorted(paths):
        yield path.relative_to(root).as_posix()


def _is_test_file(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    parts = rel.split("/")
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py" or \
        any(p in ("tests", "test", "testing") for p in parts[:-1])


def module_name(rel: str, source_roots: list[str]) -> str | None:
    """Import path of a repo file ("src/shopcart/cart.py" -> "shopcart.cart"), None if not under a source root."""
    for root in sorted(source_roots, key=len, reverse=True):
        prefix = "" if root == "." else root.rstrip("/") + "/"
        if rel.startswith(prefix):
            mod = rel[len(prefix):].removesuffix(".py").replace("/", ".")
            return mod.removesuffix(".__init__")
    return None


def profile_repo(root: Path) -> RepoProfile:
    root = root.resolve()
    files = list(_walk(root))
    tests = [f for f in files if _is_test_file(f)]
    sources = [f for f in files if f not in tests and not f.startswith(("docs/", "examples/", "scripts/",
                                                                         "benchmarks/", "migrations/"))
               and f.rsplit("/", 1)[-1] not in ("setup.py", "noxfile.py", "manage.py")]
    roots = ["src"] if (root / "src").is_dir() and any(f.startswith("src/") for f in sources) else ["."]
    pythonpath = list(roots)
    deps: list[str] = []
    pyproject = root / "pyproject.toml"
    if pyproject.exists() and is_inside(root, pyproject):
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            deps = list(data.get("project", {}).get("dependencies", []))
            ini = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
            pythonpath = list(dict.fromkeys(pythonpath + list(ini.get("pythonpath", []))))
        except tomllib.TOMLDecodeError:
            pass
    req = root / "requirements.txt"
    if req.exists() and is_inside(root, req):
        deps += [ln.strip() for ln in req.read_text(encoding="utf-8").splitlines()
                 if ln.strip() and not ln.startswith(("#", "-"))]
    packages = sorted({(module_name(f, roots) or "").split(".")[0] for f in sources} - {""})
    test_dirs = sorted({t.split("/")[0] for t in tests if "/" in t})
    return RepoProfile(root=root, language="python", source_roots=roots, packages=packages,
                       test_dirs=test_dirs or ["tests"], test_files=tests, source_files=sources,
                       dependencies=deps, pythonpath=pythonpath)


def all_functions(profile: RepoProfile) -> list[FunctionInfo]:
    out: list[FunctionInfo] = []
    for rel in profile.source_files:
        source = (profile.root / rel).read_text(encoding="utf-8", errors="replace")
        out.extend(extract_functions(source, rel, module_name(rel, profile.source_roots)))
    return out
