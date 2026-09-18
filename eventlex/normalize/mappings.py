"""Loader for the per-asset mapping YAML format.

A mapping file describes one telemetry asset: how to dispatch a raw event onto an event class
(``dispatch_key`` + ``activity_map``) and where each canonical field lives on the raw event
(``field_mapping``). See :mod:`eventlex.discovery.mapping_import` for the full file format and for
what happens to these documents (published ontology bindings) — this module is only the read side:
no database, no scope registry (that is :mod:`eventlex.sources.scopes`), just YAML in, dicts out.
Both the discovery-side importer and the normalizer's :mod:`eventlex.normalize.derive` read mapping
files through here so the two can never disagree about what a file says.

Files live in one directory, named ``EVENTLEX_MAPPINGS_DIR``, one file per asset::

    okta.example.yaml:
        asset_id: splunk:idp_okta
        dispatch_key: eventType
        activity_map:
          user.session.start: {class_key: authentication.session_start, confidence: 0.95}
        field_mapping:
          actor_user: {path: actor.alternateId}
          geo_country: {path: client.geographicalContext.country, value_format: country_name}
        dedup_key_fields: [uuid]

A file may declare its asset_id explicitly (``asset_id:`` key, as above) or, if omitted, it is
derived from the filename pattern ``<source>__<scope>.yaml`` (e.g. ``splunk__okta.yaml``).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from eventlex.logging import get_logger

log = get_logger(__name__)


def mappings_dir() -> Path | None:
    raw = os.environ.get("EVENTLEX_MAPPINGS_DIR")
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_dir() else None


def _asset_id_from_filename(path: Path) -> str | None:
    stem = path.stem
    if "__" in stem:
        source, _, scope = stem.partition("__")
        if source and scope:
            return f"{source}:{scope}"
    return None


def _load_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    if not isinstance(doc, dict):
        raise ValueError(f"mapping file {path} must be a mapping at the top level")
    asset_id = str(doc.get("asset_id") or "").strip() or _asset_id_from_filename(path)
    if not asset_id:
        raise ValueError(
            f"mapping file {path} has no asset_id key and its filename is not <source>__<scope>.yaml"
        )
    doc = dict(doc)
    doc["asset_id"] = asset_id
    doc["_file"] = path.name
    return doc


def load_mapping_files(directory: Path | None = None) -> list[dict[str, Any]]:
    """One normalized mapping document per ``*.yaml``/``*.yml`` file in the directory, each
    carrying its own ``asset_id`` and its source filename (``_file``). Empty when the directory is
    unset or missing. A file that cannot be resolved to an asset_id is skipped with a warning
    rather than failing the whole load."""
    directory = directory if directory is not None else mappings_dir()
    if directory is None:
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml")):
        try:
            out.append(_load_file(path))
        except ValueError as e:
            log.warning("mapping file skipped", extra={"file": path.name, "error": str(e)})
    return out


def load_mapping(asset_id: str, directory: Path | None = None) -> dict[str, Any]:
    """The mapping document for ``asset_id`` (e.g. ``"splunk:idp_okta"``). Raises ``KeyError`` when no
    file resolves to that asset — callers that want a floor mapping instead fall back on their own
    default (see :mod:`eventlex.normalize.derive`)."""
    for doc in load_mapping_files(directory):
        if doc["asset_id"] == asset_id:
            return doc
    raise KeyError(f"no mapping file for asset {asset_id!r}")


def has_mapping(asset_id: str, directory: Path | None = None) -> bool:
    try:
        load_mapping(asset_id, directory)
        return True
    except KeyError:
        return False


def field_paths(asset_id: str, directory: Path | None = None) -> dict[str, Any]:
    """``{canonical_field: raw_path}`` for ``asset_id`` — the ``path`` (or list of candidate
    paths) out of each ``field_mapping`` entry, dropping the ``value_format`` annotation."""
    doc = load_mapping(asset_id, directory)
    out: dict[str, Any] = {}
    for field, spec in (doc.get("field_mapping") or {}).items():
        out[field] = spec.get("path") if isinstance(spec, dict) else spec
    return out


def value_formats(asset_id: str, directory: Path | None = None) -> dict[str, str]:
    """``{canonical_field: value_format}`` for the entries of ``asset_id``'s mapping that declare
    one."""
    doc = load_mapping(asset_id, directory)
    out: dict[str, str] = {}
    for field, spec in (doc.get("field_mapping") or {}).items():
        if isinstance(spec, dict) and spec.get("value_format"):
            out[field] = str(spec["value_format"])
    return out
