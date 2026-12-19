"""A run's private copy of the target repo. The user's checkout is never written to during a run."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..analysis.repo import SKIP_DIRS, safe_link

PLUGIN_SRC = Path(__file__).with_name("_testeng_plugin.py")
META = ".testeng"


class Workspace:
    def __init__(self, root: Path):
        self.root = root
        self.meta = root / META
        self._recover()

    @classmethod
    def create(cls, repo: Path, dest: Path) -> Workspace:
        if dest.exists():
            shutil.rmtree(dest)
        src_root = repo.resolve()

        def ignore(_dir: str, names: list[str]) -> set[str]:
            skip = {n for n in names if n in SKIP_DIRS or n.endswith((".pyc", ".pyo"))}
            # Links are followed by the copy: one pointing outside the repo would put a host file (a key, another
            # run's workspace) inside the sandbox. Only links to files inside the repo are kept.
            for n in names:
                p = Path(_dir) / n
                if n not in skip and (p.is_symlink() or p.is_junction()) and not safe_link(src_root, p):
                    skip.add(n)
            return skip

        shutil.copytree(repo, dest, ignore=ignore)
        ws = cls(dest)
        ws.install_plugin()
        ws.hand_to_sandbox_user()
        return ws

    def hand_to_sandbox_user(self, uid: int = 1000) -> None:
        """When the platform itself runs as root (a worker container), give the copy to the sandbox's non-root user
        so tests can write their coverage and result files."""
        if getattr(os, "geteuid", lambda: -1)() != 0:
            return
        for path in [self.root, *self.root.rglob("*")]:
            os.chown(path, uid, uid)

    def install_plugin(self) -> None:
        (self.meta / "plugin").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PLUGIN_SRC, self.meta / "plugin" / "_testeng_plugin.py")

    def path(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if not p.is_relative_to(self.root.resolve()):
            raise ValueError(f"path escapes the workspace: {rel}")
        return p

    def read(self, rel: str) -> str:
        return self.path(rel).read_text(encoding="utf-8")

    def write(self, rel: str, text: str) -> None:
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def remove(self, rel: str) -> None:
        self.path(rel).unlink(missing_ok=True)

    # ------------------------------------------------------------------ mutants
    @property
    def _marker(self) -> Path:
        return self.meta / "mutating.json"

    @contextmanager
    def mutated(self, rel: str, source: str) -> Iterator[None]:
        """Swap in a mutated file for the duration of the block. A marker with the original text is written first,
        so if the process dies mid-mutant, the next Workspace() on this folder restores the original."""
        original = self.read(rel)
        self.meta.mkdir(parents=True, exist_ok=True)
        self._marker.write_text(json.dumps({"file": rel, "original": original}), encoding="utf-8")
        try:
            self.write(rel, source)
            yield
        finally:
            self.write(rel, original)
            self._marker.unlink(missing_ok=True)

    def _recover(self) -> None:
        if self._marker.exists():
            data = json.loads(self._marker.read_text(encoding="utf-8"))
            self.write(data["file"], data["original"])
            self._marker.unlink()
