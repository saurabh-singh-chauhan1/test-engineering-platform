"""Convert BugsInPy bugs into benchmark cases (buggy/ + fixed/ + case.toml) for `testeng eval`.

BugsInPy (https://github.com/soarsmu/BugsInPy) describes each bug in projects/<project>/bugs/<n>/bug.info with the
buggy and fixed commit ids, and the project's repository in projects/<project>/project.info. This script clones the
project once, checks out both commits into a case folder and picks the target function: the one the fix changed.

    uv run python benchmarks/bugsinpy.py <path to BugsInPy checkout> --project PySnooper --bugs 1 2 3
    uv run testeng eval data/bugsinpy_cases

Note: each project needs its own dependencies installed in the interpreter the sandbox uses (TESTENG_PYTHON, or a
Docker image per dependency set), which is why the bundled CI benchmark is the self-contained known_bugs set.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import subprocess
import tarfile
from pathlib import Path

# Third-party code goes under data/ (git-ignored, outside the linted source tree), not into benchmarks/.
OUT = Path(__file__).resolve().parents[1] / "data" / "bugsinpy_cases"


def read_info(path: Path) -> dict[str, str]:
    """BugsInPy .info files are KEY="value" lines."""
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r'\s*(\w+)\s*=\s*"?(.*?)"?\s*$', line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def changed_function(fixed_src: str, buggy_src: str) -> str | None:
    """Qualified name of the first function whose source differs between the two versions."""
    def defs(src: str) -> dict[str, str]:
        out = {}
        for node in ast.parse(src).body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                out[node.name] = ast.unparse(node)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                        out[f"{node.name}.{item.name}"] = ast.unparse(item)
        return out
    a, b = defs(fixed_src), defs(buggy_src)
    return next((name for name in a if name in b and a[name] != b[name]), None)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


def extract_commit(clone: Path, sha: str, dest: Path) -> None:
    """Files of one commit into `dest` (no shell, no tar binary: works the same on Windows). The "data" filter
    refuses absolute paths, links out of the folder and special files from the archive."""
    data = subprocess.run(["git", "-C", str(clone), "archive", "--format=tar", sha], capture_output=True,
                          check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")


def convert(bugsinpy: Path, project: str, bug: int, work: Path, out: Path = OUT) -> Path | None:
    proj = bugsinpy / "projects" / project
    repo_url = read_info(proj / "project.info")["github_url"]
    info = read_info(proj / "bugs" / str(bug) / "bug.info")
    clone = work / project
    if not clone.exists():
        subprocess.run(["git", "clone", "--quiet", repo_url, str(clone)], check=True)
    case = out / f"{project}-{bug}"
    for variant, sha in (("buggy", info["buggy_commit_id"]), ("fixed", info["fixed_commit_id"])):
        dest = case / variant
        dest.mkdir(parents=True, exist_ok=True)
        extract_commit(clone, sha, dest)
    changed = [f for f in _git(clone, "diff", "--name-only", info["buggy_commit_id"], info["fixed_commit_id"])
               .split() if f.endswith(".py") and "test" not in f]
    target = None
    for f in changed:
        try:
            target = changed_function((case / "fixed" / f).read_text(), (case / "buggy" / f).read_text())
        except (OSError, SyntaxError):
            continue
        if target:
            break
    if not target:
        return None
    (case / "case.toml").write_text(f'target = "{target}"\nkind = "bug"\ndescription = "BugsInPy {project} '
                                    f'#{bug}"\n', encoding="utf-8")
    return case


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("bugsinpy", type=Path)
    ap.add_argument("--project", required=True)
    ap.add_argument("--bugs", type=int, nargs="+", required=True)
    ap.add_argument("--out", type=Path, default=OUT, help="Where to write the cases (default data/bugsinpy_cases)")
    ap.add_argument("--work", type=Path, default=OUT / ".clones")
    args = ap.parse_args()
    for bug in args.bugs:
        case = convert(args.bugsinpy, args.project, bug, args.work, args.out)
        print(f"{args.project} #{bug}: {case or 'no changed function found, skipped'}")


if __name__ == "__main__":
    main()
