# 9. Extending the catalog

Everything a proposer may bind and a consumer may declare comes from YAML catalogs shipped inside
the package (`eventlex/catalog/`). Override or extend them by pointing `EVENTLEX_CATALOG_DIR` at a
directory holding files of the same names; top-level mappings merge key by key over the defaults.

## Canonical fields (`canonical_fields.yaml`)

```yaml
fields:
  device_id: { description: "Managed-device identifier" }
  actor_badge_id: { description: "Physical access badge of the actor", identity: true }
```
Fields marked `identity: true` are join keys; under the `structural` policy their bindings always
wait for a human.

## Value formats (`value_formats.yaml`)

```yaml
formats:
  mac_address: { description: "IEEE 802 MAC address", aliases: [mac] }
heuristics:
  - { contains: mac, format: mac_address }
```

## Realms (`realms.yaml`)

```yaml
realms:
  partner:
    description: "Identities of partner organisations' staff using our systems."
    sensitivity_notes: "Contractual data-handling terms apply."
    aliases: [partners, vendor]
```
Run `eventlex bootstrap` after changing realms; it upserts `ontology.identity_realms`.

## Event classes (`event_classes.yaml`)

```yaml
classes:
  - class_key: physical.badge_entry
    category: physical
    description: A badge was used to enter a controlled space.
    risk_tier: low
    ocsf_class_uid: null
    analyst_terms: ["badge in", "door entry", "badge access"]
    canonical_fields: { actor_badge_id: { required: true }, resource: { required: false } }
    external_refs:
      citations: ["https://…"]
      crosswalks: { "MyVocab": "PHYS_ENTRY" }
```
`eventlex bootstrap` upserts classes (`seeded: true`); it never deletes. Classes proposed by discovery
and approved in the docket have `seeded: false`.

## Crosswalks

`external_refs.crosswalks` maps a class to the name another vocabulary uses for the same behaviour
(your SIEM's rule taxonomy, Sigma, ECS, a data-lake column). The resolver renders them as tags
(`[risk high · MyVocab "PHYS_ENTRY"]`), so a request phrased in that vocabulary resolves to the
right class.

## Mapping files (curated bindings)

If you already maintain mappings, import them as `provenance: imported_mapping`:

```yaml
asset_id: splunk:idp
dispatch_key: eventType
activity_map:
  user.session.start: { class_key: authentication.logon_success, confidence: 0.95 }
field_mapping:
  actor_user: { path: actor.alternateId }
  geo_country: { path: client.geographicalContext.country, value_format: country_name }
```
Place them in `EVENTLEX_MAPPINGS_DIR`; `eventlex bootstrap` imports them idempotently.

## Application inventory

`ontology.applications` / `application_services` accept a Backstage-style export
(`knowledge/applications.example.yaml`): which application a service belongs to, criticality, owner,
compliance scope, contacts, and the log-source patterns it emits under. The API's
`/ontology/services/lookup` answers "which application does this source belong to and who owns it".
