# 5. Bootstrapping knowledge

An empty ontology learns slowly. Three ways to seed it, from most to least trusted:

## Curated mapping files (`provenance: imported_mapping`)

If you already keep mappings — a normalizer's YAML, a parser table — express them in the mapping
format and point `EVENTLEX_MAPPINGS_DIR` at them (examples in `mappings/`):

```yaml
asset_id: splunk:idp
dispatch_key: eventType
activity_map:
  user.session.start: { class_key: authentication.logon_success, confidence: 0.95 }
  user.session.end:   { class_key: authentication.session_end,   confidence: 0.95 }
field_mapping:
  actor_user:  { path: actor.alternateId }
  src_ip:      { path: client.ipAddress, value_format: ip_address }
  geo_country: { path: client.geographicalContext.country, value_format: country_name }
```

`eventlex bootstrap` publishes them directly (they are your word). It is idempotent; re-running
changes nothing. Re-verification then measures them like everything else — a curated mapping that
never matches live events is flagged, not trusted forever.

## The knowledge corpus (`provenance: imported_knowledge`)

A corpus is a directory (`EVENTLEX_KNOWLEDGE_DIR`, default the packaged `eventlex/knowledge/`) of
**cited candidates**: what a vendor's documentation says an event type or field means.

```
knowledge/
  sources.yaml                 # where each fact comes from, with revision and status
  bindings/<source>__<scope>.yaml
  applications.example.yaml    # optional application inventory
```

```yaml
# bindings/splunk__idp_okta.yaml
asset_id: splunk:idp_okta
event_candidates:
  - discriminator_field: eventType
    discriminator_value: user.session.start
    class_key: authentication.logon_success
    confidence: 0.9
    source_key: okta_system_log
    citation: https://developer.okta.com/docs/reference/api/event-types/
    caveat: "SUCCESS and FAILURE share this type; outcome.result carries the result."
field_candidates:
  - canonical_field: geo_country
    source_path: client.geographicalContext.country
    value_format: country_name
    confidence: 0.9
    source_key: okta_system_log
    citation: https://developer.okta.com/docs/reference/api/system-log/
gaps:
  - summary: "No documented field carries the device posture for this tenant."
    source_key: okta_system_log
```

`eventlex discovery knowledge_import` turns candidates into proposals **after probing every one
against your data**: a 24-hour count, then a 168-hour pass over the misses so rare-by-design
behaviours (privilege grants, audit tampering) are not mislabelled as absent. The docket shows
`live: true` (matched), `false` (probed and empty — with wording that reminds you silence can be
healthy for high-risk behaviours), or `null` (not probed / inconclusive). Only `true` can
auto-publish under any policy. `{"refresh": true}` supersedes the importer's own open proposals for
the targeted assets and rebuilds them after you edit the corpus.

A corpus file names the asset its facts were written for (`splunk:idp_okta`). If that asset does
not exist but exactly one registered asset carries the same scope under another source, the importer
applies the facts there (the demo's `postgres_json:idp_okta`); pass `asset_alias` or
`source_override` in the event to control this explicitly.

The shipped corpus covers Okta System Log, Auth0 log event codes and AWS CloudTrail event names with
public citations. Add your own files for your applications — an internal wiki page or a parser
repository is a fine source of record; cite it.

## Discovery (`provenance: discovery_llm`)

With a model configured, the nightly profile run proposes bindings for event shapes the corpus did
not cover, constrained to the class catalog and to discriminator fields that actually appear in the
profile. See chapter 6.

## The application inventory

`applications.yaml` (or an export from your service catalog) fills `ontology.applications` and
`application_services`: which application a log source belongs to, its criticality, owner,
compliance scope and contacts. `GET /ontology/services/lookup?source=…` answers "whose log is this".
