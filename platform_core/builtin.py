"""Builtin workspaces — the Olist demo as the platform's first *client*.

``olist-demo`` is not a special case in the platform; it is a workspace whose files happen to live
where the existing single-tenant pipeline already put them::

    data/lakehouse/meridian.duckdb      the verified Olist warehouse (unchanged)
    data/lakehouse/bronze/*.parquet     the landed artefacts (unchanged)

Registering it as an *external* workspace — rather than moving the files into
``data/workspaces/olist-demo/`` — is what lets Phase 7 be additive: the dbt build, the MLflow runs,
the reports, the DataOps gates and the CI workflows all keep pointing at the same paths, so there is
nothing to migrate and nothing to break.

The workspace's identity is written to ``data/workspaces/olist-demo/workspace.json`` (metadata only —
no data is copied), which means it appears in workspace listings alongside uploaded companies while
its warehouse stays where the pipeline expects it.
"""

from __future__ import annotations

from pathlib import Path

from platform_core.workspace import Workspace

WORKSPACE_SLUG = "olist-demo"
DISPLAY_NAME = "Olist marketplace (demo)"
DESCRIPTION = (
    "The Brazilian e-commerce marketplace snapshot this repository was built on: 99,441 orders, "
    "2016-09 to 2018-08. Served from the existing lakehouse file so the original pipeline, KPIs, "
    "notebooks and model artefacts continue to apply unchanged."
)


def olist_workspace(lakehouse_dir: Path, metadata_root: Path) -> Workspace:
    """Describe the demo workspace without creating or moving its data."""
    return Workspace(
        slug=WORKSPACE_SLUG,
        root=Path(metadata_root) / WORKSPACE_SLUG,
        display_name=DISPLAY_NAME,
        kind="builtin",
        description=DESCRIPTION,
        extra={"warehouse_path": str(Path(lakehouse_dir) / "meridian.duckdb")},
    )


def register_into(registry, *, settings=None) -> Workspace:
    """Register the demo workspace in ``registry`` and write its manifest.

    The manifest is metadata, so writing it is safe and idempotent. It is skipped (rather than
    failing) when the metadata root is not writable, which keeps read-only environments — a container
    with a mounted warehouse — working.
    """
    from src.config import get_settings

    settings = settings or get_settings()
    workspace = olist_workspace(settings.lakehouse_dir, settings.resolved_workspaces_root)
    # The demo warehouse lives outside the metadata directory, so it is resolved by the registry as an
    # external workspace; the manifest is a breadcrumb for humans and for `list_slugs` on disk.
    try:
        workspace.root.mkdir(parents=True, exist_ok=True)
        if not workspace.manifest_path.is_file():
            workspace.write_manifest()
    except OSError:  # pragma: no cover - read-only filesystem
        pass
    registry.register_external(workspace)
    return workspace


__all__ = ["DESCRIPTION", "DISPLAY_NAME", "WORKSPACE_SLUG", "olist_workspace", "register_into"]
