# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately through GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
on this repository. Do not open a public issue for security reports. You should receive an
acknowledgement within five working days.

## Scope

- Query construction: any way for sampled data or model output to reach a source query unfiltered.
- The logger's fail-closed guarantee (`raw` payloads must never be logged).
- Authentication and authorisation in `eventlex.api` (API-key and OIDC modes).
- The redactor: sample values leaking to a model for assets whose sensitivity forbids it.

## What eventlex sends where

- **To your telemetry stores** (Splunk, Datadog, your own adapters): bounded, deterministic queries
  built by the adapter. Never free text from a model.
- **To the language model provider you configure**: a *redacted statistical profile* of an asset —
  field names, types and coverage; sample values only for low-cardinality enum-like fields on assets
  whose sensitivity is `low` or `medium`. Never full events. With the `null` provider nothing leaves
  the process.
- **Nowhere else.** eventlex has no telemetry, update check or phone-home of any kind.

## Supported versions

The latest minor release receives fixes.
