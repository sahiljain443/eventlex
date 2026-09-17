# eventlex

A continuously verified ontology of what your security telemetry means and where it lives.

eventlex maps the raw event types and fields in your log sources (Splunk, Datadog, and
anything you write an adapter for) onto a fixed catalog of security behaviours, keeps every
mapping grounded in live data with per-fact confidence, coverage and provenance, re-verifies
it on a schedule so it cannot silently rot, and hands consuming applications — detection-rule
generators, investigation assistants, chat tools — a trustworthy answer to "which source,
which event type, which field" before they write a query.

**Status:** pre-release, under active extraction. Not yet published.
