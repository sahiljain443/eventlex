# 14. FAQ and glossary

## FAQ

**Do I need an LLM to use eventlex?** No. With the `null` provider you still get the census, the
profiler's measurements, cited knowledge import with live probes, the docket, re-verification, drift
and the resolver. A model adds proposals for event shapes your corpus does not cover.

**Does eventlex send my logs anywhere?** Never full events. A model receives a redacted statistical
profile (names, types, coverage; values only for enum-like fields on low/medium-sensitivity assets).
Your stores receive bounded deterministic queries. See chapter 11.

**Why not OCSF / ECS / ASIM / Sigma logsources directly?** Those are vocabularies; eventlex is the
*measured, versioned mapping* of your concrete sources onto a vocabulary, with drift detection.
Class keys carry OCSF ids as labels and `crosswalks` let you tag classes with your SIEM's or Sigma's
names, so the vocabularies compose rather than compete.

**Why is nothing auto-publishing?** Under the default `structural` policy the first binding of a
class on an asset, a new discriminator field, identity fields and low-coverage fields all wait for a
human. That is intended for a new deployment. Switch to `confidence_only` once you trust your probes,
and review the `auto_published` lane after the fact.

**A binding shows `live: null` — is it wrong?** Unknown. The probe could not run (unfaceted Datadog
attribute, search timeout, adapter without `value_counts`). It can never auto-publish; approve it
only if you have verified it another way.

**The same vendor appears under two sources with different paths. Bug?** No. Paths are
adapter-native: a Datadog adapter addresses the search API envelope, a Splunk adapter addresses
extracted fields. The corpus carries both; the resolver picks a source per request when you did not.

**Can I run several eventlex instances on one database?** One ontology per database. Several
deployments should use separate databases; cross-instance sharing is a roadmap topic.

**How do I delete an asset?** Set `registry_status = disabled` (API PATCH or SQL). Deleting rows
breaks the provenance of everything that pointed at them; deprecation is the intended path.

**How do I connect my own store?** Chapter 3, "Writing an adapter". Ten methods; golden-string tests.

**How do I feed outcomes back?** Implement `OutcomeSource.stats(...)` returning how consumers built on
a binding actually behaved (runs, zero-candidate runs, findings, non-benign, confirmed true
positives) and set `EVENTLEX_OUTCOME_SOURCE=your.module:YourClass`.

## Glossary

- **asset** — one queryable slice of a store, `source:scope`.
- **adapter** — the class that knows one store's query language, path semantics and credentials.
- **binding** — a measured statement that a raw event type or field means a class or canonical field.
- **canonical field** — a role (`actor_user`, `src_ip`, `geo_country`, `tenant_id`, …).
- **caveat** — an analyst's warning about how a field may be read.
- **class** — a behaviour named once in the catalog that many sources express.
- **consumer** — an application that writes queries over the telemetry and reads the ontology.
- **crosswalk** — the name another vocabulary uses for a class.
- **discriminator** — the raw field (and value) that tells event types apart.
- **docket** — the review queue of proposals, organised in lanes.
- **drift** — a published binding whose live measurement departed from its baseline on consecutive
  sweeps.
- **family** — a shape group inside an asset (Splunk sourcetype).
- **pin** — a consumer artifact version's record of the release and bindings it was built on.
- **probe** — a bounded live query proving a value or path exists in your data.
- **provenance** — where a binding came from: analyst, imported mapping, imported knowledge,
  discovery model.
- **realm** — whose identity an event is about (`external`, `internal`).
- **release** — a monotonic version of the published ontology.
- **selector** — the adapter-native prefix scoping every query to an asset.
- **value format** — the shape of a field's values (`iso3166_alpha2`, `ip_address`, …).
