"""Workspace dashboard — the KPI store generated from a company's own data.

This is the counterpart to the Olist Executive page. The Olist pages read the hand-written 33-KPI
catalogue; this page reads the **generated** store in the selected workspace's semantic catalogue
(Phase 9), so an uploaded company sees its own metrics — records, measure totals, monthly trend,
category / region / payment breakdowns, repeat rate, margin — and nothing that was defined for a
dataset it does not have.

Every card and chart here is a KPI id from that store, executed through ``src.kpi.run`` against the
workspace's own read-only connection and validated against its own ``SchemaView``; every one carries
an SQL trace expander, exactly like the Olist pages. Chart type is chosen by result shape
(:mod:`platform_core.dashboard`), never a fixed template.

The demo workspace (``olist-demo``) has no generated store: it keeps the curated catalogue and this
page points at the Executive / KPI catalogue pages instead of pretending otherwise.
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui, workspace_ui  # noqa: E402
from platform_core import capability, dashboard, kpi_gen  # noqa: E402
from platform_core.registry import default_registry  # noqa: E402
from platform_core.security import rbac  # noqa: E402
from platform_core.semantic import Catalogue  # noqa: E402
from src import kpi  # noqa: E402

st.set_page_config(page_title="Workspace dashboard · Meridian", page_icon="🧭", layout="wide")

#: Store order groups: cards first, then charts, then tables.
_KIND_ORDER = {"metric": 0, "time_series": 1, "bar": 2, "distribution": 3, "table": 4, "empty": 5}


def _window(store: dict) -> kpi.KpiFilters:
    defaults = store.get("defaults", {})
    try:
        low = date.fromisoformat(defaults.get("date_from", "1970-01-01"))
        high = date.fromisoformat(defaults.get("date_to", "2100-01-01"))
    except ValueError:
        low, high = date(1970, 1, 1), date(2100, 1, 1)
    left, right = st.columns(2)
    with left:
        start = st.date_input("From", value=low, key="wsdash-from")
    with right:
        end = st.date_input("To (exclusive)", value=high, key="wsdash-to")
    return kpi.KpiFilters(
        date_from=start.isoformat(),
        date_to=end.isoformat(),
        complete_months_only=False,
    )


def _generate_button(workspace, user) -> bool:
    """Render the regenerate control for a user who may onboard; return True when it was used."""
    allowed = rbac.Action.ONBOARD in rbac.allowed_actions(user.role)
    if not allowed:
        st.caption("Generating the KPI store is an owner action.")
        return False
    if st.button("Generate / refresh the KPI store", type="primary", key="wsdash-generate"):
        try:
            result = kpi_gen.generate_for_workspace(workspace, by=user.username)
            st.success(f"Generated and validated {result.kpi_count} KPI(s) from {', '.join(result.datasets)}.")
            return True
        except (kpi_gen.GenerationError, kpi.KpiError) as exc:
            st.warning(str(exc))
    return False


def main() -> None:
    from app.auth_ui import current_user  # local import keeps the module import-safe for tests

    user = current_user()
    st.title("Workspace dashboard")
    workspace = workspace_ui.render_selector(user)
    registry = default_registry()
    try:
        target = registry.get(workspace)
    except Exception as exc:  # a workspace whose warehouse is missing
        st.warning(str(exc))
        return

    if target.kind == "builtin":
        st.info(
            "The demo workspace (`olist-demo`) is curated by hand: use the **KPI catalogue** and "
            "**Executive** pages for its 33 reviewed definitions. This page renders the KPI store "
            "generated from a company's own uploaded data."
        )
        return

    catalogue = Catalogue.load(target)
    st.caption(f"Workspace **{workspace}** · datasets: {', '.join(sorted(catalogue.datasets)) or 'none yet'}")

    regenerated = _generate_button(target, user)
    if regenerated:
        st.rerun()

    if not catalogue.kpi_store.get("kpis"):
        st.markdown(
            "No KPI store yet for this workspace. Upload and publish a dataset on **Data onboarding**, "
            "then generate the store here."
        )
        return

    store = catalogue.kpi_store
    _store, stale = kpi_gen.store_for_workspace(target, catalogue=catalogue)
    if stale:
        st.warning(stale)

    matrix = capability.build_matrix(catalogue, workspace=workspace, kpi_count=len(store["kpis"]))
    left, middle, right = st.columns(3)
    left.metric("KPIs generated", f"{len(store['kpis'])}")
    middle.metric("Capabilities available", f"{len(matrix.available())} / {len(matrix.capabilities)}")
    right.metric("Datasets", f"{len(store.get('datasets', []))}")
    if matrix.unavailable():
        st.caption(
            "Not computable on this data: "
            + "; ".join(f"**{c.name}** — {c.reason}" for c in matrix.unavailable())
        )

    filters = _window(store)

    from contextlib import ExitStack

    results: list[tuple[kpi.KpiResult, dashboard.ChartSpec]] = []
    try:
        with ExitStack() as stack:
            bound = stack.enter_context(
                workspace_ui.selected_connection(user, action=rbac.Action.RUN_ANALYTICS)
            )
            conn = bound.connection
            try:
                view = bound.guard_view()
            except Exception:  # pragma: no cover - a workspace without a catalogue
                view = None
            definitions = kpi.definitions(store)
            for definition in definitions.values():
                result = kpi.run(definition.id, filters, conn, store=store, view=view)
                spec = dashboard.spec_for_result(result, definition)
                results.append((result, spec))
    except Exception as exc:  # pragma: no cover - authorisation refusal or a missing warehouse
        st.warning(str(exc))
        return

    results.sort(key=lambda pair: (_KIND_ORDER.get(pair[1].kind, 9), pair[0].name))

    def _is_anomaly(kpi_id: str) -> bool:
        return kpi_id.endswith(("_missing", "_negative"))

    cards = [(r, s) for r, s in results if s.kind == "metric" and not _is_anomaly(r.kpi_id)]
    plots = [(r, s) for r, s in results if s.kind in {"time_series", "bar", "distribution"}]
    others = [
        (r, s) for r, s in results
        if s.kind in {"table", "empty"} or (s.kind == "metric" and _is_anomaly(r.kpi_id))
    ]

    if cards:
        st.subheader("Headline metrics")
        columns = st.columns(3)
        for index, (result, _spec) in enumerate(cards):
            with columns[index % 3]:
                ui.kpi_card(result, store=store)
                with st.expander(f"SQL trace · `{result.kpi_id}`", expanded=False):
                    st.code(result.sql, language="sql")
                    st.caption(kpi.definitions(store)[result.kpi_id].definition)

    for result, spec in plots:
        st.subheader(spec.title)
        st.caption(spec.reason)
        dashboard.render(spec, result.frame, key=f"wsdash-{result.kpi_id}")
        definition = kpi.definitions(store)[result.kpi_id]
        st.caption(definition.definition)
        for caveat in definition.caveats:
            st.caption(f"⚠ {caveat}")
        with st.expander(f"SQL trace · `{result.kpi_id}`", expanded=False):
            st.code(result.sql, language="sql")

    if others:
        st.subheader("Details and unavailable metrics")
        with st.expander(f"Rows and unavailable metrics ({len(others)})", expanded=False):
            overview = pd.DataFrame(
                [
                    {
                        "kpi": result.kpi_id,
                        "name": result.name,
                        "status": "ok" if result.ok else "error",
                        "rows": len(result.frame),
                        "detail": spec.reason if spec.kind == "empty" else result.error or "shown as table",
                    }
                    for result, spec in others
                ]
            )
            st.dataframe(overview, use_container_width=True, hide_index=True)
        for result, spec in others:
            if spec.kind == "table" and result.ok:
                st.markdown(f"**{result.name}** — {kpi.definitions(store)[result.kpi_id].definition}")
                dashboard.render(spec, result.frame, key=f"wsdash-{result.kpi_id}")
                with st.expander(f"SQL trace · `{result.kpi_id}`", expanded=False):
                    st.code(result.sql, language="sql")

    st.caption(
        "Every figure on this page is a KPI from this workspace's generated store "
        f"(`{workspace}/catalogue/catalogue.json`, fingerprint `{catalogue.kpi_fingerprint}`), "
        "executed read-only through the platform session boundary."
    )


main()
