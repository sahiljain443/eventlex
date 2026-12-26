"""Tests for the Elasticsearch & OpenSearch adapter (eventlex.sources.elasticsearch)."""

from __future__ import annotations

import pytest

from eventlex.resolver.fragments import compared_values, es_compared_values
from eventlex.sources import Asset, SourceConfigError, configure_from_env, get_adapter, unregister_all
from eventlex.sources.elasticsearch import ElasticsearchAdapter, OpenSearchAdapter


def test_es_expression_golden_strings_and_safety() -> None:
    a = ElasticsearchAdapter("https://es.example.net:9200", api_key="k")
    assert a.shape_expr("event.action", "user.session.start") == 'event.action:"user.session.start"'
    assert a.exists_expr("client.ip") == "_exists_:client.ip"
    assert a.exists_expr("target[].alternateId") == "_exists_:target.alternateId"
    assert a.and_expr(a.shape_expr("a", "b"), None, a.exists_expr("c")) == 'a:"b" AND _exists_:c'
    assert a.or_expr(a.shape_expr("a", "x"), a.shape_expr("a", "y")) == '(a:"x" OR a:"y")'
    # Injection attempt rejected cleanly.
    assert a.shape_expr("event.action", 'x" OR 1=1') is None
    assert a.exists_expr("bad field!") is None

    frag = '(event.action:"user.session.start" OR event.action:"user.bogus")'
    assert a.compared_values(frag, "event.action") == ["user.bogus", "user.session.start"]
    assert es_compared_values("event.action:(s OR f OR gd_*)", "event.action") == {"s", "f"}
    assert compared_values("elasticsearch", frag, "event.action") == {"user.bogus", "user.session.start"}
    assert compared_values("opensearch", frag, "event.action") == {"user.bogus", "user.session.start"}


def test_es_census_sampling_and_probes_with_mocked_transport(monkeypatch) -> None:
    a = ElasticsearchAdapter("https://es.example.net:9200", token="tok")
    calls: list[tuple[str, str, dict | None]] = []

    def fake_request(method, path, *, payload=None):
        calls.append((method, path, payload))
        if path.startswith("/_cat/indices"):
            return [
                {"index": ".kibana_1", "docs.count": "12"},
                {"index": "logs-okta", "docs.count": "4500"},
                {"index": "logs-cloudtrail", "docs.count": "900"},
            ]
        if path.endswith("/_count"):
            return {"count": 42}
        if path.endswith("/_search"):
            aggs = (payload or {}).get("aggs") or {}
            if "shapes" in aggs:
                return {
                    "aggregations": {
                        "shapes": {
                            "buckets": [
                                {"key": "user.session.start", "doc_count": 300},
                                {"key": "user.mfa.factor.update", "doc_count": 15},
                            ]
                        }
                    }
                }
            if "vals" in aggs:
                return {
                    "aggregations": {
                        "vals": {
                            "buckets": {
                                "user.session.start": {"doc_count": 300},
                                "missing": {"doc_count": 0},
                            }
                        }
                    }
                }
            if "present" in aggs:
                return {
                    "hits": {"total": {"value": 100}},
                    "aggregations": {
                        "present": {
                            "buckets": {
                                "actor.alternateId": {"doc_count": 100},
                                "client.ipAddress": {"doc_count": 85},
                            }
                        }
                    },
                }
            return {
                "hits": {
                    "hits": [
                        {
                            "_source": {
                                "eventType": "user.session.start",
                                "actor": {"alternateId": "u@example.com"},
                            }
                        }
                    ]
                }
            }
        raise AssertionError(f"unexpected request: {method} {path}")

    monkeypatch.setattr(a, "_request", fake_request)

    assets = a.census()
    assert [x.asset_id for x in assets] == ["elasticsearch:logs-okta", "elasticsearch:logs-cloudtrail"]
    assert assets[0].count == 4500

    okta = assets[0]
    assert a.count(okta, 'eventType:"user.session.start"', 24) == 42
    assert a.shape_counts(okta, None, "eventType") == [
        ("user.session.start", 300),
        ("user.mfa.factor.update", 15),
    ]
    assert a.value_counts(okta, "eventType", ["user.session.start", "missing"], 24) == {
        "user.session.start": 300
    }
    assert a.field_presence(okta, None, ["actor.alternateId", "client.ipAddress"], 200) == {
        "actor.alternateId": 1.0,
        "client.ipAddress": 0.85,
    }
    rows = a.sample(okta, "", 5)
    assert len(rows) == 1 and rows[0]["eventType"] == "user.session.start"

    # Path-traversal selectors are rejected cleanly without calling the server.
    bad = Asset("elasticsearch:bad", "elasticsearch", "bad", selector="../_all")
    assert a.sample(bad, "", 5) == []
    assert a.count(bad, "", 24) is None


def test_es_and_opensearch_from_env(monkeypatch) -> None:
    monkeypatch.delenv("EVENTLEX_ES_URL", raising=False)
    monkeypatch.delenv("EVENTLEX_OPENSEARCH_URL", raising=False)
    with pytest.raises(SourceConfigError):
        ElasticsearchAdapter.from_env()

    unregister_all()
    try:
        monkeypatch.setenv("EVENTLEX_SOURCES", "elasticsearch,opensearch")
        monkeypatch.setenv("EVENTLEX_ES_URL", "https://es.example.net:9200")
        monkeypatch.setenv("EVENTLEX_ES_API_KEY", "test-api-key")
        monkeypatch.setenv("EVENTLEX_OPENSEARCH_URL", "https://os.example.net:9200")
        monkeypatch.setenv("EVENTLEX_OPENSEARCH_USER", "reader")
        monkeypatch.setenv("EVENTLEX_OPENSEARCH_PASSWORD", "pw")
        reg = configure_from_env()
        assert "elasticsearch" in reg and "opensearch" in reg
        assert isinstance(get_adapter("elasticsearch"), ElasticsearchAdapter)
        assert isinstance(get_adapter("opensearch"), OpenSearchAdapter)
        assert get_adapter("opensearch").base == "https://os.example.net:9200"
    finally:
        unregister_all()
