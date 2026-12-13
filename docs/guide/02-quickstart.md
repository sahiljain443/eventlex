# 2. Quickstart (demo mode, no cloud account)

Ten minutes, nothing leaves your machine. You need Docker (or Podman with compose) — or a local
Postgres 14+ and Python 3.12 for the manual path.

## With docker compose

```bash
git clone https://github.com/sahiljain443/eventlex.git && cd eventlex
docker compose -f deploy/docker-compose.yml up --build
```

The `migrate` service applies the schema, runs `eventlex bootstrap` (realms, class catalog, scope
registry) and loads seven days of synthetic identity-provider and cloud-audit events into
`demo.events`. Then open <http://localhost:8088> and paste the API key `demo-admin-key`
(override with `EVENTLEX_API_KEY=… docker compose …`).

Walk the loop from another shell:

```bash
alias ex='docker compose -f deploy/docker-compose.yml exec api eventlex'
ex discovery census                      # inventory: three assets found
ex discovery knowledge_import            # cited vendor facts probed live against your events
ex discovery profile                     # shapes, coverage, measurements (proposals empty with the null provider)
ex discovery reverify                    # nothing has drifted yet
```

In the UI: **Review** shows the docket. Under the default `structural` policy the imported facts are
waiting for you — approve a few for `postgres_json:idp_okta` (or inspect and approve them from the CLI
with `ex proposals list --asset postgres_json:idp_okta` and `ex proposals resolve --verdict approve --by you@example.com <id>`).
**Overview** now draws them on the wheel.

Run the sample consumer to see what an application gets — and pin it to the published release:

```bash
docker compose -f deploy/docker-compose.yml exec api \
  python examples/sample_consumer/consumer.py "MFA factor changes from a new country" postgres_json:idp_okta
```

Then break something and watch drift appear (targeting `idp_okta` explicitly so you do not have to
wait for the 24-hour re-verification cadence; two consecutive drifted sweeps cross `STREAK_TO_FLAG`):

```bash
docker compose -f deploy/docker-compose.yml exec db psql -U eventlex -c \
  "UPDATE demo.events SET raw = raw - 'client' WHERE source_name = 'idp_okta' AND event_time > now() - interval '2 days'"
ex discovery reverify --json '{"asset_id":"postgres_json:idp_okta"}'   # sweep 1 -> asset enters suspect mode
ex discovery reverify --json '{"asset_id":"postgres_json:idp_okta"}'   # sweep 2 -> drift proposal raised + consumer pin stamped
```

Re-run the sample consumer (or check **Review → Drift** in the UI): `drift flags` now reports the
drifted pin and the docket holds a `reverify_drift` proposal with **Keep mapping / Retire mapping**.

To run the background interval scheduler alongside the API and UI, start compose with
`docker compose -f deploy/docker-compose.yml --profile scheduler up -d`.

## Manual path

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
export DATABASE_URL=postgresql://postgres@127.0.0.1:5432/eventlex     # any Postgres 14+ with pgcrypto
export EVENTLEX_SOURCES=postgres_json
eventlex db upgrade && eventlex bootstrap && eventlex demo load
eventlex discovery census && eventlex discovery knowledge_import && eventlex discovery profile
EVENTLEX_AUTH_MODE=none eventlex api serve            # http://127.0.0.1:8080 (loopback only in this mode)
cd ui && npm ci && VITE_API_BASE=http://127.0.0.1:8080 VITE_AUTH_MODE=none npm run dev
```

## With a model

```bash
export EVENTLEX_LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=...
eventlex discovery profile
```

The proposer now reads each asset's redacted profile and proposes bindings for the event shapes the
catalog covers; validation probes every proposal live before it can reach the docket.

## Next

- Chapter 3 to connect Splunk or Datadog and register the scopes that matter.
- Chapter 8 to wire your own application to the resolver.
