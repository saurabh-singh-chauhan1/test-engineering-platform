// Thin API client. The token (JWT or API key) lives in sessionStorage; a 401 sends the user to the sign-in form.
export type Json = Record<string, any>;

const KEY = "testeng.token";
export const token = {
  get: () => sessionStorage.getItem(KEY),
  set: (t: string) => sessionStorage.setItem(KEY, t),
  clear: () => sessionStorage.removeItem(KEY),
};

export class Unauthorized extends Error {}

export async function api<T = any>(path: string, init: RequestInit = {}): Promise<T> {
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
export const when = (s: string) => new Date(s).toLocaleString();
