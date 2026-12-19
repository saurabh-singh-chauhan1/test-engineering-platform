import { useState } from "react";
import { Json, pct, post, share, token, when } from "./api";
import { Code, Status, Tile, TrendChart, useApi } from "./components";

// ---------------------------------------------------------------- sign in
export function Login({ onDone }: { onDone: () => void }) {
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    try {
      const res = await post<Json>("/auth/token", { api_key: key.trim() });
      token.set(res.access_token);
      onDone();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <main style={{ maxWidth: 460 }}>
      <div className="card">
        <h2>Sign in</h2>
        <p className="muted">Paste an API key (<code>testeng admin create-key &lt;name&gt;</code>).</p>
        <div className="row">
          <input type="password" placeholder="tek_..." value={key} onChange={(e) => setKey(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && submit()} style={{ flex: 1 }} aria-label="API key" />
          <button className="primary" onClick={submit} disabled={!key}>Sign in</button>
        </div>
        <p><a href="/auth/github/login">Sign in with GitHub</a></p>
        {error && <p className="error">{error}</p>}
      </div>
    </main>
  );
}

// ---------------------------------------------------------------- repos
export function Repos() {
  const { data: repos, error, reload } = useApi<Json[]>("/repos", 10000);
  const [location, setLocation] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const act = async (fn: () => Promise<unknown>, ok: string) => {
    try {
      await fn();
      setMsg(ok);
      reload();
    } catch (e) {
      setMsg((e as Error).message);
    }
  };
  return (
    <main>
      <div className="card">
        <h2>Repositories</h2>
        {error && <p className="error">{error}</p>}
        <table>
          <thead><tr><th>Repo</th><th>Last run</th><th className="num">Coverage</th><th className="num">Mutation score</th>
            <th className="num">Flaky tests</th><th /></tr></thead>
          <tbody>
            {(repos ?? []).map((r) => {
              const run = r.last_run;
              const m = run?.metrics;
              return (
                <tr key={r.id}>
                  <td><a href={`#/repos/${r.id}`}><strong>{r.name}</strong></a><div className="muted">{r.location}</div></td>
                  <td>{run ? <><a href={`#/runs/${run.id}`}>{run.id}</a><div><Status value={run.status} /></div></> : "–"}</td>
                  <td className="num">{m ? `${pct(m.coverage_before)} → ${pct(m.coverage_after)}` : "–"}</td>
                  <td className="num">{m ? `${share(m.mutation_before)} → ${share(m.mutation_after)}` : "–"}</td>
                  <td className="num">{r.flaky}</td>
                  <td><div className="row" style={{ justifyContent: "flex-end" }}>
                    <button onClick={() => act(() => post(`/repos/${r.id}/runs`, { top: 5 }), `Run started for ${r.name}`)}>
                      Generate tests</button>
                    <button onClick={() => act(() => post(`/repos/${r.id}/flaky`, { runs: 10 }), `Flaky scan queued for ${r.name}`)}>
                      Scan flaky</button>
                  </div></td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {repos?.length === 0 && <p className="muted">No repositories yet.</p>}
      </div>
      <div className="card">
        <h2>Register a repository</h2>
        <div className="row">
          <input placeholder="https://github.com/owner/repo or a folder the workers can see" value={location}
            onChange={(e) => setLocation(e.target.value)} style={{ flex: 1 }} aria-label="Repository location" />
          <button className="primary" disabled={!location}
            onClick={() => act(() => post("/repos", { location }), "Registered")}>Register</button>
        </div>
        {msg && <p className="muted">{msg}</p>}
      </div>
    </main>
  );
}

// ---------------------------------------------------------------- one repo
export function Repo({ id }: { id: string }) {
  const { data: repo } = useApi<Json>(`/repos/${id}`);
  const { data: trends } = useApi<Json[]>(`/repos/${id}/trends`);
  const { data: runs } = useApi<Json[]>(`/runs?repo_id=${id}`, 10000);
  const { data: flaky } = useApi<Json[]>(`/repos/${id}/flaky`, 15000);
  return (
    <main>
      <div className="row"><a href="#/">← Repositories</a></div>
      <h1 style={{ margin: 0, fontSize: 22 }}>{repo?.name}</h1>
      <div className="card">
        <h2>Coverage and mutation score after each run</h2>
        {trends && trends.length >= 2 ? <TrendChart trends={trends} /> :
          <p className="muted">The trend appears after two finished runs{trends?.length === 1 ? " (one so far)" : ""}.</p>}
      </div>
      <div className="card">
        <h2>Runs</h2>
        {runs?.length === 0 ? <p className="muted">No runs yet: start one from the repositories page.</p> : <table>
          <thead><tr><th>Run</th><th>Status</th><th>Trigger</th><th className="num">Coverage</th>
            <th className="num">Mutation score</th><th className="num">Accepted</th><th className="num">Bugs</th><th>Started</th></tr></thead>
          <tbody>{(runs ?? []).map((r) => (
            <tr key={r.id}>
              <td><a href={`#/runs/${r.id}`}>{r.id}</a></td><td><Status value={r.status} />
                {r.stage !== r.status && <div className="muted">{r.stage}</div>}</td>
              <td>{r.trigger}</td>
              <td className="num">{r.metrics ? `${pct(r.metrics.coverage_before)} → ${pct(r.metrics.coverage_after)}` : "–"}</td>
              <td className="num">{r.metrics ? `${share(r.metrics.mutation_before)} → ${share(r.metrics.mutation_after)}` : "–"}</td>
              <td className="num">{r.metrics?.accepted ?? "–"}</td><td className="num">{r.metrics?.bugs ?? "–"}</td>
              <td>{when(r.started_at)}</td>
            </tr>))}
          </tbody>
        </table>}
      </div>
      <div className="card">
        <h2>Flaky tests</h2>
        {flaky?.length ? (
          <table>
            <thead><tr><th>Test</th><th>Status</th><th>Root cause</th><th className="num">Failed</th><th>Evidence and fix</th></tr></thead>
            <tbody>{flaky.map((f) => (
              <tr key={f.id}>
                <td><code>{f.test_id}</code></td><td><Status value={f.status} /></td><td>{f.root_cause}</td>
                <td className="num">{f.failures}/{f.runs}</td>
                <td>{f.polluter && <div>Fails after <code>{f.polluter}</code></div>}
                  {f.explanation && <div>{f.explanation}</div>}
                  {f.fix && <div><strong>Fix:</strong> {f.fix}</div>}
                  <details><summary className="muted">Evidence</summary><ul>{f.evidence.map((e: string) => <li key={e}>{e}</li>)}</ul></details>
                </td>
              </tr>))}
            </tbody>
          </table>
        ) : <p className="muted">No flaky tests found (run a scan from the repositories page).</p>}
      </div>
    </main>
  );
}

// ---------------------------------------------------------------- one run
export function Run({ id }: { id: string }) {
  const { data: run, reload } = useApi<Json>(`/runs/${id}`, 4000);
  const live = run?.status === "running";
  const { data: events } = useApi<Json>(`/runs/${id}/events`, live ? 2000 : undefined);
  const { data: targets } = useApi<Json[]>(`/runs/${id}/targets`, live ? 5000 : undefined);
  const { data: tests } = useApi<Json[]>(`/runs/${id}/tests`, live ? 5000 : undefined);
  const { data: bugs } = useApi<Json[]>(`/runs/${id}/bugs`, live ? 5000 : undefined);
  const { data: mutants } = useApi<Json[]>(`/runs/${id}/mutants`);
  const [filter, setFilter] = useState("accepted");
  const [msg, setMsg] = useState<string | null>(null);
  if (!run) return <main><p className="muted">Loading…</p></main>;
  const m = run.metrics;
  const act = async (path: string, ok: string) => {
    try { await post(path); setMsg(ok); reload(); } catch (e) { setMsg((e as Error).message); }
  };
  const survivors = (mutants ?? []).filter((x) => x.after === "survived");
  return (
    <main>
      <div className="row"><a href={`#/repos/${run.repo_id}`}>← {run.repo?.name}</a></div>
      <div className="row" style={{ justifyContent: "space-between" }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22 }}>Run {run.id}</h1>
          <div className="row muted"><Status value={run.status} />{run.stage !== run.status && <> · {run.stage}</>} · {run.trigger} · {when(run.started_at)}
            {run.commit_sha && <> · <code>{run.commit_sha.slice(0, 10)}</code></>}</div>
        </div>
        <div className="row">
          {(run.status === "paused" || run.status === "failed") &&
            <button onClick={() => act(`/runs/${id}/resume`, "Resume queued")}>Resume</button>}
          {run.status === "done" && (run.repo?.settings?.github
            ? <button className="primary" onClick={() => act(`/runs/${id}/approve`, "Pull request queued")}>Approve → open PR</button>
            : <button disabled title="Register the repo with GitHub settings to open pull requests">Approve → open PR</button>)}
          {run.status === "done" && <a href={`/runs/${id}/patch`} target="_blank" rel="noreferrer"><button>Patch</button></a>}
          {run.pr_url && <a href={run.pr_url} target="_blank" rel="noreferrer">Pull request ↗</a>}
        </div>
      </div>
      {run.error && <div className="card"><span className="error">{run.error}</span></div>}
      {msg && <p className="muted">{msg}</p>}
      {m && (
        <div className="tiles">
          <Tile label="Repo coverage (lines + branches)" before={pct(m.coverage_before)} after={pct(m.coverage_after)} />
          <Tile label="Mutation score (targeted functions)" before={share(m.mutation_before)} after={share(m.mutation_after)} />
          <Tile label="Tests accepted" after={String(m.accepted)} sub={`${m.rejected} rejected by the gates`} />
          <Tile label="Suspected bugs" after={String(m.bugs)} sub="each with a reproducing test" />
          <Tile label="Cloud LLM calls" after={String(run.llm?.cloud_calls ?? 0)}
            sub={`${run.llm?.local_calls ?? 0} local · ${run.llm?.cached_calls ?? 0} cached`} />
        </div>
      )}
      {(live || !m) && events && (
        <div className="card"><h2>Progress</h2>
          <div className="events">{events.lines.map((l: string, i: number) => <div key={i}>{l.slice(11, 19)} {l.slice(26)}</div>)}</div>
        </div>
      )}
      <div className="card">
        <h2>Targets</h2>
        <table>
          <thead><tr><th>Function</th><th className="num">Risk</th><th className="num">Lines covered</th>
            <th className="num">Branches covered</th><th className="num">Mutants killed</th><th>Why chosen</th></tr></thead>
          <tbody>{(targets ?? []).map((t) => {
            const x = t.metrics || {};
            const f = (a: number, b: number) => (b ? `${Math.round((a / b) * 100)}%` : "–");
            return (
              <tr key={t.id}>
                <td><code>{t.symbol}</code><div className="muted">{t.file}</div></td>
                <td className="num">{t.risk.toFixed(2)}</td>
                <td className="num">{t.status === "done" ? `${f(x.lines_before, x.lines_total)} → ${f(x.lines_after, x.lines_total)}` : "pending"}</td>
                <td className="num">{t.status === "done" ? `${f(x.branches_before, x.branches_total)} → ${f(x.branches_after, x.branches_total)}` : "–"}</td>
                <td className="num">{t.status === "done" ? `${x.mutants_killed_before} → ${x.mutants_killed_after} of ${x.mutants_total}` : "–"}</td>
                <td className="muted">{t.reasons.join("; ")}</td>
              </tr>
            );
          })}</tbody>
        </table>
      </div>
      {bugs && bugs.length > 0 && (
        <div className="card">
          <h2>Suspected bugs <span className="muted">(leads to check, not verdicts)</span></h2>
          {bugs.map((b) => (
            <div key={b.id} style={{ marginBottom: 14 }}>
              <div><Status value="suspected_bug" /> <code>{b.target_key.split("::").pop()}</code> · confidence {Math.round(b.confidence * 100)}%</div>
              <p>{b.explanation}</p>
              <div className="muted">Spec says: “{b.spec_quote}” · expected {b.expected} · actual {b.actual}</div>
              <Code code={b.repro_code} />
            </div>
          ))}
        </div>
      )}
      <div className="card">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>Generated tests</h2>
          <select value={filter} onChange={(e) => setFilter(e.target.value)} aria-label="Filter tests">
            <option value="accepted">Accepted</option><option value="rejected">Rejected</option><option value="">All</option>
          </select>
        </div>
        {(tests ?? []).filter((t) => !filter || t.status === filter).map((t) => (
          <details key={t.id} style={{ borderBottom: "1px solid var(--grid)", padding: "6px 0" }}>
            <summary><Status value={t.status} /> <code>{t.name}</code> <span className="muted">
              {t.status === "accepted"
                ? (t.gate_results.find((g: Json) => g.gate === "adds value")?.detail ?? "")
                : t.reason.slice(0, 140)}</span></summary>
            <ul>{t.gate_results.map((g: Json) => <li key={g.gate}>{g.passed ? "✓" : "✕"} {g.gate}{g.detail ? `: ${g.detail}` : ""}</li>)}</ul>
            {t.code && <Code code={t.code} />}
          </details>
        ))}
      </div>
      {survivors.length > 0 && (
        <div className="card">
          <h2>Mutants still alive <span className="muted">({survivors.length}: injected bugs no test catches yet)</span></h2>
          <ul>{survivors.slice(0, 40).map((x) => <li key={x.id}><code>{x.target_key.split("::").pop()}</code> {x.description}</li>)}</ul>
        </div>
      )}
    </main>
  );
}
