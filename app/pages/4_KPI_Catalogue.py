"""KPI catalogue — the governance page for the metric layer itself.

If the other three pages are the business review, this page is the definition review: every KPI with
its owner-facing name, version, grain, source, supported filters and caveats, plus a live health
check that every definition still executes. It exists because a dashboard without a catalogue
becomes folklore — the point of Phase 3 is that a number can always be traced back to a versioned
definition.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui, workspace_ui  # noqa: E402
from src import kpi  # noqa: E402

st.set_page_config(page_title="KPI catalogue · Meridian", page_icon="📚", layout="wide")


def _health_sweep(conn, filters: kpi.KpiFilters, store: dict) -> pd.DataFrame:
    """Execute every KPI once and record status, rows, latency and dropped filters."""
    rows: list[dict] = []
    for kpi_id in kpi.definitions(store):
        result = kpi.run(kpi_id, filters, conn, store=store)
        rows.append(
            {
                "kpi": kpi_id,
                "name": result.name,
                "version": result.version,
                "status": "ok" if result.ok else "error",
                "rows": len(result.frame),
                "ms": round(result.duration_ms, 1),
                "dropped_filters": ", ".join(result.dropped_filters) or "—",
                "error": result.error or "",
            }
        )
    return pd.DataFrame(rows)


def main() -> None:
    from app.auth_ui import current_user

    workspace_ui.require_demo_workspace(current_user())
    if not ui.db_path().is_file():
        st.error("Lakehouse missing. Run `python -m src.run_pipeline ingest` then `... dbt`.")
        st.stop()

    conn = ui.connect_read_only()
    store = kpi.load_store()
    try:
        st.title("KPI catalogue")
        st.caption(
            "Every number in the product is defined once, in `metrics/kpi_definitions.yaml`, with a version, a "
            "grain and its caveats. This page is that file made readable."
        )

        defaults = store.get("defaults", {})
        filters = ui.sidebar_filters(conn, store, key_prefix="cat_")

        st.markdown(
            f"""
            **Store** `v{store.get('version')}` · schema `{store.get('schema_version')}` ·
            **{len(store['kpis'])} KPIs** · default window `{defaults.get('date_from')} → {defaults.get('date_to')}` ·
            complete months only: `{defaults.get('complete_months_only')}`.
            """
        )

        catalogue = kpi.catalogue(store)
        counted = catalogue["grain"].value_counts().rename_axis("grain").reset_index(name="kpis")
        g1, g2, g3, g4 = st.columns(4)
        with g1:
            st.metric("KPIs defined", f"{len(catalogue)}")
        with g2:
            st.metric("Distinct grains", f"{catalogue['grain'].nunique()}")
        with g3:
            st.metric("Documented caveats", f"{int(catalogue['caveats'].sum())}")
        with g4:
            st.metric("Filter dimensions", f"{len(store.get('filter_dimensions', {}))}")

        # ------------------------------------------------------------------ health sweep
        st.subheader("Health check")
        st.caption(
            "Every KPI is executed against the live gold layer with the current filter state. Anything red is a "
            "broken definition, not a broken dashboard — the app never invents a number to fill a card."
        )
        if st.button("Run all KPIs", type="primary", key="cat_sweep"):
            st.session_state["cat_sweep_result"] = _health_sweep(conn, filters, store)
        if "cat_sweep_result" in st.session_state:
            health = st.session_state["cat_sweep_result"]
            failed = health[health["status"] != "ok"]
            h1, h2, h3 = st.columns(3)
            with h1:
                st.metric("Passed", f"{int((health['status'] == 'ok').sum())} / {len(health)}")
            with h2:
                st.metric("Slowest", f"{health['ms'].max():.0f} ms")
            with h3:
                st.metric("Total runtime", f"{health['ms'].sum() / 1000:.2f} s")
            if failed.empty:
                st.success("All KPI definitions execute against the current window and filters.")
            else:
                st.error(f"{len(failed)} KPI(s) failed — see the table.")
                st.dataframe(failed[["kpi", "error"]], use_container_width=True, hide_index=True)
            ui.data_table(health[["kpi", "name", "version", "status", "rows", "ms", "dropped_filters"]])
            ui.download_csv(health, "meridian_kpi_health.csv", label="Download health report (CSV)")
        else:
            st.info("Press **Run all KPIs** to execute the full catalogue (~2 s on the Olist gold layer).")

        # ------------------------------------------------------------------ catalogue table
        st.subheader("The catalogue")
        with st.expander(f"Grain distribution · {len(counted)} grains", expanded=False):
            st.dataframe(counted, use_container_width=True, hide_index=True)
        st.dataframe(
            catalogue[["kpi", "name", "version", "format", "grain", "source", "supports", "caveats", "fingerprint"]],
            use_container_width=True,
            hide_index=True,
        )
        ui.download_csv(catalogue, "meridian_kpi_catalogue.csv", label="Download catalogue (CSV)")

        # ------------------------------------------------------------------ definition cards
        st.subheader("Definition detail")
        options = list(kpi.definitions(store))
        selected = st.selectbox(
            "Choose a KPI",
            options,
            format_func=lambda k: f"{k} — {kpi.definitions(store)[k].name}",
            key="cat_select",
        )
        definition = kpi.definitions(store)[selected]
        result = kpi.run(selected, filters, conn, store=store)

        d1, d2, d3 = st.columns([2, 1, 1])
        with d1:
            st.markdown(f"### {definition.name}")
            st.markdown(definition.definition)
        with d2:
            st.metric("Version", f"v{definition.version}")
            st.metric("Grain", definition.grain)
        with d3:
            st.metric("Source", definition.source)
            st.metric(
                "Result",
                "ok" if result.ok else "error",
                help=f"{len(result.frame)} row(s) · {result.duration_ms:.0f} ms",
            )

        if definition.caveats:
            st.markdown("**Caveats — read before quoting this number**")
            for caveat in definition.caveats:
                st.markdown(f"- {caveat}")
        st.markdown(f"**Supported filters:** {', '.join(definition.supports) or 'none (global KPI)'}")
        if result.dropped_filters:
            st.warning(
                f"Active filters this KPI cannot honour: {', '.join(result.dropped_filters)}. They were ignored "
                "rather than applied at the wrong grain — the value below is unfiltered on those dimensions."
            )

        if result.ok and not result.frame.empty:
            ui.data_table(result.frame.head(50))
            ui.download_csv(result.frame, f"meridian_kpi_{selected}.csv", label=f"Download {selected} (CSV)")
        elif not result.ok:
            st.error(result.error)
        ui.sql_trace(result, expanded=True)

        # ------------------------------------------------------------------ governance notes
        st.subheader("How the layer is governed")
        st.markdown(
            """
            - **Single source.** Pages hold no aggregation SQL; they call `kpi.run(kpi_id, filters)`. A number
              that is not in the store cannot appear on a dashboard.
            - **Versioned.** Changing a definition's SQL bumps its version, so a screenshot can be tied to the
              exact logic that produced it.
            - **Grain-aware.** Every KPI declares its grain; summing a customer-grain KPI would be a bug, and the
              catalogue shows the grain next to the name.
            - **Filter-honest.** A KPI declares which dimensions it supports. Unsupported filters are dropped and
              *reported*, never silently applied.
            - **Read-only.** Definitions are parsed and rejected if they contain a write keyword or reference a
              relation outside the gold star schema.
            - **Tested.** `tests/test_kpis.py` asserts uniqueness, versioning, safety, filter behaviour and that
              every KPI executes and reconciles to the gold facts.
            """
        )
        st.markdown("---")
        st.caption(
            f"Window {filters.date_from} → {filters.date_to} · catalogue {len(catalogue)} KPIs · "
            "sourced read-only from `main_gold`."
        )
    finally:
        conn.close()


main()
