# 11. Security and privacy

## Threat model

eventlex reads security telemetry, sends *summaries* of it to a model you choose, and publishes
facts that other systems act on. The risks that matter:

1. **Query injection from data.** A value sampled from logs is embedded back into a query. Mitigation:
   every adapter passes values through `eventlex.sources.safety` (charset allowlists) and the caller
   never builds query text.
2. **Model output reaching a query.** Mitigation: the model's output is a proposal row; publication
   re-validates the discriminator/field against samples and a live probe; only then can it be read
   by a consumer — and the consumer's queries are its own.
3. **Sensitive values leaking to a model.** Mitigation: the redactor shows values only for
   low-cardinality enum-like fields on `low`/`medium` sensitivity assets, never for fields whose
   names look like identifiers, addresses, secrets or free text; assets default to `high`.
4. **Raw events in logs.** Mitigation: the logger raises `PIILeakError` on any `raw` key in a
   structured log payload and redacts identifier-shaped values.
5. **Unauthorised mutation of trusted state.** Mitigation: every API route requires at least the
   viewer role; mutations require analyst/admin; every mutation is audited with actor, before/after
   and client address; `none` auth mode refuses to bind to anything but loopback.
6. **Poisoning through the knowledge corpus.** A cited fact is still probed against your data before
   it can publish; citations are part of the row.

## Data flows

| destination | data | when |
|---|---|---|
| your telemetry stores | bounded deterministic queries | discovery, probes, re-verification |
| your LLM provider | redacted profile, class catalog, published bindings for the asset | profile runs only |
| your Postgres | everything eventlex knows | always |
| nowhere else | — | eventlex has no telemetry or update check |

## Secrets

Credentials come from environment variables or from a resolver you register
(`eventlex.db.register_dsn_resolver`, adapter constructors). Nothing is written to disk by eventlex.

## Hardening checklist

- Run the API behind TLS with `apikey` or `oidc` mode; set `EVENTLEX_TRUST_PROXY=true` only behind a
  proxy you control.
- Give the Splunk/Datadog credentials search-only scopes limited to the indexes/services you register.
- Keep assets at `high` sensitivity until an owner has looked at what the profiler reports.
- Review the `auto_published` lane weekly if you use `confidence_only`.
- Install the local hooks (`scripts/install-hooks.sh`) with your organisation's private denylist so
  internal names never reach a commit.
