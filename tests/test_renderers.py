"""Tests for the ontology export + HTML renderers under scripts/.

scripts/ is a flat directory of standalone tools, not part of the eventlex package (the renderers
import each other the same way — by putting scripts/ on sys.path), so this module does the same
before importing them.

The contract under test:
  - the catalog-mode export (no database) is big enough to be a meaningful demo and internally
    consistent (every binding's class_key actually exists in the class list);
  - each of the three renderers turns that export into HTML that mentions every class and asset
    the export defines;
  - rendering the same document twice is byte-identical (no wall-clock, randomness, or dict/set
    ordering leaking into the output);
  - none of the three renderer source files hard-codes a vendor or realm name — every such label
    in their output has to have come from the export document, never from the renderer itself.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import export_ontology  # noqa: E402
import render_flow  # noqa: E402
import render_graph  # noqa: E402
import render_map  # noqa: E402

RENDERER_FILES = [SCRIPTS / "render_map.py", SCRIPTS / "render_graph.py", SCRIPTS / "render_flow.py"]
RENDER_FUNCS = [render_map.render, render_graph.render, render_flow.render]
BANNED_WORDS = ("splunk", "datadog", "okta", "auth0", "internal", "external")


@pytest.fixture(scope="module")
def catalog_export() -> dict:
    return export_ontology.build_export_from_catalog()


# ── export shape ──────────────────────────────────────────────────────────────


def test_catalog_export_has_enough_classes_and_assets(catalog_export):
    assert len(catalog_export["classes"]) >= 40
    assert len(catalog_export["assets"]) >= 3


def test_catalog_export_top_level_shape(catalog_export):
    for key in (
        "generated_at",
        "release_id",
        "realms",
        "classes",
        "assets",
        "event_bindings",
        "field_bindings",
        "identity_links",
        "canonical_fields",
        "gaps",
    ):
        assert key in catalog_export, f"export is missing {key!r}"
    assert catalog_export["release_id"] is None  # catalog mode never claims a release


def test_every_event_binding_class_key_exists_in_classes(catalog_export):
    class_keys = {c["class_key"] for c in catalog_export["classes"]}
    assert catalog_export["event_bindings"], "expected at least one event binding in the demo export"
    for b in catalog_export["event_bindings"]:
        assert b["class_key"] in class_keys, (
            f"event binding on {b['asset_id']} cites unknown class {b['class_key']!r}"
        )
        assert b["status"] == "candidate"  # nothing in the packaged corpus has been analyst-reviewed


def test_every_field_binding_class_key_exists_when_set(catalog_export):
    class_keys = {c["class_key"] for c in catalog_export["classes"]}
    assert catalog_export["field_bindings"], "expected at least one field binding in the demo export"
    for b in catalog_export["field_bindings"]:
        if b.get("class_key") is not None:
            assert b["class_key"] in class_keys


def test_asset_ids_are_source_colon_scope(catalog_export):
    for a in catalog_export["assets"]:
        assert a["asset_id"] == f"{a['source']}:{a['scope']}"


# ── renderer output ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("render_func", RENDER_FUNCS, ids=["map", "graph", "flow"])
def test_renderer_produces_html_document(render_func, catalog_export):
    out = render_func(catalog_export)
    assert out.lstrip().lower().startswith("<!doctype html>")
    assert "<html" in out and "</html>" in out


@pytest.mark.parametrize("render_func", RENDER_FUNCS, ids=["map", "graph", "flow"])
def test_renderer_mentions_every_class_and_asset(render_func, catalog_export):
    out = render_func(catalog_export)
    for c in catalog_export["classes"]:
        assert c["class_key"] in out, f"{c['class_key']} missing from renderer output"
    for a in catalog_export["assets"]:
        assert a["asset_id"] in out, f"{a['asset_id']} missing from renderer output"


@pytest.mark.parametrize("render_func", RENDER_FUNCS, ids=["map", "graph", "flow"])
def test_renderer_output_is_small(render_func, catalog_export):
    out = render_func(catalog_export)
    assert len(out.encode("utf-8")) < 400_000


# ── determinism ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("render_func", RENDER_FUNCS, ids=["map", "graph", "flow"])
def test_renderer_is_deterministic(render_func, catalog_export):
    first = render_func(catalog_export)
    second = render_func(catalog_export)
    assert first == second


def test_catalog_export_classes_are_deterministic():
    # generated_at is a wall-clock stamp and is allowed to differ; everything a renderer draws
    # from should not.
    a = export_ontology.build_export_from_catalog()
    b = export_ontology.build_export_from_catalog()
    assert a["classes"] == b["classes"]
    assert a["assets"] == b["assets"]
    assert a["event_bindings"] == b["event_bindings"]
    assert a["field_bindings"] == b["field_bindings"]
    assert a["gaps"] == b["gaps"]


# ── vocabulary-agnostic renderer source ─────────────────────────────────────────


@pytest.mark.parametrize("path", RENDERER_FILES, ids=[p.name for p in RENDERER_FILES])
def test_renderer_source_has_no_hardcoded_vendor_or_realm_words(path):
    text = path.read_text().lower()
    hits = {word: len(re.findall(re.escape(word), text)) for word in BANNED_WORDS}
    hits = {word: n for word, n in hits.items() if n}
    assert not hits, f"{path.name} hard-codes vendor/realm word(s): {hits}"


def test_banned_words_do_appear_in_the_export_data_itself(catalog_export):
    # Sanity check on the test above: the words are banned from renderer SOURCE, not from the
    # world. The demo corpus is Splunk/Okta/Auth0-flavoured, so at least one banned word should
    # show up in the data the renderers are handed -- otherwise the source-code check would be
    # trivially true for the wrong reason (an export with nothing to hide).
    blob = " ".join(a["asset_id"] for a in catalog_export["assets"]).lower()
    assert any(word in blob for word in BANNED_WORDS)


def test_render_graph_svg_is_deterministic_and_standalone(catalog_export):
    first = render_graph.render_svg(catalog_export)
    second = render_graph.render_svg(catalog_export)
    assert first == second
    assert first.startswith('<svg xmlns="http://www.w3.org/2000/svg"')
    assert first.rstrip().endswith("</svg>")
    assert "<script" not in first
