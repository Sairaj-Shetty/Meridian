"""Workspace sessions — the single boundary every analytics path must pass through.

This module exists so that "which workspace am I querying?" and "am I allowed to?" are answered in one
place. Before it, a caller could open the lakehouse file directly and nothing would check a role; now
:func:`open_session` is the documented entry point, and it does three things in order:

1. resolves the workspace through the registry (slug validation, containment, existence),
2. authorises the signed-in user for that workspace and action (:mod:`platform_core.security.rbac`),
3. audits the decision — including the refusal.

Only then is a **read-only** connection handed back, bound to that workspace's own database file.

The connection is deliberately not cached here. DuckDB allows many readers *or* one writer on a file,
never both at once, and a cached reader outliving its use is exactly the failure documented in ADR
0026. Callers open a session for the duration of one operation and let the context manager close it.

Why this is not "security theatre": the tests in `tests/test_tenant_isolation.py` attempt every
crossing they can think of — a query naming the other tenant's table, a query naming its schema, a raw
`ATTACH` of the other file, a path traversal in the slug, and a signed-in user asking for a workspace
they were not assigned — against real, separately-populated warehouses.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import duckdb

from platform_core.registry import WorkspaceRegistry, default_registry
from platform_core.security import rbac
from platform_core.security.audit import AuditLog, default_audit_log, redact_sql
from platform_core.security.auth import Session
from platform_core.workspace import Workspace, WorkspaceError


def personal_columns_for(workspace: Workspace) -> dict[str, str]:
    """The workspace's profiler-classified PII columns, as ``column -> reason`` for the guard.

    Reads the semantic catalogue (metadata only). A table that was uploaded but never profiled has no
    entry, so it contributes no blocks — and the guard's conservative default then applies: an
    unlisted column cannot be projected until it has been classified.
    """
    from platform_core.semantic import Catalogue

    try:
        catalogue = Catalogue.load(workspace)
    except Exception:  # pragma: no cover - a corrupt catalogue must not silently unblock PII
        return {}
    personal: dict[str, str] = {}
    for entry in catalogue.datasets.values():
        if entry.status == "removed":
            continue
        for column in entry.columns:
            if column.pii_kind:
                personal[column.name] = column.pii_reason or f"PII — {column.pii_kind}"
    return personal


@dataclass(slots=True)
class WorkspaceSession:
    """A bound, authorised view of one workspace. Short-lived by design."""

    workspace: Workspace
    session: Session
    connection: duckdb.DuckDBPyConnection
    principal: rbac.Principal

    @property
    def slug(self) -> str:
        return self.workspace.slug

    def guard_view(self):
        """The allow-list to give the SQL guard for this workspace.

        Built from the live catalogue of *this* connection, so a table that does not exist here cannot
        be named — and a table that exists only in another workspace is not in this view at all.

        For an uploaded workspace the profiler's PII classification is loaded from its semantic
        catalogue and passed in, so a personal column is blocked from query results by the guard
        (Phase 8). The classification is per workspace and never shared, like everything else here.
        """
        from platform_core.schema_view import SchemaView

        if self.workspace.kind == "builtin":
            # The demo workspace keeps its reviewed policy (blocked PII columns, person identifiers)
            # *and* its live column list, so the guard can refuse a hallucinated column by name.
            return SchemaView.olist_demo(self.connection, workspace=self.slug)
        personal = personal_columns_for(self.workspace)
        return SchemaView.for_workspace(self.slug, self.connection, personal_columns=personal)


def open_session(
    *,
    slug: str | None,
    user: Session,
    action: rbac.Action = rbac.Action.READ_WORKSPACE,
    registry: WorkspaceRegistry | None = None,
    audit: AuditLog | None = None,
    read_only: bool = True,
) -> WorkspaceSession:
    """Authorise ``user`` for ``slug`` and open a connection to that workspace only.

    Raises:
        PermissionDenied: the user's role or workspace assignment does not allow it.
        WorkspaceError: the workspace does not exist, has no data, or could not be opened.
    """
    registry = registry or default_registry()
    log = audit or default_audit_log()
    actor = getattr(user, "username", "anonymous")
    target = slug or ""

    # 1. Resolve. A hostile slug fails here, before any path is built.
    try:
        workspace = registry.get(slug)
    except WorkspaceError as exc:
        log.error("workspace.resolve", actor=actor, workspace=target, detail={"error": str(exc)[:200]})
        raise

    # 2. Authorise. The role/ACL check is the control; the UI's hidden buttons are not.
    try:
        rbac.authorize(user, action, workspace=workspace.slug)
    except rbac.PermissionDenied as exc:
        log.deny(
            action.value,
            actor=actor,
            workspace=workspace.slug,
            object_type="workspace",
            object_id=workspace.slug,
            detail={"role": user.role, "reason": str(exc)[:200]},
        )
        raise

    # 3. Open, then record the grant.
    connection = workspace.connect(read_only=read_only)
    log.allow(
        action.value,
        actor=actor,
        workspace=workspace.slug,
        object_type="workspace",
        object_id=workspace.slug,
        detail={"role": user.role, "read_only": read_only, "kind": workspace.kind},
    )
    principal = rbac.Principal(username=actor, role=user.role, workspace=workspace.slug)
    return WorkspaceSession(
        workspace=workspace, session=user, connection=connection, principal=principal
    )


@contextmanager
def workspace_connection(
    *,
    slug: str | None,
    user: Session,
    action: rbac.Action = rbac.Action.READ_WORKSPACE,
    registry: WorkspaceRegistry | None = None,
    audit: AuditLog | None = None,
) -> Iterator[WorkspaceSession]:
    """Context manager form: the connection is always closed, even on an exception."""
    bound = open_session(slug=slug, user=user, action=action, registry=registry, audit=audit)
    try:
        yield bound
    finally:
        bound.connection.close()


def run_guarded(
    *,
    slug: str | None,
    user: Session,
    sql: str,
    action: rbac.Action = rbac.Action.RUN_ANALYTICS,
    row_limit: int = 200,
    registry: WorkspaceRegistry | None = None,
    audit: AuditLog | None = None,
):
    """Validate ``sql`` against the workspace's own view, then execute it read-only.

    This is the function Ask Meridian, the KPI layer and any future notebook should call. It cannot be
    pointed at a workspace the user may not read, and it cannot run SQL the guard refuses.
    """
    from genai import sql_guard

    log = audit or default_audit_log()
    actor = getattr(user, "username", "anonymous")
    with workspace_connection(
        slug=slug, user=user, action=action, registry=registry, audit=audit
    ) as bound:
        view = bound.guard_view()
        try:
            guarded = sql_guard.validate(sql, view, row_limit=row_limit)
        except sql_guard.GuardError as exc:
            log.deny(
                "sql.validate",
                actor=actor,
                workspace=bound.slug,
                object_type="query",
                object_id=redact_sql(sql),
                detail={"code": exc.code},
            )
            raise
        log.allow(
            "sql.validate",
            actor=actor,
            workspace=bound.slug,
            object_type="query",
            object_id=redact_sql(sql),
            detail={"tables": list(guarded.tables), "row_limit": row_limit},
        )
        return sql_guard.execute(guarded, bound.connection, row_limit=row_limit)


__all__ = ["WorkspaceSession", "open_session", "run_guarded", "workspace_connection"]
