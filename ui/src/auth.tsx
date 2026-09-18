/**
 * Pluggable auth context for eventlex.
 *
 * VITE_AUTH_MODE selects one of three strategies:
 *   - "none"   (default) — no Authorization header; the API is assumed to be
 *              running open (e.g. local dev). useCan() treats everyone as admin.
 *   - "apikey" — a static bearer token read from localStorage, sent as
 *              `Authorization: Bearer <key>`. Prompted once if absent.
 *   - "oidc"   — generic OpenID Connect Authorization Code + PKCE flow via
 *              oauth4webapi. Needs VITE_OIDC_AUTHORITY + VITE_OIDC_CLIENT_ID.
 *
 * Identity/role comes from GET /me → {email, role}. Roles are ranked
 * viewer < analyst < admin; useCan(role) checks the caller's rank is at
 * least that of the requested role.
 */
import React, { createContext, useContext, useEffect, useRef, useState } from "react";
import * as oauth from "oauth4webapi";
import { api, setTokenGetter } from "./api";

export type Role = "viewer" | "analyst" | "admin";
const ROLE_RANK: Record<Role, number> = { viewer: 0, analyst: 1, admin: 2 };

export type Me = { email: string; role: Role | null };

type AuthMode = "none" | "apikey" | "oidc";
const AUTH_MODE = String(import.meta.env.VITE_AUTH_MODE ?? "none").toLowerCase() as AuthMode;

type AuthState = {
  me: Me | null;
  phase: "loading" | "ready" | "error";
  /** true when GET /me could not be reached/parsed at all (not just "no role"). */
  meUnavailable: boolean;
  logout: () => void;
};

const AuthCtx = createContext<AuthState>({ me: null, phase: "loading", meUnavailable: false, logout: () => {} });
export const useAuth = () => useContext(AuthCtx);

/** Role gate for the UI. The server enforces regardless — this only hides
 * controls. When /me is unreachable, "none" mode assumes admin (no real
 * auth backend to defer to); other modes fail safe to viewer. */
export function useCan(role: Role): boolean {
  const { me, meUnavailable } = useAuth();
  if (meUnavailable) return AUTH_MODE === "none";
  const rank = me?.role ? ROLE_RANK[me.role] : -1;
  return rank >= ROLE_RANK[role];
}

/* ---------------- apikey mode ---------------- */
const API_KEY_STORAGE = "eventlex_api_key";
function getApiKey(): string | null {
  let key = localStorage.getItem(API_KEY_STORAGE);
  if (!key) {
    key = window.prompt("Enter your eventlex API key:");
    if (key) localStorage.setItem(API_KEY_STORAGE, key);
  }
  return key || null;
}

/* ---------------- oidc mode (Authorization Code + PKCE) ---------------- */
const OIDC_AUTHORITY = String(import.meta.env.VITE_OIDC_AUTHORITY ?? "");
const OIDC_CLIENT_ID = String(import.meta.env.VITE_OIDC_CLIENT_ID ?? "");
const REDIRECT_URI = `${window.location.origin}/login/callback`;
const TOKENS_KEY = "eventlex_oidc_tokens";

const oidcClient: oauth.Client = { client_id: OIDC_CLIENT_ID };
const clientAuth = oauth.None();

type StoredTokens = { access_token: string; refresh_token?: string; expires_at: number };

const loadTokens = (): StoredTokens | null => {
  try {
    const raw = sessionStorage.getItem(TOKENS_KEY);
    return raw ? (JSON.parse(raw) as StoredTokens) : null;
  } catch {
    return null;
  }
};
const saveTokens = (t: StoredTokens) => sessionStorage.setItem(TOKENS_KEY, JSON.stringify(t));
const clearTokens = () => sessionStorage.removeItem(TOKENS_KEY);

let asCache: oauth.AuthorizationServer | null = null;
async function authServer(): Promise<oauth.AuthorizationServer> {
  if (asCache) return asCache;
  const issuer = new URL(OIDC_AUTHORITY);
  const response = await oauth.discoveryRequest(issuer, { algorithm: "oidc" });
  asCache = await oauth.processDiscoveryResponse(issuer, response);
  return asCache;
}

async function startOidcLogin(): Promise<void> {
  const as = await authServer();
  const code_verifier = oauth.generateRandomCodeVerifier();
  const code_challenge = await oauth.calculatePKCECodeChallenge(code_verifier);
  const state = oauth.generateRandomState();
  sessionStorage.setItem("eventlex_oidc_verifier", code_verifier);
  sessionStorage.setItem("eventlex_oidc_state", state);
  sessionStorage.setItem("eventlex_oidc_return_to", window.location.pathname);
  const url = new URL(as.authorization_endpoint!);
  url.searchParams.set("client_id", OIDC_CLIENT_ID);
  url.searchParams.set("redirect_uri", REDIRECT_URI);
  url.searchParams.set("response_type", "code");
  url.searchParams.set("scope", "openid profile email");
  url.searchParams.set("code_challenge", code_challenge);
  url.searchParams.set("code_challenge_method", "S256");
  url.searchParams.set("state", state);
  window.location.assign(url.toString());
}

async function refreshOidcToken(t: StoredTokens): Promise<StoredTokens | null> {
  if (!t.refresh_token) return null;
  try {
    const as = await authServer();
    const response = await oauth.refreshTokenGrantRequest(as, oidcClient, clientAuth, t.refresh_token);
    const result = await oauth.processRefreshTokenResponse(as, oidcClient, response);
    const next: StoredTokens = {
      access_token: result.access_token,
      refresh_token: result.refresh_token ?? t.refresh_token,
      expires_at: Date.now() + (result.expires_in ?? 300) * 1000,
    };
    saveTokens(next);
    return next;
  } catch {
    return null;
  }
}

/** Get a currently-valid access token (refreshing if needed); null when unauthenticated. */
export async function getAccessToken(): Promise<string | null> {
  if (AUTH_MODE === "apikey") return getApiKey();
  if (AUTH_MODE !== "oidc") return null;
  let t = loadTokens();
  if (!t) return null;
  if (t.expires_at - 15_000 < Date.now()) t = await refreshOidcToken(t);
  return t?.access_token ?? null;
}
setTokenGetter(getAccessToken);

/** Route target for the OIDC redirect: exchanges ?code= then bounces back. */
export function LoginCallback() {
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    (async () => {
      try {
        const as = await authServer();
        const expectedState = sessionStorage.getItem("eventlex_oidc_state") ?? undefined;
        const verifier = sessionStorage.getItem("eventlex_oidc_verifier") ?? "";
        const returnTo = sessionStorage.getItem("eventlex_oidc_return_to") || "/";
        const params = oauth.validateAuthResponse(as, oidcClient, new URL(window.location.href), expectedState);
        const response = await oauth.authorizationCodeGrantRequest(as, oidcClient, clientAuth, params, REDIRECT_URI, verifier);
        const result = await oauth.processAuthorizationCodeResponse(as, oidcClient, response);
        saveTokens({
          access_token: result.access_token,
          refresh_token: result.refresh_token,
          expires_at: Date.now() + (result.expires_in ?? 300) * 1000,
        });
        sessionStorage.removeItem("eventlex_oidc_verifier");
        sessionStorage.removeItem("eventlex_oidc_state");
        sessionStorage.removeItem("eventlex_oidc_return_to");
        window.location.replace(returnTo);
      } catch (e) {
        setError(String((e as Error)?.message ?? e));
      }
    })();
  }, []);
  if (error) {
    return (
      <div style={{ display: "grid", placeItems: "center", height: "100vh", textAlign: "center" }}>
        <div>
          <h2>Sign-in failed</h2>
          <p style={{ opacity: 0.7 }}>{error}</p>
        </div>
      </div>
    );
  }
  return <div style={{ display: "grid", placeItems: "center", height: "100vh" }}>Completing sign-in…</div>;
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<AuthState>({ me: null, phase: "loading", meUnavailable: false, logout: () => {} });
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    (async () => {
      if (AUTH_MODE === "oidc" && !loadTokens()) {
        await startOidcLogin();
        return; // navigating away to the authorization endpoint
      }
      const logout = () => {
        if (AUTH_MODE === "oidc") clearTokens();
        if (AUTH_MODE === "apikey") localStorage.removeItem(API_KEY_STORAGE);
        window.location.reload();
      };
      try {
        const me = await api<Me>("/me");
        setState({ me, phase: "ready", meUnavailable: false, logout });
      } catch {
        setState({ me: null, phase: "ready", meUnavailable: true, logout });
      }
    })();
  }, []);

  if (state.phase === "loading") {
    return <div style={{ display: "grid", placeItems: "center", height: "100vh" }}>Signing in…</div>;
  }
  return <AuthCtx.Provider value={state}>{children}</AuthCtx.Provider>;
}
