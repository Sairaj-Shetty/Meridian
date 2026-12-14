"""Onboarding — the one service that turns an uploaded file into a published, confirmed dataset.

Landing, profiling, inference, cataloguing and publishing are separate modules because each has a
single job (and is tested on its own). This module is the *workflow* that strings them together, so
the CLI and the Streamlit page cannot drift into two different sequences with two different checks.

The sequence is fixed and each step is explicit:

    upload → validate & land (immutable raw) → profile → infer roles/keys → draft entry
           → [human confirms] → publish (versioned table + live view)

Every step records an audit event (who, which workspace, which dataset). Nothing is inferred *and*
published in the same call: a draft is always returned first, with its pending confirmations listed,
which is what makes confirmation a real gate rather than a formality.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from platform_core.infer import Relationship, infer_relationships
from platform_core.landing import Landing, LandingError, SheetPayload, land_file
from platform_core.profile import DatasetProfile, profile_sheet
from platform_core.publish import PublishError, PublishResult, publish_dataset
from platform_core.security.audit import AuditLog, default_audit_log
from platform_core.semantic import (
    Catalogue,
    CatalogueError,
    DatasetEntry,
    PendingConfirmation,
    confirm_canonical,
    confirm_primary_key,
    confirm_role,
    critical_unconfirmed,
    draft_from_landing,
)
from platform_core.workspace import Workspace

#: The maximum number of datasets a single workspace may hold. A ceiling stops a runaway loop from
#: filling a disk; it is generous for a portfolio-scale product.
MAX_DATASETS_PER_WORKSPACE: int = 200


class OnboardingError(RuntimeError):
    """An onboarding step was refused. User-facing."""


@dataclass(slots=True)
class DraftResult:
    """What upload returns: the draft dataset, its profile, and what still needs confirming."""

    dataset: str
    landing: Landing
    entry: DatasetEntry
    profile: DatasetProfile
    pending: list[PendingConfirmation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "source_file": self.entry.source_file,
            "sha256": self.entry.source_sha256,
            "rows": self.entry.row_count,
            "quality": self.entry.profile.get("quality", {}),
            "pending": [p.as_dict() for p in self.pending],
            "warnings": self.warnings,
        }


def _audit(
    audit: AuditLog | None,
    action: str,
    *,
    actor: str,
    workspace: str,
    dataset: str,
    detail: dict[str, Any] | None = None,
) -> None:
    log = audit or default_audit_log()
    log.allow(
        action,
        actor=actor,
        workspace=workspace,
        object_type="dataset",
        object_id=dataset,
        detail=detail or {},
    )


def upload_file(
    workspace: Workspace,
    source_path: Path,
    *,
    dataset: str | None = None,
    by: str = "",
    audit: AuditLog | None = None,
    catalogue: Catalogue | None = None,
) -> list[DraftResult]:
    """Land, profile and draft every table in the file (one for CSV, one per sheet for xlsx).

    Returns one :class:`DraftResult` per table. Refuses a file that is not a valid table (see
    :mod:`platform_core.landing`) and refuses to grow a workspace beyond
    :data:`MAX_DATASETS_PER_WORKSPACE` datasets.
    """
    if workspace.kind == "builtin":
        raise OnboardingError("The demo workspace is read-only; upload into an uploaded workspace.")
    if not by or not by.strip():
        raise OnboardingError("An upload must name who performed it.")
    cat = catalogue or Catalogue.load(workspace)
    if len(cat.datasets) >= MAX_DATASETS_PER_WORKSPACE:
        raise OnboardingError(
            f"This workspace already holds {len(cat.datasets)} datasets; the limit is "
            f"{MAX_DATASETS_PER_WORKSPACE}."
        )

    try:
        landing = land_file(workspace, source_path)
    except LandingError as exc:
        _audit(audit, "dataset.upload", actor=by, workspace=workspace.slug, dataset="(refused)",
               detail={"error": str(exc)[:200]})
        raise OnboardingError(str(exc)) from exc

    results: list[DraftResult] = []
    multiple = len(landing.sheets) > 1
    for sheet in landing.sheets:
        stem = Path(landing.filename).stem
        suggested = dataset or (f"{stem}_{sheet.name}" if multiple else stem)
        profile = profile_sheet(sheet)
        entry = draft_from_landing(cat, landing, sheet, profile, name=suggested, created_by=by)
        results.append(
            DraftResult(
                dataset=entry.name,
                landing=landing,
                entry=entry,
                profile=profile,
                pending=critical_unconfirmed(entry),
                warnings=list(profile.warnings) + list(landing.warnings),
            )
        )
    cat.save(workspace.root)
    for result in results:
        _audit(audit, "dataset.draft", actor=by, workspace=workspace.slug, dataset=result.dataset,
               detail={"rows": result.entry.row_count, "sha256": result.entry.source_sha256[:16]})
    return results


def re_draft(
    workspace: Workspace,
    source_path: Path,
    *,
    dataset: str,
    by: str,
) -> DraftResult:
    """Draft a replacement for an existing dataset (the 'replace/update' path)."""
    results = upload_file(workspace, source_path, dataset=dataset, by=by)
    if len(results) != 1:
        raise OnboardingError("A replacement must be a single-table file (one CSV, or a one-sheet workbook).")
    return results[0]


def _require_entry(catalogue: Catalogue, dataset: str) -> DatasetEntry:
    entry = catalogue.datasets.get(dataset)
    if entry is None:
        raise OnboardingError(f"No dataset called {dataset!r} in this workspace.")
    return entry


def confirm(
    workspace: Workspace,
    dataset: str,
    *,
    column: str,
    role: str | None = None,
    canonical: str | None = None,
    by: str,
    audit: AuditLog | None = None,
    catalogue: Catalogue | None = None,
) -> DatasetEntry:
    """Confirm or correct a column's role and/or canonical concept, then persist."""
    cat = catalogue or Catalogue.load(workspace)
    entry = _require_entry(cat, dataset)
    try:
        if role is not None:
            confirm_role(entry, column, role, by=by)
        if canonical is not None:
            confirm_canonical(entry, column, canonical, by=by)
    except CatalogueError as exc:
        raise OnboardingError(str(exc)) from exc
    cat.save(workspace.root)
    _audit(audit, "dataset.confirm", actor=by, workspace=workspace.slug, dataset=dataset,
           detail={"column": column, "role": role, "canonical": canonical})
    return entry


def confirm_key(
    workspace: Workspace,
    dataset: str,
    *,
    column: str,
    by: str,
    audit: AuditLog | None = None,
    catalogue: Catalogue | None = None,
) -> DatasetEntry:
    cat = catalogue or Catalogue.load(workspace)
    entry = _require_entry(cat, dataset)
    try:
        confirm_primary_key(entry, column, by=by)
    except CatalogueError as exc:
        raise OnboardingError(str(exc)) from exc
    cat.save(workspace.root)
    _audit(audit, "dataset.confirm_key", actor=by, workspace=workspace.slug, dataset=dataset,
           detail={"column": column})
    return entry


def publish(
    workspace: Workspace,
    dataset: str,
    *,
    by: str,
    audit: AuditLog | None = None,
    catalogue: Catalogue | None = None,
) -> PublishResult:
    """Publish a confirmed draft. Refuses while any critical mapping is unconfirmed."""
    cat = catalogue or Catalogue.load(workspace)
    entry = _require_entry(cat, dataset)
    landing_sha = entry.source_sha256
    raw = workspace.raw_dir / "uploads"
    candidates = list(raw.glob(f"{landing_sha}.*"))
    if not candidates:
        raise OnboardingError(
            f"The raw upload for `{dataset}` is missing ({landing_sha[:12]}…); upload the file again."
        )
    sheets = _parse_raw(candidates[0], entry.source_file)
    sheet = _sheet_for(sheets, entry.sheet)
    try:
        result = publish_dataset(workspace, cat, dataset, rows=sheet.rows, by=by)
    except PublishError as exc:
        raise OnboardingError(str(exc)) from exc
    _audit(audit, "dataset.publish", actor=by, workspace=workspace.slug, dataset=dataset,
           detail={"version": result.version, "rows": result.rows, "created": result.created})
    if result.created:
        # A cached Ask-Meridian catalogue built before the publish would describe the old schema.
        from genai.catalog import clear_default_catalog

        clear_default_catalog()
    return result


def _parse_raw(path: Path, filename: str) -> list[SheetPayload]:
    from platform_core.landing import parse_payload

    fmt = path.suffix.lower().lstrip(".")
    return parse_payload(path.read_bytes(), filename=filename, fmt=fmt)


def _sheet_for(sheets: list[SheetPayload], sheet_name: str) -> SheetPayload:
    for sheet in sheets:
        if sheet.name == sheet_name:
            return sheet
    if len(sheets) == 1:
        return sheets[0]
    raise OnboardingError(f"Sheet {sheet_name!r} is no longer present in the uploaded file.")


def discover_relationships(
    workspace: Workspace,
    catalogue: Catalogue | None = None,
    *,
    profiles: dict[str, DatasetProfile] | None = None,
) -> list[Relationship]:
    """Detect foreign-key relationships across the workspace's datasets by value overlap."""
    cat = catalogue or Catalogue.load(workspace)
    tables: dict[str, list[list[str]]] = {}
    columns: dict[str, list[str]] = {}
    loaded_profiles: dict[str, DatasetProfile] = dict(profiles or {})

    for name, entry in cat.datasets.items():
        if entry.status == "removed":
            continue
        raw = workspace.raw_dir / "uploads"
        candidates = list(raw.glob(f"{entry.source_sha256}.*"))
        if not candidates:
            continue
        try:
            sheets = _parse_raw(candidates[0], entry.source_file)
            sheet = _sheet_for(sheets, entry.sheet)
        except OnboardingError:
            continue
        tables[name] = sheet.rows
        columns[name] = sheet.columns
        if name not in loaded_profiles:
            loaded_profiles[name] = profile_sheet(sheet)
    return infer_relationships(tables, columns, profiles=loaded_profiles)


__all__ = [
    "MAX_DATASETS_PER_WORKSPACE",
    "DraftResult",
    "OnboardingError",
    "confirm",
    "confirm_key",
    "discover_relationships",
    "publish",
    "re_draft",
    "upload_file",
]
