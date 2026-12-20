import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Json, api, toDate } from "./api";
import * as I from "./icons";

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

// ---------------------------------------------------------------- may the user start or change things (not a viewer)?
export const CanAct = createContext(true);
export const useCanAct = () => useContext(CanAct);

// ---------------------------------------------------------------- toasts
type Toast = { id: number; text: string; kind: "good" | "critical" };
const ToastCtx = createContext<(text: string, kind?: Toast["kind"]) => void>(() => {});
export const useToast = () => useContext(ToastCtx);

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [items, setItems] = useState<Toast[]>([]);
  const next = useRef(0);
  const dismiss = (id: number) => setItems((xs) => xs.filter((x) => x.id !== id));
  const notify = useCallback((text: string, kind: Toast["kind"] = "good") => {
    const id = ++next.current;
    setItems((xs) => [...xs.slice(-3), { id, text, kind }]);
    setTimeout(() => dismiss(id), kind === "critical" ? 8000 : 4000);
  }, []);
  return (
    <ToastCtx.Provider value={notify}>
      {children}
      <div className="toasts" role="status" aria-live="polite">
        {items.map((t) => (
          <div key={t.id} className={`toast ${t.kind}`}>
            <span className="ic">{t.kind === "good" ? <I.Check /> : <I.Alert />}</span>
            <span className="msg">{t.text}</span>
            <button onClick={() => dismiss(t.id)} aria-label="Dismiss"><I.X size={14} /></button>
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

// ---------------------------------------------------------------- button: shows a spinner while its action runs
type BtnProps = Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, "onClick"> & {
  variant?: "primary" | "ghost" | "default"; size?: "sm"; icon?: React.ReactNode; block?: boolean;
  onClick?: () => unknown | Promise<unknown>;
};
export function Button({ variant = "default", size, icon, block, onClick, children, disabled, ...rest }: BtnProps) {
  const [busy, setBusy] = useState(false);
  const click = async () => {
    if (!onClick) return;
    const r = onClick();
    if (r instanceof Promise) {
      setBusy(true);
      try { await r; } finally { setBusy(false); }
    }
  };
  const cls = ["btn", variant !== "default" && variant, size, block && "block"].filter(Boolean).join(" ");
  return (
    <button type="button" className={cls} onClick={click} disabled={disabled || busy} aria-busy={busy} {...rest}>
      {busy ? <span className="spinner" aria-hidden /> : icon}
      {children}
    </button>
  );
}

// ---------------------------------------------------------------- status: icon + label + tint, never color alone
const STATUS: Record<string, { tone: string; label: string; live?: boolean }> = {
  done: { tone: "good", label: "Done" },
  paused: { tone: "warning", label: "Paused" },
  failed: { tone: "critical", label: "Failed" },
  running: { tone: "info", label: "Running", live: true },
  queued: { tone: "neutral", label: "Queued", live: true },
  accepted: { tone: "good", label: "Accepted" },
  rejected: { tone: "neutral", label: "Rejected" },
  suspected_bug: { tone: "critical", label: "Suspected bug" },
  flaky: { tone: "warning", label: "Flaky" },
  fixed: { tone: "good", label: "Fixed" },
  stable: { tone: "good", label: "Stable" },
};

export function Status({ value }: { value: string }) {
  const s = STATUS[value] ?? { tone: "neutral", label: value.replace(/_/g, " ") };
  return (
    <span className={`pill ${s.tone}${s.live ? " live" : ""}`}>
      <span className="dot" aria-hidden />{s.label}
    </span>
  );
}

// ---------------------------------------------------------------- page header
export function PageHeader({ crumbs, title, subtitle, actions }: {
  crumbs?: { href: string; label: string }[]; title: React.ReactNode; subtitle?: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <div className="page-head">
      <div style={{ minWidth: 0 }}>
        {crumbs && (
          <nav className="crumbs" aria-label="Breadcrumb">
            {crumbs.map((c, i) => (
              <span key={c.href} className="row" style={{ gap: 6 }}>
                {i === 0 && <I.ArrowLeft size={13} />}
                <a href={c.href}>{c.label}</a>
                {i < crumbs.length - 1 && <I.Chevron size={12} />}
              </span>
            ))}
          </nav>
        )}
        <h1>{title}</h1>
        {subtitle && <div className="subtitle">{subtitle}</div>}
      </div>
      {actions && <div className="actions">{actions}</div>}
    </div>
  );
}

export function Card({ title, hint, action, flush, children }: {
  title?: React.ReactNode; hint?: React.ReactNode; action?: React.ReactNode; flush?: boolean; children: React.ReactNode;
}) {
  return (
    <section className="card">
      {title && (
        <div className="card-head">
          <div><h2>{title}</h2>{hint && <div className="hint">{hint}</div>}</div>
          {action}
        </div>
      )}
      <div className={`card-body${flush ? " flush" : ""}`}>{children}</div>
    </section>
  );
}

// ---------------------------------------------------------------- stat tile with change badge
export function Tile({ label, icon, value, from, delta, sub }: {
  label: string; icon?: React.ReactNode; value: string; from?: string; delta?: { value: number; unit: string } | null;
  sub?: React.ReactNode;
}) {
  return (
    <div className="tile">
      <div className="top"><span className="label">{label}</span>{icon && <span className="icon">{icon}</span>}</div>
      <div className="value">{value}{from !== undefined && <span className="from"> from {from}</span>}</div>
      {(delta || sub) && (
        <div className="sub">
          {delta && <Delta {...delta} />}
          {sub}
        </div>
      )}
    </div>
  );
}

export function Delta({ value, unit }: { value: number; unit: string }) {
  const r = Math.round(value * 10) / 10;
  const cls = r > 0 ? "" : r < 0 ? " down" : " flat";
  return <span className={`delta${cls}`}>{r > 0 ? "▲ +" : r < 0 ? "▼ " : ""}{r}{unit}</span>;
}

// ---------------------------------------------------------------- before -> after meter (0-100)
export function Meter({ before, after, format }: { before?: number | null; after?: number | null; format: (v: number) => string }) {
  if (after == null) return <span className="faint">–</span>;
  const b = Math.max(0, Math.min(100, before ?? 0));
  const a = Math.max(0, Math.min(100, after));
  return (
    <span className="meter" title={`${before == null ? "–" : format(before)} before, ${format(after)} after`}>
      <span className="nums">
        <span className="before">{before == null ? "–" : format(before)}</span>
        <span className="after">{format(after)}</span>
      </span>
      <span className="bar" aria-hidden>
        <span className="gain" style={{ width: `${a}%` }} />
        <span className="base" style={{ width: `${Math.min(a, b)}%` }} />
      </span>
    </span>
  );
}

// ---------------------------------------------------------------- empty state, skeleton, banner
export function Empty({ icon, title, children, action }: {
  icon: React.ReactNode; title: string; children?: React.ReactNode; action?: React.ReactNode;
}) {
  return (
    <div className="empty">
      <div className="icon">{icon}</div>
      <h3>{title}</h3>
      {children && <p>{children}</p>}
      {action && <div style={{ marginTop: 8 }}>{action}</div>}
    </div>
  );
}

export function Skeleton({ rows = 3, height = 18 }: { rows?: number; height?: number }) {
  return (
    <div style={{ display: "grid", gap: 12, padding: "4px 0" }} aria-busy aria-label="Loading">
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="skeleton" style={{ height, width: `${92 - i * 11}%` }} />
      ))}
    </div>
  );
}

export function ErrorBanner({ title, children }: { title: string; children?: React.ReactNode }) {
  return (
    <div className="banner critical" role="alert">
      <I.Alert size={18} />
      <div className="body"><strong>{title}</strong>{children}</div>
    </div>
  );
}

// ---------------------------------------------------------------- code with copy button
export function Code({ code }: { code: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch { /* clipboard blocked: the text is still selectable */ }
  };
  return (
    <div className="code">
      <pre><code>{code}</code></pre>
      <button className="btn sm copy" onClick={copy} aria-label="Copy code">
        {copied ? <><I.Check size={14} /> Copied</> : <><I.Copy size={14} /> Copy</>}
      </button>
    </div>
  );
}

// ---------------------------------------------------------------- segmented control with counts
export function Segmented<T extends string>({ value, onChange, options, label }: {
  value: T; onChange: (v: T) => void; options: { value: T; label: string; count?: number }[]; label: string;
}) {
  return (
    <div className="segmented" role="tablist" aria-label={label}>
      {options.map((o) => (
        <button key={o.value} role="tab" aria-selected={value === o.value} className={value === o.value ? "on" : ""}
          onClick={() => onChange(o.value)}>
          {o.label}{o.count !== undefined && <span className="count">{o.count}</span>}
        </button>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------- dialog
export function Dialog({ title, description, onClose, children, footer }: {
  title: string; description?: string; onClose: () => void; children: React.ReactNode; footer: React.ReactNode;
}) {
  useEffect(() => {
    const on = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [onClose]);
  return (
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="dialog" role="dialog" aria-modal aria-labelledby="dialog-title">
        <header><h2 id="dialog-title">{title}</h2>{description && <p>{description}</p>}</header>
        <div className="content">{children}</div>
        <footer>{footer}</footer>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- run progress: prepare -> baseline -> targets -> done
export function RunSteps({ status, stage }: { status: string; stage: string }) {
  const m = /^target (\d+)\/(\d+)/.exec(stage);
  const order = ["prepare", "baseline", "targets", "done"];
  const idx = status === "done" ? 4 : m ? 2 : Math.max(0, order.indexOf(stage));
  const names = ["Prepare", "Baseline", m ? `Targets ${m[1]} of ${m[2]}` : "Targets", "Report"];
  return (
    <div className="steps">
      {names.map((n, i) => {
        const done = i < idx;
        const current = i === idx;
        let width = done ? 100 : 0;
        if (current && i === 2 && m) width = ((Number(m[1]) - 1) / Number(m[2])) * 100 + 4;
        else if (current) width = 35;
        return (
          <div key={n} className={`step${done ? " done" : ""}${current ? " current" : ""}`}>
            <div className="bar"><span style={{ width: `${width}%` }} /></div>
            <div className="name">{done ? "✓ " : ""}{n}</div>
          </div>
        );
      })}
    </div>
  );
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
  const [view, setView] = useState<"chart" | "table">("chart");
  const data = trends.map((t, i) => ({
    label: `#${i + 1}`,
    run: t.run_id,
    date: toDate(t.started_at).toLocaleDateString(),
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
    <div style={{ display: "grid", gap: 10 }}>
      <div className="row" style={{ justifyContent: "space-between" }}>
        <div className="legend">
          {SERIES.map((s) => (
            <span key={s.key}><span className="sw" style={{ background: s.color }} />{s.name}</span>
          ))}
        </div>
        <Segmented label="Trend view" value={view} onChange={setView}
          options={[{ value: "chart", label: "Chart" }, { value: "table", label: "Table" }]} />
      </div>
      {view === "table" ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>Run</th><th>Date</th><th className="num">Coverage</th><th className="num">Mutation score</th></tr></thead>
            <tbody>{data.map((d) => (
              <tr key={d.run}><td><a href={`#/runs/${d.run}`}>{d.run}</a></td><td>{d.date}</td>
                <td className="num">{d.coverage}%</td><td className="num">{d.mutation}%</td></tr>
            ))}</tbody>
          </table>
        </div>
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
