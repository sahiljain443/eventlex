# eventlex

**A continuously verified ontology of what your security telemetry means and where it lives — so the
AI tooling you build on top of it stops guessing.**

Every SIEM has the same rot problem: someone once mapped `eventType=user.session.start` to "login"
and `client.geographicalContext.country` to "country", nobody measured it since, the vendor renamed
a field, and now a detection rule (or a model writing one) filters on values that never match.
eventlex treats those mappings as **facts with evidence**: each one has provenance, confidence,
measured coverage, a value format, a last-verified timestamp and a release number; a scheduled job
re-measures them against live data and flags drift; and applications *pin* the release they were
built against so they hear when their knowledge changed.

```
sources (Splunk · Datadog · yours) ──▶ deterministic profiling ──▶ LLM proposes ──▶ live-probe validation
      ──▶ policy-gated publication ──▶ analyst docket ──▶ resolver ──▶ your rule generator / assistant
                                  ▲                                          │
                                  └────── nightly re-verification + drift ◀───┘  (release pins)
```

<p align="center">
  <a href="https://sahiljain443.github.io/eventlex/renders/graph.html">
    <img src="docs/renders/wheel.svg" alt="eventlex hub-and-spoke ontology wheel" width="880" />
  </a>
  <br />
  <em>
    Hub-and-spoke ontology wheel (canonical model → behaviour categories → event classes → telemetry sources).
    Explore interactive views:
    <a href="https://sahiljain443.github.io/eventlex/renders/graph.html">Wheel</a> ·
    <a href="https://sahiljain443.github.io/eventlex/renders/map.html">Coverage matrix</a> ·
    <a href="https://sahiljain443.github.io/eventlex/renders/flow.html">Risk flow</a>
  </em>
</p>

## What you get

- **A versioned ontology on plain Postgres** — telemetry assets, a curated catalog of security
  behaviours, event/field bindings with confidence · coverage · value format · provenance, proposals,
  releases, identity joins, measurements. One extension (`pgcrypto`), six migrations.
- **A discovery loop** — census, stratified profiling, redaction, model proposals through a single
  forced tool call, deterministic validation with live probes (including a rare-event pass),
  three auto-publish policies, nightly re-verification with same-weekday drift baselines, outcome
  feedback, and import of *cited* vendor knowledge that is probed before it can publish.
- **A resolver for consumers** — a disambiguation block for prompts, advisory checks on generated
  queries (unknown event types, literals in the wrong value format), source selection among stores
  that carry the same scope, and release pins with drift notification.
- **A review docket** — REST API (`none` / API-key / OIDC auth, audited) and a React UI: lanes,
  verdicts, asset admin, identity joins, an overview wheel.
- **Adapters and providers you can swap** — Splunk, Datadog Logs, Elasticsearch / OpenSearch,
  Local JSONL/NDJSON files (evaluate on your own log exports with zero SIEM), and a Postgres-JSON
  adapter ship; Anthropic API, Amazon Bedrock, OpenAI-compatible (OpenAI · Azure · Ollama · vLLM ·
  LiteLLM), and a deterministic Null provider ship. Ten methods add a store.
- **First-party MCP server & security-standard exporters** — `eventlex mcp serve` exposes verified
  telemetry knowledge directly to Claude Code, Cursor, and SOC agents; `eventlex export` generates
  `pySigma` processing pipelines and MITRE ATT&CK Navigator telemetry-readiness layers (both live
  and offline `--from-catalog`).
- **A no-cloud demo** — synthetic identity-provider and cloud-audit events, the whole loop without a
  model, drift you can trigger yourself.

## Quickstart

```bash
git clone https://github.com/sahiljain443/eventlex.git && cd eventlex
docker compose -f deploy/docker-compose.yml up --build
# UI: http://localhost:8088  (API key: demo-admin-key)   API: http://localhost:8080
docker compose -f deploy/docker-compose.yml exec api eventlex discovery knowledge_import
# Approve proposals in the UI (or via `eventlex proposals list` / `resolve`), then run the sample consumer:
docker compose -f deploy/docker-compose.yml exec api \
  python examples/sample_consumer/consumer.py "MFA factor changes from a new country" postgres_json:idp_okta
```

For local/non-Docker configuration, copy [`.env.example`](.env.example) to `.env`.
Then read [the guide](docs/guide/01-concepts.md): concepts → quickstart → connecting your sources →
choosing a model → bootstrapping knowledge → running discovery → the docket → consuming the ontology
→ extending the catalog → operating → security → limitations → beyond security.

## Using it from your application

```python
from eventlex import resolver

ctx = await resolver.ontology_context(["splunk:idp"])
prompt += resolver.disambiguation_block(ctx)  # verified values and paths, in the prompt
notes = resolver.advisory_field_check(artifact, ctx)  # soft warnings on what the model wrote
await resolver.pin_consumer("rule", rule_id, version, ctx, resolver.bindings_used(artifact, ctx))
drift = await resolver.drift_for_consumer("rule", rule_id)  # later: has the knowledge changed?
```

## Using it with Claude Code / Cursor (MCP)

Plug eventlex directly into any MCP-compatible AI assistant so it looks up verified field paths,
event-type values, and caveats instead of guessing:

```json
{
  "mcpServers": {
    "eventlex": {
      "command": "eventlex",
      "args": ["mcp", "serve", "--from-catalog"]
    }
  }
}
```

Drop `--from-catalog` and set `DATABASE_URL` to query your live Postgres ontology.

## Exporting to pySigma & MITRE ATT&CK Navigator

```bash
# Verified pySigma field-mapping pipeline for an asset (works live or offline with --from-catalog)
eventlex export sigma-pipeline --asset splunk:idp_okta --from-catalog -o okta_pipeline.yaml

# MITRE ATT&CK Navigator v4.5 telemetry-readiness layer (green=verified, amber=drifted, red=unbound)
eventlex export attack-readiness --from-catalog -o attack_readiness.json
```

## What it is not

eventlex is the knowledge layer. It ships **no detection engine, ingest pipeline or alerting**; those
are your consumers. Identity resolution is analyst-declared, not automatic. Compound event types
(field A **and** field B) are a known gap. See [limitations](docs/guide/12-limitations-and-roadmap.md).

## Status

Pre-release (`0.1.0.dev0`). The schema, adapter contract and resolver API are stable enough to build
on; expect additive changes before 0.1.0.

## License

[MIT](LICENSE). See [NOTICE](NOTICE), [CONTRIBUTING](CONTRIBUTING.md), [SECURITY](SECURITY.md).
