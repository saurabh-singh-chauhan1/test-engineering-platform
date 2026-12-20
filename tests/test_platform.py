"""Phase 5-6: REST API, auth, job queue semantics, GitHub webhooks and PR bot (GitHub API faked with httpx)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from testeng.adapters.llm.errors import BudgetExhausted, ModelUnavailable, QuotaExhausted
from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.sandbox import LocalSandbox
from testeng.adapters.store import Store
from testeng.api import create_app, sign
from testeng.config import Settings
from testeng.github.client import GitHubClient, app_jwt
from testeng.github.prbot import open_pull_request
from testeng.jobs import InlineQueue, backoff, execute_job, next_quota_reset
from testeng.service import Platform

SECRET = "test-secret-that-is-long-enough-for-hs256"
PARSE_TEST = ("from shopcart.textutil import parse_quantity\n\n\ndef test_parse_quantity_count():\n"
              "    assert parse_quantity('3 x Blue mug') == (3, 'Blue mug')\n")


def _cfg(tmp_path, **kw) -> Settings:
    return Settings(data_dir=tmp_path / "data", rag="bm25", cache_enabled=False, secret=SECRET,
                    github_webhook_secret="hook", job_max_tries=3, **kw)


def _platform_factory(cfg, store):
    def make():
        llm = ScriptedLLM(lambda schema, system, prompt: {"code": PARSE_TEST})
        router = LLMRouter(Provider("scripted", llm, cloud=False), None, budget=10)
        return Platform(cfg, router=router, sandbox=LocalSandbox(), store=store)
    return make


@pytest.fixture
def api(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.database_url)
    factory = _platform_factory(cfg, store)
    queue = InlineQueue(factory, cfg, sync=True, backoff_scale=0)
    app = create_app(cfg, platform=factory(), queue=queue)
    admin = store.create_api_key(store.create_user("ada", "admin"))
    viewer = store.create_api_key(store.create_user("vic", "viewer"))
    client = TestClient(app)
    return client, {"admin": {"Authorization": f"Bearer {admin}"}, "viewer": {"Authorization": f"Bearer {viewer}"}}, \
        store, queue


def test_auth_and_roles(api, sample_repo):
    client, h, _store, _q = api
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/repos").status_code == 401
    assert client.get("/repos", headers={"Authorization": "Bearer tek_nope"}).status_code == 401
    assert client.get("/repos", headers=h["viewer"]).status_code == 200
    assert client.post("/repos", json={"location": str(sample_repo)}, headers=h["viewer"]).status_code == 403
    assert client.post("/repos", json={"location": "/no/such/dir"}, headers=h["admin"]).status_code == 422
    tok = client.post("/auth/token", json={"api_key": h["viewer"]["Authorization"][7:]}).json()["access_token"]
    assert jwt.decode(tok, SECRET, algorithms=["HS256"])["role"] == "viewer"
    assert client.get("/me", headers={"Authorization": f"Bearer {tok}"}).json()["name"] == "vic"
    assert client.get("/me", headers={"Authorization": f"Bearer {tok}x"}).status_code == 401


def test_public_viewer_reads_without_a_token_but_cannot_act(tmp_path, sample_repo):
    """Public demo (TESTENG_PUBLIC_VIEWER=1): anyone may look, only a key may start or change anything."""
    cfg = _cfg(tmp_path, public_viewer=True)
    store = Store(cfg.database_url)
    factory = _platform_factory(cfg, store)
    app = create_app(cfg, platform=factory(), queue=InlineQueue(factory, cfg, sync=True, backoff_scale=0))
    admin = {"Authorization": f"Bearer {store.create_api_key(store.create_user('ada', 'admin'))}"}
    client = TestClient(app)
    assert client.get("/me").json() == {"id": -1, "name": "guest", "role": "viewer"}
    assert client.get("/repos").status_code == 200
    assert client.post("/repos", json={"location": str(sample_repo)}).status_code == 403
    repo = client.post("/repos", json={"location": str(sample_repo)}, headers=admin).json()
    assert client.post(f"/repos/{repo['id']}/runs", json={}).status_code == 403
    assert client.post(f"/repos/{repo['id']}/flaky", json={}).status_code == 403
    assert client.get("/repos", headers={"Authorization": "Bearer tek_nope"}).status_code == 401  # a bad key is not a guest


@pytest.mark.slow
def test_run_through_the_api(api, sample_repo):
    client, h, store, queue = api
    repo = client.post("/repos", json={"location": str(sample_repo)}, headers=h["admin"]).json()
    run = client.post(f"/repos/{repo['id']}/runs", json={"targets": ["parse_quantity"]}, headers=h["admin"]).json()
    assert run["trigger"] == "api:ada"
    got = client.get(f"/runs/{run['id']}", headers=h["viewer"]).json()
    assert got["status"] == "done" and got["metrics"]["accepted"] == 1
    assert [t["name"] for t in client.get(f"/runs/{run['id']}/tests", headers=h["viewer"]).json()] == [
        "test_parse_quantity_count"]
    assert client.get(f"/runs/{run['id']}/mutants", headers=h["viewer"]).json()
    assert "Test engineering run" in client.get(f"/runs/{run['id']}/report", headers=h["viewer"]).text
    assert client.get(f"/runs/{run['id']}/patch", headers=h["viewer"]).text.startswith("diff --git")
    ev = client.get(f"/runs/{run['id']}/events", headers=h["viewer"]).json()
    assert any("Done." in line for line in ev["lines"])
    assert [t["run_id"] for t in client.get(f"/repos/{repo['id']}/trends", headers=h["viewer"]).json()] == [run["id"]]
    assert client.post(f"/runs/{run['id']}/approve", headers=h["admin"]).status_code == 409  # no GitHub settings
    assert client.post(f"/runs/{run['id']}/resume", headers=h["admin"]).status_code == 409   # already done
    assert client.get("/runs/nope", headers=h["viewer"]).status_code == 404


# --------------------------------------------------------------------------- job semantics
class _FakePlatform:
    def __init__(self, store, error=None):
        self.store, self.error, self.closed = store, error, False

    def execute(self, run_id, resume=False):
        if self.error:
            raise self.error

    def close(self):
        self.closed = True


def _store_with_run(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'j.db').as_posix()}")
    run_id = store.create_run(store.upsert_repo("/r", "r"), commit="", trigger="t", scope={})
    return store, run_id


@pytest.mark.parametrize("error, status", [
    (None, "done"),
    (QuotaExhausted("daily quota"), "reschedule"),
    (BudgetExhausted("budget"), "paused"),
    (__import__("testeng.adapters.llm.errors", fromlist=["LLMError"]).LLMError("No Gemini API key"), "paused"),
    (ModelUnavailable("503"), "retry"),
    (RuntimeError("boom"), "retry"),
])
def test_job_outcomes(tmp_path, error, status):
    store, run_id = _store_with_run(tmp_path)
    fake = _FakePlatform(store, error)
    out = execute_job(lambda: fake, "run_pipeline", [run_id], attempt=1, max_tries=3)
    assert out.status == status and fake.closed
    if status == "reschedule":
        assert out.job == "resume_run" and out.at > datetime.now(UTC)


def test_job_dead_letter_after_last_try(tmp_path):
    store, run_id = _store_with_run(tmp_path)
    out = execute_job(lambda: _FakePlatform(store, RuntimeError("boom")), "run_pipeline", [run_id], attempt=3,
                      max_tries=3)
    assert out.status == "dead"
    assert store.dead_letters()[0]["error"] == "RuntimeError: boom"
    assert store.get_run(run_id)["status"] == "failed"


def test_backoff_and_quota_reset():
    assert [backoff(i) for i in (1, 2, 3)] == [30, 60, 120] and backoff(20) == 900
    reset = next_quota_reset(datetime(2026, 12, 11, 20, 0, tzinfo=UTC))   # 12:00 in Los Angeles
    assert reset == datetime(2026, 12, 12, 8, 5, tzinfo=UTC)              # 00:05 next day in Los Angeles


def test_inline_queue_dedupes_and_retries(tmp_path):
    import asyncio

    store, run_id = _store_with_run(tmp_path)
    calls = []

    class Flaky(_FakePlatform):
        def execute(self, run_id, resume=False):
            calls.append(run_id)
            if len(calls) < 3:
                raise ConnectionError("network blip")

    q = InlineQueue(lambda: Flaky(store), _cfg(tmp_path), sync=True, backoff_scale=0)
    assert asyncio.run(q.enqueue("run_pipeline", run_id, job_id=f"run:{run_id}"))
    assert len(calls) == 3 and [o.status for _j, _a, o in q.history] == ["retry", "retry", "done"]
    q._active.add("run:busy")
    assert not asyncio.run(q.enqueue("run_pipeline", "x", job_id="run:busy"))   # duplicate id: not queued


# --------------------------------------------------------------------------- GitHub
class FakeGitHub:
    """Just enough of the GitHub REST API for the PR bot."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        self.calls.append((request.method, path, body))
        if path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "inst-token", "expires_at": "2099-01-01T00:00:00Z"})
        if request.method == "GET" and path == "/repos/acme/shop":
            return httpx.Response(200, json={"default_branch": "main"})
        if "/git/ref/heads/" in path:
            return httpx.Response(200, json={"object": {"sha": "base123"}})
        if "/git/commits/" in path and request.method == "GET":
            return httpx.Response(200, json={"tree": {"sha": "tree0"}})
        if path.endswith("/git/blobs"):
            return httpx.Response(201, json={"sha": f"blob{len(self.calls)}"})
        if path.endswith("/git/trees"):
            return httpx.Response(201, json={"sha": "tree1"})
        if path.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "commit1"})
        if path.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": body["ref"]})
        if path.endswith("/pulls"):
            return httpx.Response(201, json={"html_url": "https://github.com/acme/shop/pull/7", "number": 7})
        if path.endswith("/comments"):
            return httpx.Response(201, json={"id": 1})
        return httpx.Response(404, json={"message": f"unexpected {request.method} {path}"})


def test_github_app_auth_uses_installation_token(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    (tmp_path / "app.pem").write_text(pem)
    token = app_jwt("123", pem, now=1_000_000)
    claims = jwt.decode(token, key.public_key(), algorithms=["RS256"], options={"verify_exp": False})
    assert claims["iss"] == "123" and claims["exp"] - claims["iat"] == 600
    fake = FakeGitHub()
    cfg = Settings(github_app_id="123", github_private_key_path=str(tmp_path / "app.pem"))
    gh = GitHubClient(cfg, installation_id=42, transport=httpx.MockTransport(fake))
    gh.repo("acme", "shop")
    gh.repo("acme", "shop")
    assert [c[1] for c in fake.calls].count("/app/installations/42/access_tokens") == 1   # token cached


def test_pr_bot_commits_all_files_once_and_opens_a_pr(tmp_path):
    cfg = _cfg(tmp_path, github_token="pat")
    store = Store(cfg.database_url)
    p = Platform(cfg, store=store, sandbox=LocalSandbox())
    repo_id = store.upsert_repo("/r", "shop")
    store.update_repo(repo_id, settings={"github": {"owner": "acme", "repo": "shop"}})
    run_id = store.create_run(repo_id, commit="", trigger="api", scope={})
    acc = p.run_dir(run_id) / "accepted" / "tests" / "testeng"
    acc.mkdir(parents=True)
    (acc / "test_a.py").write_text("def test_a():\n    assert 1 == 1\n")
    (acc / "test_b.py").write_text("def test_b():\n    assert 2 == 2\n")
    store.save_metrics(run_id, coverage_before=10, coverage_after=30, accepted=2)
    fake = FakeGitHub()
    url = open_pull_request(p, run_id, client=GitHubClient(cfg, transport=httpx.MockTransport(fake)))
    assert url == "https://github.com/acme/shop/pull/7" and store.get_run(run_id)["pr_url"] == url
    kinds = [(m, path.rsplit("/", 1)[-1]) for m, path, _ in fake.calls]
    assert kinds.count(("POST", "blobs")) == 2 and kinds.count(("POST", "commits")) == 1
    ref = next(b for m, path, b in fake.calls if path.endswith("/git/refs"))
    assert ref == {"ref": f"refs/heads/testeng/{run_id}", "sha": "commit1"}   # a new branch, never main
    pr = next(b for m, path, b in fake.calls if path.endswith("/pulls"))
    assert pr["base"] == "main" and "10.0% | 30.0%" in pr["body"]


def test_webhook_signature_routing_and_idempotency(api, sample_repo, monkeypatch):
    client, h, store, queue = api
    repo = client.post("/repos", json={"location": str(sample_repo), "github": {"owner": "acme", "repo": "shop"}},
                       headers=h["admin"]).json()
    enqueued = []

    async def fake_enqueue(job, *args, job_id=None, defer_until=None):
        enqueued.append((job, args))
        return True
    monkeypatch.setattr(queue, "enqueue", fake_enqueue)
    payload = {"action": "opened", "installation": {"id": 99},
               "repository": {"name": "shop", "owner": {"login": "acme"}},
               "pull_request": {"number": 5, "head": {"sha": "abc", "ref": "feature"}, "base": {"sha": "def"}}}
    body = json.dumps(payload).encode()
    bad = client.post("/webhooks/github", content=body, headers={"X-Hub-Signature-256": "sha256=0",
                                                                 "X-GitHub-Event": "pull_request"})
    assert bad.status_code == 401
    good = {"X-Hub-Signature-256": sign("hook", body), "X-GitHub-Event": "pull_request"}
    first = client.post("/webhooks/github", content=body, headers=good).json()
    again = client.post("/webhooks/github", content=body, headers=good).json()   # GitHub redelivery
    assert "run" in first and again == {"duplicate": first["run"]}
    assert enqueued == [("run_pipeline", (first["run"],))]
    run = store.get_run(first["run"])
    assert run["scope"]["changed_since"] == "def" and run["scope"]["ref"] == "pull/5/head"
    assert run["scope"]["pr_number"] == 5 and run["trigger"] == "github:pr#5"
    assert store.repo(repo["id"])["settings"]["github"]["installation_id"] == 99
    other = json.dumps(payload | {"repository": {"name": "x", "owner": {"login": "y"}}}).encode()
    assert "ignored" in client.post("/webhooks/github", content=other,
                                    headers=good | {"X-Hub-Signature-256": sign("hook", other)}).json()


def test_webhook_redeliveries_racing_start_one_run(api, sample_repo, monkeypatch):
    """Two API processes handle the same delivery at once: both pass the "already started?" scan, and the unique
    dedupe key still lets only one of them create a run."""
    client, h, store, queue = api
    client.post("/repos", json={"location": str(sample_repo), "github": {"owner": "acme", "repo": "shop"}},
                headers=h["admin"])
    enqueued = []

    async def fake_enqueue(job, *args, job_id=None, defer_until=None):
        enqueued.append(args)
        return True
    monkeypatch.setattr(queue, "enqueue", fake_enqueue)
    monkeypatch.setattr(store, "list_runs", lambda **_kw: [])   # the other process has not committed yet
    body = json.dumps({"action": "synchronize", "repository": {"name": "shop", "owner": {"login": "acme"}},
                       "pull_request": {"number": 7, "head": {"sha": "f00d", "ref": "b"}, "base": {"sha": "0"}}}).encode()
    good = {"X-Hub-Signature-256": sign("hook", body), "X-GitHub-Event": "pull_request"}
    first = client.post("/webhooks/github", content=body, headers=good).json()
    second = client.post("/webhooks/github", content=body, headers=good).json()
    assert second == {"duplicate": first["run"]} and enqueued == [(first["run"],)]
    assert store.get_run(first["run"])["scope"]["head_sha"] == "f00d"


def test_short_jwt_secret_is_refused(tmp_path):
    with pytest.raises(ValueError, match="at least 32 bytes"):
        create_app(_cfg(tmp_path).__class__(data_dir=tmp_path / "d2", secret="short"))


def test_github_oauth_sign_in(tmp_path):
    cfg = _cfg(tmp_path, github_client_id="cid", github_client_secret="csecret")
    store = Store(cfg.database_url)
    store.create_user("grace", "maintainer", github_login="gracehopper")

    def github(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            assert b"code=abc" in request.content and b"client_secret=csecret" in request.content
            return httpx.Response(200, json={"access_token": "gho_x"})
        if request.url.path == "/user":
            login = "gracehopper" if request.headers["Authorization"] == "Bearer gho_x" else "?"
            return httpx.Response(200, json={"login": login})
        return httpx.Response(404)

    app = create_app(cfg, platform=Platform(cfg, store=store), queue=InlineQueue(lambda: None, cfg),
                     http_transport=httpx.MockTransport(github))
    client = TestClient(app, follow_redirects=False)
    login = client.get("/auth/github/login")
    assert login.status_code == 307 and login.headers["location"].startswith("https://github.com/login/oauth/authorize")
    state = login.headers["location"].split("state=")[1].split("&")[0]
    cb = client.get(f"/auth/github/callback?code=abc&state={state}")
    assert cb.status_code == 307 and cb.headers["location"].startswith("/#token=")
    token = cb.headers["location"].split("=", 1)[1]
    assert client.get("/me", headers={"Authorization": f"Bearer {token}"}).json()["name"] == "grace"
    assert client.get("/auth/github/callback?code=abc&state=forged").status_code == 400
    store.create_user("eve", "viewer")
    other = create_app(cfg, platform=Platform(cfg, store=store), queue=InlineQueue(lambda: None, cfg),
                       http_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
                           "access_token": "t", "login": "stranger"})))
    c2 = TestClient(other, follow_redirects=False)
    st = c2.get("/auth/github/login").headers["location"].split("state=")[1].split("&")[0]
    assert c2.get(f"/auth/github/callback?code=x&state={st}").status_code == 403   # unknown GitHub user
