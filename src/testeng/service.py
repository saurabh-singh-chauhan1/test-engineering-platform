"""Application service: the one entry point the CLI (and, from Phase 5, the API and workers) call.

It wires the ports to adapters (sandbox, LLM router, store) and implements the pipeline's nodes. Every dependency
can be injected, which is how the offline tests run the whole pipeline with a scripted LLM.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from .adapters import git
from .adapters.llm.router import LLMRouter, make_router
from .adapters.sandbox import make_sandbox
from .adapters.store import Store
from .analysis.integration import describe as describe_signals
from .analysis.integration import integration_signals, needs_services
from .analysis.repo import RepoProfile, all_functions, drop_unsafe_links, is_inside, module_name, profile_repo
from .config import Settings
from .config import settings as default_settings
from .domain.models import FunctionInfo, MutantStatus, Target
from .domain.mutation import MutationEngine, mutation_score
from .domain.risk import risk_score
from .domain.testcode import parse_test_file
from .execution.mutation_runner import MutationRunner
from .execution.pytest_runner import PytestRunner, unit_of
from .execution.workspace import Workspace
from .observability import setup_tracing, span
from .pipeline.engine import Baseline, TargetProcessor
from .pipeline.graph import RunState, build_graph, make_checkpointer
from .pipeline.report import make_patch, render_report
from .rag import CodeIndex

KINDS = ("unit", "integration")


class RunError(RuntimeError):
    pass


@dataclass
class Analysis:
    profile: RepoProfile
    baseline: Baseline
    targets: list[Target]
    total_functions: int


def _slug(text: str) -> str:
    return re.sub(r"[^\w.-]+", "-", text).strip("-")[:60] or "repo"


def _rmtree(path: Path) -> None:
    """shutil.rmtree that also deletes read-only files (git's pack files are read-only on Windows)."""
    def retry(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onexc=retry)


def _is_url(location: str) -> bool:
    return location.startswith(("https://", "git@"))


def _repo_name(location: str) -> str:
    """`https://github.com/a/utils.git` / `git@github.com:a/utils.git` / a folder -> `utils`."""
    tail = location.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return _slug(tail.removesuffix(".git"))


def repo_key(location: str) -> str:
    """Folder name for a repo's scratch data: its name plus a hash of the full location, so two repos with the same
    name (`github.com/a/utils`, `github.com/b/utils`) never share a folder."""
    norm = location.strip().rstrip("/").removesuffix(".git") if _is_url(location) else \
        str(Path(location).expanduser().resolve())
    return f"{_repo_name(norm)}-{hashlib.sha256(norm.encode()).hexdigest()[:10]}"


def target_to_json(t: Target) -> dict:
    return asdict(t)


def target_from_json(d: dict) -> Target:
    d = dict(d)
    fn = FunctionInfo(**d.pop("function"))
    return Target(function=fn, **d)


class Platform:
    def __init__(self, cfg: Settings | None = None, *, router: LLMRouter | None = None, sandbox=None,
                 store: Store | None = None, emit: Callable[[str], None] | None = None):
        self.cfg = cfg or default_settings
        self.cfg.ensure_dirs()
        self._router = router
        self._sandbox = sandbox
        self.store = store or Store(self.cfg.database_url)
        self.emit = emit or (lambda _m: None)
        setup_tracing()
        self._graph = None
        self._indexes: dict[str, CodeIndex] = {}

    # ------------------------------------------------------------------ wiring
    @property
    def sandbox(self):
        if self._sandbox is None:
            self._sandbox = make_sandbox(self.cfg)
        return self._sandbox

    @property
    def router(self) -> LLMRouter:
        if self._router is None:
            self._router = make_router(self.cfg)
        return self._router

    def run_dir(self, run_id: str) -> Path:
        return self.cfg.runs_dir / run_id

    def _log(self, run_id: str | None, msg: str) -> None:
        self.emit(msg)
        if run_id:
            path = self.run_dir(run_id) / "events.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{datetime.now(UTC).isoformat(timespec='seconds')} {msg}\n")

    def resolve_repo(self, location: str, ref: str | None = None, *, dest: Path | None = None) -> Path:
        """A local folder (used as it is), or a git URL cloned into `dest`, a folder private to the caller.

        Every caller gets its own clone, so runs never check out different refs in a shared folder under each other,
        and a clone is never stale: a run clones once (its clone survives a resume), anything else clones fresh.
        Links that point out of the clone are deleted: the repo is untrusted."""
        if not _is_url(location):
            path = Path(location).expanduser().resolve()
            if not path.is_dir():
                raise FileNotFoundError(f"repo folder not found: {location}")
            return path
        if dest is None:
            raise ValueError("a git URL needs a destination folder for its clone")
        # its own .git: `git rev-parse` would also say yes for any folder inside another checkout
        if not (dest / ".git").is_dir() or not git.is_repo(dest):
            if dest.exists():
                _rmtree(dest)  # a clone interrupted half-way
            self.emit(f"Cloning {location}")
            git.clone(location, dest)
        if ref:
            git.checkout(dest, ref)
        removed = drop_unsafe_links(dest)
        if removed:
            self.emit(f"Removed {len(removed)} link(s) pointing outside the repo: {', '.join(removed[:5])}")
        return dest

    def _scratch_dir(self, kind: str, location: str) -> Path:
        """Fresh scratch folder for one CLI command or job on one repo (a git URL is cloned into `source/`)."""
        folder = self.cfg.data_dir / "scratch" / f"{kind}-{repo_key(location)}"
        if folder.exists():
            _rmtree(folder)
        return folder

    @contextmanager
    def _services(self, run_id: str, targets: list[Target]) -> Iterator[dict[str, str]]:
        """Start the services these targets' integration tests need (a PostgreSQL server) for the duration of the
        block; yields the environment the tests get. If a service cannot start, the run goes on without it and the
        tests that need it are dropped as environment failures."""
        need = set().union(*(needs_services(t.signals) for t in targets)) if targets else set()
        if "postgres" not in need:
            yield {}
            return
        from .services import PostgresService, ServiceError

        svc = PostgresService(self.cfg.postgres_image)
        try:
            env = svc.start(self.sandbox)
        except ServiceError as e:
            self._log(run_id, f"No PostgreSQL service ({e}): tests that need one will be dropped")
            yield {}
            return
        self._log(run_id, f"PostgreSQL service started for integration tests ({self.cfg.postgres_image}, "
                          f"{'private network, no internet' if svc.network else 'localhost only'})")
        try:
            yield env
        finally:
            svc.stop()

    def _runner(self, ws: Workspace, profile: RepoProfile) -> PytestRunner:
        ensure = getattr(self.sandbox, "ensure_image", None)
        if ensure is not None:  # Docker: bake the repo's dependencies into an image (the only step with network)
            ensure(profile.dependencies)
        return PytestRunner(self.sandbox, ws, profile, omit=[f"{self.cfg.generated_dir}/*"],
                            timeout=self.cfg.suite_timeout_s)

    # ------------------------------------------------------------------ shared steps
    def measure_baseline(self, runner: PytestRunner) -> Baseline:
        run = runner.run([], coverage=True, label="baseline")
        if run.exec.timed_out:
            raise RunError(f"the existing test suite took longer than {self.cfg.suite_timeout_s}s "
                           "(raise TESTENG_SUITE_TIMEOUT)")
        if run.exitstatus is None or run.exitstatus in (3, 4) or run.coverage is None:
            tail = "\n".join((run.exec.stderr or run.exec.stdout).strip().splitlines()[-15:])
            raise RunError(f"could not run the existing tests with coverage:\n{tail}")
        failing = [r.nodeid for r in run.results if r.outcome in ("failed", "error")]
        durations = {r.nodeid: r.duration for r in run.results}
        return Baseline(run.coverage, durations, failing, run.summary())

    def prioritize(self, profile: RepoProfile, baseline: Baseline, *, top: int, changed_since: str | None = None,
                   only: list[str] | None = None, kind: str = "unit") -> tuple[list[Target], int]:
        """Rank functions by risk. `kind="integration"` keeps only functions that use a database, an HTTP service
        or other repo modules (the integration-test writer's targets)."""
        functions = all_functions(profile)
        churn = git.churn(profile.root, self.cfg.churn_days)
        changed = git.changed_lines(profile.root, changed_since) if changed_since else None
        cov = baseline.coverage
        modules = {module_name(f, profile.source_roots) for f in profile.source_files} - {None}
        sources: dict[str, str] = {}
        out: list[Target] = []
        for fn in functions:
            if fn.module is None or fn.statements < 1:
                continue
            if fn.name.startswith("__") and fn.name.endswith("__") and fn.statements < 3:
                continue
            if changed is not None and not any(fn.contains(ln) for ln in changed.get(fn.file, ())):
                continue
            if only and not any(o == fn.qualname or o == fn.name or o in fn.key for o in only):
                continue
            lt, lc, bt, bc = cov.function_stats(fn.file, fn.body_lineno, fn.end_lineno)
            if lt == 0:
                continue
            signals: list[str] = []
            if kind == "integration":
                if fn.file not in sources:
                    sources[fn.file] = (profile.root / fn.file).read_text(encoding="utf-8", errors="replace")
                signals = integration_signals(sources[fn.file], fn, modules)  # type: ignore[arg-type]
                if not signals:
                    continue
            score, reasons = risk_score(complexity=fn.complexity, churn=churn.get(fn.file, 0),
                                        line_cov=lc / lt, branch_cov=(bc / bt) if bt else None,
                                        statements=fn.statements)
            if fn.name.startswith("_") and not fn.name.startswith("__"):
                score, reasons = round(score * 0.5, 4), reasons + ["private: better tested through public callers"]
            covering = [t for t in cov.tests_covering(fn.file, fn.body_lineno, fn.end_lineno)
                        if t not in baseline.failing]
            if signals:
                reasons = [*reasons, f"integration: {describe_signals(signals)}"]
            out.append(Target(fn, score, churn.get(fn.file, 0), lt, lc, bt, bc, covering, reasons, signals))
        out.sort(key=lambda t: (-t.risk, t.key))
        return (out[:top] if top else out), len(functions)

    def analyze(self, location: str, *, top: int = 10, changed_since: str | None = None,
                only: list[str] | None = None, kind: str = "unit") -> Analysis:
        """Baseline coverage and risk ranking. No LLM calls; runs in a scratch copy of the repo."""
        scratch = self._scratch_dir("analyze", location)
        repo = self.resolve_repo(location, dest=scratch / "source")
        profile = profile_repo(repo)
        ws = Workspace.create(repo, scratch / "workspace")
        runner = self._runner(ws, profile)
        self.emit(f"Measuring baseline coverage of {len(profile.test_files)} test file(s)")
        baseline = self.measure_baseline(runner)
        targets, total = self.prioritize(profile, baseline, top=top, changed_since=changed_since, only=only,
                                         kind=kind)
        self._scratch = (ws, runner)
        return Analysis(profile, baseline, targets, total)

    def mutation_report(self, analysis: Analysis) -> list[dict]:
        """Baseline mutation score per target: how many injected bugs the existing tests catch. No LLM calls."""
        ws, runner = self._scratch
        mrun = MutationRunner(runner)
        out = []
        for t in analysis.targets:
            fn = t.function
            engine = MutationEngine(ws.read(fn.file), fn.file, fn.qualname)
            mutants = engine.mutants(self.cfg.max_mutants)
            self.emit(f"{fn.qualname}: running {len(mutants)} mutants")
            secs = sum(analysis.baseline.durations.get(x, 0.1) for x in t.covering_tests)
            res = mrun.run(engine, mutants, t.covering_tests, per_unit=False, baseline_s=secs)
            killed = sum(1 for o in res.values() if o.status in (MutantStatus.KILLED, MutantStatus.TIMEOUT))
            out.append({"target": t, "total": len(mutants), "killed": killed,
                        "score": mutation_score(killed, len(mutants)),
                        "survivors": [m.describe() for m in mutants
                                      if res[m.id].status in (MutantStatus.SURVIVED, MutantStatus.NO_COVERAGE)]})
        return out

    # ------------------------------------------------------------------ runs
    def register_repo(self, location: str) -> int:
        """A local folder (must exist) or a git URL (cloned later, by the worker that runs it)."""
        if _is_url(location):
            return self.store.upsert_repo(location, _repo_name(location))
        path = Path(location).expanduser().resolve()
        if not path.is_dir():
            raise FileNotFoundError(f"repo folder not found: {location}")
        return self.store.upsert_repo(str(path), path.name)

    def start_run(self, location: str, *, top: int | None = None, changed_since: str | None = None,
                  only: list[str] | None = None, trigger: str = "cli", ref: str | None = None,
                  scope_extra: dict | None = None, dedupe_key: str | None = None, kind: str = "unit") -> str:
        """Create a run record. Nothing slow happens here (cloning is the pipeline's first step).

        `kind`: "unit" (default) or "integration" (functions that use a database, HTTP or other repo modules, tested
        together with their real collaborators).

        With `dedupe_key`, raises `DuplicateRun` if a run with that key exists (atomic: two concurrent GitHub
        redeliveries of one event start one run)."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r} (use {' or '.join(KINDS)})")
        repo_id = self.register_repo(location)
        stored = self.store.repo(repo_id)["location"]
        run_id = self.store.create_run(repo_id, commit="", trigger=trigger, dedupe_key=dedupe_key,
                                       scope={"location": stored, "top": top or self.cfg.top,
                                              "changed_since": changed_since, "only": only or [], "ref": ref,
                                              "kind": kind, **(scope_extra or {})})
        self.run_dir(run_id).mkdir(parents=True, exist_ok=True)
        return run_id

    def _traced(self, name: str, fn):
        def node(state: RunState) -> dict:
            with span(f"run.{name}", **{"testeng.run_id": state.get("run_id"), "testeng.index": state.get("index")}):
                return fn(state)
        return node

    def _graph_app(self):
        if self._graph is None:
            self._graph = build_graph({"prepare": self._traced("prepare", self._node_prepare),
                                       "baseline": self._traced("baseline", self._node_baseline),
                                       "prioritize": self._traced("prioritize", self._node_prioritize),
                                       "target": self._traced("target", self._node_target),
                                       "finalize": self._traced("finalize", self._node_finalize)},
                                      make_checkpointer(self.cfg.database_url, self.cfg.checkpoint_path))
        return self._graph

    def execute(self, run_id: str, *, resume: bool = False) -> dict:
        """Run (or resume) the pipeline. Quota and budget stops leave the run 'paused' and resumable."""
        from .adapters.llm.errors import LLMError

        app = self._graph_app()
        config = {"configurable": {"thread_id": run_id}, "recursion_limit": 1000}
        if resume:
            snapshot = app.get_state(config)
            if not snapshot.next:
                status = self.store.get_run(run_id)["status"]
                if status == "done":
                    return self.store.get_run(run_id)
                graph_input: dict | None = {"run_id": run_id}  # never started: begin from the top
            else:
                graph_input = None
            self.store.update_run(run_id, status="running", error="")
        else:
            graph_input = {"run_id": run_id, "index": 0, "total": 0}
        self._llm_snapshot(run_id)
        try:
            app.invoke(graph_input, config)
        except LLMError as e:
            self._save_llm(run_id)
            self.store.update_run(run_id, status="paused", error=str(e))
            self._log(run_id, f"Paused: {e}")
            raise
        except Exception as e:
            self._save_llm(run_id)
            self.store.update_run(run_id, status="failed", error=f"{type(e).__name__}: {e}")
            self._log(run_id, f"Failed: {type(e).__name__}: {e}")
            raise
        return self.store.get_run(run_id)

    def _llm_snapshot(self, run_id: str) -> None:
        """LLM call counts carry over across resumes."""
        prev = self.store.get_run(run_id).get("llm") or {}
        self._llm_base = {k: prev.get(k, 0) for k in ("cloud_calls", "local_calls", "cached_calls")}

    def _save_llm(self, run_id: str) -> None:
        if self._router is None:
            return
        st = self._router.stats
        base = getattr(self, "_llm_base", {})
        self.store.update_run(run_id, llm={
            "describe": self._router.describe(),
            "cloud_calls": base.get("cloud_calls", 0) + st.cloud_calls,
            "local_calls": base.get("local_calls", 0) + st.local_calls,
            "cached_calls": base.get("cached_calls", 0) + st.cached_calls,
            "by_task": st.by_task})

    # ------------------------------------------------------------------ pipeline nodes
    def _ctx(self, run_id: str):
        run = self.store.get_run(run_id)
        repo = Path(run["scope"].get("path") or run["scope"]["location"])
        prof = profile_repo(repo)
        ws = Workspace(self.run_dir(run_id) / "workspace")
        return run, prof, ws

    def _node_prepare(self, state: RunState) -> dict:
        run_id = state["run_id"]
        run = self.store.get_run(run_id)
        scope = dict(run["scope"])
        repo = self.resolve_repo(scope["location"], ref=scope.get("ref"), dest=self.run_dir(run_id) / "source")
        scope["path"] = str(repo)
        prof = profile_repo(repo)
        self.store.update_run(run_id, scope=scope, commit_sha=git.head_sha(repo))
        self._log(run_id, f"Run {run_id}: {repo.name} ({len(prof.source_files)} source files, "
                          f"{len(prof.test_files)} test files, sandbox={self.cfg.sandbox})")
        Workspace.create(repo, self.run_dir(run_id) / "workspace")
        self.store.update_run(run_id, stage="prepare", profile=prof.to_dict())
        return {}

    def _node_baseline(self, state: RunState) -> dict:
        run_id = state["run_id"]
        _run, prof, ws = self._ctx(run_id)
        self._log(run_id, "Measuring baseline: existing tests with branch coverage, per test")
        baseline = self.measure_baseline(self._runner(ws, prof))
        (self.run_dir(run_id) / "baseline.json").write_text(json.dumps(baseline.to_json()), encoding="utf-8")
        self._log(run_id, f"Baseline: {baseline.summary}, coverage {baseline.coverage.percent:.1f}%"
                  + (f" ({len(baseline.failing)} existing tests already fail)" if baseline.failing else ""))
        self.store.update_run(run_id, stage="baseline")
        return {}

    def _baseline(self, run_id: str) -> Baseline:
        return Baseline.from_json(json.loads((self.run_dir(run_id) / "baseline.json").read_text(encoding="utf-8")))

    def _node_prioritize(self, state: RunState) -> dict:
        run_id = state["run_id"]
        run, prof, _ws = self._ctx(run_id)
        scope = run["scope"]
        targets, total = self.prioritize(prof, self._baseline(run_id), top=scope["top"],
                                         changed_since=scope.get("changed_since"), only=scope.get("only") or None,
                                         kind=scope.get("kind", "unit"))
        (self.run_dir(run_id) / "targets.json").write_text(json.dumps([target_to_json(t) for t in targets]),
                                                           encoding="utf-8")
        self.store.save_targets(run_id, targets)
        self._log(run_id, f"Chose {len(targets)} of {total} functions by risk: "
                  + ", ".join(t.function.qualname for t in targets))
        self.store.update_run(run_id, stage="targets")
        return {"index": 0, "total": len(targets)}

    def _targets(self, run_id: str) -> list[Target]:
        data = json.loads((self.run_dir(run_id) / "targets.json").read_text(encoding="utf-8"))
        return [target_from_json(d) for d in data]

    def _spec_docs(self, root: Path) -> str:
        for name in ("README.md", "README.rst", "README.txt", "README"):
            p = root / name
            if p.exists() and is_inside(root, p):  # never a link out of the repo: this text goes to the LLM
                return p.read_text(encoding="utf-8", errors="replace")[:4000]
        return ""

    def code_index(self, key: str, prof: RepoProfile, run_id: str | None = None) -> CodeIndex | None:
        """Phase 3 code index for a repo (built once per run, embeddings cached on disk)."""
        if self.cfg.rag == "off":
            return None
        if key not in self._indexes:
            idx = CodeIndex(prof.root, prof.source_files, prof.test_files, mode=self.cfg.rag,
                            cache_path=self.cfg.embeddings_path, bug_days=self.cfg.churn_days * 4)
            st = idx.stats()
            self._log(run_id, f"Code index: {st.get('code', 0)} code, {st.get('test', 0)} test, {st.get('doc', 0)} doc "
                              f"and {st.get('bug', 0)} bug-fix chunks, {st['call_edges']} call edges, "
                              f"{'hybrid' if idx.index.dense else 'BM25'} retrieval")
            self._indexes[key] = idx
        return self._indexes[key]

    def _node_target(self, state: RunState) -> dict:
        run_id, i = state["run_id"], state["index"]
        _run, prof, ws = self._ctx(run_id)
        target = self._targets(run_id)[i]
        kind = _run["scope"].get("kind", "unit")
        self._log(run_id, f"[{i + 1}/{state['total']}] {target.function.qualname} "
                          f"(risk {target.risk:.2f}: {', '.join(target.reasons)})")
        runner = self._runner(ws, prof)
        with self._services(run_id, [target]) as env:
            runner.service_env = env
            proc = TargetProcessor(cfg=self.cfg, profile=prof, workspace=ws, runner=runner,
                                   router=self.router, baseline=self._baseline(run_id),
                                   spec_docs=self._spec_docs(prof.root), index=self.code_index(run_id, prof, run_id),
                                   emit=lambda m: self._log(run_id, m), kind=kind)
            already = self._baseline(run_id).coverage.all_items | self.store.accepted_items(run_id)
            outcome = proc.process(target, already)
        self.store.save_outcome(run_id, outcome)
        self._save_llm(run_id)
        acc = len(outcome.accepted)
        self._log(run_id, f"{target.function.qualname}: {acc} accepted, "
                          f"{len(outcome.units) - acc - len(outcome.bugs)} rejected, {len(outcome.bugs)} suspected "
                          f"bug(s); mutants killed {outcome.mutants_killed_before} -> {outcome.mutants_killed_after}"
                          f" of {outcome.mutants_total}")
        self.store.update_run(run_id, stage=f"target {i + 1}/{state['total']}")
        return {"index": i + 1}

    def _node_finalize(self, state: RunState) -> dict:
        """Run the whole suite plus every accepted test together (twice, shuffled) to catch interference, then
        measure final coverage and write the report, the patch and the bug reproductions."""
        run_id = state["run_id"]
        _run, prof, ws = self._ctx(run_id)
        runner = self._runner(ws, prof)
        baseline = self._baseline(run_id)
        targets = self.store.targets(run_id)
        files = {t["test_path"]: t["file_code"] for t in targets if t["file_code"]}
        warnings: list[str] = []
        final_cov = baseline.coverage.percent
        if files:
            # integration tests that need a database get it here too: the whole suite runs together
            with self._services(run_id, self._targets(run_id)) as env:
                runner.service_env = env
                self._log(run_id, f"Final check: full suite + {len(files)} generated file(s), shuffled, twice")
                for attempt in range(3):
                    runs = [runner.run([], coverage=True, seed=101, label="final"),
                            runner.run([], seed=202, label="final")]
                    broken: dict[str, set[str]] = {}
                    for r in runs:
                        for res in r.failed:
                            path = res.nodeid.split("::")[0]
                            if path in files:
                                broken.setdefault(path, set()).add(unit_of(res.nodeid))
                    if runs[0].coverage is not None:
                        final_cov = runs[0].coverage.percent
                    newly = sorted({res.nodeid for r in runs for res in r.failed
                                    if res.nodeid.split("::")[0] not in files and res.nodeid not in baseline.failing})
                    if not broken or attempt == 2:
                        if newly:
                            warnings.append("existing tests failed when run with the generated tests: "
                                            + ", ".join(newly[:5]))
                        break
                    for path, units in broken.items():
                        tf = parse_test_file(files[path])
                        keep = set(tf.units) - units
                        for u in units:
                            self.store.reject_test(run_id, path, u, "fails when run with the full suite "
                                                                    "(depends on test order or shared state)")
                        files[path] = tf.render(keep=keep) if keep else ""
                        if files[path]:
                            ws.write(path, files[path])
                        else:
                            ws.remove(path)
                        self.store.set_target_file(run_id, path, files[path])
                        self._log(run_id, f"Removed {len(units)} test(s) from {path}: they fail in the full suite")
                    files = {p: c for p, c in files.items() if c}

        # outputs
        out_dir = self.run_dir(run_id)
        acc_dir = out_dir / "accepted"
        if acc_dir.exists():
            shutil.rmtree(acc_dir)
        for path, code in files.items():
            dest = acc_dir / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(code, encoding="utf-8")
        (out_dir / "patch.diff").write_text(make_patch(files), encoding="utf-8")
        bugs = self.store.bugs(run_id)
        bug_dir = out_dir / "bugs"
        for b in bugs:
            bug_dir.mkdir(exist_ok=True)
            name = _slug(f"test_bug_{b['target_key'].split('::')[-1]}_{b['unit']}")
            (bug_dir / f"{name}.py").write_text(b["repro_code"], encoding="utf-8")

        tests = self.store.tests(run_id)
        total_m = sum((t["metrics"] or {}).get("mutants_total", 0) for t in targets)
        before_m = sum((t["metrics"] or {}).get("mutants_killed_before", 0) for t in targets)
        after_m = sum((t["metrics"] or {}).get("mutants_killed_after", 0) for t in targets)
        self._save_llm(run_id)
        run = self.store.get_run(run_id)
        self.store.save_metrics(run_id, coverage_before=baseline.coverage.percent, coverage_after=final_cov,
                                mutation_before=mutation_score(before_m, total_m),
                                mutation_after=mutation_score(after_m, total_m),
                                accepted=sum(1 for t in tests if t["status"] == "accepted"),
                                rejected=sum(1 for t in tests if t["status"] == "rejected"),
                                bugs=len(bugs), llm_calls=(run.get("llm") or {}).get("cloud_calls", 0))
        self.store.update_run(run_id, status="done", stage="done", finished_at=datetime.now(UTC))
        report = render_report(self.store.get_run(run_id), self.store.metrics(run_id), targets,
                               self.store.tests(run_id), bugs, warnings)
        (out_dir / "report.md").write_text(report, encoding="utf-8")
        self._log(run_id, f"Done. Coverage {baseline.coverage.percent:.1f}% -> {final_cov:.1f}%, "
                          f"mutation score {mutation_score(before_m, total_m):.0%} -> "
                          f"{mutation_score(after_m, total_m):.0%}. Report: {out_dir / 'report.md'}")
        return {}

    # ------------------------------------------------------------------ flaky tests (Phase 4)
    def flaky_scan(self, location: str, *, runs: int = 10, explain: bool = False):
        """Find and classify flaky tests in a repo's existing suite; results are stored per repo."""
        from .flaky import FlakyDetective

        scratch = self._scratch_dir("flaky", location)
        repo = self.resolve_repo(location, dest=scratch / "source")
        prof = profile_repo(repo)
        repo_id = self.register_repo(location)
        ws = Workspace.create(repo, scratch / "workspace")
        detective = FlakyDetective(self._runner(ws, prof), self.code_index(f"flaky:{repo}", prof), emit=self.emit)
        report = detective.scan(runs)
        if explain:
            for f in report.flaky:
                self.emit(f"explaining {f.test_id}")
                detective.explain(f, self.router)
        self.store.save_flaky_scan(repo_id, report.flaky, set(report.all_tests))
        return repo_id, report

    # ------------------------------------------------------------------ results
    def apply(self, run_id: str, dest: str | None = None, force: bool = False) -> list[Path]:
        """Copy a run's accepted tests into the repo (never overwrites unless force). Review them first!"""
        run = self.store.get_run(run_id)
        if run["status"] != "done":
            raise RunError(f"run {run_id} is {run['status']}, not done")
        root = Path(dest or run["scope"].get("path") or run["scope"]["location"])
        acc = self.run_dir(run_id) / "accepted"
        written = []
        for src in sorted(acc.rglob("*.py")) if acc.exists() else []:
            rel = src.relative_to(acc)
            target = root / rel
            if target.exists() and not force:
                raise RunError(f"{target} already exists (use --force to overwrite)")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            written.append(target)
        return written

    def close(self) -> None:
        """Release warm sandbox containers and the checkpointer connection."""
        close = getattr(self._sandbox, "close", None)
        if close:
            close()
        if self._graph is not None:
            conn = getattr(getattr(self._graph, "checkpointer", None), "conn", None)
            if conn is not None and hasattr(conn, "close"):
                conn.close()
