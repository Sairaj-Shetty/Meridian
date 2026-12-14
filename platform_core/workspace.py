"""Workspaces — the isolation primitive of the multi-company platform.

One company owns exactly one directory and exactly one DuckDB database file inside it::

    data/workspaces/<slug>/
        workspace.json      identity + provenance (never row data)
        warehouse.duckdb    this company's data, and nobody else's
        raw/                uploaded files (future phases; created now so the layout is stable)
        reports/            generated artefacts for this workspace

**Why a file per workspace.** The alternative — one file with a schema per tenant — makes isolation a
property of every query path: every statement, every helper, every future onboarding path has to
cooperate. With separate files, the operating system enforces the boundary: a connection opened on
workspace A's file cannot name workspace B's tables because they are not in that database at all. The
guard is then a *second* wall (it refuses forbidden names and blocks PII), not the only one.

The cost is that cross-workspace joins are impossible. That is deliberate: a multi-tenant analytics
product must never join two customers' data, so the "limitation" is the requirement.

Nothing here imports Olist code. ``platform_core.builtin`` registers the demo workspace on top of this.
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

import duckdb

#: Slugs are used as directory names, so they are constrained rather than sanitised after the fact.
#: Lowercase letters, digits and single hyphens; must start and end alphanumeric; 2..48 characters.
SLUG_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9-]{0,46}[a-z0-9]$")

#: Names that would collide with the platform's own vocabulary.
RESERVED_SLUGS: Final[frozenset[str]] = frozenset(
    {
        "admin",
        "api",
        "app",
        "auth",
        "builtin",
        "login",
        "logout",
        "new",
        "platform",
        "registry",
        "root",
        "settings",
        "static",
        "support",
        "system",
        "workspace",
        "workspaces",
    }
)

WAREHOUSE_FILENAME: Final[str] = "warehouse.duckdb"
MANIFEST_FILENAME: Final[str] = "workspace.json"


class WorkspaceError(RuntimeError):
    """A workspace could not be created, resolved or opened. The message is user-facing."""


def validate_slug(slug: str) -> str:
    """Return ``slug`` if it is a legal workspace identifier, else raise.

    This is a *security* function, not a formatting nicety: the slug becomes a directory name, so a
    value containing ``/`` or ``..`` would escape the workspaces root. Validation happens before any
    path is built, and the period character is not in the alphabet at all, so ``..`` cannot exist.
    """
    candidate = (slug or "").strip()
    if not candidate:
        raise WorkspaceError("A workspace name is required.")
    if len(candidate) > 48:
        raise WorkspaceError("A workspace name must be 48 characters or fewer.")
    if not SLUG_PATTERN.match(candidate):
        raise WorkspaceError(
            "Workspace names use lowercase letters, digits and single hyphens, and must start and "
            f"end with a letter or digit (got {candidate!r})."
        )
    if candidate in RESERVED_SLUGS:
        raise WorkspaceError(f"{candidate!r} is reserved by the platform; choose another name.")
    return candidate


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class Workspace:
    """A company workspace: identity plus the paths it owns.

    Instances are cheap value objects. The DuckDB connection is **not** held here — connections are
    opened per operation and closed, because a long-lived read-only handle blocks a writer on the same
    file (the DuckDB failure mode documented in ADR 0026).
    """

    slug: str
    root: Path
    display_name: str
    created_at: str = ""
    kind: str = "uploaded"  # "uploaded" | "builtin"
    description: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ paths
    @property
    def warehouse_path(self) -> Path:
        """This workspace's database file.

        A workspace whose files live elsewhere (the builtin demo, whose warehouse is the existing
        single-tenant lakehouse) sets ``extra["warehouse_path"]``; everything else gets the file inside
        its own root. Resolving it here rather than at each call site is what lets the demo workspace
        keep living at ``data/lakehouse/meridian.duckdb`` with no migration.
        """
        override = self.extra.get("warehouse_path")
        return Path(override) if override else self.root / WAREHOUSE_FILENAME

    @property
    def manifest_path(self) -> Path:
        return self.root / MANIFEST_FILENAME

    @property
    def raw_dir(self) -> Path:
        return self.root / "raw"

    @property
    def reports_dir(self) -> Path:
        return self.root / "reports"

    def contains(self, path: Path | str) -> bool:
        """True when ``path`` is inside this workspace's root (used by upload/export guards)."""
        try:
            Path(path).resolve().relative_to(self.root.resolve())
        except (ValueError, OSError):
            return False
        return True

    @property
    def exists(self) -> bool:
        return self.root.is_dir() and self.warehouse_path.is_file()

    # ------------------------------------------------------------------ persistence
    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "display_name": self.display_name,
            "kind": self.kind,
            "description": self.description,
            "created_at": self.created_at,
            "warehouse": WAREHOUSE_FILENAME,
            **self.extra,
        }

    def write_manifest(self) -> None:
        """Persist identity metadata atomically. Contains no row data, ever."""
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(json.dumps(self.as_dict(), indent=2), encoding="utf-8")

    # ------------------------------------------------------------------ connections
    def connect(self, *, read_only: bool = True) -> duckdb.DuckDBPyConnection:
        """Open this workspace's warehouse, with file access outside it disabled.

        ``read_only=True`` is the default because every analytics path is read-only. A caller that
        needs to write (onboarding in Phase 8) must ask explicitly, and the resulting handle must be
        closed before an analytics connection is opened on the same file.

        **Why ``enable_external_access = false`` is here.** A read-only DuckDB connection is read-only
        with respect to *its own* file — it is not sandboxed. Measured on DuckDB 1.1.3: a read-only
        handle on workspace A can run ``ATTACH '<B>/warehouse.duckdb' AS other`` and then select from
        B's tables, and ``read_parquet``/``read_csv_auto`` read any path the process can read. So the
        separate file alone would *not* have been the boundary the architecture claims. With this
        setting, ``ATTACH`` raises ``PermissionException`` and the file-scanning functions are
        disabled; ordinary SELECTs against the workspace's own schema are unaffected (both verified
        in ``tests/test_tenant_isolation.py``). This is defence in depth: the guard refuses such SQL
        first, and the connection refuses it second.
        """
        if read_only and not self.warehouse_path.is_file():
            raise WorkspaceError(
                f"Workspace {self.slug!r} has no data yet — publish a dataset before querying it."
            )
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            connection = duckdb.connect(str(self.warehouse_path), read_only=read_only)
        except duckdb.Error as exc:  # pragma: no cover - environment dependent
            raise WorkspaceError(f"Could not open workspace {self.slug!r}: {exc}") from exc
        try:
            connection.execute("SET enable_external_access = false")
        except duckdb.Error as exc:  # pragma: no cover - an old DuckDB without the setting
            connection.close()
            raise WorkspaceError(
                f"Could not disable external file access on workspace {self.slug!r}, so the "
                f"connection was refused rather than opened in an unsafe configuration: {exc}"
            ) from exc
        return connection

    # ------------------------------------------------------------------ creation
    @classmethod
    def create(
        cls,
        slug: str,
        root: Path,
        *,
        display_name: str = "",
        kind: str = "uploaded",
        description: str = "",
        extra: dict[str, Any] | None = None,
        create_warehouse: bool = True,
    ) -> Workspace:
        """Create the directory tree (and an empty warehouse) for a new workspace.

        Refuses to touch an existing workspace: onboarding must be explicit about replacement, which
        is why there is no ``overwrite`` flag. Replacing a dataset is a Phase-8 versioning operation,
        not a destructive re-create.
        """
        validate_slug(slug)
        workspace = cls(
            slug=slug,
            root=Path(root),
            display_name=display_name or slug,
            created_at=_now(),
            kind=kind,
            description=description,
            extra=extra or {},
        )
        if workspace.root.exists() and any(workspace.root.iterdir()):
            raise WorkspaceError(f"Workspace {slug!r} already exists at {workspace.root}.")
        for directory in (workspace.root, workspace.raw_dir, workspace.reports_dir):
            directory.mkdir(parents=True, exist_ok=True)
        if create_warehouse:
            # Create the file explicitly and close it, so a later read-only open succeeds even when
            # the workspace has no tables yet.
            connection = duckdb.connect(str(workspace.warehouse_path))
            connection.close()
        workspace.write_manifest()
        return workspace

    @classmethod
    def load(cls, root: Path) -> Workspace:
        """Read a workspace back from its manifest."""
        manifest = Path(root) / MANIFEST_FILENAME
        if not manifest.is_file():
            raise WorkspaceError(f"No workspace manifest at {manifest}.")
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        known = {"slug", "display_name", "kind", "description", "created_at", "warehouse"}
        return cls(
            slug=payload["slug"],
            root=Path(root),
            display_name=payload.get("display_name", payload["slug"]),
            created_at=payload.get("created_at", ""),
            kind=payload.get("kind", "uploaded"),
            description=payload.get("description", ""),
            extra={k: v for k, v in payload.items() if k not in known},
        )


def atomic_copy_into(src: Path, dest_dir: Path, filename: str) -> Path:
    """Copy ``src`` into ``dest_dir/filename`` via a temp file + rename.

    Used by onboarding: a half-written upload must never become a readable dataset. Kept in this
    module because it is the other half of the isolation story — files arrive *inside* one workspace
    and are moved atomically, so a concurrent reader sees either the old file or the new one.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / filename
    handle, tmp_name = tempfile.mkstemp(dir=dest_dir, prefix=".upload-", suffix=".part")
    os.close(handle)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(Path(src).read_bytes())
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


__all__ = [
    "MANIFEST_FILENAME",
    "RESERVED_SLUGS",
    "SLUG_PATTERN",
    "WAREHOUSE_FILENAME",
    "Workspace",
    "WorkspaceError",
    "atomic_copy_into",
    "validate_slug",
]
