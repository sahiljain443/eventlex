"""Tests for eventlex.profiling — flatten/type-inference/field-stats and the
discriminator heuristic (known-binding wins; metadata fields excluded)."""

from __future__ import annotations

from eventlex import profiling

OKTA_ISH = [
    {
        "eventType": "user.session.start",
        "actor": {"alternateId": f"u{i}@x.com"},
        "client": {"ipAddress": "10.0.0.1", "geographicalContext": {"country": "India"}},
        "outcome": {"result": "SUCCESS"},
        "_bkt": "meta",
        "splunk_server": "s1",
    }
    for i in range(8)
] + [
    {
        "eventType": "user.mfa.factor.update",
        "actor": {"alternateId": "u9@x.com"},
        "outcome": {"result": "SUCCESS"},
    }
    for _ in range(2)
]


def test_flatten_dotted_paths_and_arrays():
    flat = profiling.flatten({"a": {"b": 1}, "t": [{"id": "x"}], "s": ["v"]})
    assert flat == {"a.b": 1, "t[].id": "x", "s[]": "v"}


def test_field_stats_coverage_and_meta_exclusion():
    stats = profiling.field_stats(OKTA_ISH)
    assert stats["eventType"]["coverage"] == 1.0
    assert stats["client.geographicalContext.country"]["coverage"] == 0.8
    assert stats["client.ipAddress"]["type"] == "ip"
    assert "_bkt" not in stats and "splunk_server" not in stats


def test_discriminator_prefers_event_type_named_field():
    stats = profiling.field_stats(OKTA_ISH)
    assert profiling.pick_discriminator(stats) == "eventType"


def test_discriminator_known_binding_wins():
    stats = profiling.field_stats(OKTA_ISH)
    assert profiling.pick_discriminator(stats, known="outcome.result") == "outcome.result"


def test_discriminator_rejects_high_cardinality():
    events = [{"only_field": f"unique-{i}"} for i in range(60)]
    stats = profiling.field_stats(events)
    assert profiling.pick_discriminator(stats) is None


def test_discriminator_refuses_hostname_valued_fields():
    # `host` is low-cardinality and fully covered, but its values are EC2
    # hostnames — not event types. The honest answer is None, not a guess.
    events = [{"host": f"ip-203-0-113-{i % 3}.compute.amazonaws.com", "msg": "x"} for i in range(30)]
    stats = profiling.field_stats(events)
    assert profiling.pick_discriminator(stats) is None
    assert not profiling.values_look_like_event_types(
        [
            "ip-203-0-113-2.compute.amazonaws.com",
            "ip-203-0-113-3.compute.amazonaws.com",
            "ip-203-0-113-4.compute.amazonaws.com",
        ]
    )


def test_discriminator_accepts_token_valued_field_without_event_name():
    # CloudTrail-style: the field is not named like an event type but its
    # values are clearly event tokens.
    events = [{"api": v} for v in ("AssumeRole", "GetObject", "PutObject", "ListBuckets") * 10]
    stats = profiling.field_stats(events)
    assert profiling.pick_discriminator(stats) == "api"
    assert profiling.values_look_like_event_types(["user.session.start", "app.oauth2.as.token.grant", "scp"])
    assert not profiling.values_look_like_event_types(["a", "b"])  # too few to judge
    assert not profiling.values_look_like_event_types(["ok", "2024-01-01T10:00:00Z", "x"])


def test_field_stats_accepts_custom_meta_prefixes():
    events = [{"vendor_meta": "x", "eventType": "a"}] * 5
    default_stats = profiling.field_stats(events)
    assert "vendor_meta" in default_stats
    scoped_stats = profiling.field_stats(events, meta_prefixes=("vendor_",))
    assert "vendor_meta" not in scoped_stats
    assert "eventType" in scoped_stats
