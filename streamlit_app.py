"""Streamlit app: browse runs and flaky tests, and (with the password) add repos, generate tests and scan for flakes.

Run locally:      uv run streamlit run streamlit_app.py
Streamlit Cloud:  main file `streamlit_app.py`; secrets (Settings -> Secrets):
    APP_PASSWORD   = "..."   # required to start anything; without it the app is read-only
    GEMINI_API_KEY = "..."   # the model that writes the tests
    TESTENG_DB_URL = "postgresql://..."   # optional: a hosted Postgres keeps runs across restarts

Jobs run on a background thread of this process, one at a time (the free tier is a small machine). Tests run in the
local sandbox: there is no Docker on Streamlit Cloud, which is why starting anything needs the password.
"""

from __future__ import annotations

import asyncio
import hmac
import os
import re
import threading
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent
SAMPLES = ROOT / "samples"
MAX_TOP = 5          # functions per run on the small free machine
MAX_FLAKY_RUNS = 20
# The bundled samples are built to show one thing each: say so, so their results are read the right way.
SAMPLE_NOTES = {
    "flakylab": "A sample made flaky on purpose: each test has one known cause (shared state, unseeded randomness, "
                "set order). Failing in about half of the shuffled runs is expected; the scan's job is to find each "
                "one and its cause.",
    "shopcart": "A sample with a planted bug: `bulk_discount_percent` uses `> 10` where its docstring promises 5% "
                "for 10 or more items. A good run reports it as a suspected bug instead of writing a test that locks "
                "it in.",
    "bookstore": "A sample for integration tests (SQLite + an HTTP rate service) with a planted bug in `reserve()`.",
}

st.set_page_config(page_title="Test Engineering Platform", page_icon="🧪", layout="wide")

# Colors come from .streamlit/config.toml (light theme); this adds the page banner, cards and sidebar chips.
st.html("""<style>
.st-key-hero { background: linear-gradient(120deg, #1d4ed8 0%, #2563eb 48%, #7c3aed 100%); border-radius: 18px;
  padding: 1.5rem 1.9rem 1.2rem; box-shadow: 0 12px 30px -14px rgba(37, 99, 235, .6); }
.st-key-hero h1 { color: #fff; padding: 0 0 .25rem; }
.st-key-hero p, .st-key-hero [data-testid="stCaptionContainer"] { color: rgba(255, 255, 255, .9) !important; }
.st-key-hero code { background: rgba(255, 255, 255, .18); color: #fff; }
.st-key-hero .stMarkdownBadge { background: #fff !important; font-weight: 700; padding: .1rem .55rem;
  border-radius: 999px; }
[data-testid="stMetric"] { background: #fff; border-radius: 14px; border-top: 4px solid #2563eb;
  box-shadow: 0 1px 2px rgba(15, 23, 42, .05), 0 8px 20px -12px rgba(15, 23, 42, .25); }
.st-key-kpis [data-testid="stColumn"]:nth-child(2) [data-testid="stMetric"] { border-top-color: #16a34a; }
.st-key-kpis [data-testid="stColumn"]:nth-child(3) [data-testid="stMetric"] { border-top-color: #7c3aed; }
.st-key-kpis [data-testid="stColumn"]:nth-child(4) [data-testid="stMetric"] { border-top-color: #ea580c; }
.st-key-kpis [data-testid="stColumn"]:nth-child(5) [data-testid="stMetric"] { border-top-color: #0891b2; }
[data-testid="stMetricLabel"] p { font-size: .78rem; font-weight: 600; letter-spacing: .04em; text-transform: uppercase;
  color: #475569; }
[class*="st-key-card-"], [data-testid="stMain"] [data-testid="stForm"], [data-testid="stExpander"] details {
  background: #fff; }
.st-key-kpis [data-testid="stMetric"] { min-height: 8.6rem; }
[class*="st-key-card-"] { box-shadow: 0 6px 18px -14px rgba(15, 23, 42, .35); border-left: 4px solid #2563eb !important; }
[class*="st-key-card-flaky"] { border-left-color: #ea580c !important; }
[class*="st-key-card-bug"] { border-left-color: #dc2626 !important; }
[data-testid="stDataFrame"] { background: #fff; border-radius: 12px; box-shadow: 0 6px 18px -14px rgba(15, 23, 42, .35); }
[data-baseweb="tab"] p { font-weight: 600; }
.brand { display: flex; gap: .7rem; align-items: center; margin-bottom: .2rem; }
.brand .logo { width: 2.5rem; height: 2.5rem; border-radius: .8rem; display: grid; place-items: center; font-size: 1.3rem;
  background: linear-gradient(135deg, #2563eb, #7c3aed); box-shadow: 0 6px 14px -6px rgba(37, 99, 235, .7); }
.brand .name { font-weight: 800; font-size: 1.05rem; color: #1e293b; line-height: 1.2; }
.brand .tag { font-size: .78rem; color: #64748b; }
.chips { display: flex; flex-direction: column; gap: .35rem; }
.chip { display: inline-flex; align-items: center; gap: .45rem; padding: .3rem .65rem; border-radius: 999px;
  font-size: .8rem; font-weight: 600; width: fit-content; }
.chip::before { content: ""; width: .5rem; height: .5rem; border-radius: 50%; background: currentColor; }
.chip.ok { background: #dcfce7; color: #15803d; } .chip.busy { background: #dbeafe; color: #1d4ed8; }
.chip.off { background: #fff; color: #64748b; border: 1px solid #cfdbf3; } .chip.warn { background: #ffedd5; color: #c2410c; }
</style>""")


# ---------------------------------------------------------------- settings from secrets (before testeng reads env)
def _secrets() -> dict:
    try:
        return {k: str(v) for k, v in st.secrets.items() if isinstance(v, (str, int, float))}
    except Exception:  # noqa: BLE001 - no secrets file: local use
        return {}


for _k, _v in _secrets().items():
    if _k.isupper():
        os.environ.setdefault(_k, _v)
os.environ.setdefault("TESTENG_RAG", "bm25")          # no embedding model download on a small machine
os.environ.setdefault("TESTENG_DATA_DIR", str(ROOT / "data"))
if os.environ.get("TESTENG_DB_URL", "").startswith(("postgres://", "postgresql://")):  # hosted Postgres URLs
    os.environ["TESTENG_DB_URL"] = re.sub(r"^postgres(ql)?://", "postgresql+psycopg://", os.environ["TESTENG_DB_URL"])

from testeng.config import Settings  # noqa: E402
from testeng.domain.flakiness import CAUSE_HELP, RootCause  # noqa: E402
from testeng.jobs import InlineQueue  # noqa: E402
from testeng.service import Platform  # noqa: E402

PASSWORD = os.environ.get("APP_PASSWORD", "")


@st.cache_resource
def services():
    cfg = Settings()
    platform = Platform(cfg)
    queue = InlineQueue(lambda: Platform(cfg), cfg)
    return cfg, platform, queue


CFG, PLATFORM, QUEUE = services()
STORE = PLATFORM.store


# ---------------------------------------------------------------- demo data: made once per process when empty
@st.cache_resource
def demo_state() -> dict:
    state = {"status": "idle", "error": ""}
    if STORE.repos() or os.environ.get("TESTENG_NO_DEMO") == "1":
        state["status"] = "skipped"
        return state

    def seed():
        state["status"] = "running"
        try:
            from testeng.adapters.llm.fake import ScriptedLLM
            from testeng.adapters.llm.router import LLMRouter, Provider
            from testeng.demo import demo_respond
            from testeng.demo import seed as seed_demo

            router = LLMRouter(Provider("scripted demo LLM", ScriptedLLM(demo_respond), cloud=False), None, budget=100)
            seed_demo(Platform(CFG, router=router), emit=lambda m: None, samples=SAMPLES)
            state["status"] = "done"
        except Exception as e:  # noqa: BLE001 - shown on the page
            state["status"], state["error"] = "error", str(e)

    threading.Thread(target=seed, daemon=True).start()
    return state


DEMO = demo_state()


# ---------------------------------------------------------------- helpers
STATUS = {"done": ("green", "Done"), "running": ("blue", "Running"), "paused": ("orange", "Paused"),
          "failed": ("red", "Failed"), "accepted": ("green", "Accepted"), "rejected": ("gray", "Rejected"),
          "flaky": ("orange", "Flaky"), "fixed": ("green", "Fixed")}


def badge(status: str) -> str:
    color, label = STATUS.get(status, ("gray", status.replace("_", " ").title()))
    return f":{color}-badge[{label}]"


def pct(v) -> str:
    return "–" if v is None else f"{v:.1f}%"


def short(location: str) -> str:
    try:
        return Path(location).resolve().relative_to(ROOT).as_posix()
    except (ValueError, OSError):
        return location


def go(**params) -> None:
    st.query_params.clear()
    st.query_params.update({k: str(v) for k, v in params.items() if v is not None})
    st.rerun()


def unlocked() -> bool:
    return bool(PASSWORD) and st.session_state.get("unlocked", False)


def enqueue(job: str, *args, job_id: str) -> bool:
    return asyncio.run(QUEUE.enqueue(job, *args, job_id=job_id))


def can_start() -> bool:
    """Starting needs the password, and one job at a time (a run, a scan or the demo data)."""
    if not unlocked():
        st.info("🔒 Enter the password in the sidebar to start runs." if PASSWORD
                else "🔒 Runs are off: set APP_PASSWORD in the app's secrets to enable them.")
        return False
    if QUEUE.busy or DEMO["status"] == "running":
        st.warning("Another job is running. This small machine runs one at a time: wait for it to finish.")
        return False
    return True


# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.html('<div class="brand"><div class="logo">🧪</div><div><div class="name">Test Engineering</div>'
            '<div class="tag">Autonomous testing platform</div></div></div>')
    st.caption("Writes tests with an LLM and keeps only the ones that pass reliably, add coverage or catch "
               "injected bugs. Suspected code bugs and flaky tests are explained.")
    if st.button("Repositories", icon=":material/folder:", width="stretch"):
        go()
    st.divider()
    st.markdown("**Access**")
    if not PASSWORD:
        st.caption("Read-only: set `APP_PASSWORD` in the secrets to start runs.")
    elif unlocked():
        st.success("Unlocked: you can start runs.", icon=":material/lock_open:")
        if st.button("Lock", width="stretch"):
            st.session_state.unlocked = False
            st.rerun()
    else:
        with st.form("unlock", border=False):
            pw = st.text_input("Password", type="password", placeholder="Password to start runs")
            if st.form_submit_button("Unlock", width="stretch"):
                st.session_state.unlocked = hmac.compare_digest(pw.encode(), PASSWORD.encode())
                st.session_state.wrong_password = not st.session_state.unlocked  # shown after the rerun
                st.rerun()
        if st.session_state.pop("wrong_password", False):
            st.error("Wrong password.")
    st.divider()
    st.markdown("**Status**")
    chips = [("ok", "Gemini key set") if os.environ.get("GEMINI_API_KEY") else ("warn", "No Gemini key: runs will pause"),
             ("busy", "A job is running") if QUEUE.busy else ("off", "No job running"),
             ("ok", "Runs are kept (Postgres)") if CFG.db_url else ("off", "Runs reset when the app restarts")]
    st.html('<div class="chips">' + "".join(f'<span class="chip {c}">{t}</span>' for c, t in chips) + "</div>")


# ---------------------------------------------------------------- pages
def page_repos() -> None:
    with st.container(key="hero"):
        st.title("Repositories")
        st.caption("Pick a repository to see its runs and flaky tests, or to generate tests.")
    if DEMO["status"] == "running":
        st.info("Preparing demo runs on the sample repos (about a minute)…", icon=":material/hourglass_top:")
    elif DEMO["status"] == "error":
        st.error(f"Could not make the demo runs: {DEMO['error']}")

    repos = STORE.repos()
    rows = []
    for r in repos:
        last = (STORE.list_runs(limit=1, repo_id=r["id"]) or [None])[0]
        m = STORE.metrics(last["id"]) if last else None
        flaky = sum(1 for f in STORE.flaky_tests(r["id"]) if f["status"] == "flaky")
        rows.append({"id": r["id"], "Repository": r["name"], "Location": short(r["location"]),
                     "Latest run": STATUS.get(last["status"], ("", last["status"]))[1] if last else "Never run",
                     "Coverage": m["coverage_after"] if m else None,
                     "Coverage gain": (m["coverage_after"] - m["coverage_before"]) if m else None,
                     "Mutation score": (m["mutation_after"] or 0) * 100 if m else None,
                     "Flaky tests": flaky})

    finished = [r for r in rows if r["Coverage"] is not None]
    c = st.container(key="kpis").columns(4)
    c[0].metric("Repositories", len(rows), border=True)
    c[1].metric("Job running", "Yes" if QUEUE.busy else "No", border=True)
    c[2].metric("Average coverage", pct(sum(r["Coverage"] for r in finished) / len(finished)) if finished else "–",
                f"{sum(r['Coverage gain'] for r in finished) / len(finished):+.1f} pts" if finished else None,
                border=True)
    c[3].metric("Flaky tests", sum(r["Flaky tests"] for r in rows), border=True)

    if rows:
        st.caption("Click a row to open the repository.")
        df = pd.DataFrame(rows)
        sel = st.dataframe(
            df.drop(columns=["id", "Coverage gain"]), hide_index=True, width="stretch",
            on_select="rerun", selection_mode="single-row",
            column_config={"Coverage": st.column_config.ProgressColumn("Coverage", format="%.0f%%", min_value=0,
                                                                         max_value=100),
                           "Mutation score": st.column_config.ProgressColumn("Mutation score", format="%.0f%%",
                                                                               min_value=0, max_value=100)})
        if sel.selection.rows:
            go(repo=int(df.iloc[sel.selection.rows[0]]["id"]))
    elif DEMO["status"] != "running":
        st.info("No repositories yet: add one below.")

    st.subheader(":blue[:material/add_circle:] Add a repository")
    if not can_start():
        return
    with st.form("add_repo"):
        loc = st.text_input("Git URL", placeholder="https://github.com/owner/repo",
                            help="A public Python repository with a tests/ folder works best.")
        if st.form_submit_button("Add repository", type="primary"):
            try:
                go(repo=PLATFORM.register_repo(loc.strip()))
            except Exception as e:  # noqa: BLE001
                st.error(str(e))
    st.caption("Or add a bundled sample:")
    cols = st.columns(3)
    for col, name in zip(cols, ("shopcart", "bookstore", "flakylab"), strict=True):
        if col.button(f"samples/{name}", width="stretch"):
            go(repo=PLATFORM.register_repo(str(SAMPLES / name)))


def page_repo(repo_id: int) -> None:
    try:
        repo = STORE.repo(repo_id)
    except KeyError:
        st.error("No such repository.")
        return
    if st.button("← Repositories"):
        go()
    with st.container(key="hero"):
        st.title(repo["name"])
        st.caption(short(repo["location"]))
    if short(repo["location"]).startswith("samples/") and repo["name"] in SAMPLE_NOTES:
        st.info(SAMPLE_NOTES[repo["name"]], icon=":material/science:")
    runs = STORE.list_runs(limit=50, repo_id=repo_id)
    flaky = STORE.flaky_tests(repo_id)
    latest = next((r for r in runs if STORE.metrics(r["id"])), None)
    if latest:
        m = STORE.metrics(latest["id"])
        c = st.container(key="kpis").columns(4)
        c[0].metric("Coverage", pct(m["coverage_after"]), f"{m['coverage_after'] - m['coverage_before']:+.1f} pts",
                    border=True)
        c[1].metric("Mutation score", f"{(m['mutation_after'] or 0) * 100:.0f}%",
                    f"{((m['mutation_after'] or 0) - (m['mutation_before'] or 0)) * 100:+.0f} pts", border=True)
        c[2].metric("Tests accepted", m["accepted"], border=True)
        c[3].metric("Flaky tests", sum(1 for f in flaky if f["status"] == "flaky"), border=True)

    t_runs, t_start, t_flaky, t_trend = st.tabs(["Runs", "Generate tests", "Flaky tests", "Trend"])
    with t_runs:
        if not runs:
            st.info("No runs yet: open **Generate tests**.")
        else:
            df = pd.DataFrame([{
                "Run": r["id"], "Status": STATUS.get(r["status"], ("", r["status"]))[1],
                "Kind": (r.get("scope") or {}).get("kind", "unit"),
                "Coverage": (STORE.metrics(r["id"]) or {}).get("coverage_after"),
                "Accepted": (STORE.metrics(r["id"]) or {}).get("accepted"),
                "Bugs": (STORE.metrics(r["id"]) or {}).get("bugs"),
                "Started": pd.to_datetime(r["started_at"]).strftime("%Y-%m-%d %H:%M UTC")} for r in runs])
            st.caption("Click a row to open the run.")
            sel = st.dataframe(df, hide_index=True, width="stretch", on_select="rerun",
                               selection_mode="single-row",
                               column_config={"Coverage": st.column_config.ProgressColumn(
                                   "Coverage", format="%.0f%%", min_value=0, max_value=100)})
            if sel.selection.rows:
                go(run=df.iloc[sel.selection.rows[0]]["Run"])
    with t_start:
        st.markdown("The riskiest functions (low coverage, high complexity, recent changes) get new tests. "
                    "A test is kept only if it passes every gate.")
        if can_start():
            with st.form("start_run"):
                kind = st.radio("Kind of tests", ["unit", "integration"], horizontal=True,
                                format_func={"unit": "Unit: one function at a time",
                                             "integration": "Integration: database, HTTP, other modules"}.get)
                top = st.slider("How many functions", 1, MAX_TOP, 2,
                                help=f"At most {MAX_TOP} on this small machine; each takes about 1-3 minutes.")
                if st.form_submit_button("Start run", type="primary", icon=":material/play_arrow:"):
                    run_id = PLATFORM.start_run(repo["location"], top=top, kind=kind, trigger="streamlit")
                    enqueue("run_pipeline", run_id, job_id=f"run:{run_id}")
                    go(run=run_id)
    with t_flaky:
        flaky_section(repo_id, flaky)
    with t_trend:
        trend = STORE.trends(repo_id)
        if len(trend) < 2:
            st.info("The trend appears after two finished runs.")
        else:
            st.line_chart(pd.DataFrame({"Coverage %": [t["coverage_after"] for t in trend],
                                        "Mutation score %": [(t["mutation_after"] or 0) * 100 for t in trend]},
                                       index=[f"#{i + 1}" for i in range(len(trend))]),
                          y_label="%", x_label="Run")


def flaky_section(repo_id: int, flaky: list[dict]) -> None:
    st.markdown("Runs the existing test suite several times in shuffled order, then explains every test that "
                "flips between pass and fail.")
    if can_start():
        with st.form("scan"):
            runs = st.slider("Number of runs", 4, MAX_FLAKY_RUNS, 8, help="More runs catch rarer flakes.")
            if st.form_submit_button("Scan for flaky tests", icon=":material/radar:"):
                enqueue("flaky_scan", repo_id, runs, job_id=f"flaky:{repo_id}")
                st.success("Scan started: this list updates when it finishes (refresh in a minute).")
    if not flaky:
        st.info("No flaky tests found yet.")
    else:
        st.caption(f"The whole suite ran {flaky[0]['runs']} times in a shuffled order. A flaky test fails only in some "
                   "of those runs, so \"failed 4 of 8\" is normal: the flipping between pass and fail is what marks "
                   "it as flaky.")
    for i, f in enumerate(flaky):
        with st.container(border=True, key=f"card-flaky-{i}"):
            st.markdown(f"**`{f['test_id']}`**  {badge(f['status'])} :gray-badge[{f['root_cause']}]  "
                        f"failed **{f['failures']} of {f['runs']}** runs")
            why, fix = CAUSE_HELP.get(RootCause(f["root_cause"]) if f["root_cause"] in RootCause._value2member_map_
                                      else RootCause.UNKNOWN, ("", ""))
            if f.get("polluter"):
                st.markdown(f"Fails when `{f['polluter']}` runs before it.")
            st.markdown(f"**Why:** {f.get('explanation') or why}")
            st.markdown(f"**Fix:** {f.get('fix') or fix}")
            with st.expander(f"Evidence ({len(f.get('evidence') or [])})"):
                for e in f.get("evidence") or []:
                    st.markdown(f"- {e}")


def page_run(run_id: str) -> None:
    try:
        run = STORE.get_run(run_id)
    except KeyError:
        st.error("No such run.")
        return
    if st.button(f"← {run.get('repo', {}).get('name', 'Repository')}"):
        go(repo=run["repo_id"])
    scope = run.get("scope") or {}
    with st.container(key="hero"):
        st.title(f"Run `{run_id}`")
        st.markdown(f"{badge(run['status'])}  {scope.get('kind', 'unit')} tests · {run['trigger']} · "
                    f"started {pd.to_datetime(run['started_at']).strftime('%Y-%m-%d %H:%M UTC')}")

    live = run["status"] == "running"

    @st.fragment(run_every=3 if live else None)
    def progress() -> None:
        now = STORE.get_run(run_id)
        if now["status"] != run["status"]:
            st.rerun()  # finished or paused: redraw the whole page with results
        if now["status"] not in ("running", "paused"):
            return
        stage = now["stage"]
        m = re.match(r"target (\d+)/(\d+)", stage)
        steps = {"prepare": 0.05, "baseline": 0.15, "targets": 0.2}
        frac = 0.2 + 0.75 * (int(m[1]) - 1) / int(m[2]) if m else steps.get(stage, 0.1)
        st.progress(frac, text=f"Stage: {stage}")
        log = PLATFORM.run_dir(run_id) / "events.log"
        if log.exists():
            lines = log.read_text(encoding="utf-8").splitlines()[-25:]
            st.code("\n".join(line[11:19] + "  " + line[26:] for line in lines), language=None)

    progress()
    if run.get("error"):
        st.error(run["error"])

    m = STORE.metrics(run_id)
    if m:
        c = st.container(key="kpis").columns(5)
        c[0].metric("Coverage", pct(m["coverage_after"]), f"{m['coverage_after'] - m['coverage_before']:+.1f} pts",
                    border=True)
        c[1].metric("Mutation score", f"{(m['mutation_after'] or 0) * 100:.0f}%",
                    f"{((m['mutation_after'] or 0) - (m['mutation_before'] or 0)) * 100:+.0f} pts", border=True)
        c[2].metric("Tests accepted", m["accepted"], f"{m['rejected']} rejected", delta_color="off", delta_arrow="off", border=True)
        c[3].metric("Suspected bugs", m["bugs"], border=True)
        llm = run.get("llm") or {}
        c[4].metric("Cloud LLM calls", llm.get("cloud_calls", 0),
                    f"{llm.get('local_calls', 0)} local · {llm.get('cached_calls', 0)} cached", delta_color="off", delta_arrow="off",
                    border=True)
        patch = PLATFORM.run_dir(run_id) / "patch.diff"
        if patch.exists() and m["accepted"]:
            st.download_button("Download the accepted tests (patch)", patch.read_bytes(), f"{run_id}.diff",
                               icon=":material/download:")

    bugs = STORE.bugs(run_id)
    if bugs:
        st.subheader(f":red[:material/bug_report:] Suspected bugs ({len(bugs)})")
        st.caption("Leads to check, not verdicts: each quotes the documentation it contradicts and has a "
                   "reproducing test.")
        for i, b in enumerate(bugs):
            with st.container(border=True, key=f"card-bug-{i}"):
                st.markdown(f":red-badge[Suspected bug] **`{b['target_key'].split('::')[-1]}`** · "
                            f"confidence {b['confidence'] * 100:.0f}%")
                st.markdown(b["explanation"])
                if b.get("spec_quote"):
                    st.markdown(f"> “{b['spec_quote']}”")
                if b.get("expected") or b.get("actual"):
                    st.markdown(f"Expected **{b.get('expected') or '–'}**, actual **{b.get('actual') or '–'}**")
                st.code(b["repro_code"], language="python")

    targets = STORE.targets(run_id)
    if targets:
        st.subheader(":violet[:material/target:] Targets")
        rows = []
        for t in targets:
            x = t.get("metrics") or {}
            done = t["status"] == "done"
            rows.append({"Function": t["symbol"], "File": t["file"], "Risk": round(t["risk"], 2),
                         "Lines covered": 100 * x["lines_after"] / x["lines_total"]
                         if done and x.get("lines_total") else None,
                         "Mutants killed": f"{x['mutants_killed_before']} → {x['mutants_killed_after']} of "
                                           f"{x['mutants_total']}" if done else "pending",
                         "Why chosen": ", ".join(t["reasons"])})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                     column_config={"Lines covered": st.column_config.ProgressColumn(
                         "Lines covered", format="%.0f%%", min_value=0, max_value=100)})

    tests = STORE.tests(run_id)
    if tests:
        st.subheader(":green[:material/fact_check:] Generated tests")
        acc = [t for t in tests if t["status"] == "accepted"]
        rej = [t for t in tests if t["status"] != "accepted"]
        for tab, group in zip(st.tabs([f"Accepted ({len(acc)})", f"Rejected ({len(rej)})"]), (acc, rej),
                              strict=True):
            with tab:
                if not group:
                    st.caption("None.")
                for t in group:
                    why = (next((g["detail"] for g in t["gate_results"] if g["gate"] == "adds value"), "")
                           if t["status"] == "accepted" else t["reason"])
                    with st.expander(f"{'✅' if t['status'] == 'accepted' else '✖️'} {t['name']} — {why[:110]}"):
                        st.markdown("  ".join(f":{'green' if g['passed'] else 'red'}-badge[{g['gate']}]"
                                              for g in t["gate_results"]))
                        for g in t["gate_results"]:
                            if g.get("detail"):
                                st.caption(f"**{g['gate']}:** {g['detail']}")
                        if t.get("code"):
                            st.code(t["code"], language="python")

    survivors = [x for x in STORE.mutations(run_id) if x.get("after") == "survived"]
    if survivors:
        with st.expander(f"Mutants still alive ({len(survivors)}): small injected bugs no test catches yet"):
            for x in survivors[:40]:
                st.markdown(f"- `{x['target_key'].split('::')[-1]}` {x['description']}")


# ---------------------------------------------------------------- router
params = st.query_params
if "run" in params:
    page_run(params["run"])
elif "repo" in params and params["repo"].isdigit():
    page_repo(int(params["repo"]))
else:
    page_repos()
