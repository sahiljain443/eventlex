# eventlex UI

Standalone Vite + React + TypeScript app: the ontology overview (hub-and-spoke
map), the review & configuration docket, and the per-asset admin page.

## Run

```sh
cd ui
npm install
VITE_API_BASE=http://127.0.0.1:8080 npm run dev
```

`VITE_API_BASE` is prepended to every API call (see `src/api.ts`); leave it
unset to call the API at the same origin the UI is served from.

## Auth modes

Set `VITE_AUTH_MODE` (default `none`):

- `none` — no `Authorization` header is sent. `useCan()` treats everyone as
  admin (there's no real auth backend to defer to).
- `apikey` — a static bearer token, read from `localStorage.eventlex_api_key`
  and sent as `Authorization: Bearer <key>`. You'll be prompted once if it's
  not already set.
- `oidc` — generic OpenID Connect Authorization Code + PKCE flow (via
  `oauth4webapi`). Requires:
  - `VITE_OIDC_AUTHORITY` — the issuer URL (OIDC discovery document lives at
    `<authority>/.well-known/openid-configuration`)
  - `VITE_OIDC_CLIENT_ID` — a public client id (no secret; PKCE only)

  The app redirects to the authorization server if no session is found, and
  exchanges the code at `/login/callback` (register this as a redirect URI on
  the OIDC client).

Identity and role come from `GET /me` → `{email, role}`. Roles rank
`viewer < analyst < admin`; `useCan(role)` checks the signed-in user's rank is
at least that of the role passed in. If `/me` is unreachable, `none` mode
still assumes admin; `apikey`/`oidc` mode fails safe to viewer.

## Build

```sh
npm run build   # tsc -b && vite build, output in dist/
npm run preview # serve the production build locally
```

`node_modules/` and `dist/` are gitignored — do not commit either.
