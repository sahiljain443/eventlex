# 12. Limitations and roadmap

Be clear-eyed about what ships.

## Not included

- **No detection engine, ingest pipeline, or alerting.** eventlex is the knowledge layer. Your
  consumer (rule generator, assistant, normalizer) is yours; `examples/sample_consumer/` shows the
  contract and `eventlex.normalize` provides library pieces for a normalizer.
- **Outcome feedback is empty until you wire it.** `outcome_score` stays NULL until an
  `OutcomeSource` reports how consumers built on a binding actually behaved.
- **No automatic identity resolution.** `identity_key_bindings` holds analyst-declared joins only.
  There is no entity graph.

## Known limitations

- **Compound discriminators.** A behaviour expressed as *field A = x AND field B = y* (a failed
  login recorded as `eventType=user.session.start` plus `outcome.result=FAILURE`) cannot be expressed
  by the single-field `event_bindings` model. Workaround: bind the outcome to the `status` canonical
  field and let consumers filter on it. Roadmap: `discriminator_extra`.
- **Array paths.** `a[].b` is understood by the normalizer's jsonpath and by adapters' existence
  probes, but SQL consumers over flattened columns cannot address it.
- **Adapter-native paths.** The same vendor through two adapters yields two different
  `source_path` vocabularies; the knowledge corpus carries paths per adapter.
- **Datadog grouped probes** need the attribute to be a facet; otherwise knowledge import queues
  candidates as *not probed* rather than publishing them.
- **Discriminator heuristic** can pick the wrong field on scopes that mix unrelated record families;
  family splitting mitigates, humans review, and `profile_notes` records what was chosen.
- **Scale envelope.** Designed for dozens–hundreds of assets, tens of classes, thousands of bindings.
  Caps (`EVENTLEX_CENSUS_MAX_NEW_ASSETS_PER_RUN`, `EVENTLEX_PROFILE_MAX_ASSETS_PER_RUN`,
  `EVENTLEX_REVERIFY_MAX_ASSETS`) are environment variables.
- **Measurements grow daily.** `binding_measurements` / `asset_measurements` are append-only; prune
  with a retention job (roadmap: built-in retention setting).
- **Splunk Cloud** needs your egress IP on the management-port allowlist; the census may skip
  indexes beyond the configured cap.

## Roadmap (contributions welcome)

1. `discriminator_extra` for compound event types.
2. OpenAI-compatible and local-model providers.
3. Adapters: Elastic/OpenSearch, Microsoft Sentinel (KQL), BigQuery, Snowflake, ClickHouse, Athena.
4. Retention for measurement tables.
5. A live, trust-coloured coverage map in the UI (published / pending / drifted per class × asset).
6. Kubernetes CronJob manifests and a serverless reference deployment.
