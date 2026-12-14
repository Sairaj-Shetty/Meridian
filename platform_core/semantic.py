"""The semantic catalogue — what a company's data *means*, and who agreed to it.

One JSON document per workspace (``<workspace>/catalogue/catalogue.json``) records every uploaded
dataset: its columns, each column's inferred *role* and its *canonical concept* (a small shared
vocabulary the across-dataset features can rely on), a confidence and a *source* for every mapping,
the primary key, and the version history of what was published.

Two rules make this a catalogue rather than a cache:

1. **Every mapping says who decided.** An inferred mapping carries ``inferred``; a confirmed one
   carries ``confirmed_by`` (the username). There is no third state, and a mapping is never silently
   upgraded from one to the other.
2. **Critical mappings cannot be published unconfirmed.** A primary key and a date column change
   every count and every time series; if the inference is wrong, the published numbers are wrong and
   nobody agreed to them. :func:`critical_unconfirmed` names exactly what is still waiting, and the
   publisher refuses until it is empty.

The file holds metadata only — never row data. Uploaded bytes stay immutable under
``raw/uploads/<sha256>`` and every version points back to the landing it came from, which is the
lineage the governance page and the onboarding page render.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from platform_core.infer import KeyCandidate, RoleInference, infer_dataset, infer_keys
from platform_core.landing import SheetPayload
from platform_core.profile import DatasetProfile

#: The shared concept vocabulary. A canonical concept is intentionally coarser than a column name:
#: two companies' "total", "amount" and "gmv" all map to ``amount``, which is what lets a later phase
#: reason about capability without understanding either schema.
CANONICAL_CONCEPTS: Final[frozenset[str]] = frozenset(
    {
        "event_date",
        "amount",
        "quantity",
        "unit_price",
        "cost",
        "unit_cost",
        "margin",
        "payment_method",
        "identifier",
        "customer_id",
        "order_id",
        "product_id",
        "region",
        "category",
        "status",
        "flag",
        "text",
        "email",
        "phone",
        "full_name",
        "address",
        "other",
    }
)

#: Roles that must be confirmed by a person before a dataset can be published. A wrong key changes
#: every count; a wrong date breaks every time series. Everything else is safe to leave inferred.
CRITICAL_ROLES: Final[frozenset[str]] = frozenset({"date"})

CATALOGUE_DIRNAME: Final[str] = "catalogue"
CATALOGUE_FILENAME: Final[str] = "catalogue.json"


class CatalogueError(RuntimeError):
    """A catalogue operation was refused. The message is user-facing."""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(name: str) -> str:
    """A table-safe dataset name: lowercase, underscores, cannot start with a digit."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_") or "dataset"
    if cleaned[0].isdigit():
        cleaned = f"t_{cleaned}"
    return cleaned[:60]


# ------------------------------------------------------------------------------------ canonical
def suggest_canonical(column: str, role: str, pii_kind: str = "") -> str:
    """Map one column onto the shared concept vocabulary (a suggestion, not a fact)."""
    tokens = [t for t in re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column).lower()) if t]
    joined = "_".join(tokens)

    if pii_kind == "email":
        return "email"
    if pii_kind == "phone":
        return "phone"
    if pii_kind == "person_name":
        return "full_name"
    if pii_kind == "address":
        return "address"
    if pii_kind == "national_id":
        return "identifier"

    if role == "date":
        return "event_date"
    if role == "amount":
        # Cost and margin are amounts with a distinct meaning, and Phase 9's capability matrix has
        # to tell them apart: "margin unavailable: no cost column" is only a true statement if a
        # cost column would be recognised as cost. Name hints, most specific first.
        if any(t in tokens for t in ("cost", "cogs")):
            return "unit_cost" if any(t in tokens for t in ("unit", "per", "average", "avg")) else "cost"
        if any(t in tokens for t in ("margin", "profit")):
            return "margin"
        if any(t in tokens for t in ("price", "unit")):
            return "unit_price"
        return "amount"
    if role == "quantity":
        return "quantity"
    if role == "id":
        if "customer" in joined:
            return "customer_id"
        if any(t in tokens for t in ("order", "invoice")):
            return "order_id"
        if "product" in joined:
            return "product_id"
        return "identifier"
    if role == "geo":
        return "region"
    if role == "category":
        if any(t in tokens for t in ("payment", "pay", "method")):
            return "payment_method"
        return "category"
    if role == "status":
        return "status"
    if role == "flag":
        return "flag"
    if role == "text":
        return "text"
    return "other"


# ------------------------------------------------------------------------------------ records
@dataclass(slots=True)
class ColumnMapping:
    """One column's meaning, with the provenance of each decision."""

    name: str
    inferred_type: str
    role: str
    canonical: str
    confidence: float
    why: str = ""
    pii_kind: str = ""
    pii_reason: str = ""
    role_confirmed_by: str = ""
    canonical_confirmed_by: str = ""
    null_fraction: float = 0.0
    invalid_count: int = 0
    distinct_count: int = 0
    date_format: str = ""
    date_ambiguous: bool = False

    @property
    def is_pii(self) -> bool:
        return bool(self.pii_kind)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "inferred_type": self.inferred_type,
            "role": self.role,
            "canonical": self.canonical,
            "confidence": round(self.confidence, 2),
            "why": self.why,
            "pii_kind": self.pii_kind,
            "pii_reason": self.pii_reason,
            "role_confirmed_by": self.role_confirmed_by,
            "canonical_confirmed_by": self.canonical_confirmed_by,
            "null_fraction": round(self.null_fraction, 4),
            "invalid_count": self.invalid_count,
            "distinct_count": self.distinct_count,
            "date_format": self.date_format,
            "date_ambiguous": self.date_ambiguous,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ColumnMapping:
        return cls(**{key: payload[key] for key in cls.__dataclass_fields__ if key in payload})


@dataclass(slots=True)
class VersionRecord:
    version: int
    rows: int
    sha256: str
    quality_score: float
    table: str  # main_versions.<name>__v<N>
    published_at: str
    published_by: str
    columns: list[str] = field(default_factory=list)
    removed_columns: list[str] = field(default_factory=list)
    added_columns: list[str] = field(default_factory=list)
    source_file: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "rows": self.rows,
            "sha256": self.sha256,
            "quality_score": self.quality_score,
            "table": self.table,
            "published_at": self.published_at,
            "published_by": self.published_by,
            "columns": self.columns,
            "removed_columns": self.removed_columns,
            "added_columns": self.added_columns,
            "source_file": self.source_file,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> VersionRecord:
        return cls(**{key: payload[key] for key in cls.__dataclass_fields__ if key in payload})


@dataclass(slots=True)
class DatasetEntry:
    """One dataset in a workspace's catalogue: draft or published, with its full history."""

    name: str
    source_file: str
    source_sha256: str
    sheet: str
    row_count: int
    duplicate_rows: int
    profile: dict[str, Any]
    columns: list[ColumnMapping]
    primary_key: str = ""
    primary_key_confirmed_by: str = ""
    status: str = "draft"  # draft | published
    current_version: int = 0
    versions: list[VersionRecord] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    created_by: str = ""

    def column(self, name: str) -> ColumnMapping | None:
        return next((c for c in self.columns if c.name == name), None)

    @property
    def quality_score(self) -> float:
        return float(self.profile.get("quality", {}).get("score", 0.0))

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source_file": self.source_file,
            "source_sha256": self.source_sha256,
            "sheet": self.sheet,
            "row_count": self.row_count,
            "duplicate_rows": self.duplicate_rows,
            "profile": self.profile,
            "columns": [column.as_dict() for column in self.columns],
            "primary_key": self.primary_key,
            "primary_key_confirmed_by": self.primary_key_confirmed_by,
            "status": self.status,
            "current_version": self.current_version,
            "versions": [version.as_dict() for version in self.versions],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "created_by": self.created_by,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> DatasetEntry:
        data = dict(payload)
        data["columns"] = [ColumnMapping.from_dict(c) for c in payload.get("columns", [])]
        data["versions"] = [VersionRecord.from_dict(v) for v in payload.get("versions", [])]
        known = set(cls.__dataclass_fields__)
        return cls(**{key: value for key, value in data.items() if key in known})


# ------------------------------------------------------------------------------------ gate
@dataclass(slots=True)
class PendingConfirmation:
    kind: str  # "role" | "primary_key"
    column: str
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "column": self.column, "message": self.message}


def critical_unconfirmed(entry: DatasetEntry) -> list[PendingConfirmation]:
    """What still needs a human before this dataset may be published.

    Two things are critical: every ``date`` column's role (a wrong date silently corrupts every time
    series) and the primary key (a wrong key changes every count). The list is empty for a dataset
    that has neither.
    """
    pending: list[PendingConfirmation] = []
    for column in entry.columns:
        if column.role in CRITICAL_ROLES and not column.role_confirmed_by:
            pending.append(
                PendingConfirmation(
                    kind="role",
                    column=column.name,
                    message=f"`{column.name}` was inferred as a {column.role} — confirm or correct it.",
                )
            )
    if entry.primary_key and not entry.primary_key_confirmed_by:
        pending.append(
            PendingConfirmation(
                kind="primary_key",
                column=entry.primary_key,
                message=f"`{entry.primary_key}` is suggested as the primary key — confirm or choose another.",
            )
        )
    return pending


# ------------------------------------------------------------------------------------ catalogue
@dataclass(slots=True)
class Catalogue:
    """The whole semantic catalogue for one workspace."""

    workspace: str
    datasource: str = ""  # provenance of the workspace's data, free text
    datasets: dict[str, DatasetEntry] = field(default_factory=dict)
    #: The workspace's generated KPI store (Phase 9). A ``src.kpi`` store document — the same schema as
    #: ``metrics/kpi_definitions.yaml`` — regenerated from the catalogue's confirmed mappings, never
    #: hand-edited. Empty until :mod:`platform_core.kpi_gen` has run for the workspace.
    kpi_store: dict[str, Any] = field(default_factory=dict)
    #: The per-dataset fingerprint the store was generated from, so a mismatch is visible rather than
    #: serving a KPI that describes a previous version of the data.
    kpi_fingerprint: str = ""

    # ---------------------------------------------------------------- persistence
    @staticmethod
    def path_for(workspace_root: Path) -> Path:
        return Path(workspace_root) / CATALOGUE_DIRNAME / CATALOGUE_FILENAME

    @classmethod
    def load(cls, workspace) -> Catalogue:
        """Load the catalogue for ``workspace`` (empty for a new workspace)."""
        path = cls.path_for(workspace.root)
        if not path.is_file():
            return cls(workspace=workspace.slug)
        payload = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            workspace=payload.get("workspace", workspace.slug),
            datasource=payload.get("datasource", ""),
            datasets={name: DatasetEntry.from_dict(entry) for name, entry in payload.get("datasets", {}).items()},
            kpi_store=payload.get("kpi_store") or {},
            kpi_fingerprint=payload.get("kpi_fingerprint", ""),
        )

    def save(self, workspace_root: Path) -> Path:
        """Write the catalogue atomically (temp file + rename) so a crash cannot tear it."""
        path = self.path_for(workspace_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "workspace": self.workspace,
            "datasource": self.datasource,
            "updated_at": _now(),
            "datasets": {name: entry.as_dict() for name, entry in self.datasets.items()},
        }
        if self.kpi_store:
            payload["kpi_store"] = self.kpi_store
            payload["kpi_fingerprint"] = self.kpi_fingerprint
        handle, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".catalogue-", suffix=".part")
        os.close(handle)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_path.replace(path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return path

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "workspace": self.workspace,
            "datasets": {n: e.as_dict() for n, e in self.datasets.items()},
        }
        if self.kpi_store:
            payload["kpi_store"] = self.kpi_store
            payload["kpi_fingerprint"] = self.kpi_fingerprint
        return payload


# ------------------------------------------------------------------------------------ drafting
def build_entry(
    *,
    dataset_name: str,
    source_file: str,
    source_sha256: str,
    sheet: SheetPayload,
    profile: DatasetProfile,
    created_by: str = "",
) -> DatasetEntry:
    """Turn a landed sheet + its profile into a draft dataset entry (all mappings inferred)."""
    inferences = infer_dataset(dataset_name, profile)
    role_by_column = {role.column: role for role in inferences.roles}
    keys: list[KeyCandidate] = infer_keys(dataset_name, profile)

    columns: list[ColumnMapping] = []
    for column_profile in profile.columns:
        role: RoleInference = role_by_column.get(
            column_profile.name,
            RoleInference(column_profile.name, "unknown", 0.3, "no signal"),
        )
        pii_kind = column_profile.pii.kind if column_profile.pii else ""
        canonical = suggest_canonical(column_profile.name, role.role, pii_kind)
        columns.append(
            ColumnMapping(
                name=column_profile.name,
                inferred_type=column_profile.inferred_type,
                role=role.role,
                canonical=canonical,
                confidence=role.confidence,
                why=role.why,
                pii_kind=pii_kind,
                pii_reason=column_profile.pii.reason if column_profile.pii else "",
                null_fraction=column_profile.null_fraction,
                invalid_count=column_profile.invalid_count,
                distinct_count=column_profile.distinct_count,
                date_format=column_profile.date_format,
                date_ambiguous=column_profile.date_ambiguous,
            )
        )

    # A canonical concept can be assigned to several columns; that is normal (two amount columns).
    primary_key = keys[0].column if keys else ""
    now = _now()
    return DatasetEntry(
        name=dataset_name,
        source_file=source_file,
        source_sha256=source_sha256,
        sheet=sheet.name,
        row_count=profile.row_count,
        duplicate_rows=profile.duplicate_rows,
        profile=profile.as_dict(),
        columns=columns,
        primary_key=primary_key,
        status="draft",
        created_at=now,
        updated_at=now,
        created_by=created_by,
    )


def draft_from_landing(
    catalogue: Catalogue,
    landing,
    sheet: SheetPayload,
    profile: DatasetProfile,
    *,
    name: str | None = None,
    created_by: str = "",
) -> DatasetEntry:
    """Draft (or re-draft) one dataset from a landing sheet. Existing published history is kept."""
    dataset_name = slugify(name or Path(landing.filename).stem if landing.filename else sheet.name)
    existing = catalogue.datasets.get(dataset_name)
    entry = build_entry(
        dataset_name=dataset_name,
        source_file=landing.filename,
        source_sha256=landing.sha256,
        sheet=sheet,
        profile=profile,
        created_by=created_by,
    )
    if existing is not None:
        # Keep the version history and the confirmed key when re-drafting the same dataset.
        entry.versions = existing.versions
        entry.current_version = existing.current_version
        entry.status = existing.status
        entry.created_at = existing.created_at
        entry.primary_key_confirmed_by = existing.primary_key_confirmed_by if existing.primary_key == entry.primary_key else ""
        # Confirmed role/canonical decisions for unchanged column names survive a re-draft.
        old = {c.name: c for c in existing.columns}
        for column in entry.columns:
            previous = old.get(column.name)
            if previous is not None:
                if previous.role == column.role:
                    column.role_confirmed_by = previous.role_confirmed_by
                if previous.canonical == column.canonical:
                    column.canonical_confirmed_by = previous.canonical_confirmed_by
    catalogue.datasets[dataset_name] = entry
    return entry


# ------------------------------------------------------------------------------------ confirming
def confirm_role(entry: DatasetEntry, column: str, role: str, *, by: str) -> ColumnMapping:
    """Confirm or correct a column's role. Records who decided."""
    target = entry.column(column)
    if target is None:
        raise CatalogueError(f"No column called {column!r} in dataset {entry.name!r}.")
    if not by or not by.strip():
        raise CatalogueError("A confirmation must name who made it.")
    target.role = role
    target.role_confirmed_by = by.strip()
    # Re-suggest the canonical concept when the role changed, unless the canonical was explicitly
    # confirmed already.
    if not target.canonical_confirmed_by:
        target.canonical = suggest_canonical(target.name, role, target.pii_kind)
    entry.updated_at = _now()
    return target


def confirm_canonical(entry: DatasetEntry, column: str, canonical: str, *, by: str) -> ColumnMapping:
    """Confirm or correct a column's canonical concept."""
    target = entry.column(column)
    if target is None:
        raise CatalogueError(f"No column called {column!r} in dataset {entry.name!r}.")
    if canonical not in CANONICAL_CONCEPTS:
        raise CatalogueError(
            f"{canonical!r} is not a canonical concept. Choose one of: {', '.join(sorted(CANONICAL_CONCEPTS))}."
        )
    if not by or not by.strip():
        raise CatalogueError("A confirmation must name who made it.")
    target.canonical = canonical
    target.canonical_confirmed_by = by.strip()
    entry.updated_at = _now()
    return target


def confirm_primary_key(entry: DatasetEntry, column: str, *, by: str) -> DatasetEntry:
    """Confirm the primary key (or accept that there is none)."""
    if column and entry.column(column) is None:
        raise CatalogueError(f"No column called {column!r} in dataset {entry.name!r}.")
    if not by or not by.strip():
        raise CatalogueError("A confirmation must name who made it.")
    entry.primary_key = column
    entry.primary_key_confirmed_by = by.strip()
    entry.updated_at = _now()
    return entry


__all__ = [
    "CANONICAL_CONCEPTS",
    "CATALOGUE_DIRNAME",
    "CATALOGUE_FILENAME",
    "CRITICAL_ROLES",
    "Catalogue",
    "CatalogueError",
    "ColumnMapping",
    "DatasetEntry",
    "PendingConfirmation",
    "VersionRecord",
    "build_entry",
    "confirm_canonical",
    "confirm_primary_key",
    "confirm_role",
    "critical_unconfirmed",
    "draft_from_landing",
    "slugify",
    "suggest_canonical",
]
