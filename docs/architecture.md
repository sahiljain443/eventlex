# Architecture

eventlex is a **metadata graph stored relationally**: knowledge *about* telemetry (which raw event
types and fields, in which store, mean which security behaviour), not the telemetry itself. It is
small — dozens to hundreds of assets, tens of classes, thousands of bindings — and every query a
consumer makes against it is a fixed-shape two- or three-hop join. That is why it lives in plain
Postgres rather than a graph database (see ADR 0001).

```
                 ┌─────────────────────────────────────────────────────────────┐
  your stores    │  discovery loop (scheduled, deterministic, bounded)         │
  ┌──────────┐   │  census ─▶ profile ─▶ redact ─▶ propose(LLM) ─▶ validate ─▶ │
  │ Splunk   │◀──┤  publish(policy) ─▶ re-verify(drift) ─▶ feedback(outcomes) │
  │ Datadog  │   │  knowledge import (cited vendor facts, live-probed)          │
  │ yours    │   └──────────────┬──────────────────────────────────────────────┘
  └──────────┘                  │ proposals                    ▲ verdicts
                                ▼                              │
                     ┌──────────────────────┐        ┌─────────────────────┐
                     │  ontology (Postgres) │◀──────▶│  review docket (UI) │
                     │  assets · classes    │        │  REST API · CLI     │
                     │  bindings · releases │        └─────────────────────┘
                     │  proposals · pins    │
                     └──────────┬───────────┘
                                │ resolver (fail-open)
                                ▼
                 ┌─────────────────────────────────────────────────────────────┐
                 │  your consumers: detection-rule generator, investigation    │
                 │  assistant, normalizer, chat tool … pinned to a release,   │
                 │  told when their knowledge drifts                           │
                 └─────────────────────────────────────────────────────────────┘
```

## Packages

| Package | Responsibility |
|---|---|
| `eventlex.core` | Vocabulary (catalog-driven) and the trusted-state lifecycle — the only code that mutates published rows. |
| `eventlex.sources` | `BaseAdapter` contract + adapters (Splunk, Datadog Logs, Postgres JSON) + scope registry. Adapters own query syntax, path semantics, credentials and budgets. |
| `eventlex.llm` | `LLMProvider` contract (one forced tool call) + providers (Anthropic API, Bedrock, Null) + usage sinks. |
| `eventlex.discovery` | The loop: census, profiler, proposer, validator, publisher, reverify, feedback, knowledge import, repairs; `runner` dispatches actions; `mapping_import` seeds realms/classes and imports curated mapping files. |
| `eventlex.resolver` | What consumers read: context, disambiguation block, advisory checks, source selection, pins/drift. |
| `eventlex.normalize` | Library pieces for building a normalizer on top of published bindings (jsonpath, mapping loader, derive). |
| `eventlex.api` | FastAPI service; auth modes `none` / `apikey` / `oidc`; audit log; on-demand jobs. |
| `ui/` | React review UI: overview wheel, docket, asset detail. |

## Design principles

1. **Deterministic code builds every query; a model only reads profiles.** The proposer sees a
   redacted statistical profile and answers through a forced tool call whose schema constrains it to
   the class catalog and to discriminator fields that exist in the profile.
2. **Every published fact is measured, versioned, and re-measured.** Provenance, confidence,
   coverage, value format and `last_verified_at` are per row; releases give consumers a stable
   version to pin; the re-verify job compares against same-weekday history and raises drift.
3. **Inconclusive is not absent.** A probe that could not run returns `None`/`{}` and can never
   auto-publish or auto-retire anything.
4. **Fail open toward consumers, fail closed on privacy.** The resolver degrades to "no ontology";
   the logger raises on a `raw` payload; the redactor shows values only where sensitivity allows.
5. **Humans hold the last word.** New concepts, identity links, edits, deprecations and drift flags
   always wait for an analyst; automatic publication is a policy you choose and can turn off.

## Runtime shapes

- **Library**: `pip install eventlex`; call the resolver from your application; run discovery from
  your scheduler through the CLI.
- **Service**: `eventlex api serve` + `ui/`; `deploy/docker-compose.yml` is the reference.
- **Serverless**: every action is a plain `async def run(event)` — wrap `runner.run_action` in the
  handler of your choice; the profile job is plan → N × profile_asset → finish, so a state machine
  with a Map state fits naturally.
