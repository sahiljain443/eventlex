"""Canonical-column derivation — turn a raw event into eventlex's canonical field values, in one
place so nothing downstream re-derives them with slightly different logic.

Field authority order:

  1. published ontology bindings for the asset (``bindings``, e.g. from
     :mod:`eventlex.normalize.bindings`) — each measured against live events and re-verified;
  2. the asset's own mapping file (:mod:`eventlex.normalize.mappings`);
  3. :data:`DEFAULT_FIELD_MAPPING` — a short list of common raw field-name guesses, so an asset with
     no mapping file yet still stages the columns most detections need instead of nothing.

A binding whose path resolves to nothing on a given event falls through to the mapping tier, so a
partially-covered binding never blanks a column the mapping file would have filled.

Values are then normalized per column (``geo_country`` -> ISO alpha-2 where the name is known; IP
columns stripped of ports/brackets) so a canonical column means the same thing whichever asset
produced it.
"""

from __future__ import annotations

import json
import re
from typing import Any

from eventlex.normalize.jsonpath import resolve_first, resolve_jsonpath
from eventlex.normalize.mappings import field_paths, has_mapping

# Columns that must survive as something Postgres' INET type will accept; anything that does not
# parse becomes None rather than failing an insert.
IP_COLUMNS = ("src_ip", "actor_ip", "dst_ip")

VIA_BINDING = "binding"
VIA_MAPPING = "mapping"
VIA_DEFAULT = "default"

# The floor mapping: common raw field names tried in order (first non-empty wins) when an asset has
# no mapping file of its own. Deliberately generic — a real deployment mapping file always outranks
# this once one exists.
DEFAULT_FIELD_MAPPING: dict[str, list[str]] = {
    "actor_user": [
        "actor_user",
        "user",
        "user_name",
        "username",
        "userName",
        "user_principal",
        "principal",
        "email",
    ],
    "actor_email": ["actor_email", "email", "user_email"],
    "actor_ip": ["actor_ip", "client_ip", "clientip"],
    "src_ip": ["src_ip", "src", "clientip", "client_ip", "origin_ip", "ip", "remote_addr", "sourceIPAddress"],
    "dst_ip": ["dst_ip", "dest_ip", "dest", "destination_ip"],
    "host": ["host", "hostname", "dvc", "computer"],
    "activity": [
        "activity",
        "action",
        "eventType",
        "event_type",
        "endpoint",
        "eventName",
        "operation",
        "method",
    ],
    "geo_country": ["geo_country", "country", "src_country", "Country"],
    "process_name": ["process_name", "process", "image"],
    "file_path": ["file_path", "path", "object_key"],
    "tenant_id": ["tenant_id", "tenantId", "org_id", "organization_id"],
}


def stringify(v: Any) -> str | None:
    """Coerce a resolved value to a string: a list takes its first element; an object JSON-encodes."""
    if v is None:
        return None
    if isinstance(v, list):
        if not v:
            return None
        v = v[0]
    if isinstance(v, dict | list):
        return json.dumps(v)
    return str(v)


def parse_ip(v: Any) -> str | None:
    """Strip an IPv4 :port suffix and IPv6 brackets; None when what remains is not an address."""
    if not v:
        return None
    if isinstance(v, list):
        v = v[0] if v else None
    if not isinstance(v, str):
        return None
    v = v.strip()
    if v.startswith("[") and "]" in v:
        v = v[1 : v.index("]")]
    if re.match(r"^(\d{1,3}\.){3}\d{1,3}:\d+$", v):
        v = v.rsplit(":", 1)[0]
    if re.match(r"^(\d{1,3}\.){3}\d{1,3}(/\d+)?$", v) or ":" in v:
        return v
    return None


# ── geo_country normalization ────────────────────────────────────────────────
#
# Some sources carry full country names ("United States"), others ISO alpha-2 ("US"). A rule or
# baseline spanning both must see ONE form. Names not in this table are kept verbatim — an unknown
# name is still information, never invented into something else.
_COUNTRY_NAMES: dict[str, str] = {
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "u.s.": "US",
    "u.s.a.": "US",
    "canada": "CA",
    "mexico": "MX",
    "united kingdom": "GB",
    "uk": "GB",
    "great britain": "GB",
    "england": "GB",
    "ireland": "IE",
    "france": "FR",
    "germany": "DE",
    "spain": "ES",
    "portugal": "PT",
    "italy": "IT",
    "netherlands": "NL",
    "the netherlands": "NL",
    "belgium": "BE",
    "luxembourg": "LU",
    "switzerland": "CH",
    "austria": "AT",
    "poland": "PL",
    "czech republic": "CZ",
    "czechia": "CZ",
    "slovakia": "SK",
    "hungary": "HU",
    "romania": "RO",
    "bulgaria": "BG",
    "greece": "GR",
    "turkey": "TR",
    "sweden": "SE",
    "norway": "NO",
    "denmark": "DK",
    "finland": "FI",
    "iceland": "IS",
    "estonia": "EE",
    "latvia": "LV",
    "lithuania": "LT",
    "ukraine": "UA",
    "russia": "RU",
    "russian federation": "RU",
    "belarus": "BY",
    "moldova": "MD",
    "serbia": "RS",
    "croatia": "HR",
    "slovenia": "SI",
    "bosnia and herzegovina": "BA",
    "albania": "AL",
    "north macedonia": "MK",
    "israel": "IL",
    "saudi arabia": "SA",
    "united arab emirates": "AE",
    "uae": "AE",
    "qatar": "QA",
    "kuwait": "KW",
    "iran": "IR",
    "iraq": "IQ",
    "egypt": "EG",
    "morocco": "MA",
    "algeria": "DZ",
    "tunisia": "TN",
    "nigeria": "NG",
    "kenya": "KE",
    "south africa": "ZA",
    "ghana": "GH",
    "ethiopia": "ET",
    "india": "IN",
    "pakistan": "PK",
    "bangladesh": "BD",
    "sri lanka": "LK",
    "nepal": "NP",
    "china": "CN",
    "hong kong": "HK",
    "taiwan": "TW",
    "japan": "JP",
    "south korea": "KR",
    "korea, republic of": "KR",
    "republic of korea": "KR",
    "north korea": "KP",
    "vietnam": "VN",
    "viet nam": "VN",
    "thailand": "TH",
    "malaysia": "MY",
    "singapore": "SG",
    "indonesia": "ID",
    "philippines": "PH",
    "australia": "AU",
    "new zealand": "NZ",
    "brazil": "BR",
    "argentina": "AR",
    "chile": "CL",
    "colombia": "CO",
    "peru": "PE",
    "venezuela": "VE",
    "ecuador": "EC",
    "uruguay": "UY",
    "bolivia": "BO",
    "paraguay": "PY",
    "costa rica": "CR",
    "panama": "PA",
    "guatemala": "GT",
    "honduras": "HN",
    "el salvador": "SV",
    "nicaragua": "NI",
    "cuba": "CU",
    "dominican republic": "DO",
    "puerto rico": "PR",
    "jamaica": "JM",
    "trinidad and tobago": "TT",
    "bahamas": "BS",
    "kazakhstan": "KZ",
    "uzbekistan": "UZ",
    "georgia": "GE",
    "armenia": "AM",
    "azerbaijan": "AZ",
    "mongolia": "MN",
    "cambodia": "KH",
    "myanmar": "MM",
    "laos": "LA",
    "afghanistan": "AF",
    "jordan": "JO",
    "lebanon": "LB",
    "syria": "SY",
    "yemen": "YE",
    "oman": "OM",
    "bahrain": "BH",
    "cyprus": "CY",
    "malta": "MT",
}
_ALPHA2_RE = re.compile(r"^[A-Za-z]{2}$")


def normalize_country(v: Any) -> str | None:
    """ISO alpha-2 when the input is a code or a known country name; otherwise the input verbatim."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    if _ALPHA2_RE.match(s):
        return s.upper()
    return _COUNTRY_NAMES.get(s.lower(), s)


def normalize_column_value(column: str, value: Any) -> Any:
    """Per-column value normalization applied after derivation, for every asset."""
    if value is None:
        return None
    if column == "geo_country":
        return normalize_country(value)
    if column in IP_COLUMNS:
        return parse_ip(value)
    return value


# ── mapping resolution ───────────────────────────────────────────────────────


def field_mapping_with_kind(asset_id: str) -> tuple[dict[str, Any], str]:
    """``(field_mapping, kind)`` for ``asset_id``; kind is ``"mapping"`` (the asset's own file) or
    ``"default"`` (the floor mapping, when the asset has none)."""
    if has_mapping(asset_id):
        return field_paths(asset_id), VIA_MAPPING
    return dict(DEFAULT_FIELD_MAPPING), VIA_DEFAULT


def field_mapping_for(asset_id: str) -> dict[str, Any]:
    """The field_mapping only (see :func:`field_mapping_with_kind`)."""
    return field_mapping_with_kind(asset_id)[0]


def _binding_path(spec: Any) -> str | None:
    if isinstance(spec, str):
        return spec or None
    if isinstance(spec, dict):
        p = spec.get("source_path")
        return str(p) if p else None
    return None


def derive_columns_with_provenance(
    asset_id: str,
    raw: dict[str, Any],
    bindings: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """``(columns, provenance)`` — provenance maps each derived column to ``"binding"``,
    ``"mapping"`` or ``"default"``. Bindings win; a binding whose path resolves to nothing on this
    event falls through to the mapping tier so a partially-covered binding never blanks a column
    the mapping file would have filled."""
    fm, kind = field_mapping_with_kind(asset_id)
    cols: dict[str, Any] = {}
    via: dict[str, str] = {}
    columns = set(fm) | {c for c in (bindings or {}) if _binding_path((bindings or {})[c])}
    for col in columns:
        val = None
        src = None
        bpath = _binding_path((bindings or {}).get(col)) if bindings else None
        if bpath:
            val = stringify(resolve_jsonpath(raw, bpath))
            if val is not None:
                src = VIA_BINDING
        if val is None and col in fm:
            val = stringify(resolve_first(raw, fm[col]))
            if val is not None:
                src = kind
        val = normalize_column_value(col, val)
        cols[col] = val
        if val is not None and src:
            via[col] = src
    return cols, via


def derive_columns(
    asset_id: str,
    raw: dict[str, Any],
    bindings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Canonical column values for a raw event. Returns every mapped column (including
    non-staging ones such as ``user_agent``) — the caller filters."""
    return derive_columns_with_provenance(asset_id, raw, bindings)[0]


def mapping_provenance(asset_id: str, bindings: dict[str, Any] | None = None) -> dict[str, list[str]]:
    """Which columns ``asset_id``'s mapping stack would fill from where — for a coverage log."""
    fm, kind = field_mapping_with_kind(asset_id)
    out: dict[str, list[str]] = {VIA_BINDING: [], VIA_MAPPING: [], VIA_DEFAULT: []}
    bound = {c for c, spec in (bindings or {}).items() if _binding_path(spec)}
    out[VIA_BINDING] = sorted(bound)
    out[kind] = sorted(c for c in fm if c not in bound)
    return out
