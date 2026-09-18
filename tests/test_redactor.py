"""Tests for eventlex.redactor — sensitivity gates, enum-like detection, and
per-value masking."""

from __future__ import annotations

from eventlex import redactor

ENUM_STAT = {
    "type": "string",
    "coverage": 0.98,
    "distinct": 3,
    "values": ["s", "f", "scp"],
    "high_cardinality": False,
}


def test_redactor_high_sensitivity_hides_values():
    out = redactor.redact_field("data.type", ENUM_STAT, "high")
    assert "values" not in out
    assert out["coverage"] == 0.98


def test_redactor_medium_sensitivity_shows_enum_values():
    out = redactor.redact_field("data.type", ENUM_STAT, "medium")
    assert out["values"] == ["s", "f", "scp"] or set(out["values"]) == {"s", "f", "scp"}


def test_redactor_identity_field_names_never_show_values():
    for path in (
        "event.message.user_name",
        "actor.alternateId",
        "client.ipAddress",
        "usr.email",
        "target[].displayName",
    ):
        out = redactor.redact_field(path, ENUM_STAT, "medium")
        assert "values" not in out, path


def test_redactor_masks_unsafe_values_individually():
    st = dict(ENUM_STAT, values=["ok_value", "someone@x.com", "10.1.2.3", "4111111111111111"])
    out = redactor.redact_field("data.type", st, "medium")
    assert out["values"] == ["ok_value"]
    assert out["values_masked"] == 3
