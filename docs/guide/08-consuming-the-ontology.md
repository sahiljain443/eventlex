# 8. Consuming the ontology

A **consumer** is any application that writes queries over the telemetry the ontology describes.
The resolver (`eventlex.resolver`) gives it verified knowledge before it writes, checks after it
wrote, and a pin so it hears about drift. Every function is fail-open: if the ontology is unreachable
you get `None`/`[]`, never an exception.

```python
from eventlex import resolver

ctx = await resolver.ontology_context(["splunk:idp", "splunk:cloudtrail"])

# 1. Put verified knowledge in the model's prompt
prompt = base_prompt + resolver.disambiguation_block(ctx)

# 2. Check what the model wrote (soft notes, never a rejection)
artifact = {
    "scope_predicates": {"splunk": {"idp": 'eventType="user.session.start" OR eventType="user.bogus"'}},
    "candidate_sql": "SELECT ... WHERE e.geo_country = 'RU'",
    "required_raw_paths": {"idp": ["client.geographicalContext.country"]},
}
notes = resolver.advisory_field_check(artifact, ctx)
# ["[splunk:idp] status_hint: ontology_unknown_event_type — ... eventType='user.bogus' ...",
#  "[splunk:idp] status_hint: ontology_value_format_mismatch — ... geo_country as country_name ..."]

# 3. Pin the artifact version to the release and the bindings it leaned on
used = resolver.bindings_used(artifact, ctx)
await resolver.pin_consumer("detection_rule", rule_id, str(version), ctx, used)

# 4. Later: has anything this artifact relies on drifted?
drifted = await resolver.drift_for_consumer("detection_rule", rule_id)
```

## Source selection

When your user did not say *which* store to query and several carry the same scope:

```python
needs = resolver.merge_needs([resolver.leg_needs(leg, await resolver.load_class_catalog()) for leg in legs])
pick = await resolver.select_leg_source_by_needs("idp", needs)
# {"chosen": "splunk", "reason": "splunk carries geo_country that this leg needs; datadog has no published mapping for it", ...}
advisories = await resolver.concept_advisories([(leg_id, source, scope, needs)])
```

`leg_needs` reads declared `concepts` / `needed_fields` from your decomposition when present and
falls back to word-boundary matching of analyst terms and field synonyms. Selection is decided once
per scope so every leg of one request lands on the same source. It never overrides a source your
user chose.

## What the artifact dict may contain

| key | meaning |
|---|---|
| `scope_predicates` | `{source: {scope: query_fragment}}` — the adapter dialect's filter text |
| `candidate_sql` | SQL over canonical columns (`e.actor_user`, `e.geo_country`, …) |
| `required_raw_paths` | `{scope: [raw paths]}` the query depends on |

## REST equivalents

The API serves the same knowledge for non-Python consumers: `GET /ontology/assets/{id}/bindings`,
`GET /ontology/classes`, `GET /ontology/graph`. See chapter 10 for the full route table.

## MCP server (Claude Code, Cursor, SOC agents)

`eventlex mcp serve` runs a read-only JSON-RPC 2.0 stdio MCP server exposing six tools:
`get_ontology_context`, `check_query`, `find_event_class`, `list_assets`, `list_telemetry_gaps`,
and `select_best_source`.

```bash
eventlex mcp serve                  # live Postgres ontology (uses DATABASE_URL)
eventlex mcp serve --from-catalog   # zero-DB mode using the packaged catalog and vendor corpus
```

## Exporting to pySigma & MITRE ATT&CK Navigator

```bash
eventlex export sigma-pipeline --asset splunk:idp_okta -o okta_pipeline.yaml
eventlex export attack-readiness -o attack_readiness.json
```

Pass `--from-catalog` to either command to export offline from the packaged catalog without Postgres.

## The sample consumer

`examples/sample_consumer/` is a 200-line request → query generator that walks these four steps
against the demo data with the Null provider, prints the block and the advisories, pins itself, then
shows the drift flag after re-verification.
