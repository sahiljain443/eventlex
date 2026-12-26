# 3. Connecting sources

eventlex talks to a store through a **source adapter**. Register adapters by listing their keys in
`EVENTLEX_SOURCES` (comma-separated) and configuring each one with environment variables, or
construct and `register_adapter(...)` them in code.

## Splunk

```bash
export EVENTLEX_SOURCES=splunk
export EVENTLEX_SPLUNK_HOST=splunk.example.net       # management API host
export EVENTLEX_SPLUNK_TOKEN=...                      # bearer token for the search API
export EVENTLEX_SPLUNK_PORT=8089                      # default
export EVENTLEX_SPLUNK_VERIFY_TLS=true                # default
export EVENTLEX_SPLUNK_PREVIOUS_TOKEN=...             # optional, tried on 401 during rotation
```

The adapter uses the blocking job API (`/services/search/jobs`). The census enumerates indexes with
`eventcount` and pulls per-sourcetype volume with one `tstats` over an explicit index list (some
cloud stacks reject `index=*` in tstats). Samples are time-stratified (six slices of the window).
Probes filter on literal values first, then aggregate, so a high-volume index does not time out into
a false zero. Splunk Cloud requires your egress IP on the management-port allowlist.

Scope entries use `selector: "index=<name>"` and `family_key: sourcetype`.

## Datadog Logs

```bash
export EVENTLEX_SOURCES=datadog
export EVENTLEX_DATADOG_SITE=datadoghq.com            # or datadoghq.eu, us3.datadoghq.com, …
export EVENTLEX_DATADOG_API_KEY=...
export EVENTLEX_DATADOG_APP_KEY=...
```

Uses Logs Search (`/api/v2/logs/events/search`) and Logs Analytics aggregate. Profiled paths are the
search API's item shape, so custom attributes appear as `attributes.attributes.<path>`; expressions
strip that envelope into `@<path>`. Grouped probes (`value_counts`) require the attribute to be a
facet in your organisation; otherwise the probe reports *inconclusive* and the proposal waits for a
human. Scope entries use `selector: "source:<name>"` or `"service:<name>"`; there is no family key.

## Postgres JSON (demo, tests, small deployments)

```bash
export EVENTLEX_SOURCES=postgres_json
export EVENTLEX_PGJSON_DATABASE_URL=postgresql://...   # defaults to DATABASE_URL
export EVENTLEX_PGJSON_TABLE=demo.events               # (event_id, source_name, family, event_time, raw jsonb)
```

Any process that can write JSONB rows into that table becomes a source. `eventlex demo load` fills it
with synthetic identity-provider and cloud-audit events.

## Elasticsearch & OpenSearch

```bash
export EVENTLEX_SOURCES=elasticsearch                # or opensearch
export EVENTLEX_ES_URL=https://es.example.net:9200   # or EVENTLEX_OPENSEARCH_URL
export EVENTLEX_ES_API_KEY=...                       # or EVENTLEX_ES_TOKEN, or _USER + _PASSWORD
export EVENTLEX_ES_TIME_FIELD=@timestamp             # default
export EVENTLEX_ES_VERIFY_TLS=true                   # default
```

Uses the standard `/_cat/indices`, `/_search`, and `/_count` REST APIs over `httpx` (compatible with
Elastic Security, Wazuh Indexer, Security Onion, and OpenSearch clusters). System indices starting
with `.` are skipped during census. Scope entries use `selector: "logs-okta-*"` (or an exact index
name) and optional `family_key: event.dataset`.

## Local JSONL / NDJSON files (zero-SIEM evaluation)

```bash
export EVENTLEX_SOURCES=jsonl
export EVENTLEX_JSONL_DIR=./my-log-exports           # .jsonl, .ndjson, .jsonl.gz, .ndjson.gz
export EVENTLEX_JSONL_IGNORE_WINDOW=true             # default true for static archived exports
export EVENTLEX_JSONL_MAX_EVENTS=50000               # per-scope memory bound
```

Every top-level `.jsonl`/`.ndjson` (or `.gz`) file becomes a scope (`idp_okta.jsonl` →
`jsonl:idp_okta`), and subdirectories of log files become scopes (`cloudtrail/*.jsonl.gz` →
`jsonl:cloudtrail`). Ideal for evaluating eventlex on a sample of your own logs before wiring SIEM
credentials.

## Several adapters at once

`EVENTLEX_SOURCES=splunk,datadog`. When the same scope name exists under two sources
(`splunk:idp` and `datadog:idp`), the resolver can pick the better one for a consumer that did not
specify a source, and name the reason.

## The scope registry

Discovery's census finds assets on its own, but you decide which ones matter. Put one YAML per
source in a directory and point `EVENTLEX_SCOPES_DIR` at it (examples in `scopes/`):

```yaml
version: 1
source: splunk
scopes:
  idp:
    description: "Workforce identity provider system log"
    selector: "index=idp"
    family_key: sourcetype
    identity_realm: internal
    sensitivity: medium          # low | medium | high (default) | restricted
    profile_priority: 1          # lower = sooner
    tags: [identity]
```

`eventlex discovery sync_registry` (also part of `eventlex bootstrap`) upserts these as
`registered` assets; census-discovered assets are never overwritten. **Sensitivity** decides what
the redactor may show a model: `high`/`restricted` → field names, types and coverage only.

## Writing an adapter

Subclass `eventlex.sources.base.BaseAdapter`:

| method | contract |
|---|---|
| `census(window_h)` | `list[Asset]` with counts — metadata-tier cost only |
| `sample(asset, expr, limit, *, window_h)` | newest events matching `expr` |
| `sample_stratified(asset, expr, per_bucket, *, buckets, window_h)` | events from equal time slices + a method label |
| `shape_counts(asset, family_expr, field, limit)` | `(value, count)` distribution, or `None` to derive from a sample |
| `count(asset, expr, hours)` | `int`, or `None` when inconclusive |
| `value_counts(asset, field, values, hours)` | batch counts; `{}` = inconclusive; may raise `NotSupported` |
| `field_presence(asset, family_expr, paths, sample)` | per-path coverage; `{}` = inconclusive; may raise `NotSupported` |
| `shape_expr(field, value)` / `exists_expr(path)` / `family_expr(family)` / `and_expr(*exprs)` | build expressions — callers never concatenate query text |
| `compared_values(fragment, field)` (optional) | parse the literals a consumer's query compares a field against |
| `list_services(asset)` (optional) | service name → source pattern for multiplexed scopes |
| `meta_prefixes` | field-name prefixes the profiler treats as store metadata |

Apply `eventlex.sources.safety` gates to every value you embed. Add golden-string tests for every
expression your adapter can produce. Expose `from_env()` and add the key to `configure_from_env`.
