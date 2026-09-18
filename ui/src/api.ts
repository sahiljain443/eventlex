const API_BASE = import.meta.env.VITE_API_BASE || "";

// Token injection is late-bound to dodge a module cycle: auth.tsx imports
// api() (for /me) and registers its token getter here at module init.
let getToken: () => Promise<string | null> = async () => null;
export function setTokenGetter(fn: () => Promise<string | null>) {
  getToken = fn;
}

export async function api<T = any>(path: string, init?: RequestInit): Promise<T> {
  const token = await getToken();
  const r = await fetch(API_BASE + path, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(init?.headers || {}),
    },
  });
  if (!r.ok) throw new Error(`${r.status} ${await errorText(r)}`);
  return r.json();
}

/**
 * FastAPI-style handled errors are wrapped as {"detail": "…"}. Surface the
 * sentence, not the JSON; keep the status prefix because callers branch on it
 * (e.g. startsWith("409")). Non-string detail (validation arrays) and
 * non-JSON bodies pass through untouched.
 */
async function errorText(r: Response): Promise<string> {
  const text = await r.text();
  try {
    const j = JSON.parse(text);
    if (j && typeof j.detail === "string") return j.detail;
  } catch {
    /* not JSON */
  }
  return text;
}
