"""Deploy the platform to a Hugging Face Space (Docker SDK).

    hf auth login                                                    # once, with a token that can write
    uv run python deploy/huggingface/deploy.py <user>/<space> --mode public
    uv run python deploy/huggingface/deploy.py <user>/<space> --mode private   # sends GEMINI_API_KEY as a secret

public:  a public Space; anyone can browse the demo runs, nothing can be started.
private: a private Space (only you can open it); sign-in off, runs allowed, GEMINI_API_KEY from the environment or
         .env is stored as a Space secret.
--stage DIR only writes the files the Space gets into DIR (to build the image locally first).

Only committed files are uploaded (git archive HEAD), plus the Space's Dockerfile and card.
"""

from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
INCLUDE = ("pyproject.toml", "uv.lock", "LICENSE", "src/", "samples/", "dashboard/", "deploy/huggingface/start.sh")
SKIP = ("node_modules/", "dashboard/dist/", "__pycache__/")
GITHUB = "https://github.com/saurabh-singh-chauhan1/test-engineering-platform-"

CARD = """---
title: Test Engineering Platform
emoji: 🧪
colorFrom: blue
colorTo: purple
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: AI-written tests, kept only if proven useful
---

# Autonomous Test Engineering Platform

Finds untested and risky code, writes unit and integration tests with an LLM, and keeps a test only if it passes
reliably, adds coverage or catches injected bugs (mutation testing), and does not lock in a bug. Suspected code bugs
are reported with the documentation they contradict and a reproducing test; flaky tests are found and explained.

{mode_note}

Source code: {github}
"""
NOTES = {
    "public": "This is a **read-only demo**: browse the demo runs (accepted and rejected tests with every gate, a "
              "suspected bug, mutants still alive) and a flaky-test scan. Starting runs is off here.",
    "private": "Private instance: start runs on the bundled samples or on a git URL.",
}


def stage(dest: Path, mode: str) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    tar = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", "HEAD"], capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as t:
        members = [m for m in t.getmembers()
                   if m.name.startswith(INCLUDE) and not any(s in m.name + "/" for s in SKIP)]
        t.extractall(dest, members=members, filter="data")
    shutil.copy(HERE / "Dockerfile", dest / "Dockerfile")
    (dest / "README.md").write_text(CARD.format(mode_note=NOTES[mode], github=GITHUB), encoding="utf-8")
    (dest / ".dockerignore").write_text("**/node_modules\n**/__pycache__\n", encoding="utf-8")


def gemini_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "")
    env = ROOT / ".env"
    if not key and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("GEMINI_API_KEY="):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
    return key


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("space", nargs="?", help="<user>/<space-name>")
    ap.add_argument("--mode", choices=["public", "private"], default="public")
    ap.add_argument("--stage", type=Path, help="only write the Space's files here")
    args = ap.parse_args()

    if args.stage:
        stage(args.stage, args.mode)
        print(f"Staged in {args.stage}")
        return
    if not args.space:
        ap.error("give the Space as <user>/<space-name>")

    from huggingface_hub import HfApi

    api = HfApi()
    private = args.mode == "private"
    api.create_repo(args.space, repo_type="space", space_sdk="docker", private=private, exist_ok=True)
    api.add_space_variable(args.space, "TESTENG_SPACE_MODE", args.mode)
    if private:
        key = gemini_key()
        if key:
            api.add_space_secret(args.space, "GEMINI_API_KEY", key)
        else:
            print("No GEMINI_API_KEY found: add it later under the Space's Settings -> Secrets.")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "space"
        stage(folder, args.mode)
        api.upload_folder(folder_path=str(folder), repo_id=args.space, repo_type="space",
                          commit_message="Deploy the Test Engineering Platform",
                          delete_patterns=["src/**", "samples/**", "dashboard/**", "deploy/**"])
    print(f"Deployed: https://huggingface.co/spaces/{args.space} (the build takes a few minutes)")


if __name__ == "__main__":
    main()
