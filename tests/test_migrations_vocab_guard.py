"""Drift guards between the Python vocabulary (eventlex.core.vocab) and the Alembic migration
chain that enforces the same vocabulary as SQL CHECK constraints, plus basic shape checks on the
migration chain itself (linear, single head, revision ids alembic can store).

These migration modules are loaded directly from ``migrations/versions/`` by file path rather
than imported as a package, so this file has no dependency on alembic's own module discovery.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

_REPO_ROOT = Path(__file__).resolve().parents[1]
_VERSIONS_DIR = _REPO_ROOT / "migrations" / "versions"


def _load_migration(filename: str) -> ModuleType:
    path = _VERSIONS_DIR / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _all_migration_files() -> list[Path]:
    return sorted(p for p in _VERSIONS_DIR.glob("*.py") if not p.name.startswith("_"))


def _all_migrations() -> list[ModuleType]:
    return [_load_migration(p.name) for p in _all_migration_files()]


# ── vocabulary drift guards ───────────────────────────────────────────────────


def test_value_formats_match_python():
    from eventlex.core import vocab

    migration = _load_migration("0002_classes_bindings.py")
    assert set(migration.VALUE_FORMATS) == set(vocab.VALUE_FORMATS)


def test_provenances_match_python():
    from eventlex.core import vocab

    migration = _load_migration("0002_classes_bindings.py")
    assert set(migration.PROVENANCES) == set(vocab.PROVENANCES)


def test_risk_tiers_match_python():
    from eventlex.core import vocab

    migration = _load_migration("0002_classes_bindings.py")
    assert set(migration.RISK_TIERS) == set(vocab.RISK_TIERS)


def test_asset_sensitivities_match_python():
    from eventlex.core import vocab

    migration = _load_migration("0001_schema.py")
    assert set(migration.SENSITIVITIES) == set(vocab.ASSET_SENSITIVITIES)


def test_identity_link_provenances_match_python():
    from eventlex.core import vocab

    migration = _load_migration("0003_proposals_usage_identity.py")
    assert set(migration.IDENTITY_LINK_PROVENANCES) == set(vocab.IDENTITY_LINK_PROVENANCES)


def test_resolvable_statuses_are_all_valid_proposal_statuses():
    """Every status resolve_proposals() treats as still-open must be a status the change_proposals
    CHECK constraint actually allows, or a resolvable proposal could never be written."""
    from eventlex.core import vocab

    migration = _load_migration("0003_proposals_usage_identity.py")
    assert set(vocab.RESOLVABLE_STATUSES) <= set(migration.PROPOSAL_STATUSES)


def test_flag_proposal_types_are_all_valid_proposal_types():
    """Every flag type keep/retire is scoped to must be a proposal_type the CHECK constraint
    actually allows, or the flag could never be proposed in the first place."""
    from eventlex.core import vocab

    migration = _load_migration("0003_proposals_usage_identity.py")
    assert set(vocab.FLAG_PROPOSAL_TYPES) <= set(migration.PROPOSAL_TYPES)


# ── lifecycle.py table references ─────────────────────────────────────────────


def test_lifecycle_sql_only_references_tables_created_by_a_migration():
    lifecycle_path = _REPO_ROOT / "eventlex" / "core" / "lifecycle.py"
    lifecycle_tables = set(re.findall(r"ontology\.(\w+)", lifecycle_path.read_text()))
    assert lifecycle_tables, "expected lifecycle.py to reference at least one ontology table"

    migration_tables: set[str] = set()
    for path in _all_migration_files():
        migration_tables |= set(re.findall(r"CREATE TABLE ontology\.(\w+)", path.read_text()))

    missing = lifecycle_tables - migration_tables
    assert not missing, f"lifecycle.py references tables with no CREATE TABLE in any migration: {missing}"


# ── migration chain shape ─────────────────────────────────────────────────────


def test_revision_ids_fit_alembics_32_char_limit():
    for module in _all_migrations():
        assert len(module.revision) <= 32, f"{module.revision!r} exceeds alembic's 32-char revision id limit"


def test_migration_chain_is_linear_with_a_single_head_from_0001():
    modules = _all_migrations()
    by_revision = {m.revision: m for m in modules}

    roots = [m for m in modules if m.down_revision is None]
    assert len(roots) == 1, "expected exactly one migration with down_revision = None"
    assert roots[0].revision == "0001_schema"

    # Every non-root's down_revision must point at a revision that exists, and no revision may
    # be the down_revision of more than one migration (that would be a branch, not a chain).
    seen_down: set[str] = set()
    for module in modules:
        down = module.down_revision
        if down is None:
            continue
        assert down in by_revision, f"{module.revision}: down_revision {down!r} matches no revision"
        assert down not in seen_down, f"revision {down!r} has more than one child (branch)"
        seen_down.add(down)

    # Exactly one head: the revision nobody's down_revision points at.
    heads = [m.revision for m in modules if m.revision not in seen_down]
    assert len(heads) == 1, f"expected exactly one head, found {heads}"
