import { useCallback, useEffect, useState } from "react";
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Json, api } from "./api";

// ---------------------------------------------------------------- data loading
export function useApi<T = any>(path: string | null, pollMs?: number) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    if (!path) return;
    try {
      setData(await api<T>(path));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [path]);
  useEffect(() => {
    load();
    if (!pollMs) return;
    const id = setInterval(load, pollMs);
    return () => clearInterval(id);
  }, [load, pollMs]);
  return { data, error, reload: load };
}

// ---------------------------------------------------------------- status: icon + label, never color alone
const STATUS: Record<string, { color: string; icon: string; label: string }> = {
  done: { color: "var(--good)", icon: "✓", label: "Done" },
  paused: { color: "var(--warning)", icon: "⏸", label: "Paused" },
  failed: { color: "var(--critical)", icon: "✕", label: "Failed" },
  running: { color: "var(--text-secondary)", icon: "⟳", label: "Running" },
  accepted: { color: "var(--good)", icon: "✓", label: "Accepted" },
  rejected: { color: "var(--text-secondary)", icon: "–", label: "Rejected" },
  suspected_bug: { color: "var(--critical)", icon: "!", label: "Suspected bug" },
  flaky: { color: "var(--warning)", icon: "≈", label: "Flaky" },
  fixed: { color: "var(--good)", icon: "✓", label: "Fixed" },
};

export function Status({ value }: { value: string }) {
  const s = STATUS[value] ?? { color: "var(--text-secondary)", icon: "·", label: value };
  return (
    <span className="status">
      <span className="dot" style={{ background: s.color }} aria-hidden />
      <span aria-hidden>{s.icon}</span>
      {s.label}
    </span>
  );
}

// ---------------------------------------------------------------- stat tile: before -> after
export function Tile({ label, before, after, sub }: { label: string; before?: string; after: string; sub?: string }) {
  return (
    <div className="tile">
      <div className="label">{label}</div>
      <div className="value">
        {before !== undefined && <span className="muted" style={{ fontSize: 16, fontWeight: 500 }}>{before} → </span>}
        {after}
      </div>
      {sub && <div className="sub">{sub}</div>}
    </div>
  );
}

export function Code({ code }: { code: string }) {
  return <pre><code>{code}</code></pre>;
}

// ---------------------------------------------------------------- trend chart
// Two measures in the same unit (percent) on ONE 0-100 axis: coverage and mutation score after each run.
// Slots 1 and 2 of the validated palette; light-mode orange is below 3:1, so the relief rule applies:
// every line is direct-labelled at its end, and a table view is one click away.
const SERIES = [
  { key: "coverage", name: "Coverage", color: "var(--series-1)" },
  { key: "mutation", name: "Mutation score", color: "var(--series-2)" },
] as const;

export function TrendChart({ trends }: { trends: Json[] }) {
  const [asTable, setAsTable] = useState(false);
  const data = trends.map((t, i) => ({
    label: `#${i + 1}`,
    run: t.run_id,
    date: new Date(t.started_at).toLocaleDateString(),
    coverage: Number(t.coverage_after?.toFixed(1)),
    mutation: Math.round((t.mutation_after ?? 0) * 100),
  }));
  const last = data.length - 1;
  const endLabel = (name: string) => (p: any) => {
    if (p.index !== last) return <g />;
    return (
      <text x={p.x + 8} y={p.y + 4} fill="var(--text-primary)" fontSize={12}>
        {name} {p.value}%
      </text>
    );
  };
  return (
    <div>
      <div className="row" style={{ justifyContent: "space-between" }}>
        <div className="legend">
          {SERIES.map((s) => (
            <span key={s.key}><span className="sw" style={{ background: s.color }} />{s.name}</span>
          ))}
        </div>
        <button onClick={() => setAsTable(!asTable)}>{asTable ? "Show chart" : "Show table"}</button>
      </div>
      {asTable ? (
        <table>
          <thead><tr><th>Run</th><th>Date</th><th className="num">Coverage</th><th className="num">Mutation score</th></tr></thead>
          <tbody>{data.map((d) => (
            <tr key={d.run}><td><a href={`#/runs/${d.run}`}>{d.run}</a></td><td>{d.date}</td>
              <td className="num">{d.coverage}%</td><td className="num">{d.mutation}%</td></tr>
          ))}</tbody>
        </table>
      ) : (
        <ResponsiveContainer width="100%" height={260}>
          <LineChart data={data} margin={{ top: 12, right: 130, bottom: 4, left: 0 }}>
            <CartesianGrid stroke="var(--grid)" vertical={false} />
            <XAxis dataKey="label" stroke="var(--axis)" tick={{ fill: "var(--text-secondary)", fontSize: 12 }}
              tickLine={false} />
            <YAxis domain={[0, 100]} ticks={[0, 25, 50, 75, 100]} unit="%" stroke="var(--axis)" width={44}
              tick={{ fill: "var(--text-secondary)", fontSize: 12 }} tickLine={false} axisLine={false} />
            <Tooltip cursor={{ stroke: "var(--axis)", strokeWidth: 1 }} content={<TrendTooltip />} />
            {SERIES.map((s) => (
              <Line key={s.key} type="linear" dataKey={s.key} name={s.name} stroke={s.color} strokeWidth={2}
                dot={{ r: 4, fill: s.color, stroke: "var(--surface-1)", strokeWidth: 2 }}
                activeDot={{ r: 6, stroke: "var(--surface-1)", strokeWidth: 2 }} isAnimationActive={false}
                label={endLabel(s.name)} />
            ))}
          </LineChart>
        </ResponsiveContainer>
      )}
    </div>
  );
}

function TrendTooltip({ active, payload }: any) {
  if (!active || !payload?.length) return null;
  const p = payload[0].payload;
  return (
    <div className="tooltip">
      <div style={{ marginBottom: 4 }}><strong>{p.run}</strong> <span className="muted">{p.date}</span></div>
      {SERIES.map((s) => (
        <div key={s.key}><span className="sw" style={{ background: s.color }} />{s.name}: <strong>{p[s.key]}%</strong></div>
      ))}
    </div>
  );
}
