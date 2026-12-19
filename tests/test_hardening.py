"""Fixes from the code review: repo links, per-run clones, long user names, JWT revocation, one run per PR commit."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient

from testeng.adapters import git
from testeng.adapters.store import TEXT_FIELD, DuplicateRun, RunRow, Store
from testeng.analysis.repo import drop_unsafe_links, is_inside, profile_repo
from testeng.api import create_app
from testeng.config import Settings
from testeng.execution.workspace import Workspace
from testeng.jobs import InlineQueue
from testeng.service import Platform, repo_key

SECRET = "test-secret-that-is-long-enough-for-hs256"


def _cfg(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path / "data", rag="off", cache_enabled=False, secret=SECRET)


def _link(target: Path, link: Path) -> None:
    """A symlink; on Windows without the privilege, a junction for folders (files: skip the test)."""
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError:
        if os.name == "nt" and target.is_dir():
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            pytest.skip("this machine cannot create symlinks")


# ---------------------------------------------------------------------------------------------- links out of a repo
@pytest.fixture
def linked_repo(tmp_path) -> tuple[Path, Path]:
    outside = tmp_path / "host"
    outside.mkdir()
    (outside / "secret.py").write_text("KEY = 'host secret'\n")
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "real.py").write_text("def f():\n    return 1\n")
    _link(outside, repo / "pkg" / "hostdir")          # a folder outside the repo
    _link(repo, repo / "pkg" / "loop")                # a folder link back up: an endless copy
    return repo, outside


def test_folder_links_are_never_followed(linked_repo, tmp_path):
    repo, outside = linked_repo
    ws = Workspace.create(repo, tmp_path / "ws")
    assert (ws.root / "pkg" / "real.py").exists()
    assert not (ws.root / "pkg" / "hostdir").exists() and not (ws.root / "pkg" / "loop").exists()
    files = profile_repo(repo).source_files
    assert "pkg/real.py" in files and not any("secret" in f or "loop" in f for f in files)
    assert sorted(drop_unsafe_links(repo)) == ["pkg/hostdir", "pkg/loop"]
    assert not (repo / "pkg" / "hostdir").exists() and (outside / "secret.py").exists()   # the target is untouched


def test_file_links_inside_are_kept_and_links_outside_dropped(tmp_path):
    outside = tmp_path / "host_key.pem"
    outside.write_text("PRIVATE KEY")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("def g():\n    return 2\n")
    _link(repo / "mod.py", repo / "alias.py")
    _link(outside, repo / "README.md")
    assert is_inside(repo, repo / "alias.py") and not is_inside(repo, repo / "README.md")
    ws = Workspace.create(repo, tmp_path / "ws")
    assert (ws.root / "alias.py").read_text().startswith("def g") and not (ws.root / "README.md").exists()
    platform = Platform(_cfg(tmp_path), store=Store("sqlite:///:memory:"))
    assert platform._spec_docs(repo) == ""                     # the README link never reaches the LLM prompt
    assert drop_unsafe_links(repo) == ["README.md"] and (repo / "alias.py").exists()


# ---------------------------------------------------------------------------------------------- clones
def test_repo_key_separates_repos_with_the_same_name():
    a, b = repo_key("https://github.com/a/utils.git"), repo_key("https://github.com/b/utils")
    assert a != b and a.startswith("utils-") and b.startswith("utils-")
    assert repo_key("git@github.com:a/utils.git") != a
    assert repo_key("https://github.com/a/utils/") == repo_key("https://github.com/a/utils.git")


@pytest.fixture
def fake_clone(monkeypatch):
    """git.clone that makes a one-commit repo holding the URL, so tests see which repo a folder holds."""
    clones: list[str] = []

    def clone(url: str, dest: Path, ref=None) -> Path:
        clones.append(url)
        dest.mkdir(parents=True)
        (dest / "origin.txt").write_text(url)
        for args in (["init", "-q"], ["add", "."], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(dest), *args], check=True, capture_output=True)
        return dest
    monkeypatch.setattr(git, "clone", clone)
    return clones


def test_each_run_and_command_gets_its_own_fresh_clone(tmp_path, fake_clone):
    p = Platform(_cfg(tmp_path), store=Store("sqlite:///:memory:"))
    a, b = "https://example.com/a/utils.git", "https://example.com/b/utils.git"
    da = p.resolve_repo(a, dest=p._scratch_dir("analyze", a) / "source")
    db = p.resolve_repo(b, dest=p._scratch_dir("analyze", b) / "source")
    assert da != db and (da / "origin.txt").read_text() == a and (db / "origin.txt").read_text() == b
    # a later command on the same URL clones again (never stale)
    again = p.resolve_repo(a, dest=p._scratch_dir("analyze", a) / "source")
    assert again == da and fake_clone == [a, b, a]
    # a run's clone is private and survives a resume
    run_dest = p.run_dir("r1") / "source"
    assert p.resolve_repo(a, dest=run_dest) == run_dest and p.resolve_repo(a, dest=run_dest) == run_dest
    assert fake_clone == [a, b, a, a]
    with pytest.raises(ValueError, match="destination"):
        p.resolve_repo(a)


def test_checkout_refuses_refs_that_look_like_options(tmp_path):
    with pytest.raises(git.GitError, match="invalid ref"):
        git.checkout(tmp_path, "--upload-pack")


# ---------------------------------------------------------------------------------------------- store and auth
def test_long_user_names_fit_the_run_fields(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'db.sqlite').as_posix()}")
    assert RunRow.__table__.c.trigger.type.length == RunRow.__table__.c.stage.type.length == TEXT_FIELD == 128
    name = "a-very-long-maintainer-name-from-an-enterprise-directory"
    run_id = store.create_run(store.upsert_repo("/r", "r"), commit="", trigger=f"api:{name}", scope={})
    store.update_run(run_id, stage=f"approved by {name}" + "!" * 200)
    run = store.get_run(run_id)
    assert run["trigger"] == f"api:{name}" and len(run["stage"]) == TEXT_FIELD
    assert run_id[1:7].isdigit() and len(run_id) == len("r261219-0930-a1b2c3")   # the id carries the year


def test_dedupe_key_creates_one_run(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'db.sqlite').as_posix()}")
    repo = store.upsert_repo("/r", "r")
    first = store.create_run(repo, commit="", trigger="t", scope={}, dedupe_key="1:pr:abc")
    with pytest.raises(DuplicateRun) as err:
        store.create_run(repo, commit="", trigger="t", scope={}, dedupe_key="1:pr:abc")
    assert err.value.run_id == first
    store.create_run(repo, commit="", trigger="t", scope={})        # no key: never a duplicate
    store.create_run(repo, commit="", trigger="t", scope={})


def test_revoking_keys_ends_jwt_sessions(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.database_url)
    app = create_app(cfg, platform=Platform(cfg, store=store), queue=InlineQueue(lambda: None, cfg))
    client = TestClient(app)
    uid = store.create_user("mallory", "maintainer")
    key = store.create_api_key(uid)
    tok = client.post("/auth/token", json={"api_key": key}).json()["access_token"]
    assert client.get("/me", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert store.revoke_keys(uid) == 1
    assert client.get("/me", headers={"Authorization": f"Bearer {key}"}).status_code == 401
    res = client.get("/me", headers={"Authorization": f"Bearer {tok}"})
    assert res.status_code == 401 and "revoked" in res.json()["detail"]
    no_iat = jwt.encode({"sub": str(uid), "exp": 4102444800}, SECRET, algorithm="HS256")
    assert client.get("/me", headers={"Authorization": f"Bearer {no_iat}"}).status_code == 401
