"""Tests for the packaged event_classes catalog (eventlex/catalog/event_classes.yaml).

The catalog is data an operator can extend or override (EVENTLEX_CATALOG_DIR); these tests are the
contract every class in it — shipped or added — must satisfy: the required keys are present, the
risk tier and canonical fields are drawn from eventlex's own vocabulary, and every citation is a
real, public URL from an allowed domain (never an internal rule id, ticket, chat channel, or
person).
"""

from __future__ import annotations

import re

import pytest
import yaml

from eventlex.core.vocab import CANONICAL_FIELDS, RISK_TIERS, load_catalog

CITATION_RE = re.compile(
    r"^https://("
    r"schema\.ocsf\.io|attack\.mitre\.org|developer\.okta\.com|help\.okta\.com|auth0\.com|"
    r"docs\.aws\.amazon\.com|docs\.github\.com|support\.google\.com|developers\.google\.com|"
    r"learn\.microsoft\.com|docs\.datadoghq\.com|docs\.splunk\.com"
    r")/"
)

REQUIRED_KEYS = {
    "class_key",
    "category",
    "description",
    "risk_tier",
    "canonical_fields",
    "analyst_terms",
    "external_refs",
}


@pytest.fixture(scope="module")
def catalog() -> dict:
    return load_catalog("event_classes")


@pytest.fixture(scope="module")
def classes(catalog) -> list[dict]:
    cls = catalog.get("classes") or []
    assert cls, "event_classes catalog defines no classes"
    return cls


def test_catalog_has_roughly_the_expected_number_of_classes(classes):
    # Not a strict count -- the catalog is meant to grow -- but a sanity floor so a loader bug that
    # silently drops most of the file is caught immediately.
    assert len(classes) >= 40


def test_no_duplicate_class_keys(classes):
    keys = [c["class_key"] for c in classes]
    dupes = {k for k in keys if keys.count(k) > 1}
    assert not dupes, f"duplicate class_key(s): {sorted(dupes)}"


@pytest.mark.parametrize(
    "cls", load_catalog("event_classes").get("classes") or [], ids=lambda c: c["class_key"]
)
def test_every_class_has_required_keys(cls):
    missing = REQUIRED_KEYS - set(cls)
    assert not missing, f"{cls.get('class_key')} is missing keys: {sorted(missing)}"
    assert cls["class_key"] and "." in cls["class_key"], "class_key must be dotted (category.name)"
    assert cls["description"].strip()
    assert isinstance(cls["analyst_terms"], list) and cls["analyst_terms"]


@pytest.mark.parametrize(
    "cls", load_catalog("event_classes").get("classes") or [], ids=lambda c: c["class_key"]
)
def test_risk_tier_is_in_the_fixed_vocabulary(cls):
    assert cls["risk_tier"] in RISK_TIERS, (
        f"{cls['class_key']}: risk_tier {cls['risk_tier']!r} not in {RISK_TIERS}"
    )


@pytest.mark.parametrize(
    "cls", load_catalog("event_classes").get("classes") or [], ids=lambda c: c["class_key"]
)
def test_canonical_fields_are_a_subset_of_the_vocabulary(cls):
    fields = cls.get("canonical_fields") or {}
    assert fields, f"{cls['class_key']}: canonical_fields is empty"
    unknown = set(fields) - set(CANONICAL_FIELDS)
    assert not unknown, f"{cls['class_key']}: unknown canonical_fields {sorted(unknown)}"
    for field, spec in fields.items():
        assert isinstance(spec, dict) and "required" in spec, f"{cls['class_key']}.{field} missing 'required'"
        assert isinstance(spec["required"], bool)


@pytest.mark.parametrize(
    "cls", load_catalog("event_classes").get("classes") or [], ids=lambda c: c["class_key"]
)
def test_external_refs_shape_and_citations(cls):
    refs = cls.get("external_refs") or {}
    assert set(refs) <= {"citations", "crosswalks"}, (
        f"{cls['class_key']}: unexpected external_refs keys {set(refs)}"
    )
    assert "crosswalks" in refs and isinstance(refs["crosswalks"], dict)
    citations = refs.get("citations") or []
    assert citations, f"{cls['class_key']}: no citations"
    for url in citations:
        assert url.startswith("https://"), f"{cls['class_key']}: citation not https: {url!r}"
        assert CITATION_RE.match(url), f"{cls['class_key']}: citation not from an allowed domain: {url!r}"


def test_class_keys_and_categories_are_generic_lower_snake_case(classes):
    # Structural guard against the exact class of leak this catalog was generalised away from --
    # an internal rule id, ticket prefix, or product codename surviving a copy-paste. Rather than
    # enumerate internal terms (which would itself spell them out in this repository), require every
    # class_key and category to be plain lower-snake-case dotted identifiers: a generic vocabulary
    # name can always take that shape, an internal id/ticket/codename generally cannot.
    key_re = re.compile(r"^[a-z][a-z_]*\.[a-z][a-z_]*$")
    category_re = re.compile(r"^[a-z][a-z_]*$")
    for c in classes:
        assert key_re.match(c["class_key"]), (
            f"class_key not generic lower_snake_case.dotted: {c['class_key']!r}"
        )
        assert category_re.match(c["category"]), (
            f"{c['class_key']}: category not lower_snake_case: {c['category']!r}"
        )


def test_yaml_file_itself_has_no_duplicate_keys():
    """Belt-and-suspenders: PyYAML silently keeps the LAST of a duplicate mapping key, so a
    hand-authored catalog with a copy-paste class_key collision would not otherwise be caught."""
    from eventlex.core.vocab import DEFAULT_CATALOG_DIR

    path = DEFAULT_CATALOG_DIR / "event_classes.yaml"
    seen_keys: list[str] = []

    class _DupeCheckingLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key == "class_key":
                seen_keys.append(loader.construct_object(value_node, deep=deep))
            if key in mapping:
                raise ValueError(f"duplicate key {key!r} in mapping at line {node.start_mark.line + 1}")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _DupeCheckingLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
    with path.open("r", encoding="utf-8") as fh:
        yaml.load(fh, Loader=_DupeCheckingLoader)  # noqa: S506 -- SafeLoader subclass, trusted file

    dupes = {k for k in seen_keys if seen_keys.count(k) > 1}
    assert not dupes, f"duplicate class_key(s) in the raw YAML: {sorted(dupes)}"
