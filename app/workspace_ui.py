"""Workspace selector for the sidebar — the multi-company entry point.

Two things this deliberately does *not* do:

1. It never lists a workspace the signed-in user may not read. Filtering happens through
   :func:`platform_core.security.rbac.visible_workspaces`, so the selector and the authorisation check
   cannot disagree — they read the same field.
2. It never hands a page a raw workspace object to open by itself. Pages ask for a **connection bound
   to the selected workspace** via :func:`selected_connection`, which routes through
   ``platform_core.session`` (authorise → audit → read-only connection). A page therefore cannot
   accidentally open the lakehouse directly and skip the check.

In demo mode (``MERIDIAN_AUTH=off``) exactly one workspace is visible — ``olist-demo`` — and the
selector renders as a caption rather than a control, so the existing single-tenant UI is unchanged.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

import duckdb
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import auth_ui  # noqa: E402
from platform_core.registry import DEFAULT_WORKSPACE, WorkspaceRegistry, default_registry  # noqa: E402
from platform_core.security import rbac  # noqa: E402
from platform_core.security.auth import Session  # noqa: E402
from platform_core.session import open_session  # noqa: E402


def _registry() -> WorkspaceRegistry:
    return default_registry()


def visible_slugs(user: Session) -> list[str]:
    registry = _registry()
    return rbac.visible_workspaces(user, registry.list_slugs())


def render_selector(user: Session) -> str:
    """Render the sidebar selector and return the selected workspace slug.

    The value is re-validated on every rerun because ``st.session_state`` is client-visible state: a
    tampered value must fail the authorisation check downstream rather than be trusted here.
    """
    slugs = visible_slugs(user)
    if not slugs:
        st.sidebar.error("You do not have access to any workspace yet.")
        st.stop()

    requested = st.session_state.get(auth_ui.WORKSPACE_KEY, "")
    selected = requested if requested in slugs else (DEFAULT_WORKSPACE if DEFAULT_WORKSPACE in slugs else slugs[0])

    if len(slugs) == 1:
        st.sidebar.caption(f"Workspace · **{selected}**")
        st.session_state[auth_ui.WORKSPACE_KEY] = selected
        return selected

    chosen = st.sidebar.selectbox(
        "Workspace",
        options=slugs,
        index=slugs.index(selected),
        key="workspace_selector",
        help="Each workspace is a separate company with its own isolated database file.",
    )
    st.session_state[auth_ui.WORKSPACE_KEY] = chosen
    return chosen


def selected_workspace(user: Session) -> str:
    """The workspace this page should read, after the selector has run."""
    slug = st.session_state.get(auth_ui.WORKSPACE_KEY) or render_selector(user)
    if slug not in visible_slugs(user):
        st.error("That workspace is not available to your account.")
        st.stop()
    return slug


@contextmanager
def selected_connection(user: Session, *, action: rbac.Action = rbac.Action.READ_WORKSPACE):
    """A read-only connection to the selected workspace, authorised and audited.

    Used by pages that need a raw handle (the KPI layer sets ``search_path`` itself). The connection is
    closed on exit — see ADR 0026 for why a cached reader is a bug, not an optimisation.
    """
    slug = selected_workspace(user)
    bound = open_session(slug=slug, user=user, action=action)
    try:
        yield bound
    finally:
        bound.connection.close()


def require_demo_workspace(user: Session) -> None:
    """Stop a curated Olist page from showing Olist numbers for a company's workspace.

    Pages 1–6 read the hand-written Olist 33-KPI catalogue against the demo lakehouse. When the
    signed-in user has selected a company workspace, those are not *that company's* numbers, so the
    page must refuse rather than display another company's dashboard. It points at the two pages that
    are driven by the workspace's own data (Workspace dashboard, Capabilities) and calls ``st.stop``.
    """
    slug = selected_workspace(user)
    if slug == DEFAULT_WORKSPACE:
        return
    st.info(
        f"The curated Olist dashboards only apply to the demo workspace. **{slug}** is driven by the "
        "KPI store generated from its own uploaded data — see **Workspace dashboard** and "
        "**Capabilities** in the sidebar."
    )
    st.stop()


def connections_for_demo() -> duckdb.DuckDBPyConnection:
    """The pre-existing demo connection helper, kept for the single-tenant pages.

    Routes through the same authorisation path so there is exactly one way to obtain a connection from
    a page, even in demo mode.
    """
    user = auth_ui.current_user()
    slug = st.session_state.get(auth_ui.WORKSPACE_KEY) or render_selector(user)
    return open_session(slug=slug, user=user).connection


__all__ = [
    "connections_for_demo",
    "render_selector",
    "require_demo_workspace",
    "selected_connection",
    "selected_workspace",
    "visible_slugs",
]
