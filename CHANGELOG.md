# Changelog

All notable changes to eventlex are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow semantic versioning.

## [Unreleased]

### Added
- Versioned ontology schema (releases, telemetry assets, event classes, event/field bindings,
  change proposals, identity links, measurements, knowledge sources, application inventory,
  consumer pins, audit log) as a six-step Alembic chain requiring only `pgcrypto`.
- Trusted-state lifecycle: publish / confirm / deprecate primitives, analyst verdicts with
  applied / closed / skipped outcomes, per-session releases, keep / retire for drift flags.
- Catalog-driven vocabulary (canonical fields, value formats, identity realms, event classes)
  with `EVENTLEX_CATALOG_DIR` overrides.
- Source adapters: contract, Splunk, Datadog Logs, Postgres JSON (demo).
- Language-model providers: contract, Anthropic API, Amazon Bedrock, deterministic Null.
- Discovery loop: census, stratified profiling, redaction, proposals, validation, tiered publish
  with three auto-publish policies, re-verification with same-weekday drift baselines, outcome
  feedback through a pluggable `OutcomeSource`, knowledge import with live probes.
- Resolver for consuming applications: disambiguation block, advisory checks, N-source selection,
  consumer pins and drift notification.
- REST API with `none` / `apikey` / `oidc` auth modes; React review UI; CLI; docker-compose demo.
