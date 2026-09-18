"""Tests for eventlex.core.vocab — catalog-driven vocabulary and normalization helpers."""

from __future__ import annotations

import re

import pytest

from eventlex.core import vocab


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("iso3166_alpha2", "iso3166_alpha2"),  # exact
        ("iso-3166-alpha2", "iso3166_alpha2"),  # alias
        ("country_code", "iso3166_alpha2"),  # alias
        ("full_name", "country_name"),  # alias
        ("country_name", "country_name"),  # exact
        ("ipv4/ipv6", "ip_address"),  # alias
        ("okta admin hostname", "hostname"),  # heuristic (contains "host")
        ("hostname", "hostname"),  # exact
        ("url-path", "url_path"),  # heuristic (contains "url")
        ("EMAIL", "email"),  # exact, case-insensitive
        ("uuid v4", "uuid"),  # heuristic (contains "uuid")
        ("epoch millis", "epoch_seconds"),  # heuristic (contains "epoch")
        ("ISO 8601 timestamp", "iso8601"),  # heuristic (contains "8601")
        ("something else entirely", None),  # unknown
        ("", None),  # empty
        (None, None),  # absent
    ],
)
def test_normalize_value_format(raw, expected):
    assert vocab.normalize_value_format(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("external", "external"),  # key
        ("internal", "internal"),  # key
        ("customer", "external"),  # alias
        ("customers", "external"),  # alias
        ("employee", "internal"),  # alias
        ("staff", "internal"),  # alias
        ("EXTERNAL", "external"),  # case-insensitive key
        ("something else", None),  # unknown
        ("", None),  # empty
        (None, None),  # absent
    ],
)
def test_normalize_realm(raw, expected):
    assert vocab.normalize_realm(raw) == expected


def test_identity_fields_are_a_subset_of_canonical_fields():
    assert vocab.IDENTITY_FIELDS
    assert vocab.IDENTITY_FIELDS <= set(vocab.CANONICAL_FIELDS)


def test_canonical_field_names_are_generic_snake_case():
    """Field names are lower snake_case identifiers with no vendor or company nouns baked in."""
    for name in vocab.CANONICAL_FIELDS:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", name), name
    assert "tenant_id" in vocab.CANONICAL_FIELDS


def test_reload_catalogs_override_adds_new_entries_and_keeps_defaults(tmp_path, monkeypatch):
    """EVENTLEX_CATALOG_DIR merges new fields/realms in over the packaged defaults rather than
    replacing them; unsetting the override and reloading again restores the packaged state."""
    override_dir = tmp_path / "catalog"
    override_dir.mkdir()
    (override_dir / "canonical_fields.yaml").write_text(
        'fields:\n  custom_widget_id: { description: "Custom widget identifier" }\n'
    )
    (override_dir / "realms.yaml").write_text(
        "realms:\n"
        "  partner:\n"
        '    description: "Partner-owned identities"\n'
        '    sensitivity_notes: "n/a"\n'
        "    aliases: [vendor_partner]\n"
    )
    try:
        monkeypatch.setenv("EVENTLEX_CATALOG_DIR", str(override_dir))
        vocab.reload_catalogs()

        assert "custom_widget_id" in vocab.CANONICAL_FIELDS
        assert "actor_user" in vocab.CANONICAL_FIELDS  # packaged default still present

        assert "partner" in vocab.ASSET_REALMS
        assert "external" in vocab.ASSET_REALMS  # packaged default still present
        assert vocab.normalize_realm("vendor_partner") == "partner"
    finally:
        monkeypatch.delenv("EVENTLEX_CATALOG_DIR", raising=False)
        vocab.reload_catalogs()

    # Reloading with the override cleared restores exactly the packaged vocabulary.
    assert "custom_widget_id" not in vocab.CANONICAL_FIELDS
    assert "partner" not in vocab.ASSET_REALMS
    assert "actor_user" in vocab.CANONICAL_FIELDS
    assert "external" in vocab.ASSET_REALMS
