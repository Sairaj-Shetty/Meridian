"""Workspace registry — listing, creating and resolving workspaces on disk.

The registry is the only supported way to turn a *name* into a workspace. Every resolution goes
through :func:`platform_core.workspace.validate_slug` and then a containment check, so a hostile slug
(``../../etc``, an absolute path, a symlink pointing outside the root) cannot produce a handle on a
directory the caller should not reach.

The demo workspace is a normal entry here: ``olist-demo`` is registered by
:mod:`platform_core.builtin`, resolves to the existing single-tenant lakehouse file, and is the default
landing workspace. Nothing about it is special-cased in this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

from platform_core.workspace import Workspace, WorkspaceError, validate_slug

#: The workspace a user lands on when none is selected. Kept as a constant so the app and tests agree.
DEFAULT_WORKSPACE: Final[str] = "olist-demo"


@dataclass(slots=True)
class WorkspaceRegistry:
    """A directory of workspaces, plus any externally-registered ones (the builtin demo)."""

    root: Path
    _external: dict[str, Workspace] | None = None

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        if self._external is None:
            self._external = {}

    # ------------------------------------------------------------------ registration
    def register_external(self, workspace: Workspace) -> None:
        """Register a workspace whose files live outside the managed root (the Olist demo).

        Used for the demo lakehouse, which must keep living at ``data/lakehouse/meridian.duckdb`` so
        the existing pipeline, reports and CI jobs continue to work unchanged. An external workspace
        is read-only through the platform — the registry does not create or delete it.
        """
        assert self._external is not None
        validate_slug(workspace.slug)
        self._external[workspace.slug] = workspace

    # ------------------------------------------------------------------ resolution
    def path_for(self, slug: str) -> Path:
        """The managed directory for ``slug``, verified to stay inside the root."""
        validate_slug(slug)
        candidate = (self.root / slug).resolve()
        root = self.root.resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:  # pragma: no cover - validate_slug already prevents this
            raise WorkspaceError(f"Refusing to resolve {slug!r} outside the workspaces root.") from exc
        return candidate

    def exists(self, slug: str) -> bool:
        try:
            validate_slug(slug)
        except WorkspaceError:
            return False
        if self._external and slug in self._external:
            return self._external[slug].exists
        return (self.path_for(slug) / "workspace.json").is_file()

    def get(self, slug: str | None = None) -> Workspace:
        """Resolve a workspace by slug, defaulting to :data:`DEFAULT_WORKSPACE`."""
        target = (slug or DEFAULT_WORKSPACE).strip()
        if self._external and target in self._external:
            workspace = self._external[target]
            if not workspace.exists:
                raise WorkspaceError(
                    f"Workspace {target!r} is registered but its warehouse is missing at "
                    f"{workspace.warehouse_path}. Rebuild it with `python -m src.run_pipeline bronze`."
                )
            return workspace
        directory = self.path_for(target)
        if not (directory / "workspace.json").is_file():
            available = ", ".join(sorted(self.list_slugs())) or "none"
            raise WorkspaceError(f"No workspace called {target!r}. Available: {available}.")
        return Workspace.load(directory)

    # ------------------------------------------------------------------ enumeration
    def list_slugs(self) -> list[str]:
        slugs: set[str] = set()
        if self.root.is_dir():
            for entry in self.root.iterdir():
                if entry.is_dir() and (entry / "workspace.json").is_file():
                    slugs.add(entry.name)
        if self._external:
            slugs.update(slug for slug, ws in self._external.items() if ws.exists)
        return sorted(slugs)

    def list_workspaces(self) -> list[Workspace]:
        workspaces: list[Workspace] = []
        for slug in self.list_slugs():
            try:
                workspaces.append(self.get(slug))
            except WorkspaceError:  # pragma: no cover - a broken manifest must not break the list
                continue
        return workspaces

    # ------------------------------------------------------------------ creation
    def create(
        self,
        slug: str,
        *,
        display_name: str = "",
        description: str = "",
        kind: str = "uploaded",
    ) -> Workspace:
        """Create a new managed workspace. Refuses duplicates and reserved names."""
        validate_slug(slug)
        if self._external and slug in self._external:
            raise WorkspaceError(f"{slug!r} is reserved by a builtin workspace.")
        return Workspace.create(
            slug,
            self.path_for(slug),
            display_name=display_name,
            kind=kind,
            description=description,
        )

    def delete(self, slug: str) -> None:
        """Remove a managed workspace directory.

        Deliberately refuses external (builtin) workspaces: the Olist demo is pipeline output, and a
        platform-level delete button must not be able to destroy it.
        """
        validate_slug(slug)
        if self._external and slug in self._external:
            raise WorkspaceError(
                f"{slug!r} is a builtin workspace; rebuild or reset it through the pipeline instead."
            )
        directory = self.path_for(slug)
        if not directory.is_dir():
            raise WorkspaceError(f"No workspace called {slug!r}.")
        import shutil

        # Resolve again immediately before deleting: never delete through a symlink.
        # `is_relative_to` compares path components (case-insensitively on Windows) rather than
        # string prefixes, so the check is right on both separators and cannot be fooled by a sibling
        # directory whose name happens to share a prefix ("/workspaces-old" vs "/workspaces").
        target = directory.resolve()
        root = self.root.resolve()
        if target == root or not target.is_relative_to(root):
            raise WorkspaceError("Refusing to delete a directory outside the workspaces root.")
        shutil.rmtree(target)


def default_registry() -> WorkspaceRegistry:
    """The registry the app and CLI use: managed root + the builtin demo workspace."""
    from platform_core import builtin
    from src.config import get_settings

    registry = WorkspaceRegistry(get_settings().resolved_workspaces_root)
    builtin.register_into(registry)
    return registry


__all__ = ["DEFAULT_WORKSPACE", "WorkspaceRegistry", "default_registry"]
