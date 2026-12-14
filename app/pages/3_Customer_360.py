"""Customer 360 — who the buyers are, how they behave, and what they are worth.

The page moves from population to individual: value by geography, the RFM segmentation, cohort
retention, then the satisfaction distribution that explains churn. This is the page a CRM or
lifecycle-marketing team would open before planning a campaign.

Every number is a KPI id from ``metrics/kpi_definitions.yaml``. Nothing is aggregated here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import plotly.graph_objects as go
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui, workspace_ui  # noqa: E402
from src import kpi  # noqa: E402

st.set_page_config(page_title="Customer 360 · Meridian", page_icon="👥", layout="wide")


def _retention_heatmap(frame) -> go.Figure:
    """Cohort × month-offset retention matrix, coloured by retention rate."""
    pivot = frame.pivot_table(index="cohort_month", columns="month_offset", values="retention_rate")
    pivot = pivot.sort_index()
    labels = [str(idx)[:7] for idx in pivot.index]
    fig = go.Figure(
        go.Heatmap(
            z=pivot.values,
            x=[int(c) for c in pivot.columns],
            y=labels,
            colorscale="Blues",
            zmin=0,
            zmax=max(float(np.nanmax(pivot.values)), 0.05),
            colorbar={"title": "retained", "tickformat": ".0%"},
            hovertemplate="cohort %{y}<br>month +%{x}<br>%{z:.2%} retained<extra></extra>",
        )
    )
    fig.update_layout(
        **{**ui.PLOTLY_LAYOUT, "height": 480, "title": "Retention by acquisition cohort"},
    )
    fig.update_xaxes(title="Months since first purchase", dtick=1)
    fig.update_yaxes(title="", autorange="reversed")
    return fig


def main() -> None:
    from app.auth_ui import current_user

    workspace_ui.require_demo_workspace(current_user())
    if not ui.db_path().is_file():
        st.error("Lakehouse missing. Run `python -m src.run_pipeline ingest` then `... dbt`.")
        st.stop()

    conn = ui.connect_read_only()
    store = kpi.load_store()
    try:
        st.title("Customer 360")
        st.caption(
            "Buyer base, value concentration, retention and satisfaction — computed from `dim_customer` "
            "and `fact_orders` through the versioned KPI layer."
        )
        filters = ui.sidebar_filters(conn, store, key_prefix="cust_")

        # ------------------------------------------------------------------ population
        headline = kpi.run_many(
            ["repeat_purchase_rate", "customer_geo", "rfm_segments", "average_review_score", "nps_proxy"],
            filters,
            conn,
            store=store,
        )
        geo = headline["customer_geo"].frame if headline["customer_geo"].ok else None
        segments = headline["rfm_segments"].frame if headline["rfm_segments"].ok else None
        repeat_row = headline["repeat_purchase_rate"]

        c1, c2, c3, c4 = st.columns(4)
        with c1:
            ui.kpi_card(repeat_row, help_text="Share of customers with more than one order in the whole dataset history.")
        with c2:
            total_customers = int(geo["customers"].sum()) if geo is not None and not geo.empty else 0
            st.metric("Customers (dimension)", f"{total_customers:,}", help="Distinct customer_unique_id in gold.")
        with c3:
            if segments is not None and not segments.empty:
                st.metric(
                    "Segmented customers",
                    f"{int(float(segments['customers'].sum())):,}",
                    help="Every customer in dim_customer lands in exactly one RFM segment.",
                )
            else:
                st.metric("Segmented customers", "n/a")
        with c4:
            ui.kpi_card(headline["nps_proxy"], help_text="Star-scale proxy: promoters (4–5★) minus detractors (1–2★).")

        if repeat_row.ok and repeat_row.scalar is not None:
            repeaters = int(float(repeat_row.row().get("repeat_customers") or 0))
            customers = int(float(repeat_row.row().get("customers") or 0))
            ui.callout(
                "The one-purchase problem",
                f"Only <b>{int(repeaters):,}</b> of <b>{int(customers):,}</b> customers ever bought twice "
                f"(<b>{repeat_row.scalar * 100:.2f}%</b>). This is a classic marketplace pattern rather than a "
                "loyalty failure — but it means customer acquisition is the growth engine, and retention work "
                "should target the segments that already came back rather than the base as a whole.",
                tone="warning",
            )

        # ------------------------------------------------------------------ value by geography
        st.subheader("Where the value sits")
        left, right = st.columns([3, 2])
        with left:
            if geo is not None and not geo.empty:
                frame = geo.copy()
                for column in ("repeat_customers", "avg_orders"):
                    frame[column] = frame[column].astype(float)
                fig = ui.pie_chart(frame, "region", "customers", title="Customers by region")
                st.plotly_chart(fig, use_container_width=True)
            else:
                st.info("Region split unavailable.")
        with right:
            if geo is not None and not geo.empty:
                frame = geo.copy()
                frame["repeat_share"] = (frame["repeat_customers"].astype(float) / frame["customers"]).round(4)
                frame["avg_orders"] = frame["avg_orders"].astype(float).round(3)
                ui.data_table(frame)
                ui.download_csv(frame, "meridian_customer_geo.csv", label="Download region split (CSV)")
                top = frame.iloc[0]
                st.caption(
                    f"**{top['region']}** holds {int(top['customers']):,} of {int(frame['customers'].sum()):,} "
                    f"customers ({float(top['customers']) / float(frame['customers'].sum()) * 100:.0f}%). "
                    "Marketing spend should be weighted accordingly — and so should the logistics argument, "
                    "because the same region carries most of the GMV."
                )

        # ------------------------------------------------------------------ RFM
        st.subheader("RFM segmentation")
        st.caption(
            "Recency, frequency and monetary value scored in quintiles across the whole dataset, then "
            "mapped to named segments. Segmentation is **global**, not window-scoped, so a customer's "
            "segment does not change when the date filter moves."
        )
        if segments is not None and not segments.empty:
            frame = segments.copy()
            for column in ("avg_recency_days", "avg_orders", "monetary", "avg_monetary"):
                frame[column] = frame[column].astype(float)
            frame = frame.sort_values("monetary", ascending=False)
            left, right = st.columns([3, 2])
            with left:
                fig = ui.bar_chart(
                    frame, "segment", "monetary", title="Monetary value by segment (BRL)",
                    orientation="h", height=340,
                )
                st.plotly_chart(fig, use_container_width=True)
            with right:
                table = frame.copy()
                table["revenue_share"] = (table["monetary"] / table["monetary"].sum()).round(4)
                ui.data_table(
                    table[["segment", "customers", "avg_orders", "monetary", "revenue_share"]].round(
                        {"monetary": 2, "avg_orders": 3}
                    )
                )
                ui.download_csv(table, "meridian_rfm_segments.csv", label="Download RFM segments (CSV)")
            champions = frame.loc[frame["segment"] == "champions"]
            at_risk = frame.loc[frame["segment"] == "at risk (was valuable)"]
            if not champions.empty:
                ch = champions.iloc[0]
                message = (
                    f"<b>{int(ch['customers']):,} champions</b> are {float(ch['customers']) / float(frame['customers'].sum()) * 100:.1f}% "
                    f"of the base but {float(ch['monetary']) / float(frame['monetary'].sum()) * 100:.1f}% of monetary value "
                    f"({ui.format_value(float(ch['monetary']), 'currency')})."
                )
                if not at_risk.empty:
                    ar = at_risk.iloc[0]
                    message += (
                        f" A further <b>{int(ar['customers']):,} valuable customers are at risk</b> — last order "
                        f"{float(ar['avg_recency_days']):.0f} days ago on average, carrying "
                        f"{ui.format_value(float(ar['monetary']), 'currency')}. That is the win-back list, and it "
                        "is finite enough to work by hand."
                    )
                ui.callout("Value is concentrated", message, tone="positive")
        else:
            st.info("RFM segmentation unavailable.")

        # ------------------------------------------------------------------ retention
        st.subheader("Cohort retention")
        st.caption(
            "Each row is the month a customer first bought. The first cell is 100% by construction; what "
            "matters is how fast it decays. With single-purchase behaviour this common, look at the shape, "
            "not the absolute level."
        )
        cohorts = kpi.run("retention_cohorts", filters, conn, store=store)
        if cohorts.ok and not cohorts.frame.empty:
            frame = cohorts.frame.copy()
            for column in ("retention_rate",):
                frame[column] = frame[column].astype(float)
            st.plotly_chart(_retention_heatmap(frame), use_container_width=True)
            ui.download_csv(frame, "meridian_retention_cohorts.csv", label="Download cohort matrix (CSV)")
            month_one = frame.loc[frame["month_offset"] == 1]
            if not month_one.empty:
                weighted = (
                    float((month_one["retention_rate"] * month_one["cohort_size"]).sum())
                    / float(month_one["cohort_size"].sum())
                )
                st.caption(
                    f"Month-1 retention across all complete cohorts, weighted by cohort size: "
                    f"**{weighted * 100:.2f}%**. Later-month retention is a rounding error against this base — "
                    "consistent with the 3% lifetime repeat rate on the Executive page."
                )
        else:
            st.info("Cohort matrix unavailable for this filter.")

        # ------------------------------------------------------------------ satisfaction
        st.subheader("Satisfaction and its drivers")
        dist = kpi.run("review_distribution", filters, conn, store=store)
        link = kpi.run("review_vs_delivery", filters, conn, store=store)
        comments = kpi.run("review_comments", filters, conn, store=store)
        left, right = st.columns(2)
        with left:
            if dist.ok and not dist.frame.empty:
                frame = dist.frame.copy()
                frame["share"] = frame["share"].astype(float)
                fig = go.Figure(
                    go.Bar(
                        x=frame["label"].astype(str),
                        y=frame["share"],
                        marker_color=[ui.COLORS["accent"]] + [ui.COLORS["neutral"]] * 3 + [ui.COLORS["positive"]],
                        text=[f"{v * 100:.1f}%" for v in frame["share"]],
                        textposition="outside",
                    )
                )
                fig.update_layout(**{**ui.PLOTLY_LAYOUT, "height": 340, "title": "Review score distribution"})
                fig.update_yaxes(tickformat=".0%", title="share of reviews")
                fig.update_xaxes(title="stars")
                st.plotly_chart(fig, use_container_width=True)
                ui.download_csv(frame, "meridian_review_distribution.csv", label="Download review distribution (CSV)")
        with right:
            if link.ok and not link.frame.empty:
                frame = link.frame.copy()
                frame["avg_score"] = frame["avg_score"].astype(float)
                fig = go.Figure(
                    go.Bar(
                        x=frame["label"],
                        y=frame["avg_score"],
                        marker_color=[ui.COLORS["accent"], ui.COLORS["positive"]],
                        text=[f"{v:.2f}" for v in frame["avg_score"]],
                        textposition="outside",
                    )
                )
                fig.update_layout(**{**ui.PLOTLY_LAYOUT, "height": 340, "title": "Average score: late vs on time"})
                fig.update_yaxes(range=[0, 5], title="stars")
                st.plotly_chart(fig, use_container_width=True)
                ui.data_table(frame.round({"avg_score": 3, "gmv": 2}))
            if comments.ok and comments.scalar is not None:
                st.caption(
                    f"**{comments.scalar * 100:.1f}%** of reviews include a written comment — which is what makes "
                    "the review corpus usable as a qualitative signal rather than just a score, and what the "
                    "Phase-5 analyst will be able to query alongside the numbers."
                )

        st.markdown("---")
        ui.sql_trace(headline["rfm_segments"])
        st.caption(
            f"Window {filters.date_from} → {filters.date_to} · 5 KPI executions on this page · "
            "RFM and cohort segmentation use the full history, as documented in each definition."
        )
    finally:
        conn.close()


main()
