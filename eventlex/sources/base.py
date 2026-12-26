"""``SourceAdapter`` — the contract between the discovery loop and a telemetry store.

Deterministic code builds every query; a model only ever reads profiles. An adapter owns three
things the rest of eventlex must never know about:

1. **Query syntax.** Callers hold opaque expression strings produced by :meth:`shape_expr`,
   :meth:`exists_expr`, :meth:`family_expr` and :meth:`and_expr`; they never concatenate query
   text themselves.
2. **Path semantics.** ``source_path`` values stored in bindings are adapter-native (a Datadog
   adapter may address the search API's envelope; a Splunk adapter addresses auto-extracted
   fields). The adapter translates a stored path into whatever its query language needs.
3. **Credentials and budgets.** Row caps, window caps, HTTP timeouts and the safe-charset gates
   in :mod:`eventlex.sources.safety` are applied inside the adapter.

All methods are blocking; the discovery loop calls them through ``asyncio.to_thread`` with a
bounded worker pool. Probes return ``None`` / ``{}`` when they cannot answer, and callers must
treat that as *inconclusive*, never as *absent* — the distinction the whole trust model rests on.

To add a source, subclass :class:`BaseAdapter`, implement the abstract methods, and register an
instance (``register_adapter(MyAdapter(...))``) or expose a ``from_env()`` classmethod and list the
adapter's key in ``EVENTLEX_SOURCES``.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

QUERY_TIMEOUT_S = 30.0
CENSUS_WINDOW_H = 24
SAMPLE_WINDOW_H = 24
STRATIFIED_BUCKETS = 6


class NotSupported(Exception):
    """The adapter cannot perform this operation. Callers record the probe as inconclusive."""


class SourceConfigError(RuntimeError):
    """The adapter is not configured (missing host, credentials, ...)."""


@dataclass(frozen=True)
class Asset:
    """A telemetry asset as the adapters see it (one row of ``ontology.telemetry_assets``)."""

    asset_id: str
    source: str
    scope: str
    selector: str | None = None
    """Adapter-native prefix that scopes every query to this asset (``index=idp``, ``source:idp``)."""
    family_key: str | None = None
    """Field that splits the scope into record families (Splunk: ``sourcetype``); None = single family."""
    sensitivity: str = "high"
    identity_realm: str | None = None
    tags: tuple[str, ...] = ()
    count: int | None = None
    """Events observed in the census window (census results only)."""
    extra: dict[str, Any] = field(default_factory=dict)
    """Adapter-specific facts (e.g. per-family counts from the census)."""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Asset:
        return cls(
            asset_id=row["asset_id"],
            source=row["source"],
            scope=row["scope"],
            selector=row.get("selector"),
            family_key=row.get("family_key"),
            sensitivity=row.get("sensitivity") or "high",
            identity_realm=row.get("identity_realm"),
            tags=tuple(row.get("tags") or ()),
        )


def sample_method_label(buckets: int, per_bucket: int) -> str:
    return f"stratified_{buckets}x{per_bucket}"


class BaseAdapter(ABC):
    """Implement the abstract methods; override the optional ones when the source can do better."""

    key: str = ""
    default_family_key: str | None = None
    meta_prefixes: tuple[str, ...] = ()
    """Field-name prefixes the profiler treats as store metadata rather than event content."""

    # ── expressions ─────────────────────────────────────────────────────────
    @abstractmethod
    def shape_expr(self, field: str, value: str) -> str | None:
        """Expression matching events whose ``field`` equals ``value``; None if not expressible."""

    @abstractmethod
    def exists_expr(self, path: str) -> str | None:
        """Expression matching events that carry ``path`` at all; None if not expressible."""

    def family_expr(self, family: str | None) -> str | None:
        """Expression selecting one record family (None family → no constraint)."""
        if family is None or self.default_family_key is None:
            return None
        return self.shape_expr(self.default_family_key, family)

    def and_expr(self, *exprs: str | None) -> str:
        """Combine expressions; the default is whitespace conjunction, which both Splunk's search
        language and Datadog's log query language use. ``None`` operands are dropped, so check the
        result of ``shape_expr`` / ``exists_expr`` yourself when that sub-expression is required —
        otherwise an unexpressible value silently degrades to the remaining operands."""
        return " ".join(e for e in exprs if e).strip()

    def or_expr(self, *exprs: str | None) -> str:
        """Combine expressions as a disjunction; the default wraps ``OR`` in parentheses, which
        both Splunk's search language and Datadog's log query language accept."""
        parts = [e for e in exprs if e]
        if not parts:
            return ""
        if len(parts) == 1:
            return parts[0]
        return "(" + " OR ".join(parts) + ")"

    # ── inventory + sampling ────────────────────────────────────────────────
    @abstractmethod
    def census(self, window_h: int = CENSUS_WINDOW_H) -> list[Asset]:
        """Metadata-only inventory of what the credentials can see, with counts in the window."""

    @abstractmethod
    def sample(
        self, asset: Asset, expr: str, limit: int, *, window_h: int = SAMPLE_WINDOW_H
    ) -> list[dict[str, Any]]:
        """Newest ``limit`` events matching ``expr`` within the asset."""

    @abstractmethod
    def sample_stratified(
        self,
        asset: Asset,
        expr: str,
        per_bucket: int,
        *,
        buckets: int = STRATIFIED_BUCKETS,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> tuple[list[dict[str, Any]], str]:
        """``per_bucket`` events from each of ``buckets`` equal time slices, plus a method label.
        A measurement over the whole window rather than the newest few seconds of a firehose."""

    # ── probes ──────────────────────────────────────────────────────────────
    def shape_counts(
        self,
        asset: Asset,
        family_expr: str | None,
        field: str,
        limit: int = 20,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> list[tuple[str, int]] | None:
        """Server-side event-shape distribution: (value, count) by ``field``. None = derive it from
        a sample instead (the default)."""
        return None

    @abstractmethod
    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        """Event count for ``expr`` over the last ``hours``. None = inconclusive."""

    def value_counts(self, asset: Asset, field: str, values: list[str], hours: int) -> dict[str, int]:
        """Exact counts for a BATCH of ``field`` values in one query. Values absent from the result
        are absent from the window; an empty dict means the probe could not run."""
        raise NotSupported(f"{self.key}: value_counts")

    def field_presence(
        self,
        asset: Asset,
        family_expr: str | None,
        paths: list[str],
        sample: int,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> dict[str, float]:
        """Per-path coverage (0..1) within the family. Empty dict = probe could not run."""
        raise NotSupported(f"{self.key}: field_presence")

    # ── optional extras ─────────────────────────────────────────────────────
    def list_services(self, asset: Asset) -> dict[str, str] | None:
        """Service name → adapter-native source pattern for assets that multiplex many services.
        None when the source has no such notion."""
        return None

    def compared_values(self, fragment: str, field: str) -> list[str]:
        """Values a consumer's query fragment compares ``field`` against, for advisory checks.
        Default: no opinion."""
        return []


# ── registry ────────────────────────────────────────────────────────────────

_ADAPTERS: dict[str, BaseAdapter] = {}


def register_adapter(adapter: BaseAdapter) -> BaseAdapter:
    if not adapter.key:
        raise ValueError("adapter.key must be set")
    _ADAPTERS[adapter.key] = adapter
    return adapter


def unregister_all() -> None:
    _ADAPTERS.clear()


def registered() -> tuple[str, ...]:
    return tuple(sorted(_ADAPTERS))


def get_adapter(key: str) -> BaseAdapter:
    try:
        return _ADAPTERS[key]
    except KeyError:
        raise KeyError(
            f"no source adapter registered for {key!r}; registered: {registered() or '(none)'}"
        ) from None


def adapter_for(asset: Asset | Mapping[str, Any]) -> BaseAdapter:
    source = asset.source if isinstance(asset, Asset) else asset["source"]
    return get_adapter(source)


def configure_from_env() -> tuple[str, ...]:
    """Register every adapter named in ``EVENTLEX_SOURCES`` (comma-separated keys) using each
    adapter's ``from_env()``. Unknown keys raise; misconfigured adapters raise SourceConfigError."""
    keys = [k.strip() for k in os.environ.get("EVENTLEX_SOURCES", "").split(",") if k.strip()]
    for key in keys:
        if key == "splunk":
            from eventlex.sources.splunk import SplunkAdapter

            register_adapter(SplunkAdapter.from_env())
        elif key == "datadog":
            from eventlex.sources.datadog import DatadogAdapter

            register_adapter(DatadogAdapter.from_env())
        elif key == "postgres_json":
            from eventlex.sources.postgres_json import PostgresJsonAdapter

            register_adapter(PostgresJsonAdapter.from_env())
        elif key == "jsonl":
            from eventlex.sources.jsonl import JsonlAdapter

            register_adapter(JsonlAdapter.from_env())
        elif key == "elasticsearch":
            from eventlex.sources.elasticsearch import ElasticsearchAdapter

            register_adapter(ElasticsearchAdapter.from_env())
        elif key == "opensearch":
            from eventlex.sources.elasticsearch import OpenSearchAdapter

            register_adapter(OpenSearchAdapter.from_env())
        else:
            raise KeyError(f"unknown source adapter key {key!r} in EVENTLEX_SOURCES")
    return registered()
