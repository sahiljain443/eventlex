"""Vocabulary and trust constants.

Canonical fields, value formats and identity realms are loaded from YAML catalogs. Defaults ship
inside the package (``eventlex/catalog/``); a deployment may override or extend them by pointing
``EVENTLEX_CATALOG_DIR`` at a directory holding files of the same names — top-level mappings
(``fields``, ``formats``, ``realms``) are merged key by key over the defaults.

Everything a proposer may bind, a consumer may declare it needs, and a migration CHECK constraint
must agree on lives here, so the vocabularies cannot drift apart.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CATALOG_DIR = Path(__file__).resolve().parent.parent / "catalog"


def catalog_dir() -> Path | None:
    """Directory of override catalogs, or None when only the packaged defaults apply."""
    raw = os.environ.get("EVENTLEX_CATALOG_DIR")
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_dir() else None


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"catalog {path} must be a mapping at the top level")
    return data


def load_catalog(name: str) -> dict[str, Any]:
    """Load ``<name>.yaml`` from the packaged defaults, merged with any override directory."""
    base = _read(DEFAULT_CATALOG_DIR / f"{name}.yaml")
    override_dir = catalog_dir()
    if override_dir is None:
        return base
    over = _read(override_dir / f"{name}.yaml")
    merged = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merged[key] = {**base[key], **value}
        else:
            merged[key] = value
    return merged


# ── fixed vocabularies (not catalog-driven) ──────────────────────────────────

RISK_TIERS = ("critical", "high", "medium", "low")

# Binding provenance. imported_mapping = lifted from a curated mapping file; imported_knowledge =
# a cited fact from a source of record (documentation, an internal catalog); discovery_llm = a
# model's proposal grounded in a profile; analyst = a human's word.
PROVENANCES = ("discovery_llm", "analyst", "imported_mapping", "imported_knowledge")
KNOWLEDGE_PROVENANCE = "imported_knowledge"

# Proposals in these statuses may still receive an analyst verdict. auto_published stays
# resolvable so an automatic publish is always reviewable and revertible after the fact.
RESOLVABLE_STATUSES = ("pending_validation", "validated", "pending_review", "auto_published")

# Flags resolve with keep / retire, never approve / reject.
FLAG_PROPOSAL_TYPES = frozenset({"reverify_drift", "outcome_low"})

RELEASE_SESSION_MINUTES = 30
ANALYST_SESSION_SUMMARY = "analyst review session"

ASSET_SENSITIVITIES = ("low", "medium", "high", "restricted")
ASSET_STATUSES_SETTABLE = ("registered", "disabled")
IDENTITY_LINK_PROVENANCES = ("authoritative", "analyst_confirmed", "observed", "llm_suggested")

# The two binding tables. Every table name interpolated into SQL anywhere in eventlex passes
# through check_binding_table() first.
BINDING_TABLES = ("event_bindings", "field_bindings")


def check_binding_table(table: str) -> str:
    if table not in BINDING_TABLES:
        raise ValueError(f"unknown binding table {table!r}; expected one of {BINDING_TABLES}")
    return table


# Skip reason for a new-mapping approval blocked by a DIFFERENT published mapping of the same fact.
CONFLICTS_WITH_PUBLISHED = "conflicts_with_published"

# ── auto-publish policy ──────────────────────────────────────────────────────
#
# structural       (default) confidence floor AND the structural gates: first binding of a class
#                  on an asset, a discriminator field not yet published on the asset, identity
#                  fields, and field coverage below AUTO_PUBLISH_FIELD_COVERAGE_FLOOR all require
#                  a human.
# confidence_only  confidence floor alone decides; the structural gates are off. Reviewability
#                  of the auto_published lane becomes the primary control.
# none             nothing publishes without a human.
# Regardless of policy: failed or inconclusive validation and conflicts with a published row
# never auto-publish, and non-binding proposal types (new classes, identity links, edits,
# deprecations, drift/outcome flags) are always analyst-gated.
AUTO_PUBLISH_POLICIES = ("structural", "confidence_only", "none")


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


AUTO_PUBLISH_POLICY = os.environ.get("EVENTLEX_AUTO_PUBLISH_POLICY", "structural").strip().lower()
if AUTO_PUBLISH_POLICY not in AUTO_PUBLISH_POLICIES:
    AUTO_PUBLISH_POLICY = "structural"
AUTO_PUBLISH_CONFIDENCE_FLOOR = _float_env("EVENTLEX_AUTO_PUBLISH_FLOOR", 0.85)
AUTO_PUBLISH_FIELD_COVERAGE_FLOOR = _float_env("EVENTLEX_AUTO_PUBLISH_COVERAGE_FLOOR", 0.5)

# ── catalog-driven vocabularies ──────────────────────────────────────────────

CANONICAL_FIELDS: tuple[str, ...] = ()
IDENTITY_FIELDS: frozenset[str] = frozenset()
FIELD_DESCRIPTIONS: dict[str, str] = {}
FIELD_CROSSWALKS: dict[str, dict[str, str]] = {}
VALUE_FORMATS: tuple[str, ...] = ()
VALUE_FORMAT_DESCRIPTIONS: dict[str, str] = {}
_VALUE_FORMAT_ALIASES: dict[str, str] = {}
_VALUE_FORMAT_HEURISTICS: tuple[tuple[str, str], ...] = ()
ASSET_REALMS: tuple[str, ...] = ()
REALM_ALIASES: dict[str, str] = {}
REALM_DESCRIPTIONS: dict[str, dict[str, str]] = {}


def reload_catalogs() -> None:
    """(Re)load the catalog-driven vocabularies. Called at import; call again after changing
    ``EVENTLEX_CATALOG_DIR`` (tests, admin tooling)."""
    global CANONICAL_FIELDS, IDENTITY_FIELDS, FIELD_DESCRIPTIONS, FIELD_CROSSWALKS
    global VALUE_FORMATS, VALUE_FORMAT_DESCRIPTIONS, _VALUE_FORMAT_ALIASES, _VALUE_FORMAT_HEURISTICS
    global ASSET_REALMS, REALM_ALIASES, REALM_DESCRIPTIONS

    fields = load_catalog("canonical_fields").get("fields") or {}
    if not fields:
        raise RuntimeError("canonical_fields catalog defines no fields")
    CANONICAL_FIELDS = tuple(fields.keys())
    IDENTITY_FIELDS = frozenset(k for k, v in fields.items() if isinstance(v, dict) and v.get("identity"))
    FIELD_DESCRIPTIONS = {k: str((v or {}).get("description", "")) for k, v in fields.items()}
    FIELD_CROSSWALKS = {
        k: {str(lbl): str(name) for lbl, name in ((v or {}).get("crosswalks") or {}).items()}
        for k, v in fields.items()
        if isinstance(v, dict) and v.get("crosswalks")
    }

    vf = load_catalog("value_formats")
    formats = vf.get("formats") or {}
    if not formats:
        raise RuntimeError("value_formats catalog defines no formats")
    VALUE_FORMATS = tuple(formats.keys())
    VALUE_FORMAT_DESCRIPTIONS = {k: str((v or {}).get("description", "")) for k, v in formats.items()}
    aliases: dict[str, str] = {}
    for key, spec in formats.items():
        for alias in (spec or {}).get("aliases") or []:
            aliases[str(alias).strip().lower()] = key
    _VALUE_FORMAT_ALIASES = aliases
    _VALUE_FORMAT_HEURISTICS = tuple(
        (str(h["contains"]).lower(), str(h["format"]))
        for h in vf.get("heuristics") or []
        if isinstance(h, dict) and h.get("contains") and h.get("format") in formats
    )

    realms = load_catalog("realms").get("realms") or {}
    if not realms:
        raise RuntimeError("realms catalog defines no realms")
    ASSET_REALMS = tuple(realms.keys())
    ralias: dict[str, str] = {}
    for key, spec in realms.items():
        for alias in (spec or {}).get("aliases") or []:
            ralias[str(alias).strip().lower()] = key
    REALM_ALIASES = ralias
    REALM_DESCRIPTIONS = {
        k: {
            "description": " ".join(str((v or {}).get("description", "")).split()),
            "sensitivity_notes": " ".join(str((v or {}).get("sensitivity_notes", "")).split()),
        }
        for k, v in realms.items()
    }


reload_catalogs()


def normalize_value_format(raw: Any) -> str | None:
    """Map free text onto VALUE_FORMATS; None when nothing fits (callers keep the raw string in
    evidence if they want it)."""
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    if s in VALUE_FORMATS:
        return s
    if s in _VALUE_FORMAT_ALIASES:
        return _VALUE_FORMAT_ALIASES[s]
    for needle, fmt in _VALUE_FORMAT_HEURISTICS:
        if needle in s:
            return fmt
    return None


def normalize_realm(raw: Any) -> str | None:
    """Accept a realm key or any of its aliases; None for empty or unknown."""
    if raw is None:
        return None
    key = str(raw).strip().lower()
    if not key:
        return None
    key = REALM_ALIASES.get(key, key)
    return key if key in ASSET_REALMS else None
