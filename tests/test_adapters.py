import subprocess
from pathlib import Path

import pytest
from pydantic import BaseModel

from testeng.adapters import git
from testeng.adapters.llm.cache import CachedLLM
from testeng.adapters.llm.errors import BudgetExhausted
from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.sandbox.docker import DockerSandbox
from testeng.adapters.sandbox.local import LocalSandbox, clean_env
from testeng.adapters.store import Store
from testeng.domain.models import FunctionInfo, GateResult, SuspectedBug, Target, UnitReport, UnitStatus
from testeng.execution.workspace import Workspace
from testeng.pipeline.engine import TargetOutcome, UnitRecord


class Answer(BaseModel):
    text: str


def _router(tmp_path, cloud=True, budget=2):
    llm = ScriptedLLM(lambda s, sys_, p: {"text": p.upper()})
    cached = CachedLLM(llm, tmp_path / "cache", "fake")
    return LLMRouter(Provider("fake", cached, cloud=cloud), None, budget=budget), llm


def test_router_budget_counts_only_uncached_cloud_calls(tmp_path):
    router, llm = _router(tmp_path)
    assert router.call("hard", "t", system="s", prompt="a", schema=Answer).text == "A"
    router.call("bulk", "t", system="s", prompt="b", schema=Answer)
    with pytest.raises(BudgetExhausted):
        router.call("hard", "t", system="s", prompt="c", schema=Answer)
    assert router.call("hard", "t", system="s", prompt="a", schema=Answer).text == "A"  # cached: free
    assert router.stats.cloud_calls == 2 and router.stats.cached_calls == 1 and len(llm.calls) == 2


def test_router_local_calls_have_no_budget(tmp_path):
    router, _ = _router(tmp_path, cloud=False, budget=0)
    router.call("bulk", "t", system="s", prompt="x", schema=Answer)
    assert router.stats.local_calls == 1


def test_bulk_tier_uses_the_fast_effort_on_the_hard_provider(tmp_path):
    seen = []

    class Spy:
        def structured(self, *, system, prompt, schema, effort="medium", max_tokens=16000):
            seen.append(effort)
            return schema(text="ok")
    router = LLMRouter(Provider("spy", Spy(), cloud=True), None, budget=5)
    router.call("bulk", "w", system="", prompt="", schema=Answer)
    router.call("hard", "c", system="", prompt="", schema=Answer)
    assert seen == ["medium", "high"]


def test_clean_env_drops_secrets(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    env = clean_env({"PYTHONPATH": "x"})
    assert "GEMINI_API_KEY" not in env and "GITHUB_TOKEN" not in env and env["PYTHONPATH"] == "x"


def test_local_sandbox_kills_on_timeout(tmp_path):
    sb = LocalSandbox()
    res = sb.run(tmp_path, [sb.python, "-c", "import time; time.sleep(30)"], env={}, timeout=1.5)
    assert res.timed_out and res.duration < 15


def test_docker_command_is_locked_down(tmp_path):
    calls = []
    sb = DockerSandbox(runner=lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
                       warm=False)
    sb.run(tmp_path, ["python", "-m", "pytest"], env={"A": "1"}, timeout=10)
    cmd = calls[0]
    joined = " ".join(cmd)
    for flag in ("--network none", "--cap-drop ALL", "--security-opt no-new-privileges", f"--user {sb.user}",
                 "--pids-limit 256", "--tmpfs /tmp:rw,size=256m"):
        assert flag in joined
    assert not sb.user.startswith("0:")
    assert f"{tmp_path.resolve()}:/work" in joined and "-e A=1" in joined
    assert cmd[-3:] == ["python", "-m", "pytest"]


def test_workspace_restores_original_after_a_crash_mid_mutant(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "m.py").write_text("X = 1\n")
    (repo / ".git").mkdir()
    ws = Workspace.create(repo, tmp_path / "ws")
    assert not (ws.root / ".git").exists() and (ws.meta / "plugin" / "_testeng_plugin.py").exists()
    with ws.mutated("pkg/m.py", "X = 2\n"):
        assert ws.read("pkg/m.py") == "X = 2\n"
    assert ws.read("pkg/m.py") == "X = 1\n"
    with pytest.raises(RuntimeError), ws.mutated("pkg/m.py", "X = 3\n"):
        raise RuntimeError("crash")
    assert ws.read("pkg/m.py") == "X = 1\n"
    # simulate a hard kill: marker left behind with the file still mutated
    ws.write("pkg/m.py", "X = 4\n")
    (ws.meta / "mutating.json").write_text('{"file": "pkg/m.py", "original": "X = 1\\n"}')
    assert Workspace(ws.root).read("pkg/m.py") == "X = 1\n"
    with pytest.raises(ValueError):
        ws.write("../escape.py", "x")


def _git(repo: Path, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_git_churn_and_changed_lines(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    (repo / "a.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 3\n")
    _git(repo, "commit", "-qam", "two")
    (repo / "a.py").write_text("def f():\n    return 10\n\n\ndef g():\n    return 3\n")  # uncommitted
    assert git.churn(repo, 30) == {"a.py": 2}
    assert git.changed_lines(repo, "HEAD") == {"a.py": {2}}
    assert git.changed_lines(repo, "HEAD~1") == {"a.py": {2, 6}}
    assert git.is_repo(repo) and not git.is_repo(tmp_path)
    with pytest.raises(git.GitError):
        git.clone("file:///etc", tmp_path / "x")


def _outcome(units):
    o = TargetOutcome(target="a.py::f", test_path="tests/testeng/test_a_f.py", file_code="code")
    o.units = units
    o.bugs = [SuspectedBug("a.py::f", "test_b", "repro", "why", "quote", "1", "2", 0.9)]
    o.mutants = [{"id": "f#0", "line": 2, "operator": "constant", "description": "d", "before": "survived",
                  "after": "killed"}]
    return o


def test_store_outcomes_are_idempotent(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'db' / 't.db').as_posix()}")
    repo_id = store.upsert_repo("/r", "r")
    assert store.upsert_repo("/r", "r") == repo_id
    run_id = store.create_run(repo_id, commit="abc", trigger="cli", scope={"top": 1})
    fn = FunctionInfo("a.py", "f", 1, 2, 2, 1, 1)
    store.save_targets(run_id, [Target(fn, 1.0, 0, 2, 0)])
    acc = UnitRecord(UnitReport("test_a", UnitStatus.ACCEPTED, gates=[GateResult("runs", True)]), "def test_a(): ...",
                     ["L|a.py|2"])
    rej = UnitRecord(UnitReport("test_c", UnitStatus.REJECTED, "redundant"), "def test_c(): ...")
    store.save_outcome(run_id, _outcome([acc, rej]))
    store.save_outcome(run_id, _outcome([acc, rej]))  # resumed run saves the same target again
    assert len(store.tests(run_id)) == 2 and len(store.bugs(run_id)) == 1 and len(store.mutations(run_id)) == 1
    assert store.accepted_items(run_id) == {"L|a.py|2"}
    assert store.targets(run_id)[0]["status"] == "done"
    store.reject_test(run_id, "tests/testeng/test_a_f.py", "test_a", "fails in the full suite")
    assert store.accepted_items(run_id) == set()
    store.save_metrics(run_id, coverage_before=10.0, coverage_after=20.0)
    store.save_metrics(run_id, accepted=1)
    assert store.metrics(run_id)["coverage_after"] == 20.0 and store.metrics(run_id)["accepted"] == 1
    assert store.list_runs()[0]["id"] == run_id
    with pytest.raises(KeyError):
        store.get_run("nope")


class _FakeDocker:
    """Records docker CLI calls; `timeout_on` makes matching exec calls time out."""

    def __init__(self, timeout_on=None, missing_images=()):
        self.calls = []
        self.timeout_on = timeout_on
        self.missing = set(missing_images)

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if self.timeout_on and cmd[1] == "exec" and self.timeout_on in cmd:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        if cmd[1:3] == ["image", "inspect"] and cmd[3] in self.missing:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")


def test_docker_warm_mode_reuses_one_locked_down_container(tmp_path):
    fake = _FakeDocker()
    sb = DockerSandbox(runner=fake)
    sb.run(tmp_path, ["python", "-c", "1"], env={"A": "1"}, timeout=5)
    sb.run(tmp_path, ["python", "-c", "2"], env={}, timeout=5)
    starts = [c for c in fake.calls if c[1] == "run"]
    execs = [c for c in fake.calls if c[1] == "exec"]
    assert len(starts) == 1 and len(execs) == 2
    assert "--network" in starts[0] and starts[0][starts[0].index("--network") + 1] == "none"
    assert starts[0][-2:] == ["sleep", "infinity"] and "--init" in starts[0]
    assert "A=1" in execs[0] and execs[1][-3:] == ["python", "-c", "2"]
    sb.close()
    assert fake.calls[-1][:3] == ["docker", "rm", "-f"]


def test_docker_timeout_replaces_the_container(tmp_path):
    fake = _FakeDocker(timeout_on="hang")
    sb = DockerSandbox(runner=fake)
    res = sb.run(tmp_path, ["hang"], env={}, timeout=1)
    assert res.timed_out and any(c[1:3] == ["rm", "-f"] for c in fake.calls)
    sb.run(tmp_path, ["ok"], env={}, timeout=1)
    assert len([c for c in fake.calls if c[1] == "run"]) == 2  # a fresh container after the timeout


def test_docker_dependency_image_is_built_once_per_dependency_set(tmp_path):
    fake = _FakeDocker(missing_images={"testeng-runner-deps:" + __import__("hashlib").sha256(
        b"requests>=2").hexdigest()[:12]})
    sb = DockerSandbox(runner=fake)
    assert sb.base_env == {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    tag = sb.ensure_image(["requests>=2"])
    assert tag.startswith("testeng-runner-deps:") and sb.image == tag and sb.base_env == {}
    build = next(c for c in fake.calls if c[1] == "build")
    assert build[-1] == "-"  # Dockerfile from stdin: FROM base, pip install, back to the non-root user
    # A second repo (the eval reuses one sandbox): derived FROM the base again, never stacked on the first one.
    assert sb.ensure_image(["rich>=13"]).startswith("testeng-runner-deps:")
    assert sb.ensure_image([]) == "testeng-runner:py312" and sb.base_env == {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}


def test_ollama_adapter_structured_output_and_errors():
    import httpx

    from testeng.adapters.llm.errors import LLMError, ModelUnavailable
    from testeng.adapters.llm.ollama import OllamaLLM

    seen = {}

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5-coder:7b"}]})
        body = __import__("json").loads(request.content)
        seen.update(body)
        if body["model"] == "missing":
            return httpx.Response(404, json={"error": "model not found"})
        content = '{"text": "hi"}' if body["model"] != "garbage" else "not json"
        return httpx.Response(200, json={"message": {"content": content}})

    client = httpx.Client(transport=httpx.MockTransport(server))
    llm = OllamaLLM("qwen2.5-coder:7b", client=client)
    assert llm.available() and not OllamaLLM("other", client=client).available()
    assert llm.structured(system="sys", prompt="p", schema=Answer).text == "hi"
    assert seen["format"]["properties"]["text"]["type"] == "string"          # the JSON schema is sent as `format`
    assert [m["role"] for m in seen["messages"]] == ["system", "user"] and seen["stream"] is False
    with pytest.raises(LLMError, match="ollama pull missing"):
        OllamaLLM("missing", client=client).structured(system="", prompt="", schema=Answer)
    with pytest.raises(LLMError, match="did not match"):
        OllamaLLM("garbage", client=client).structured(system="", prompt="", schema=Answer)

    def down(request):
        raise httpx.ConnectError("refused")
    with pytest.raises(ModelUnavailable):
        OllamaLLM("x", client=httpx.Client(transport=httpx.MockTransport(down))).structured(
            system="", prompt="", schema=Answer)


def test_a_failed_local_call_goes_to_the_hard_model_instead_of_stopping_the_run():
    from testeng.adapters.llm.errors import LLMError, ModelUnavailable

    class Local:
        def __init__(self, error):
            self.error = error

        def structured(self, **kw):
            raise self.error

    class Hard:
        efforts: list = []

        def structured(self, *, system, prompt, schema, effort="medium", max_tokens=16000):
            self.efforts.append(effort)
            return schema(text="from hard")

    for error in (ModelUnavailable("Ollama timed out"), LLMError("output did not match Answer")):
        router = LLMRouter(Provider("gemini", Hard(), cloud=True), Provider("ollama:x", Local(error), cloud=False))
        assert router.call("bulk", "write", system="", prompt="", schema=Answer).text == "from hard"
        assert router.stats.bulk_fallbacks == 1 and router.stats.cloud_calls == 1 and router.stats.local_calls == 0
    assert Hard.efforts == ["medium", "medium"]          # still the bulk task's effort
    router = LLMRouter(Provider("gemini", Hard(), cloud=True), Provider("ollama:x", Local(LLMError("x")), cloud=False),
                       budget=0)
    with pytest.raises(BudgetExhausted):                 # the fallback is a cloud call and keeps to the budget
        router.call("bulk", "write", system="", prompt="", schema=Answer)


def test_ollama_output_is_capped_so_a_looping_model_ends_before_the_timeout():
    import json

    import httpx

    from testeng.adapters.llm.ollama import MAX_OUTPUT, OllamaLLM

    seen = {}

    def server(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": '{"text": "ok"}'}})

    llm = OllamaLLM("m", client=httpx.Client(transport=httpx.MockTransport(server)))
    llm.structured(system="", prompt="", schema=Answer, max_tokens=16000)
    assert seen["options"]["num_predict"] == MAX_OUTPUT < 16000
    llm.structured(system="", prompt="", schema=Answer, max_tokens=500)
    assert seen["options"]["num_predict"] == 500


def test_router_falls_back_when_ollama_is_down(tmp_path, monkeypatch):
    from testeng.adapters.llm import router as router_mod
    from testeng.config import Settings

    monkeypatch.setattr(router_mod.OllamaLLM, "available", lambda self: False)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-construction")
    r = router_mod.make_router(Settings(data_dir=tmp_path, llm_bulk="ollama:qwen2.5-coder:7b", llm_hard="gemini"))
    assert r.bulk_provider is None and "fast model" in r.describe()
    monkeypatch.setattr(router_mod.OllamaLLM, "available", lambda self: True)
    r = router_mod.make_router(Settings(data_dir=tmp_path, llm_bulk="ollama:qwen2.5-coder:7b", llm_hard="gemini"))
    assert r.bulk_provider is not None and not r.bulk_provider.cloud


def test_replay_mode_needs_no_cloud_key(tmp_path, monkeypatch):
    """CI's eval gate replays recorded answers: it has no Gemini key and must not need one."""
    from testeng.adapters.llm import router as router_mod
    from testeng.adapters.llm.errors import LLMError
    from testeng.config import Settings

    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(router_mod.OllamaLLM, "available", lambda self: False)
    with pytest.raises(LLMError, match="No Gemini API key"):
        router_mod.make_router(Settings(data_dir=tmp_path, llm_bulk="gemini", llm_hard="gemini"))
    r = router_mod.make_router(Settings(data_dir=tmp_path, llm_bulk="gemini", llm_hard="gemini", llm_replay=True))
    assert r.hard_provider.cloud


def test_store_adopts_a_database_made_before_migrations(tmp_path):
    """Phases 1-2 created the schema with create_all: no alembic_version, no runs.pr_url, no platform tables."""
    import sqlite3

    db = tmp_path / "legacy.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE repos (id INTEGER PRIMARY KEY, location VARCHAR(1024) NOT NULL UNIQUE, name VARCHAR(255) NOT NULL,
            language VARCHAR(32) NOT NULL, settings JSON NOT NULL, created_at DATETIME NOT NULL);
        CREATE TABLE runs (id VARCHAR(40) PRIMARY KEY, repo_id INTEGER NOT NULL REFERENCES repos(id),
            commit_sha VARCHAR(64) NOT NULL, trigger VARCHAR(32) NOT NULL, scope JSON NOT NULL, status VARCHAR(16) NOT NULL,
            stage VARCHAR(32) NOT NULL, error TEXT NOT NULL, profile JSON NOT NULL, llm JSON NOT NULL,
            started_at DATETIME NOT NULL, finished_at DATETIME);
        INSERT INTO repos VALUES (1, '/old', 'old', 'python', '{}', '2026-12-11 10:00:00');
        INSERT INTO runs VALUES ('r-old', 1, '', 'cli', '{}', 'done', 'done', '', '{}', '{}', '2026-12-11 10:00:00', NULL);
        -- what a crashed first upgrade leaves on SQLite (DDL is not rolled back): an empty version table, a new table
        CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY);
        CREATE TABLE dead_letters (id INTEGER PRIMARY KEY, job VARCHAR(64) NOT NULL, args JSON NOT NULL,
            error TEXT NOT NULL, tries INTEGER NOT NULL, created_at DATETIME NOT NULL);
    """)
    con.commit()
    con.close()
    store = Store(f"sqlite:///{db.as_posix()}")
    assert store.get_run("r-old")["pr_url"] == ""                      # 0002 added the column, keeping the row
    assert store.get_run("r-old")["dedupe_key"] is None                # 0003 too (users came from the models)
    uid = store.create_user("ada", "admin")                              # platform tables were created
    assert store.authenticate_key(store.create_api_key(uid))["name"] == "ada"
    Store(f"sqlite:///{db.as_posix()}")                                  # idempotent on the next start
