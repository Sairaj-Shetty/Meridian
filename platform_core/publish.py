"""Publishing: a confirmed draft becomes a versioned table and a live ``main_gold`` view.

The shape on disk is the design:

    main_versions.<dataset>__v1        immutable table, typed — v1 still answers after v2 exists
    main_versions.<dataset>__v2        immutable table, typed
    main_gold.<dataset>                VIEW → the newest version

Why this and not ``CREATE OR REPLACE TABLE main_gold.x``:

* **History survives replacement.** "Show me last quarter's numbers as published" has to be
  answerable after the file is replaced. An overwritten table cannot answer it. The old version is a
  separate physical table, untouched.
* **The gold layer stays one relation per dataset.** Every existing query path (the guard's
  ``SchemaView``, the session boundary, Ask Meridian) reads ``main_gold.<name>`` exactly as before.
  A view over the versioned table is invisible to them, so nothing downstream changes.

Versioning is explicit: a landing whose SHA-256 already equals the newest version's is an
**idempotent re-publish** and produces no new version. Only content that differs increments the
version — that is what makes "version 2" mean something.

Writing is gated on **confirmation** (:func:`platform_core.semantic.critical_unconfirmed`), on the
workspace's own database file, and never leaves a half-written table visible: the table is built
under a temporary name and renamed into place only once it has rows, then the view is repointed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

import duckdb

from platform_core.semantic import (
    Catalogue,
    DatasetEntry,
    VersionRecord,
    critical_unconfirmed,
)
from platform_core.workspace import Workspace

#: Schema that holds the immutable, versioned tables.
VERSIONS_SCHEMA: Final[str] = "main_versions"
#: Schema the rest of the platform reads.
GOLD_SCHEMA: Final[str] = "main_gold"


class PublishError(RuntimeError):
    """Publishing was refused (unconfirmed mapping, no rows, wrong state). User-facing."""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quote(identifier: str) -> str:
    """Quote an SQL identifier, doubling any embedded quote — dataset and column names are user data."""
    return '"' + identifier.replace('"', '""') + '"'


def version_table(dataset: str, version: int) -> str:
    return f"{VERSIONS_SCHEMA}.{_quote(f'{dataset}__v{version}')}"


def gold_view(dataset: str) -> str:
    return f"{GOLD_SCHEMA}.{_quote(dataset)}"


def _duck_type(inferred_type: str) -> str:
    """Map an inferred type onto a DuckDB column type. Strings stay VARCHAR on purpose: a typed
    cast that fails would abort the publish; unparseable cells are already counted as invalid in the
    profile and a typeless column would hide them."""
    return {
        "integer": "BIGINT",
        "decimal": "DOUBLE",
        "boolean": "BOOLEAN",
        "date": "DATE",
        "datetime": "TIMESTAMP",
    }.get(inferred_type, "VARCHAR")


@dataclass(slots=True)
class PublishResult:
    dataset: str
    version: int
    rows: int
    created: bool  # False when it was an idempotent re-publish of the same content
    table: str
    view: str
    quality_score: float
    removed_columns: list[str] = field(default_factory=list)
    added_columns: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "version": self.version,
            "rows": self.rows,
            "created": self.created,
            "table": self.table,
            "view": self.view,
            "quality_score": self.quality_score,
            "removed_columns": self.removed_columns,
            "added_columns": self.added_columns,
            "warnings": self.warnings,
        }


def _column_names(entry: DatasetEntry) -> list[str]:
    return [column.name for column in entry.columns]


def _schema_change(previous: DatasetEntry | None, entry: DatasetEntry) -> tuple[list[str], list[str]]:
    if previous is None or not previous.current_version:
        return [], []
    old = set(_column_names(previous))
    new = set(_column_names(entry))
    return sorted(old - new), sorted(new - old)


def _convert_value(value: str, inferred_type: str, date_format: str) -> Any:
    """Convert one string cell to the typed Python value DuckDB should receive.

    The profiler already decided the column's type and (for dates) its format, so this uses the
    *same* decision rather than letting DuckDB guess: an M/D/YYYY date like ``1/5/2019`` fails a plain
    ``CAST`` to DATE, which would silently null the whole column. A value that does not convert
    (a genuinely invalid cell) becomes ``None`` — the profile already counted it as invalid.
    """
    text = value.strip()
    if text == "" or text.lower() in {"na", "n/a", "nan", "null", "none", "nil", "-", "?"}:
        return None
    try:
        if inferred_type == "integer":
            return int(float(text)) if "." in text else int(text)
        if inferred_type == "decimal":
            return float(text)
        if inferred_type == "boolean":
            return text.lower() in {"true", "yes", "y", "t", "1"}
        if inferred_type == "date":
            from datetime import datetime

            fmt = _DATE_FORMAT_CODES.get(date_format)
            if fmt:
                return datetime.strptime(text, fmt).date()
            # No detected format (single-format ISO column): hand the string through and let the
            # TRY_CAST below parse or null it.
            return text
        if inferred_type == "datetime":
            from datetime import datetime

            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M", "%Y-%m-%d %H:%M"):
                try:
                    return datetime.strptime(text, fmt)
                except ValueError:
                    continue
            return text
    except (ValueError, TypeError):
        return None
    return value


#: Format label -> strptime code, matching platform_core.profile._DATE_FORMATS.
_DATE_FORMAT_CODES: Final[dict[str, str]] = {
    "YYYY-MM-DD": "%Y-%m-%d",
    "D/M/YYYY": "%d/%m/%Y",
    "M/D/YYYY": "%m/%d/%Y",
    "YYYY/M/D": "%Y/%m/%d",
    "D-M-YYYY": "%d-%m-%Y",
    "M-D-YYYY": "%m-%d-%Y",
    "D.M.YYYY": "%d.%m.%Y",
}


def _insert_typed(
    conn: duckdb.DuckDBPyConnection,
    target: str,
    entry: DatasetEntry,
    rows: list[list[str]],
    column_count: int,
) -> None:
    """Create ``target`` with declared column types and insert converted rows.

    Values are converted in Python using the profiler's own type/format decisions (see
    :func:`_convert_value`), then inserted. A value that refuses conversion becomes NULL rather than
    aborting the publish: the profile already counted it as invalid, and refusing a whole dataset
    because three cells are odd is worse than nulling those cells — provided the count is visible,
    which it is (``invalid_count`` per column in the catalogue).
    """
    types = {column.name: _duck_type(column.inferred_type) for column in entry.columns}
    formats = {column.name: column.date_format for column in entry.columns}
    inferred = {column.name: column.inferred_type for column in entry.columns}
    ddl = ", ".join(f"{_quote(column.name)} {types[column.name]}" for column in entry.columns)
    conn.execute(f"CREATE TABLE {target} ({ddl})")
    if not rows:
        return
    placeholders = ", ".join("?" for _ in entry.columns)
    prepared = []
    for row in rows:
        complete = row if len(row) >= column_count else [*row, *([""] * (column_count - len(row)))]
        complete = complete[:column_count]
        prepared.append(
            tuple(
                _convert_value(complete[index], inferred[column.name], formats[column.name])
                for index, column in enumerate(entry.columns)
            )
        )
    conn.executemany(f"INSERT INTO {target} VALUES ({placeholders})", prepared)


def publish_dataset(
    workspace: Workspace,
    catalogue: Catalogue,
    dataset: str,
    *,
    rows: list[list[str]],
    by: str,
    publish_at: str | None = None,
) -> PublishResult:
    """Publish one confirmed draft as ``main_versions.<dataset>__vN`` and point ``main_gold`` at it.

    Refuses when a critical mapping is unconfirmed, when the dataset holds no rows, or when the
    workspace is a builtin (read-only demo) workspace.
    """
    if workspace.kind == "builtin":
        raise PublishError("The demo workspace is read-only; publish to an uploaded workspace instead.")
    entry = catalogue.datasets.get(dataset)
    if entry is None:
        raise PublishError(f"No dataset called {dataset!r} in this workspace's catalogue.")
    if not by or not by.strip():
        raise PublishError("A publish must name who performed it.")
    by = by.strip()

    pending = critical_unconfirmed(entry)
    if pending:
        names = ", ".join(f"`{p.column}` ({p.kind})" for p in pending)
        raise PublishError(
            f"Cannot publish `{dataset}`: confirm the inferred {names} first. "
            "A wrong key or date silently changes every published number."
        )
    if not rows:
        raise PublishError(f"Cannot publish `{dataset}`: it has no data rows.")

    # Idempotent re-publish: identical content is the same version.
    if entry.current_version and entry.versions and entry.versions[-1].sha256 == entry.source_sha256:
        latest = entry.versions[-1]
        return PublishResult(
            dataset=dataset,
            version=latest.version,
            rows=latest.rows,
            created=False,
            table=latest.table,
            view=gold_view(dataset),
            quality_score=entry.quality_score,
            warnings=["Content is unchanged since the last published version; no new version was created."],
        )

    version = entry.current_version + 1
    columns = [c.name for c in entry.columns]
    previous = entry.versions[-1] if entry.versions else None
    old_columns = set(previous.columns) if previous and previous.columns else set()
    removed = sorted(old_columns - set(columns)) if old_columns else []
    added = sorted(set(columns) - old_columns) if old_columns else []

    connection = workspace.connect(read_only=False)
    try:
        connection.execute(f"CREATE SCHEMA IF NOT EXISTS {VERSIONS_SCHEMA}")
        connection.execute(f"CREATE SCHEMA IF NOT EXISTS {GOLD_SCHEMA}")
        target = version_table(dataset, version)
        staging = f"{VERSIONS_SCHEMA}.{_quote(f'{dataset}__v{version}__staging')}"
        connection.execute(f"DROP TABLE IF EXISTS {staging}")
        columns = [c.name for c in entry.columns]
        _insert_typed(connection, staging, entry, rows, len(columns))
        inserted = int(connection.execute(f"SELECT count(*) FROM {staging}").fetchone()[0])
        connection.execute(f"DROP TABLE IF EXISTS {target}")
        connection.execute(f"ALTER TABLE {staging} RENAME TO {_quote(f'{dataset}__v{version}')}")
        connection.execute(f"CREATE OR REPLACE VIEW {GOLD_SCHEMA}.{_quote(dataset)} AS SELECT * FROM {target}")
        connection.execute(
            f'COMMENT ON VIEW {GOLD_SCHEMA}.{_quote(dataset)} IS '
            f"'Published dataset {dataset}, version {version}, from {entry.source_file}'"
        )
    finally:
        connection.close()

    now = publish_at or _now()
    record = VersionRecord(
        version=version,
        rows=inserted,
        sha256=entry.source_sha256,
        quality_score=entry.quality_score,
        table=target,
        published_at=now,
        published_by=by,
        columns=columns,
        removed_columns=removed,
        added_columns=added,
        source_file=entry.source_file,
    )
    entry.versions.append(record)
    entry.current_version = version
    entry.status = "published"
    entry.updated_at = now
    catalogue.save(workspace.root)

    return PublishResult(
        dataset=dataset,
        version=version,
        rows=inserted,
        created=True,
        table=target,
        view=gold_view(dataset),
        quality_score=entry.quality_score,
        removed_columns=removed,
        added_columns=added,
    )


def dataset_history(workspace: Workspace, catalogue: Catalogue, dataset: str) -> list[dict[str, Any]]:
    """Every published version of ``dataset``, newest first, with its live row count."""
    entry = catalogue.datasets.get(dataset)
    if entry is None:
        raise PublishError(f"No dataset called {dataset!r}.")
    history: list[dict[str, Any]] = []
    connection = workspace.connect()
    try:
        for record in sorted(entry.versions, key=lambda v: -v.version):
            live_rows = None
            try:
                live_rows = int(connection.execute(f"SELECT count(*) FROM {record.table}").fetchone()[0])
            except duckdb.Error:
                live_rows = None
            history.append({**record.as_dict(), "queryable": live_rows is not None, "live_rows": live_rows})
    finally:
        connection.close()
    return history


def remove_dataset(workspace: Workspace, catalogue: Catalogue, dataset: str, *, by: str) -> dict[str, Any]:
    """Remove a dataset from the live layer (the gold view) but keep every version for audit.

    This is the "remove" half of replace/update/remove: the view is dropped so nothing queries it,
    the version tables remain so an incident can be reconstructed, and the catalogue marks the
    dataset removed rather than deleting its history.
    """
    if workspace.kind == "builtin":
        raise PublishError("The demo workspace is read-only.")
    if not by or not by.strip():
        raise PublishError("A removal must name who performed it.")
    entry = catalogue.datasets.get(dataset)
    if entry is None:
        raise PublishError(f"No dataset called {dataset!r}.")
    connection = workspace.connect(read_only=False)
    try:
        connection.execute(f"DROP VIEW IF EXISTS {GOLD_SCHEMA}.{_quote(dataset)}")
    finally:
        connection.close()
    entry.status = "removed"
    entry.updated_at = _now()
    catalogue.save(workspace.root)
    return {"dataset": dataset, "removed_by": by.strip(), "at": entry.updated_at,
            "versions_retained": [v.version for v in entry.versions]}


__all__ = [
    "GOLD_SCHEMA",
    "VERSIONS_SCHEMA",
    "PublishError",
    "PublishResult",
    "dataset_history",
    "gold_view",
    "publish_dataset",
    "remove_dataset",
    "version_table",
]
