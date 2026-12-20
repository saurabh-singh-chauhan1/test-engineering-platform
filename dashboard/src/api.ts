// Thin API client. The token (JWT or API key) lives in sessionStorage; a 401 sends the user to the sign-in form.
export type Json = Record<string, any>;

const KEY = "testeng.token";
export const token = {
  get: () => sessionStorage.getItem(KEY),
  set: (t: string) => sessionStorage.setItem(KEY, t),
  clear: () => sessionStorage.removeItem(KEY),
};

export class Unauthorized extends Error {}

// Static demo build (VITE_STATIC=1): no server; every GET is a JSON file exported next to the page, nothing can change.
export const STATIC = import.meta.env.VITE_STATIC === "1";
export const SOURCE_URL = import.meta.env.VITE_SOURCE_URL || "";
export const staticFile = (path: string, ext = "json") =>
  `api/${path.replace(/^\//, "").replace(/[?&=]/g, "_")}.${ext}`;
export const patchUrl = (runId: string) => (STATIC ? staticFile(`/runs/${runId}/patch`, "txt") : `/runs/${runId}/patch`);

async function fromStatic<T>(path: string, init: RequestInit): Promise<T> {
  if (init.method && init.method !== "GET") throw new Error("This is a read-only demo: run the platform yourself to start runs.");
  if (path === "/me") return { id: -1, name: "guest", role: "viewer" } as T;
  const res = await fetch(staticFile(path));
  if (!res.ok) throw new Error("Not part of the demo data.");
  return res.json() as Promise<T>;
}

export async function api<T = any>(path: string, init: RequestInit = {}): Promise<T> {
  if (STATIC) return fromStatic<T>(path, init);
  const t = token.get();
  const res = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(t ? { Authorization: `Bearer ${t}` } : {}),
      ...(init.headers || {}) },
  });
  if (res.status === 401) {
    token.clear();
    throw new Unauthorized();
  }
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail ?? detail; } catch { /* plain text */ }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  const type = res.headers.get("content-type") || "";
  return (type.includes("json") ? res.json() : res.text()) as Promise<T>;
}

export const post = <T = any>(path: string, body: unknown = {}) =>
  api<T>(path, { method: "POST", body: JSON.stringify(body) });

export const pct = (v: number | null | undefined, digits = 1) =>
  v == null ? "–" : `${v.toFixed(digits)}%`;
export const share = (v: number | null | undefined) => (v == null ? "–" : `${Math.round(v * 100)}%`);
// The API stores UTC without a zone ("2026-12-19T11:01:08"); without the Z a browser would read it as local time.
export const toDate = (s: string) => new Date(/(Z|[+-]\d\d:?\d\d)$/i.test(s) ? s : s + "Z");
export const when = (s: string) => toDate(s).toLocaleString();
export function ago(s: string) {
  const sec = (Date.now() - toDate(s).getTime()) / 1000;
  if (sec < 60) return "just now";
  const units: [number, string][] = [[60, "minute"], [3600, "hour"], [86400, "day"], [604800, "week"]];
  let pick = units[0];
  for (const u of units) if (sec >= u[0]) pick = u;
  const n = Math.floor(sec / pick[0]);
  return n > 4 && pick[1] === "week" ? toDate(s).toLocaleDateString() : `${n} ${pick[1]}${n === 1 ? "" : "s"} ago`;
}
