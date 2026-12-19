"""Command line: `uv run testeng --help`."""

from __future__ import annotations

import functools
import logging
import os
import shutil
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table

from .adapters.git import GitError
from .adapters.llm.errors import BudgetExhausted, LLMError, ModelUnavailable, QuotaExhausted
from .adapters.sandbox import DockerError
from .config import settings

app = typer.Typer(help="Autonomous Test Engineering Platform: writes tests for risky code and keeps only those that "
                       "run reliably, add coverage and catch injected bugs.", no_args_is_help=True,
                  pretty_exceptions_enable=False)
console = Console()


def _platform():
    from .service import Platform

    return Platform(emit=lambda m: console.print(f"[cyan]•[/] {escape(m)}", highlight=False))


def _guard(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        from .service import RunError

        try:
            return fn(*a, **k)
        except (QuotaExhausted, BudgetExhausted, ModelUnavailable) as e:
            console.print(f"[yellow]Paused:[/] {escape(str(e))}\nFinished targets are saved; `testeng resume <run-id>` "
                          "continues (earlier LLM calls are replayed from the cache at no cost).")
            raise typer.Exit(2) from None
        except LLMError as e:
            console.print(f"[red]LLM error:[/] {escape(str(e))}")
            raise typer.Exit(1) from None
        except (RunError, GitError, DockerError, FileNotFoundError, KeyError, ValueError) as e:
            console.print(f"[red]Error:[/] {escape(str(e))}")
            raise typer.Exit(1) from None
    return wrapper


def _risk_table(targets, title: str) -> Table:
    t = Table("#", "Function", "Risk", "Lines", "Branches", "Cx", "Churn", "Why", title=title)
    for i, x in enumerate(targets, 1):
        fn = x.function
        t.add_row(str(i), f"{escape(fn.qualname)}\n[dim]{escape(fn.file)}:{fn.lineno}[/]", f"{x.risk:.2f}",
                  f"{x.lines_covered}/{x.lines_total}", f"{x.branches_covered}/{x.branches_total}",
                  str(fn.complexity), str(x.churn), escape("; ".join(x.reasons)))
    return t


@app.command()
@_guard
def analyze(repo: str = typer.Argument(..., help="Repo folder or https:// git URL"),
            top: int = typer.Option(10, help="How many functions to list"),
            changed: str = typer.Option(None, help="Only functions changed since this git ref"),
            mutation: bool = typer.Option(False, "--mutation", help="Also measure the baseline mutation score"),
            integration: bool = typer.Option(False, "--integration",
                                             help="Rank integration targets: functions that use a database, HTTP "
                                                  "or other repo modules")):
    """Baseline coverage and risk ranking (no LLM calls)."""
    p = _platform()
    a = p.analyze(repo, top=top, changed_since=changed, kind="integration" if integration else "unit")
    pr = a.profile
    console.print(f"\n[bold]{pr.root.name}[/] · {len(pr.source_files)} source files · {len(pr.test_files)} test "
                  f"files · packages: {', '.join(pr.packages) or '-'} · source roots: {', '.join(pr.source_roots)}")
    console.print(f"Existing tests: {a.baseline.summary} · coverage (lines + branches): "
                  f"[bold]{a.baseline.coverage.percent:.1f}%[/]")
    if a.baseline.failing:
        console.print(f"[yellow]{len(a.baseline.failing)} existing test(s) fail:[/] {', '.join(a.baseline.failing[:5])}")
    console.print(_risk_table(a.targets, f"Riskiest {len(a.targets)} of {a.total_functions} functions"))
    if mutation:
        _print_mutation(p.mutation_report(a))


def _print_mutation(rows) -> None:
    t = Table("Function", "Mutants", "Killed by existing tests", "Score", title="Baseline mutation score")
    for r in rows:
        style = "green" if r["score"] >= 0.8 else ("yellow" if r["score"] >= 0.5 else "red")
        t.add_row(r["target"].function.qualname, str(r["total"]), str(r["killed"]),
                  f"[{style}]{r['score']:.0%}[/]")
    console.print(t)
    for r in rows:
        if r["survivors"]:
            console.print(f"[bold]{r['target'].function.qualname}[/] survivors:")
            for s in r["survivors"][:8]:
                console.print(f"   [dim]{escape(s)}[/]", highlight=False)


@app.command()
@_guard
def mutate(repo: str = typer.Argument(..., help="Repo folder or https:// git URL"),
           top: int = typer.Option(5, help="How many of the riskiest functions to mutate"),
           target: list[str] = typer.Option(None, "--target", "-t", help="Function name(s) instead of the top N")):
    """Mutation report: how many injected bugs the existing tests catch, and which survive (no LLM calls)."""
    p = _platform()
    a = p.analyze(repo, top=0 if target else top, only=target or None)
    _print_mutation(p.mutation_report(a))


@app.command()
@_guard
def flaky(repo: str = typer.Argument(..., help="Repo folder or https:// git URL"),
          runs: int = typer.Option(10, help="Shuffled full-suite runs"),
          explain: bool = typer.Option(False, "--explain", help="Ask the LLM to explain each flaky test and suggest "
                                                                "a fix (one hard-model call per test)")):
    """Find flaky tests, decide why they are flaky by experiment, and find polluters of order-dependent tests."""
    p = _platform()
    _repo_id, rep = p.flaky_scan(repo, runs=runs, explain=explain)
    console.print(f"\n{rep.tests} tests, {rep.runs} shuffled runs: [bold]{len(rep.flaky)} flaky[/], "
                  f"{len(rep.broken)} always failing, {len(rep.at_risk)} at risk")
    if rep.flaky:
        t = Table("Test", "Fails", "Root cause", "Evidence", title="Flaky tests")
        for f in rep.flaky:
            ev = f"polluter: {f.polluter}" if f.polluter else f.evidence[-1]
            t.add_row(escape(f.test_id), f"{f.failures}/{f.runs}", f.root_cause.value, escape(ev))
        console.print(t)
        for f in rep.flaky:
            if f.explanation:
                console.print(f"[bold]{escape(f.test_id)}[/]\n  {escape(f.explanation)}\n  [green]Fix:[/] {escape(f.fix)}")
    for test in rep.broken:
        console.print(f"[red]always fails:[/] {escape(test)}")
    for test, why in rep.at_risk:
        console.print(f"[yellow]at risk ({', '.join(why)}):[/] {escape(test)} passes now but depends on "
                      f"{' and '.join(why)}")


@app.command()
@_guard
def run(repo: str = typer.Argument(..., help="Repo folder or https:// git URL"),
        top: int = typer.Option(None, help="Generate tests for the N riskiest functions (default TESTENG_TOP)"),
        changed: str = typer.Option(None, help="Only functions changed since this git ref, e.g. main"),
        target: list[str] = typer.Option(None, "--target", "-t", help="Specific function(s), e.g. Cart.total"),
        integration: bool = typer.Option(False, "--integration",
                                         help="Write integration tests: functions that use a database, HTTP or other "
                                              "repo modules, tested with their real collaborators (PostgreSQL via "
                                              "Docker when the code uses it)")):
    """Generate tests, keep only those that pass every acceptance gate, and report suspected bugs."""
    p = _platform()
    llm = p.router.describe()  # fail on a missing key before a run is created
    run_id = p.start_run(repo, top=top, changed_since=changed, only=target or None,
                         kind="integration" if integration else "unit")
    console.print(f"Run [bold]{run_id}[/] · LLM: {escape(llm)}")
    p.execute(run_id)
    _show(p, run_id)


@app.command()
@_guard
def resume(run_id: str):
    """Continue a paused or failed run from its last checkpoint."""
    p = _platform()
    console.print(f"Resuming [bold]{run_id}[/] · LLM: {escape(p.router.describe())}")
    p.execute(run_id, resume=True)
    _show(p, run_id)


def _show(p, run_id: str) -> None:
    m = p.store.metrics(run_id)
    if not m:
        return
    console.print(f"\n[bold green]Done.[/] Coverage {m['coverage_before']:.1f}% -> {m['coverage_after']:.1f}% · "
                  f"mutation score {m['mutation_before']:.0%} -> {m['mutation_after']:.0%} · "
                  f"{m['accepted']} accepted, {m['rejected']} rejected, {m['bugs']} suspected bug(s)")
    out = p.run_dir(run_id)
    console.print(f"Report: {out / 'report.md'}\nAccepted tests: {out / 'accepted'} · patch: {out / 'patch.diff'}\n"
                  f"Review, then `testeng apply {run_id}` copies them into the repo.")


@app.command()
@_guard
def report(run_id: str, raw: bool = typer.Option(False, help="Print Markdown source")):
    """Show a run's report: metrics, accepted and rejected tests, suspected bugs, surviving mutants."""
    p = _platform()
    path = p.run_dir(run_id) / "report.md"
    if not path.exists():
        r = p.store.get_run(run_id)
        console.print(f"Run {run_id} is {r['status']} (stage: {r['stage']}). {r['error']}")
        return
    text = path.read_text(encoding="utf-8")
    console.print(text if raw else Markdown(text))


@app.command()
@_guard
def runs(limit: int = 20):
    """List recent runs."""
    p = _platform()
    t = Table("Run", "Repo", "Status", "Stage", "Coverage", "Mutation", "Accepted", "Bugs", "Started")
    for r in p.store.list_runs(limit):
        m = r["metrics"] or {}
        t.add_row(r["id"], r["repo_name"], r["status"], r["stage"],
                  f"{m.get('coverage_before', 0):.0f}% -> {m.get('coverage_after', 0):.0f}%" if m else "-",
                  f"{m.get('mutation_before', 0):.0%} -> {m.get('mutation_after', 0):.0%}" if m else "-",
                  str(m.get("accepted", "-")), str(m.get("bugs", "-")), r["started_at"].strftime("%Y-%m-%d %H:%M"))
    console.print(t)


@app.command()
@_guard
def apply(run_id: str, dest: str = typer.Option(None, help="Repo folder (default: the run's repo)"),
          force: bool = typer.Option(False, help="Overwrite existing files")):
    """Copy a finished run's accepted tests into the repo."""
    written = _platform().apply(run_id, dest, force)
    for w in written:
        console.print(f"[green]+[/] {w}")
    console.print(f"{len(written)} file(s) written. Review and commit them yourself; nothing is pushed.")


@app.command()
def usage():
    """LLM calls made today (free-tier quotas reset at midnight Pacific time)."""
    from .adapters.llm.usage import UsageTracker

    data = UsageTracker(settings.usage_path).get_today()
    if not data:
        console.print("No LLM calls today.")
    for k, v in sorted(data.items()):
        console.print(f"{k}: {v}")


@app.command()
def doctor():
    """Check the environment: interpreter, test tools, sandbox, LLM providers."""
    ok = "[green]ok[/]"
    console.print(f"python      {sys.version.split()[0]} ({settings.python or sys.executable})")
    for mod in ("pytest", "coverage", "hypothesis", "ruff"):
        try:
            __import__(mod)
            console.print(f"{mod:<11} {ok}")
        except ImportError:
            console.print(f"{mod:<11} [red]missing[/]")
    console.print(f"sandbox     {settings.sandbox}")
    if shutil.which("docker"):
        from .adapters.sandbox import DockerSandbox

        try:
            DockerSandbox().check()
            console.print(f"docker      {ok}")
        except DockerError as e:
            console.print(f"docker      [yellow]{e}[/]")
    else:
        console.print("docker      [dim]not installed (local sandbox only)[/]")
    from .adapters.llm.ollama import OllamaLLM

    bulk = settings.llm_bulk
    if bulk.startswith("ollama"):
        model = bulk.partition(":")[2] or "qwen2.5-coder:7b"
        state = ok if OllamaLLM(model, settings.ollama_host).available() else \
            f"[yellow]not available (run `ollama pull {model}`); bulk work falls back to {settings.llm_hard}[/]"
        console.print(f"bulk LLM    {bulk}: {state}")
    else:
        console.print(f"bulk LLM    {bulk}")
    hard = settings.llm_hard
    key = {"gemini": "GEMINI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}.get(hard.split(":")[0])
    has = key is None or bool(os.getenv(key) or (key == "GEMINI_API_KEY" and os.getenv("GOOGLE_API_KEY")))
    console.print(f"hard LLM    {hard}: " + (ok if has else f"[red]{key} is not set (add it to .env)[/]"))
    console.print(f"data        {Path(settings.data_dir).resolve()}")


@app.command()
@_guard
def e2e(url: str = typer.Argument(..., help="Base URL of a running app (staging or local, never production)"),
        out: Path = typer.Option(None, help="Where to write the tests (default data/e2e/<host>)"),
        login: str = typer.Option(None, help="Test account as user:password (sent to the LLM: use a test account)"),
        reset_url: str = typer.Option(None, help="URL to POST before every test to reset the app's data"),
        pages: int = typer.Option(20, help="Max pages to explore")):
    """Explore a web app, write Playwright tests, and keep those that pass reliably and cover distinct routes."""
    from urllib.parse import urlparse

    from .e2e.generate import generate
    from .service import Platform

    p = Platform(emit=lambda m: console.print(f"[cyan]•[/] {escape(m)}", highlight=False))
    out = out or settings.data_dir / "e2e" / (urlparse(url).netloc.replace(":", "_") or "app")
    creds = tuple(login.split(":", 1)) if login else None
    res = generate(p.router, url, out, login=creds, reset_url=reset_url, max_pages=pages,  # type: ignore[arg-type]
                   max_attempts=settings.max_attempts, emit=p.emit)
    console.print(f"\n[bold]{len(res.accepted)} E2E tests accepted[/], {len(res.rejected)} rejected → {out}")
    for name, routes in res.accepted.items():
        console.print(f"  [green]✓[/] {name}: {', '.join(routes)}")
    for name, why in res.rejected.items():
        console.print(f"  [dim]– {name}: {escape(why)}[/]")


@app.command("js")
@_guard
def js_cmd(repo: Path = typer.Argument(..., help="Folder of a JavaScript/TypeScript project (package.json, Jest)"),
           top: int = typer.Option(None, help="Generate tests for the N riskiest exported functions"),
           target: list[str] = typer.Option(None, "--target", "-t", help="Specific function(s), e.g. slugify"),
           keep: bool = typer.Option(False, help="Keep the run's workspace (for debugging)")):
    """JS/TS track (Phase 9b): write Jest tests, keep those that pass reliably, add coverage or kill StrykerJS
    mutants, and report code that contradicts its doc comment."""
    from .adapters.sandbox import LocalSandbox
    from .adapters.sandbox.docker import NodeDockerSandbox
    from .js.pipeline import JsPipeline
    from .js.runner import JsSetupError
    from .service import Platform

    p = Platform(emit=lambda m: console.print(f"[cyan]•[/] {escape(m)}", highlight=False))
    if settings.sandbox == "docker":
        sandbox = NodeDockerSandbox(settings.node_image, cpus=settings.docker_cpus, memory=settings.node_memory)
        sandbox.check()
    else:
        sandbox = LocalSandbox()
    console.print(f"LLM: {escape(p.router.describe())}")
    try:
        res = JsPipeline(settings, p.router, sandbox, p.emit).run(repo, top=top, only=target or None,
                                                                    keep_workspace=keep)
    except JsSetupError as e:
        console.print(f"[red]Setup:[/] {escape(str(e))}")
        raise typer.Exit(1) from None
    acc = sum(len(t.accepted) for t in res.targets)
    bugs = sum(len(t.bugs) for t in res.targets)
    console.print(f"\n[bold]Done.[/] {acc} test(s) accepted, {bugs} suspected bug(s). {escape(res.final_check)}")
    for t in res.targets:
        mut = f", mutants killed {t.killed_before} -> {t.killed_after} of {t.mutants_total}" if t.mutants_total else ""
        console.print(f"  {escape(t.qualname)}: {len(t.accepted)} accepted{mut}")
    console.print(f"Report: {res.out_dir / 'report.md'} · accepted tests: {res.out_dir / 'accepted'}")


@app.command()
@_guard
def heal(test_dir: Path = typer.Argument(..., help="Folder with E2E test files"),
         base_url: str = typer.Option(..., help="URL of the changed app"),
         reset_url: str = typer.Option(None, help="URL to POST before every test"),
         do_apply: bool = typer.Option(False, "--apply", help="Write the verified fixes into the test files")):
    """Repair locators broken by UI changes: proposes verified replacements; writes them only with --apply."""
    from .e2e.healer import apply as apply_heal
    from .e2e.healer import heal as run_heal

    rep = run_heal(test_dir, base_url, reset_url=reset_url)
    if not rep.proposals and not rep.still_failing:
        console.print("All E2E tests pass: nothing to heal.")
        return
    for pr in rep.proposals:
        mark = "[green]verified[/]" if pr.verified else "[yellow]unverified[/]"
        console.print(f"{pr.file}::{pr.test}: {pr.kind} [red]{escape(pr.old)!r}[/] → [green]{escape(pr.new)!r}[/] "
                      f"(similarity {pr.score}, {mark}, seen on {pr.page})")
    for test, why in rep.still_failing.items():
        console.print(f"[red]still failing:[/] {escape(test)}: {escape(why)}")
    if rep.patch:
        patch = test_dir / "heal.patch"
        patch.write_text(rep.patch, encoding="utf-8")
        console.print(f"Patch: {patch}")
    if do_apply:
        for w in apply_heal(rep, test_dir):
            console.print(f"[green]updated[/] {w}")
    elif rep.proposals:
        console.print("Review the patch, then re-run with --apply to write the verified fixes.")


@app.command("eval")
@_guard
def eval_cmd(benchmark: Path = typer.Argument(Path("benchmarks/known_bugs"), help="Folder of benchmark cases"),
             case: list[str] = typer.Option(None, "--case", help="Only these cases"),
             out: Path = typer.Option(None, help="Write results JSON here"),
             baseline: Path = typer.Option(None, "--gate", help="Fail if worse than this results JSON")):
    """Run the pipeline on known-bug cases and score it against ground truth (fixed versions).

    Record once with a live model (`TESTENG_LLM_CACHE_DIR=benchmarks/llm_cache`), then CI replays it with
    `TESTENG_LLM_REPLAY=1`: same prompts, recorded answers, no API calls."""
    import json
    import tempfile

    from .evals import evaluate_case, gate, load_cases, report_markdown, save, summarize
    from .service import Platform

    cases = load_cases(benchmark, case or None)
    if not cases:
        raise FileNotFoundError(f"no cases in {benchmark} (build them: uv run python benchmarks/build_known_bugs.py)")
    root = Path(tempfile.mkdtemp(prefix="testeng-eval-"))

    def make(case_dir: Path):
        from dataclasses import replace

        return Platform(replace(settings, data_dir=root / case_dir.name),
                        emit=lambda m: console.print(f"[dim]  {escape(m)}[/]", highlight=False))

    results = []
    for c in cases:
        console.print(f"[cyan]•[/] {c.name}")
        results.append(evaluate_case(c, make))
    summary = summarize(results)
    console.print(Markdown(report_markdown(results, summary)))
    if out:
        save(results, summary, out)
        console.print(f"Results: {out}")
    if baseline:
        problems = gate(summary, json.loads(baseline.read_text(encoding="utf-8"))["summary"])
        if problems:
            for pr in problems:
                console.print(f"[red]regression:[/] {pr}")
            raise typer.Exit(1)
        console.print("[green]No regressions against the baseline.[/]")


@app.command()
@_guard
def demo():
    """Run the real pipeline on the sample repos with a scripted LLM (no API key needed), to try the dashboard."""
    from .adapters.llm.fake import ScriptedLLM
    from .adapters.llm.router import LLMRouter, Provider
    from .demo import demo_respond, seed
    from .service import Platform

    router = LLMRouter(Provider("scripted demo LLM", ScriptedLLM(demo_respond), cloud=False), None, budget=100)
    p = Platform(emit=lambda m: console.print(f"[cyan]•[/] {escape(m)}", highlight=False), router=router)
    runs = seed(p)
    console.print(f"Demo data ready: runs {', '.join(runs)} and a flaky scan of samples/flakylab. "
                  "Open the dashboard with `testeng api` (TESTENG_AUTH=0 for local use).")


# ---------------------------------------------------------------------- platform (Phase 5-6)
admin_app = typer.Typer(help="Users and API keys.", no_args_is_help=True)
db_app = typer.Typer(help="Database migrations.", no_args_is_help=True)
app.add_typer(admin_app, name="admin")
app.add_typer(db_app, name="db")


@app.command()
def api(host: str = "127.0.0.1", port: int = 8000, reload: bool = False):
    """Serve the REST API (and the dashboard, when built) with uvicorn."""
    import uvicorn

    uvicorn.run("testeng.api:create_app", factory=True, host=host, port=port, reload=reload)


@app.command()
def worker():
    """Run an arq worker (needs TESTENG_QUEUE=arq and Redis)."""
    from arq import run_worker

    from .worker import WorkerSettings

    run_worker(WorkerSettings)  # type: ignore[arg-type]


@db_app.command("upgrade")
def db_upgrade():
    """Apply database migrations (also done automatically when the platform starts)."""
    from sqlalchemy import create_engine

    from .migrations import upgrade

    upgrade(create_engine(settings.database_url))
    console.print(f"Database at the latest revision ({settings.database_url.split('@')[-1]}).")


@admin_app.command("create-user")
@_guard
def create_user(name: str, role: str = typer.Option("viewer", help="viewer | maintainer | admin"),
                github: str = typer.Option(None, help="GitHub login, for dashboard sign-in with GitHub")):
    from .adapters.store import Store

    uid = Store(settings.database_url).create_user(name, role, github)
    console.print(f"User {name} (id {uid}) is {role}.")


@admin_app.command("create-key")
@_guard
def create_key(name: str):
    """Create an API key for a user. It is shown once; only its hash is stored."""
    from sqlalchemy import select

    from .adapters.store import Store, UserRow

    store = Store(settings.database_url)
    with store.session() as s:
        user = s.scalar(select(UserRow).where(UserRow.name == name))
    if user is None:
        raise KeyError(f"no user {name} (create it with `testeng admin create-user`)")
    console.print(f"API key for {name} ({user.role}), shown once:\n[bold]{store.create_api_key(user.id)}[/]")


@admin_app.command("revoke-keys")
@_guard
def revoke_keys(name: str):
    from sqlalchemy import select

    from .adapters.store import Store, UserRow

    store = Store(settings.database_url)
    with store.session() as s:
        user = s.scalar(select(UserRow).where(UserRow.name == name))
    if user is None:
        raise KeyError(f"no user {name}")
    console.print(f"Revoked {store.revoke_keys(user.id)} key(s) of {name}; their signed-in sessions (JWTs) end too.")


@app.command()
@_guard
def comment(run_id: str, repo: str = typer.Option(..., help="owner/name"), pr: int = typer.Option(...)):
    """Post a run's metrics and suspected bugs as a pull-request comment (uses GITHUB_TOKEN). For CI."""
    from .github.client import GitHubClient
    from .github.prbot import summary_markdown

    p = _platform()
    owner, _, name = repo.partition("/")
    GitHubClient(settings).comment(owner, name, pr, summary_markdown(p, run_id))
    console.print(f"Commented on {repo}#{pr}.")


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    app()


if __name__ == "__main__":
    main()
