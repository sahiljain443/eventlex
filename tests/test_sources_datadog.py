"""Golden-string tests for the Datadog Logs adapter."""

from __future__ import annotations

import pytest

from eventlex.sources import Asset
from eventlex.sources.datadog import DatadogAdapter, strip_envelope, time_buckets


@pytest.fixture
def adapter() -> DatadogAdapter:
    return DatadogAdapter("datadoghq.com", "api", "app")


@pytest.fixture
def asset() -> Asset:
    return Asset("datadog:idp", "datadog", "idp", selector="source:idp")


def test_expressions_strip_the_search_api_envelope(adapter: DatadogAdapter) -> None:
    assert adapter.shape_expr("attributes.attributes.data.type", "s") == '@data.type:"s"'
    assert (
        adapter.exists_expr("attributes.attributes.results[].location.country")
        == "@results.location.country:*"
    )
    assert adapter.shape_expr("attributes.host", "s") is None  # outside the envelope
    assert adapter.shape_expr("attributes.attributes.results[].x", "s") is None  # arrays not addressable
    assert adapter.family_expr("anything") is None  # no family concept
    assert strip_envelope("attributes.attributes.a.b") == "a.b" and strip_envelope("x") is None


def test_time_buckets_are_absolute_iso_pairs() -> None:
    buckets = time_buckets(24, 4)
    assert len(buckets) == 4
    assert all(a.endswith("Z") and b.endswith("Z") for a, b in buckets)
    assert buckets[0][0] < buckets[-1][1]


def test_probes_translate_to_aggregate_payloads(adapter: DatadogAdapter, asset: Asset, monkeypatch) -> None:
    payloads: list[dict] = []

    def fake_aggregate(payload):
        payloads.append(payload)
        if payload.get("group_by"):
            return {"data": {"buckets": [{"by": {"@data.type": "s"}, "computes": {"c0": 5}}]}}
        return {"data": {"buckets": [{"computes": {"c0": 42}}]}}

    monkeypatch.setattr(adapter, "aggregate", fake_aggregate)
    assert adapter.count(asset, adapter.shape_expr("attributes.attributes.data.type", "s"), 24) == 42
    assert payloads[-1]["filter"]["query"] == 'source:idp @data.type:"s"'
    assert adapter.value_counts(asset, "attributes.attributes.data.type", ["s", "f", 'bad"'], 24) == {"s": 5}
    assert payloads[-1]["filter"]["query"] == 'source:idp @data.type:("s" OR "f")'
    assert payloads[-1]["group_by"][0]["facet"] == "@data.type"


def test_field_presence_is_a_ratio_of_counts(adapter: DatadogAdapter, asset: Asset, monkeypatch) -> None:
    def fake_count(a, expr, hours):
        return 100 if expr == "" else 25

    monkeypatch.setattr(adapter, "count", fake_count)
    out = adapter.field_presence(asset, None, ["attributes.attributes.data.ip", "not.in.envelope"], 500)
    assert out == {"attributes.attributes.data.ip": 0.25}


def test_inconclusive_when_aggregate_fails(adapter: DatadogAdapter, asset: Asset, monkeypatch) -> None:
    def boom(payload):
        raise RuntimeError("facet not enabled")

    monkeypatch.setattr(adapter, "aggregate", boom)
    assert adapter.count(asset, "", 24) is None
    assert adapter.value_counts(asset, "attributes.attributes.data.type", ["s"], 24) == {}
