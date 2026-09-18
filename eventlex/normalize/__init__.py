"""Raw-event normalization — turning one source's event shape into eventlex's canonical fields.

Three independent pieces, meant to be used together but each useful alone:

- :mod:`eventlex.normalize.jsonpath` — a tiny path resolver (``a.b``, ``a[].b``) with no
  dependency on the rest of eventlex; every other module here is built on it.
- :mod:`eventlex.normalize.mappings` — the loader for the per-asset mapping YAML format
  :mod:`eventlex.discovery.mapping_import` publishes from (``EVENTLEX_MAPPINGS_DIR``). Read-only,
  no database, no scope registry.
- :mod:`eventlex.normalize.bindings` — the normalizer's read path onto PUBLISHED ontology field
  bindings, the highest-trust source of "where does this field live" because each one is measured
  against live events and re-verified on a schedule.
- :mod:`eventlex.normalize.derive` — combines the three into one function, in the field authority
  order published bindings -> mapping file -> built-in default, so a canonical column means the
  same thing regardless of which tier actually resolved it.
"""
