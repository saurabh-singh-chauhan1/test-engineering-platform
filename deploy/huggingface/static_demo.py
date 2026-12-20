"""Free public demo: the dashboard as a static Hugging Face Space, with real demo runs saved as JSON.

    uv run python deploy/huggingface/static_demo.py --out site                  # build only (open site/index.html
                                                                                 # through any static file server)
    uv run python deploy/huggingface/static_demo.py --space <user>/<name>       # build and upload (hf auth login)

Steps: `testeng demo` in a fresh data folder (the real pipeline on the bundled samples, scripted LLM), every API
response the dashboard reads saved under api/ (local folder paths removed), the dashboard built with VITE_STATIC=1,
and a Space card with `sdk: static`. Static Spaces are free; nothing runs on the server.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_URL = "https://github.com/saurabh-singh-chauhan1/test-engineering-platform-"

CARD = """---
title: Test Engineering Platform
emoji: 🧪
colorFrom: blue
colorTo: purple
sdk: static
app_file: index.html
pinned: false
license: mit
short_description: AI-written tests, kept only if proven useful
---

# Autonomous Test Engineering Platform: demo

Finds untested and risky code, writes unit and integration tests with an LLM, and keeps a test only if it passes
reliably, adds coverage or catches injected bugs (mutation testing), and does not lock in a bug. Suspected code bugs
are reported with the documentation they contradict and a reproducing test; flaky tests are found and explained.

This Space is a **read-only snapshot** of real runs on the bundled sample repos: accepted and rejected tests with
every gate, a suspected bug, surviving mutants, and a flaky-test scan. To start runs, run the platform yourself.

Source code: {source}
"""


def static_name(path: str, ext: str = "json") -> str:
    """Same mapping as staticFile() in dashboard/src/api.ts."""
    name = path.lstrip("/")
    for ch in "?&=":
        name = name.replace(ch, "_")
    return f"api/{name}.{ext}"


def scrub(value, prefixes: list[str]):
    """Remove local folder paths (they name this machine's folders) from every string."""
    if isinstance(value, str):
        for p in prefixes:
            value = value.replace(p, "")
        return value.replace("samples\\", "samples/")  # what is left is repo-relative: write it the portable way
    if isinstance(value, list):
        return [scrub(v, prefixes) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v, prefixes) for k, v in value.items()}
    return value


def build(out: Path) -> None:
    work = Path(tempfile.mkdtemp(prefix="testeng-static-"))
    data = work / "data"
    env = os.environ | {"TESTENG_DATA_DIR": str(data), "TESTENG_RAG": "bm25"}
    print("Making demo runs (the real pipeline on the samples; about a minute)...")
    subprocess.run([sys.executable, "-m", "testeng.cli", "demo"], cwd=ROOT, env=env, check=True,
                   stdout=subprocess.DEVNULL)

    print("Building the dashboard in static mode...")
    if out.exists():
        shutil.rmtree(out)
    npm = shutil.which("npm") or "npm"
    subprocess.run([npm, "run", "build", "--", "--outDir", str(out.resolve()), "--emptyOutDir"], cwd=ROOT / "dashboard",
                   env=os.environ | {"VITE_STATIC": "1", "VITE_SOURCE_URL": SOURCE_URL}, check=True,
                   stdout=subprocess.DEVNULL)

    print("Saving the API responses...")
    from fastapi.testclient import TestClient

    from testeng.api import create_app
    from testeng.config import Settings

    cfg = Settings(data_dir=data, auth=False, rag="bm25")
    client = TestClient(create_app(cfg))
    prefixes = []
    for p in (ROOT, data, work):
        for form in (str(p), p.as_posix(), str(p).replace("\\", "\\\\")):
            prefixes += [form + "\\", form + "/", form]
    prefixes = sorted(set(prefixes), key=len, reverse=True)

    def save(path: str, text: bool = False) -> object:
        res = client.get(path)
        res.raise_for_status()
        target = out / static_name(path, "txt" if text else "json")
        target.parent.mkdir(parents=True, exist_ok=True)
        if text:
            target.write_text(scrub(res.text, prefixes), encoding="utf-8")
            return None
        body = scrub(res.json(), prefixes)
        target.write_text(json.dumps(body), encoding="utf-8")
        return body

    repos = save("/repos")
    for r in repos:
        for suffix in ("", "/trends", "/flaky"):
            save(f"/repos/{r['id']}{suffix}")
        for run in save(f"/runs?repo_id={r['id']}"):
            for suffix in ("", "/targets", "/tests", "/bugs", "/mutants", "/events"):
                save(f"/runs/{run['id']}{suffix}")
            if run["status"] == "done":
                save(f"/runs/{run['id']}/patch", text=True)

    leaks = [f for f in out.rglob("*") if f.is_file() and f.suffix in (".json", ".txt")
             and any(s in f.read_text(encoding="utf-8") for s in (str(Path.home()), Path.home().as_posix()))]
    if leaks:
        raise SystemExit(f"local paths left in: {leaks}")
    (out / "README.md").write_text(CARD.format(source=SOURCE_URL), encoding="utf-8")
    shutil.rmtree(work, ignore_errors=True)
    print(f"Static demo in {out}: {sum(1 for _ in (out / 'api').rglob('*.*'))} data files")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--space", help="<user>/<space-name> to upload to (created as a public static Space)")
    ap.add_argument("--out", type=Path, help="where to build (default: a temporary folder)")
    args = ap.parse_args()
    out = args.out or Path(tempfile.mkdtemp(prefix="testeng-site-")) / "site"
    build(out)
    if not args.space:
        return
    from huggingface_hub import HfApi

    api = HfApi()
    api.create_repo(args.space, repo_type="space", space_sdk="static", exist_ok=True)
    api.upload_folder(folder_path=str(out), repo_id=args.space, repo_type="space",
                      commit_message="Publish the static demo", delete_patterns=["api/**", "assets/**"])
    print(f"Deployed: https://huggingface.co/spaces/{args.space}")


if __name__ == "__main__":
    main()
