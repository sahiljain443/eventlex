# 10. Operating

## Deployment shapes

- **docker compose** (`deploy/docker-compose.yml`): Postgres, API, UI (nginx proxying the API under
  the same origin), scheduler. Reference and demo.
- **Kubernetes**: run the API image as a Deployment, the UI image as a Deployment, and one CronJob per
  discovery action calling `eventlex discovery <action>`; Postgres managed or your own.
- **Serverless**: wrap `eventlex.discovery.runner.run_action` in your function handler; the API image
  runs behind any ASGI-compatible adapter.
- **Library only**: `pip install eventlex`, use `eventlex.resolver` from your application, run
  discovery from your existing scheduler.

## Configuration reference

| variable | purpose |
|---|---|
| `DATABASE_URL` | Postgres DSN (`postgresql://user:pass@host:5432/db?sslmode=require`) |
| `EVENTLEX_DB_POOL_MIN` / `_MAX` / `EVENTLEX_DB_TIMEOUT_S` | pool sizing, per-statement ceiling |
| `EVENTLEX_SOURCES` | comma list of adapter keys to register (`splunk,datadog,postgres_json`) |
| `EVENTLEX_SPLUNK_*`, `EVENTLEX_DATADOG_*`, `EVENTLEX_PGJSON_*` | adapter credentials (chapter 3) |
| `EVENTLEX_SCOPES_DIR` | scope registry YAMLs |
| `EVENTLEX_CATALOG_DIR` | catalog overrides (chapter 9) |
| `EVENTLEX_MAPPINGS_DIR`, `EVENTLEX_KNOWLEDGE_DIR` | curated mappings, knowledge corpus (chapter 5) |
| `EVENTLEX_LLM_PROVIDER` / `_MODEL` / `EVENTLEX_LLM_USAGE_SINK` | model provider (chapter 4) |
| `EVENTLEX_PROPOSER_DOMAIN_HINT` | what the proposer should value most |
| `EVENTLEX_AUTO_PUBLISH_POLICY` / `_FLOOR` / `_COVERAGE_FLOOR` | trust policy (trust model) |
| `EVENTLEX_OUTCOME_SOURCE` | `null` or `package.module:Class` implementing `OutcomeSource` |
| `EVENTLEX_AUTH_MODE` | `none` (loopback only) · `apikey` · `oidc` |
| `EVENTLEX_API_BIND` | bind address; `none` mode refuses non-loopback |
| `EVENTLEX_API_KEYS` | `key:role:email,...` for `apikey` mode |
| `EVENTLEX_OIDC_ISSUER` / `_AUDIENCE` / `_JWKS_URL` / `_ROLE_CLAIM` / `_DEFAULT_ROLE` | `oidc` mode |
| `EVENTLEX_API_CORS_ORIGINS` | allowed browser origins (empty = none) |
| `EVENTLEX_TRUST_PROXY` | honour `X-Forwarded-For` for audit client addresses |
| `EVENTLEX_RESOLVER_DISAMBIGUATION` / `_VALIDATION` / `_SOURCE_SELECTION` | resolver facets (default on) |
| `EVENTLEX_CENSUS_MAX_NEW_ASSETS_PER_RUN`, `EVENTLEX_PROFILE_MAX_ASSETS_PER_RUN`, `EVENTLEX_PROFILE_PRIORITY_PER_RUN`, `EVENTLEX_REPROFILE_AFTER_DAYS`, `EVENTLEX_PROFILE_CONCURRENCY`, `EVENTLEX_REVERIFY_MAX_ASSETS` | caps (chapter 6) |
| `EVENTLEX_NORMALIZER_BINDINGS_ENABLED` | let `eventlex.normalize` prefer published bindings over mapping files |
| `LOG_LEVEL` | logger level |

## Auth modes

- `none` — every request is a local admin. The app refuses to start unless it binds to loopback.
- `apikey` — `Authorization: Bearer <key>`; keys carry a role and an identity for the audit log.
- `oidc` — RS256 JWTs from any OpenID provider; role from a claim you name (highest of
  viewer/analyst/admin present); email from `email` / `preferred_username`.

Roles: **viewer** reads everything; **analyst** issues verdicts; **admin** edits assets, bindings,
identity links, and triggers jobs. Every mutation lands in `ontology.audit_log`.

## REST API route table

| method & path | min role | purpose |
|---|---|---|
| `GET /health` | public | liveness probe |
| `GET /me` | `viewer` | current authenticated identity and role |
| `GET /ontology/graph` | `viewer` | published assets, classes, bindings, identity links, and gaps for the map |
| `GET /ontology/classes` | `viewer` | event class catalog with published binding counts |
| `GET /ontology/knowledge` | `viewer` | imported knowledge sources, stated gaps, and unbound classes |
| `GET /ontology/vocab` | `viewer` | fixed vocabularies (canonical fields, value formats, realms, sensitivities, risk tiers) |
| `GET /ontology/assets` | `viewer` | list telemetry assets (filterable by `source`, `registry_status`, `identity_realm`) |
| `GET /ontology/assets/{asset_id}` | `viewer` | asset metadata and `profile_notes` |
| `PATCH /ontology/assets/{asset_id}` | `admin` | update sensitivity, realm, priority, status, or analyst notes |
| `POST /ontology/assets/{asset_id}/profile` | `admin` | queue an asset for priority profiling on the next scheduled run |
| `GET /ontology/assets/{asset_id}/bindings` | `viewer` | event bindings, field bindings, and identity joins for an asset |
| `POST /ontology/assets/{asset_id}/bindings` | `admin` | manually publish an event or field binding |
| `PATCH /ontology/bindings/{table}/{binding_id}` | `admin` | edit a published binding's value format, class, or confidence |
| `POST /ontology/bindings/{table}/{binding_id}/retire` | `admin` | deprecate a published binding |
| `GET /ontology/identity-links` | `viewer` | list cross-asset identity joins |
| `POST /ontology/identity-links` | `admin` | publish a cross-asset identity join |
| `POST /ontology/identity-links/{link_id}/revoke` | `admin` | revoke a published identity join |
| `GET /ontology/proposals` / `.../summary` | `viewer` | list proposals (filterable by `lane`/`status`) and docket lane counts |
| `POST /ontology/proposals/{proposal_id}/{verdict}` | `analyst` | issue `approve`, `reject`, `keep`, or `retire` verdict |
| `GET /ontology/status` / `.../releases` | `viewer` | discovery job health and ontology release history |
| `POST /ontology/discovery/run` | `admin` | start an on-demand discovery action (`census`, `profile_asset`, `knowledge_import`, …) |
| `GET /ontology/discovery/jobs/{job_id}` | `viewer` | poll status of an on-demand discovery job |
| `GET /ontology/applications` / `.../{app_id}` / `.../services/lookup` | `viewer` | application inventory and log-source ownership lookup |
| `GET /registry/scopes` | `viewer` | configured scopes across registered adapters |

## Migrations and upgrades

`eventlex db upgrade` is idempotent; run it on every deploy before starting the API. `eventlex db
upgrade --sql` prints the DDL for review. Downgrades exist per revision. Catalog changes need
`eventlex bootstrap` afterwards (realms, classes; never deletes).

## Backups and retention

The ontology is small; a nightly `pg_dump` of the `ontology` schema is sufficient.
`binding_measurements` and `asset_measurements` grow by one row per binding/asset per sweep; prune
rows older than your drift window (default history is five weeks) with a scheduled `DELETE`.
`llm_usage` is optional and append-only.

## Observability

Logs are JSON lines (`LOG_LEVEL`); the PII guard raises on any `raw` payload. `GET /ontology/status`
summarises every job's last run against its expected cadence (`ok · running · failed · overdue ·
never`). `GET /health` is unauthenticated for probes.

## Local hooks

`scripts/install-hooks.sh` installs the scrub check on commit/push and a secret scan on push. Set
`SCRUB_DENYLIST` to your organisation's private pattern list so internal names never reach a commit.
