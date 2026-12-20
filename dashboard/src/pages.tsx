import { useState } from "react";
import { Json, STATIC, ago, patchUrl, pct, post, share, token, when } from "./api";
import {
  Button, Card, Code, Delta, Dialog, Empty, ErrorBanner, Meter, PageHeader, RunSteps, Segmented, Skeleton, Status,
  Tile, TrendChart, useApi, useCanAct, useToast,
} from "./components";
import * as I from "./icons";

const pctFmt = (v: number) => `${v.toFixed(0)}%`;
// The bundled samples are built to show one thing each: say so, so their results are read the right way.
const SAMPLE_NOTES: Record<string, string> = {
  flakylab: "A sample made flaky on purpose: each test has one known cause (shared state, unseeded randomness, set "
    + "order). Failing in about half of the shuffled runs is expected; the scan's job is to find each one and its cause.",
  shopcart: "A sample with a planted bug: bulk_discount_percent uses `> 10` where its docstring promises 5% for "
    + "10 or more items. A good run reports it as a suspected bug instead of writing a test that locks it in.",
  bookstore: "A sample for integration tests (SQLite + an HTTP rate service) with a planted bug in reserve().",
  jscart: "A TypeScript sample with a planted bug in bulkDiscountPercent.",
};
const CAUSE_HELP: Record<string, [string, string]> = {
  "order-dependent": ["It shares state with another test: it passes alone and fails when that test runs first.",
    "Reset the shared state between tests (a fixture or monkeypatch), or stop keeping it in a module-level variable."],
  "hash-order": ["Its result depends on a set's iteration order, which changes with Python's hash seed on every run.",
    "Sort the result, or use dict.fromkeys(items) to drop duplicates while keeping the order."],
  randomness: ["The code uses random numbers without a fixed seed, so some runs take the path the test does not expect.",
    "Seed the generator in the test, or assert on what holds for every possible result."],
  time: ["It reads the real clock, so the result depends on when it runs.", "Pass the time in, or freeze it in the test."],
};
const sampleNote = (repo: Json | null | undefined) =>
  repo && /[\\/]?samples[\\/]/.test(repo.location) ? SAMPLE_NOTES[repo.name] : undefined;
const shareFmt = (v: number) => `${Math.round(v)}%`;
const go = (href: string) => { window.location.hash = href; };
const isUrl = (s: string) => /^https?:\/\//.test(s);
const shortLocation = (s: string) => (isUrl(s) ? s.replace(/^https?:\/\/(www\.)?/, "") : s.split(/[\\/]/).slice(-2).join("/"));

// ---------------------------------------------------------------- sign in
export function Login({ onDone, onCancel }: { onDone: () => void; onCancel?: () => void }) {
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setError(null);
    try {
      const res = await post<Json>("/auth/token", { api_key: key.trim() });
      token.set(res.access_token);
      onDone();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <div className="auth">
      <form className="panel" onSubmit={(e) => { e.preventDefault(); if (key) submit(); }}>
        <span className="brand"><span className="mark"><I.Flask size={22} /></span></span>
        <div>
          <h1>Sign in</h1>
          <p>Generate tests that are proven useful, find flaky tests and review suspected bugs.</p>
        </div>
        <div className="field">
          <label htmlFor="api-key">API key</label>
          <input id="api-key" className="input" type="password" placeholder="tek_…" value={key} autoFocus
            onChange={(e) => setKey(e.target.value)} autoComplete="off" />
          <span className="help">Create one with <code>testeng admin create-key &lt;name&gt;</code>.</span>
        </div>
        {error && <ErrorBanner title="Could not sign in">{" "}{error}</ErrorBanner>}
        <Button variant="primary" block disabled={!key} onClick={submit}>Sign in</Button>
        <div className="divider">or</div>
        <a className="btn block" href="/auth/github/login"><I.Github /> Continue with GitHub</a>
        {onCancel && <Button variant="ghost" block onClick={onCancel}>Back to the read-only demo</Button>}
      </form>
    </div>
  );
}

// ---------------------------------------------------------------- dialogs
function NewRunDialog({ repo, onClose, onStarted }: { repo: Json; onClose: () => void; onStarted: (id: string) => void }) {
  const toast = useToast();
  const [kind, setKind] = useState<"unit" | "integration">("unit");
  const [top, setTop] = useState(5);
  const start = async () => {
    try {
      const run = await post<Json>(`/repos/${repo.id}/runs`, { kind, top });
      toast(`Run ${run.id} started for ${repo.name}`);
      onStarted(run.id);
    } catch (e) {
      toast((e as Error).message, "critical");
    }
  };
  return (
    <Dialog title={`Generate tests for ${repo.name}`} onClose={onClose}
      description="The riskiest functions get new tests. Only tests that pass every gate are kept."
      footer={<><Button variant="ghost" onClick={onClose}>Cancel</Button>
        <Button variant="primary" icon={<I.Play size={14} />} onClick={start}>Start run</Button></>}>
      <div className="field">
        <label>Kind of tests</label>
        <div className="choice" role="radiogroup">
          <label><input type="radio" name="kind" checked={kind === "unit"} onChange={() => setKind("unit")} />
            <span className="t">Unit tests</span><span className="d">One function at a time, fast and isolated</span></label>
          <label><input type="radio" name="kind" checked={kind === "integration"} onChange={() => setKind("integration")} />
            <span className="t">Integration tests</span><span className="d">Functions that use a database, HTTP or other modules</span></label>
        </div>
      </div>
      <div className="field">
        <label htmlFor="top">How many functions</label>
        <input id="top" className="input" type="number" min={1} max={50} value={top}
          onChange={(e) => setTop(Math.max(1, Math.min(50, Number(e.target.value) || 1)))} />
        <span className="help">Picked by risk: low coverage, high complexity, recent changes. More functions take longer.</span>
      </div>
    </Dialog>
  );
}

function FlakyDialog({ repo, onClose }: { repo: Json; onClose: () => void }) {
  const toast = useToast();
  const [runs, setRuns] = useState(10);
  const start = async () => {
    try {
      const res = await post<Json>(`/repos/${repo.id}/flaky`, { runs });
      toast(res.queued === false ? `A flaky scan of ${repo.name} is already running` : `Flaky scan queued for ${repo.name}`);
      onClose();
    } catch (e) {
      toast((e as Error).message, "critical");
    }
  };
  return (
    <Dialog title={`Scan ${repo.name} for flaky tests`} onClose={onClose}
      description="Runs the existing test suite several times in shuffled order, then explains every test that flips."
      footer={<><Button variant="ghost" onClick={onClose}>Cancel</Button>
        <Button variant="primary" icon={<I.Scan size={14} />} onClick={start}>Start scan</Button></>}>
      <div className="field">
        <label htmlFor="runs">Number of runs</label>
        <input id="runs" className="input" type="number" min={2} max={200} value={runs}
          onChange={(e) => setRuns(Math.max(2, Math.min(200, Number(e.target.value) || 2)))} />
        <span className="help">More runs catch rarer flakes. 10 is a good start.</span>
      </div>
    </Dialog>
  );
}

function AddRepoDialog({ onClose, onAdded }: { onClose: () => void; onAdded: () => void }) {
  const toast = useToast();
  const [location, setLocation] = useState("");
  const [error, setError] = useState<string | null>(null);
  const add = async () => {
    setError(null);
    try {
      const repo = await post<Json>("/repos", { location: location.trim() });
      toast(`${repo.name} added`);
      onAdded();
      onClose();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <Dialog title="Add a repository" onClose={onClose}
      description="A git URL is cloned for each run; a folder must be visible to the workers."
      footer={<><Button variant="ghost" onClick={onClose}>Cancel</Button>
        <Button variant="primary" disabled={!location.trim()} onClick={add}>Add repository</Button></>}>
      <div className="field">
        <label htmlFor="loc">Git URL or folder</label>
        <input id="loc" className="input" placeholder="https://github.com/owner/repo" value={location} autoFocus
          onChange={(e) => setLocation(e.target.value)} onKeyDown={(e) => e.key === "Enter" && location.trim() && add()} />
        <span className="help">Example folder: <code>/samples/shopcart</code></span>
      </div>
      {error && <ErrorBanner title="Could not add it">{" "}{error}</ErrorBanner>}
    </Dialog>
  );
}

type RepoAction = { kind: "run" | "flaky"; repo: Json } | null;

function RepoActionDialogs({ action, close }: { action: RepoAction; close: () => void }) {
  if (!action) return null;
  return action.kind === "run"
    ? <NewRunDialog repo={action.repo} onClose={close} onStarted={(id) => { close(); go(`#/runs/${id}`); }} />
    : <FlakyDialog repo={action.repo} onClose={close} />;
}

// ---------------------------------------------------------------- repositories
export function Repos() {
  const canAct = useCanAct();
  const { data: repos, error, reload } = useApi<Json[]>("/repos", 10000);
  const [adding, setAdding] = useState(false);
  const [action, setAction] = useState<RepoAction>(null);

  const list = repos ?? [];
  const finished = list.map((r) => r.last_run?.metrics).filter((m) => m && m.coverage_after != null);
  const avgCov = finished.length ? finished.reduce((s, m) => s + m.coverage_after, 0) / finished.length : null;
  const avgGain = finished.length
    ? finished.reduce((s, m) => s + (m.coverage_after - (m.coverage_before ?? 0)), 0) / finished.length : null;
  const active = list.filter((r) => r.last_run?.status === "running").length;
  const flaky = list.reduce((s, r) => s + (r.flaky ?? 0), 0);

  return (
    <main>
      <PageHeader title="Repositories"
        subtitle="Pick a repository to generate tests, follow a run, or hunt down flaky tests."
        actions={canAct && <Button variant="primary" icon={<I.Plus size={15} />} onClick={() => setAdding(true)}>Add repository</Button>} />

      {error && <ErrorBanner title="Could not load repositories">{" "}{error}</ErrorBanner>}
      {STATIC && (
        <div className="banner info">
          <I.Shield size={18} />
          <div className="body"><strong>A read-only snapshot of real runs.</strong> Starting runs needs a server and a
            password: letting anyone add a repository would run strangers' code and spend the model's API key. For live
            runs, use the password-protected Streamlit app or run the platform on your own machine.</div>
        </div>
      )}

      <div className="tiles">
        <Tile label="Repositories" icon={<I.Folder />} value={repos ? String(list.length) : "–"} />
        <Tile label="Runs in progress" icon={<I.Refresh />} value={repos ? String(active) : "–"}
          sub={active ? "updating live" : "none right now"} />
        <Tile label="Average coverage" icon={<I.Chart />} value={avgCov == null ? "–" : pct(avgCov, 0)}
          delta={avgGain == null ? null : { value: avgGain, unit: " pts" }} sub={avgGain == null ? "after the latest runs" : "from the latest runs"} />
        <Tile label="Flaky tests" icon={<I.Wave />} value={repos ? String(flaky) : "–"}
          sub={flaky ? "need attention" : "none found"} />
      </div>

      <Card title="All repositories" hint="Coverage and mutation score: before → after the latest run." flush>
        {!repos ? <div className="card-body"><Skeleton rows={3} /></div> : list.length === 0 ? (
          <Empty icon={<I.Folder size={22} />} title="No repositories yet"
            action={canAct && <Button variant="primary" icon={<I.Plus size={15} />} onClick={() => setAdding(true)}>Add your first repository</Button>}>
            Add a git URL or a folder, then generate tests for its riskiest functions.
          </Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Repository</th><th>Latest run</th><th>Coverage</th><th>Mutation score</th>
                <th className="num">Flaky</th><th /></tr></thead>
              <tbody>
                {list.map((r) => {
                  const run = r.last_run;
                  const m = run?.metrics;
                  return (
                    <tr key={r.id} className="link" onClick={() => go(`#/repos/${r.id}`)}>
                      <td>
                        <div className="row" style={{ gap: 10, flexWrap: "nowrap" }}>
                          <span style={{ color: "var(--text-faint)", display: "grid" }}>
                            {isUrl(r.location) ? <I.Git size={18} /> : <I.Folder size={18} />}</span>
                          <div><a className="title" href={`#/repos/${r.id}`} onClick={(e) => e.stopPropagation()}>{r.name}</a>
                            <div className="sub" title={r.location}>{shortLocation(r.location)}{r.language ? ` · ${r.language}` : ""}</div></div>
                        </div>
                      </td>
                      <td>{run ? <div style={{ display: "grid", gap: 4, justifyItems: "start" }}>
                        <Status value={run.status} /><span className="faint" style={{ fontSize: 12.5 }}>{ago(run.started_at)}</span></div>
                        : <span className="faint">Never run</span>}</td>
                      <td><Meter before={m?.coverage_before} after={m?.coverage_after} format={pctFmt} /></td>
                      <td><Meter before={m?.mutation_before == null ? null : m.mutation_before * 100}
                        after={m?.mutation_after == null ? null : m.mutation_after * 100} format={shareFmt} /></td>
                      <td className="num"><span className={`count-badge${r.flaky ? " warn" : ""}`}>{r.flaky}</span></td>
                      <td className="actions-cell" onClick={(e) => e.stopPropagation()}>
                        {canAct && <div className="actions" style={{ justifyContent: "flex-end", flexWrap: "nowrap" }}>
                          <Button size="sm" variant="primary" icon={<I.Play size={13} />}
                            onClick={() => setAction({ kind: "run", repo: r })}>Generate tests</Button>
                          <Button size="sm" icon={<I.Scan size={13} />} onClick={() => setAction({ kind: "flaky", repo: r })}
                            title="Find flaky tests">Scan</Button>
                        </div>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {adding && <AddRepoDialog onClose={() => setAdding(false)} onAdded={reload} />}
      <RepoActionDialogs action={action} close={() => setAction(null)} />
    </main>
  );
}

// ---------------------------------------------------------------- one repository
export function Repo({ id }: { id: string }) {
  const canAct = useCanAct();
  const { data: repo, error } = useApi<Json>(`/repos/${id}`);
  const { data: trends } = useApi<Json[]>(`/repos/${id}/trends`);
  const { data: runs } = useApi<Json[]>(`/runs?repo_id=${id}`, 10000);
  const { data: flaky } = useApi<Json[]>(`/repos/${id}/flaky`, 15000);
  const [action, setAction] = useState<RepoAction>(null);
  const [flakyView, setFlakyView] = useState<"flaky" | "all">("flaky");

  if (error) return <main><PageHeader crumbs={[{ href: "#/", label: "Repositories" }]} title="Repository" />
    <ErrorBanner title="Could not load this repository">{" "}{error}</ErrorBanner></main>;

  const latest = runs?.find((r) => r.metrics);
  const m = latest?.metrics;
  const flakyList = (flaky ?? []).filter((f) => flakyView === "all" || f.status === "flaky");
  const flakyCount = (flaky ?? []).filter((f) => f.status === "flaky").length;

  const flakyFirst = flakyCount > 0 && runs?.length === 0;
  const note = sampleNote(repo);
  const flakyCard = (
      <Card title="Flaky tests" hint="Tests that pass and fail without a code change, with the likely cause and a fix."
        action={flaky && flaky.length > 0 && <Segmented label="Flaky filter" value={flakyView} onChange={setFlakyView}
          options={[{ value: "flaky", label: "Flaky", count: flakyCount }, { value: "all", label: "All", count: flaky.length }]} />}
        flush>
        {!flaky ? <div className="card-body"><Skeleton rows={2} /></div> : flakyList.length === 0 ? (
          <Empty icon={<I.Wave size={22} />} title={flaky.length ? "No flaky tests right now" : "No scan yet"}
            action={repo && canAct && !flaky.length && <Button icon={<I.Scan size={14} />} onClick={() => setAction({ kind: "flaky", repo })}>Scan for flaky tests</Button>}>
            {flaky.length ? "Every test found earlier is fixed or stable." : "Run a scan to find tests that fail at random."}
          </Empty>
        ) : <>
          <div className="flaky-item muted" style={{ fontSize: 13 }}>
            The whole suite ran {flakyList[0].runs} times in a shuffled order. A flaky test fails only in some of those
            runs, so "failed 4 of 8" is normal: it is the flipping between pass and fail that marks it as flaky.
          </div>
          {flakyList.map((f) => (
          <div key={f.id} className="flaky-item">
            <div className="head">
              <code style={{ fontWeight: 600 }}>{f.test_id}</code>
              <div className="row"><span className="chip">{f.root_cause}</span><Status value={f.status} />
                <span className="faint" style={{ fontSize: 12.5 }}>failed {f.failures} of {f.runs} runs</span></div>
            </div>
            {f.polluter && <div className="muted">Fails after <code>{f.polluter}</code> runs first.</div>}
            {(f.explanation || CAUSE_HELP[f.root_cause]) && <div><strong>Why:</strong> {f.explanation || CAUSE_HELP[f.root_cause][0]}</div>}
            {(f.fix || CAUSE_HELP[f.root_cause]) && <div><strong>Suggested fix:</strong> {f.fix || CAUSE_HELP[f.root_cause][1]}</div>}
            {f.evidence?.length > 0 && (
              <details className="evidence"><summary>Evidence ({f.evidence.length})</summary>
                <ul>{f.evidence.map((e: string) => <li key={e}>{e}</li>)}</ul></details>
            )}
          </div>
        ))}</>}
      </Card>
  );

  return (
    <main>
      <PageHeader crumbs={[{ href: "#/", label: "Repositories" }]}
        title={repo ? repo.name : <span className="skeleton" style={{ width: 180, height: 28, display: "inline-block" }} />}
        subtitle={repo && <>
          <span className="row" style={{ gap: 6 }}>{isUrl(repo.location) ? <I.Git size={14} /> : <I.Folder size={14} />}
            {isUrl(repo.location) ? <a href={repo.location} target="_blank" rel="noreferrer">{shortLocation(repo.location)}</a>
              : <span title={repo.location}>{repo.location}</span>}</span>
          {repo.language && <><span className="sep">·</span><span>{repo.language}</span></>}
          {runs && <><span className="sep">·</span><span>{runs.length} run{runs.length === 1 ? "" : "s"}</span></>}
        </>}
        actions={repo && canAct && <>
          <Button icon={<I.Scan size={14} />} onClick={() => setAction({ kind: "flaky", repo })}>Scan for flaky tests</Button>
          <Button variant="primary" icon={<I.Play size={14} />} onClick={() => setAction({ kind: "run", repo })}>Generate tests</Button>
        </>} />

      {note && <div className="banner info"><I.Flask size={18} /><div className="body">{note}</div></div>}

      {m && (
        <div className="tiles">
          <Tile label="Coverage" icon={<I.Chart />} value={pct(m.coverage_after, 1)} from={pct(m.coverage_before, 1)}
            delta={{ value: m.coverage_after - m.coverage_before, unit: " pts" }} sub="latest finished run" />
          <Tile label="Mutation score" icon={<I.Shield />} value={share(m.mutation_after)} from={share(m.mutation_before)}
            delta={{ value: (m.mutation_after - m.mutation_before) * 100, unit: " pts" }} sub="targeted functions" />
          <Tile label="Tests accepted" icon={<I.Check />} value={String(m.accepted)} sub={`${m.rejected} rejected by the gates`} />
          <Tile label="Flaky tests" icon={<I.Wave />} value={flaky ? String(flakyCount) : "–"}
            sub={flakyCount ? "see the list below" : "none found"} />
        </div>
      )}

      {flakyFirst && flakyCard}
      {runs && runs.length > 0 && (
        <Card title="Trend" hint="Coverage and mutation score after each finished run.">
        {!trends ? <Skeleton rows={2} /> : trends.length >= 2 ? <TrendChart trends={trends} /> :
          <Empty icon={<I.Chart size={22} />} title="Not enough runs yet">
            The trend appears after two finished runs{trends.length === 1 ? " (one so far)" : ""}.
          </Empty>}
      </Card>

      )}
      <Card title="Runs" hint="Click a run to see its tests, bugs and gates." flush>
        {!runs ? <div className="card-body"><Skeleton rows={3} /></div> : runs.length === 0 ? (
          <Empty icon={<I.Play size={22} />} title="No runs yet"
            action={repo && canAct && <Button variant="primary" icon={<I.Play size={14} />} onClick={() => setAction({ kind: "run", repo })}>Generate tests</Button>}>
            Start a run to get tests for the riskiest functions of this repository.
          </Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Run</th><th>Status</th><th>Coverage</th><th>Mutation score</th>
                <th className="num">Accepted</th><th className="num">Bugs</th><th>Started</th></tr></thead>
              <tbody>{runs.map((r) => (
                <tr key={r.id} className="link" onClick={() => go(`#/runs/${r.id}`)}>
                  <td><a className="title" href={`#/runs/${r.id}`} onClick={(e) => e.stopPropagation()}><code>{r.id}</code></a>
                    <div className="sub">{r.scope?.kind === "integration" ? "integration tests" : "unit tests"} · {r.trigger}</div></td>
                  <td><Status value={r.status} />{r.status === "running" && r.stage !== "running" &&
                    <div className="sub">{r.stage}</div>}</td>
                  <td><Meter before={r.metrics?.coverage_before} after={r.metrics?.coverage_after} format={pctFmt} /></td>
                  <td><Meter before={r.metrics?.mutation_before == null ? null : r.metrics.mutation_before * 100}
                    after={r.metrics?.mutation_after == null ? null : r.metrics.mutation_after * 100} format={shareFmt} /></td>
                  <td className="num">{r.metrics?.accepted ?? "–"}</td>
                  <td className="num">{r.metrics?.bugs ? <span className="pill critical">{r.metrics.bugs}</span> : (r.metrics ? 0 : "–")}</td>
                  <td title={when(r.started_at)}>{ago(r.started_at)}</td>
                </tr>))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {!flakyFirst && flakyCard}
      <RepoActionDialogs action={action} close={() => setAction(null)} />
    </main>
  );
}

// ---------------------------------------------------------------- one run
export function Run({ id }: { id: string }) {
  const toast = useToast();
  const canAct = useCanAct();
  const { data: run, error, reload } = useApi<Json>(`/runs/${id}`, 4000);
  const live = run?.status === "running";
  const { data: events } = useApi<Json>(`/runs/${id}/events`, live ? 2000 : undefined);
  const { data: targets } = useApi<Json[]>(`/runs/${id}/targets`, live ? 5000 : undefined);
  const { data: tests } = useApi<Json[]>(`/runs/${id}/tests`, live ? 5000 : undefined);
  const { data: bugs } = useApi<Json[]>(`/runs/${id}/bugs`, live ? 5000 : undefined);
  const { data: mutants } = useApi<Json[]>(`/runs/${id}/mutants`);
  const [filter, setFilter] = useState<"accepted" | "rejected" | "all">("accepted");

  if (error && !run) return <main><PageHeader crumbs={[{ href: "#/", label: "Repositories" }]} title={`Run ${id}`} />
    <ErrorBanner title="Could not load this run">{" "}{error}</ErrorBanner></main>;
  if (!run) return <main><Skeleton rows={1} height={30} /><div className="tiles">
    {[0, 1, 2, 3].map((i) => <div key={i} className="tile"><Skeleton rows={2} /></div>)}</div></main>;

  const m = run.metrics;
  const act = async (path: string, ok: string) => {
    try { await post(path); toast(ok); reload(); } catch (e) { toast((e as Error).message, "critical"); }
  };
  const survivors = (mutants ?? []).filter((x) => x.after === "survived");
  const all = tests ?? [];
  const counts = { accepted: all.filter((t) => t.status === "accepted").length,
    rejected: all.filter((t) => t.status === "rejected").length, all: all.length };
  const shown = all.filter((t) => filter === "all" || t.status === filter);
  const canPr = Boolean(run.repo?.settings?.github);

  return (
    <main>
      <PageHeader crumbs={[{ href: "#/", label: "Repositories" }, { href: `#/repos/${run.repo_id}`, label: run.repo?.name ?? "Repository" }]}
        title={<>Run <code style={{ fontSize: "0.85em" }}>{run.id}</code> <Status value={run.status} /></>}
        subtitle={<>
          <span>{run.scope?.kind === "integration" ? "Integration tests" : "Unit tests"}</span><span className="sep">·</span>
          <span>{run.trigger}</span><span className="sep">·</span>
          <span title={when(run.started_at)}>started {ago(run.started_at)}</span>
          {run.commit_sha && <><span className="sep">·</span><code>{run.commit_sha.slice(0, 10)}</code></>}
        </>}
        actions={<>
          {canAct && (run.status === "paused" || run.status === "failed") &&
            <Button icon={<I.Refresh size={14} />} onClick={() => act(`/runs/${id}/resume`, "Resume queued")}>Resume</Button>}
          {run.status === "done" && <a className="btn" href={patchUrl(id)} target="_blank" rel="noreferrer">
            <I.Download size={14} /> Download patch</a>}
          {run.pr_url ? <a className="btn primary" href={run.pr_url} target="_blank" rel="noreferrer">
            <I.External size={14} /> View pull request</a>
            : canAct && run.status === "done" && <Button variant="primary" icon={<I.Github size={14} />} disabled={!canPr}
              title={canPr ? "Open a pull request with the accepted tests" : "Add GitHub settings to this repository to open pull requests"}
              onClick={() => act(`/runs/${id}/approve`, "Pull request queued")}>Approve and open PR</Button>}
        </>} />

      {run.error && <ErrorBanner title={run.status === "paused" ? "The run paused" : "The run stopped"}>
        <pre>{run.error}</pre></ErrorBanner>}

      {(live || run.status === "paused") && (
        <Card title={live ? "In progress" : "Progress"} hint={live ? "This page updates by itself." : undefined}>
          <RunSteps status={run.status} stage={run.stage} />
          {(events?.lines?.length ?? 0) > 0 && (
            <div className="events">{events!.lines.slice(-200).map((l: string, i: number) => (
              <div key={i}><time>{l.slice(11, 19)}</time>{l.slice(26)}</div>))}</div>
          )}
        </Card>
      )}

      {m && (
        <div className="tiles">
          <Tile label="Coverage" icon={<I.Chart />} value={pct(m.coverage_after)} from={pct(m.coverage_before)}
            delta={{ value: m.coverage_after - m.coverage_before, unit: " pts" }} sub="lines + branches" />
          <Tile label="Mutation score" icon={<I.Shield />} value={share(m.mutation_after)} from={share(m.mutation_before)}
            delta={{ value: (m.mutation_after - m.mutation_before) * 100, unit: " pts" }} sub="targeted functions" />
          <Tile label="Tests accepted" icon={<I.Check />} value={String(m.accepted)} sub={`${m.rejected} rejected by the gates`} />
          <Tile label="Suspected bugs" icon={<I.Bug />} value={String(m.bugs)} sub={m.bugs ? "each with a reproducing test" : "none found"} />
          <Tile label="Cloud LLM calls" icon={<I.Cloud />} value={String(run.llm?.cloud_calls ?? 0)}
            sub={`${run.llm?.local_calls ?? 0} local · ${run.llm?.cached_calls ?? 0} cached`} />
        </div>
      )}

      {bugs && bugs.length > 0 && (
        <Card title={<span className="row" style={{ gap: 8 }}><I.Bug size={16} /> Suspected bugs ({bugs.length})</span>}
          hint="Leads to check, not verdicts: each quotes the documentation it contradicts and has a reproducing test.">
          {bugs.map((b) => (
            <div key={b.id} className="callout">
              <div className="head">
                <code style={{ fontWeight: 650 }}>{b.target_key.split("::").pop()}</code>
                <span className="chip">confidence {Math.round(b.confidence * 100)}%</span>
              </div>
              <div>{b.explanation}</div>
              {b.spec_quote && <blockquote>“{b.spec_quote}”</blockquote>}
              {(b.expected || b.actual) && <div className="kv">
                {b.expected && <span><b>Expected</b>{b.expected}</span>}
                {b.actual && <span><b>Actual</b>{b.actual}</span>}
              </div>}
              <Code code={b.repro_code} />
            </div>
          ))}
        </Card>
      )}

      <Card title="Targets" hint="The functions this run worked on, riskiest first." flush>
        {!targets ? <div className="card-body"><Skeleton rows={2} /></div> : targets.length === 0 ? (
          <Empty icon={<I.Target size={22} />} title={live ? "Choosing targets…" : "No targets"}>
            {live ? "The run is ranking functions by risk." : "No function needed new tests."}</Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Function</th><th className="num">Risk</th><th>Lines</th><th>Branches</th>
                <th>Mutants killed</th><th>Why chosen</th></tr></thead>
              <tbody>{targets.map((t) => {
                const x = t.metrics || {};
                const done = t.status === "done";
                const of = (a: number, b: number) => (b ? (a / b) * 100 : null);
                return (
                  <tr key={t.id}>
                    <td><code className="title">{t.symbol}</code><div className="sub">{t.file}</div></td>
                    <td className="num">{t.risk.toFixed(2)}</td>
                    <td>{done ? <Meter before={of(x.lines_before, x.lines_total)} after={of(x.lines_after, x.lines_total)} format={pctFmt} />
                      : live ? <Status value="queued" /> : <span className="faint">not finished</span>}</td>
                    <td>{done && x.branches_total ? <Meter before={of(x.branches_before, x.branches_total)}
                      after={of(x.branches_after, x.branches_total)} format={pctFmt} /> : <span className="faint">–</span>}</td>
                    <td style={{ whiteSpace: "nowrap" }}>{done ? <span className="row" style={{ gap: 6, flexWrap: "nowrap" }}>
                      <strong>{x.mutants_killed_after}</strong><span className="faint">of {x.mutants_total}</span>
                      {x.mutants_killed_after > x.mutants_killed_before &&
                        <Delta value={x.mutants_killed_after - x.mutants_killed_before} unit="" />}</span>
                      : <span className="faint">–</span>}</td>
                    <td><div className="row" style={{ gap: 4 }}>{t.reasons.map((r: string) => <span key={r} className="chip">{r}</span>)}</div></td>
                  </tr>
                );
              })}</tbody>
            </table>
          </div>
        )}
      </Card>

      <Card title="Generated tests" hint="Open a test to see its code and every gate it went through." flush
        action={<Segmented label="Test filter" value={filter} onChange={setFilter} options={[
          { value: "accepted", label: "Accepted", count: counts.accepted },
          { value: "rejected", label: "Rejected", count: counts.rejected },
          { value: "all", label: "All", count: counts.all }]} />}>
        {!tests ? <div className="card-body"><Skeleton rows={3} /></div> : shown.length === 0 ? (
          <Empty icon={<I.List size={22} />} title={`No ${filter === "all" ? "" : filter + " "}tests`}>
            {live ? "Tests appear here as each target finishes." : "Nothing in this list for this run."}</Empty>
        ) : shown.map((t) => {
          const why = t.status === "accepted"
            ? (t.gate_results.find((g: Json) => g.gate === "adds value")?.detail ?? "")
            : t.reason;
          return (
            <details key={t.id} className="test">
              <summary>
                <Status value={t.status} />
                <div style={{ minWidth: 0 }}><div className="name"><code>{t.name}</code></div>
                  {why && <div className="why" title={why}>{why}</div>}</div>
                <span className="chev"><I.Chevron /></span>
              </summary>
              <div className="detail">
                <div className="gates">{t.gate_results.map((g: Json) => (
                  <span key={g.gate} className={`chip ${g.passed ? "pass" : "fail"}`} title={g.detail || undefined}>
                    {g.passed ? <I.Check size={12} /> : <I.X size={12} />}{g.gate}</span>))}</div>
                {t.gate_results.filter((g: Json) => g.detail).map((g: Json) => (
                  <div key={g.gate} className="muted" style={{ fontSize: 12.5 }}><strong>{g.gate}:</strong> {g.detail}</div>))}
                {t.code && <Code code={t.code} />}
              </div>
            </details>
          );
        })}
      </Card>

      {survivors.length > 0 && (
        <Card title={`Mutants still alive (${survivors.length})`}
          hint="Small bugs injected on purpose that no test catches yet: good candidates for the next run." flush>
          <ul className="survivors">{survivors.slice(0, 40).map((x) => (
            <li key={x.id}><code>{x.target_key.split("::").pop()}</code><span className="muted">{x.description}</span></li>))}
          </ul>
        </Card>
      )}
    </main>
  );
}
