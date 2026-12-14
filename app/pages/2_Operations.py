"""Operations dashboard — the fulfilment and seller-quality review.

The Executive page answers "is the business growing?"; this page answers "where is the operation
leaking?". Layout follows the logistics chain: promise → delivery → seller hand-off → payment, then
the two failure modes that show up in the data (late-by-state and seller tail).

Every number is a KPI id from ``metrics/kpi_definitions.yaml``. Nothing is aggregated here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import plotly.graph_objects as go
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui, workspace_ui  # noqa: E402
from src import kpi  # noqa: E402

st.set_page_config(page_title="Operations · Meridian", page_icon="🚚", layout="wide")

HEADLINE_KPIS = ["on_time_delivery_rate", "cancellation_rate", "unavailable_rate", "orders_without_items"]


def _percentiles(result: kpi.KpiResult) -> dict[str, float]:
    """Pull the delivery percentile row into a plain dict (empty when the KPI failed)."""
    if not result.ok or result.frame.empty:
        return {}
    return {key: float(value) for key, value in result.row().items() if value is not None}


def main() -> None:
    from app.auth_ui import current_user

    workspace_ui.require_demo_workspace(current_user())
    if not ui.db_path().is_file():
        st.error("Lakehouse missing. Run `python -m src.run_pipeline ingest` then `... dbt`.")
        st.stop()

    conn = ui.connect_read_only()
    store = kpi.load_store()
    try:
        st.title("Operations")
        st.caption(
            "Fulfilment, seller hand-off and payment behaviour — the operational read of the same "
            "gold star schema the Executive page uses."
        )
        filters = ui.sidebar_filters(conn, store, with_categories=True, key_prefix="ops_")

        # ------------------------------------------------------------------ service headline
        service = kpi.run_many(
            [*HEADLINE_KPIS, "delivery_days_percentiles", "items_without_seller_sla", "aov_median"],
            filters,
            conn,
            store=store,
        )

        c1, c2, c3, c4 = st.columns(4)
        with c1:
            ui.kpi_card(service["on_time_delivery_rate"], help_text="Share of delivered orders that beat the estimate.")
        with c2:
            ui.kpi_card(service["cancellation_rate"], help_text="Canceled orders as a share of all orders in the window.")
        with c3:
            ui.kpi_card(service["unavailable_rate"], help_text="Orders the marketplace could not fulfil (stock or seller failure).")
        with c4:
            ui.kpi_card(service["orders_without_items"], help_text="Orders with no item line — they carry no GMV.")

        pct = _percentiles(service["delivery_days_percentiles"])
        sla = service["items_without_seller_sla"]
        p1, p2, p3, p4 = st.columns(4)
        with p1:
            st.metric("Median delivery", f"{pct.get('median_days', 0):.1f} days")
        with p2:
            st.metric("p90 delivery", f"{pct.get('p90_days', 0):.1f} days", help="9 in 10 orders arrive within this.")
        with p3:
            st.metric("p99 delivery", f"{pct.get('p99_days', 0):.1f} days", help="The tail that generates the 1-star reviews.")
        with p4:
            if sla.ok and not sla.frame.empty:
                st.metric(
                    "Late carrier hand-offs",
                    f"{int(float(sla.row()['late_lines'])):,}",
                    help="Order lines handed to the carrier after the seller's shipping limit date.",
                )
            else:
                st.metric("Late carrier hand-offs", "n/a")

        if pct:
            median = pct.get("median_days", 0.0)
            promise = pct.get("median_promise_days", 0.0)
            st.caption(
                f"Promise window median {promise:.1f} days vs actual median {median:.1f} days — "
                "the quoted estimate is roughly twice what a typical order needs."
            )
        ui.callout(
            "The shape of delivery",
            f"The median order lands in <b>{pct.get('median_days', 0):.1f} days</b> but the p90 is "
            f"<b>{pct.get('p90_days', 0):.1f}</b> and the worst reaches "
            f"<b>{pct.get('worst_days', 0):.0f} days</b>. Averaging hides this: the operation is fast for most "
            "customers and slow for a costly tail, and the tail is what reviews remember.",
            tone="warning",
        )

        # ------------------------------------------------------------------ promise buckets
        st.subheader("Does a tighter promise predict a miss?")
        st.caption("Orders grouped by the delivery window quoted at checkout; late share within each bucket.")
        buckets = kpi.run("delay_by_promise_bucket", filters, conn, store=store)
        left, right = st.columns([3, 2])
        with left:
            if buckets.ok and not buckets.frame.empty:
                frame = buckets.frame.copy()
                frame["late_share"] = frame["late_share"].astype(float)
                fig = ui.bar_chart(
                    frame,
                    "label",
                    "late_share",
                    title="Late share by promised window",
                    text_format=".1%",
                    height=330,
                )
                fig.update_yaxes(tickformat=".0%")
                st.plotly_chart(fig, use_container_width=True)
            else:
                st.info("Promise buckets unavailable for this filter.")
        with right:
            if buckets.ok and not buckets.frame.empty:
                frame = buckets.frame.copy()
                frame["late_share"] = frame["late_share"].astype(float)
                ui.data_table(frame.assign(late_share=lambda f: (f["late_share"] * 100).round(2)))
                ui.download_csv(frame, "meridian_promise_buckets.csv", label="Download promise buckets (CSV)")
                worst = frame.loc[frame["late_share"].idxmax()]
                st.caption(
                    f"Worst bucket: **{worst['label']}** at {float(worst['late_share']) * 100:.1f}% late over "
                    f"{int(float(worst['delivered_orders'])):,} delivered orders. Short promises are "
                    "ambitious rather than generous — that is a quoting problem as much as a carrier problem."
                )

        # ------------------------------------------------------------------ late by state
        st.subheader("Where deliveries fail")
        late = kpi.run("late_share_by_state", filters, conn, store=store)
        if late.ok and not late.frame.empty:
            frame = late.frame.copy()
            for column in ("late_share", "avg_days", "avg_promise_days"):
                frame[column] = frame[column].astype(float)
            left, right = st.columns([3, 2])
            with left:
                top = frame.head(12)
                fig = ui.bar_chart(
                    top, "state", "late_share", title="Late share by state (worst 12, min 30 orders)",
                    orientation="h", text_format=".1%", height=380,
                )
                fig.update_xaxes(tickformat=".0%")
                st.plotly_chart(fig, use_container_width=True)
            with right:
                ui.data_table(frame.assign(late_share=(frame["late_share"] * 100).round(2)).head(15))
                ui.download_csv(frame, "meridian_late_by_state.csv", label="Download state lateness (CSV)")
            worst = frame.iloc[0]
            best = frame.iloc[-1]
            ui.callout(
                "Geography is the biggest driver",
                f"<b>{worst['state']}</b> misses <b>{float(worst['late_share']) * 100:.1f}%</b> of promises while "
                f"<b>{best['state']}</b> misses {float(best['late_share']) * 100:.1f}%. The gap is mostly transit "
                f"time: {float(worst['avg_days']):.1f} days actual against a "
                f"{float(worst['avg_promise_days']):.1f}-day promise, so the promise is not the binding problem — "
                "the route is.",
                tone="risk",
            )
        else:
            st.info("No state with enough delivered orders in this window.")

        # ------------------------------------------------------------------ sellers
        st.subheader("Seller quality tail")
        st.caption(
            "Sellers with at least 20 delivered orders in the window. A small share of sellers produces most "
            "of the late deliveries; those are the accounts to coach first."
        )
        sellers = kpi.run("seller_performance", filters, conn, store=store)
        if sellers.ok and not sellers.frame.empty:
            frame = sellers.frame.copy()
            for column in ("gmv", "late_share", "avg_days"):
                frame[column] = frame[column].astype(float)
            network_late = 1.0 - float(service["on_time_delivery_rate"].scalar or 0.0)
            threshold = max(network_late * 2, 0.05)
            flagged = frame[frame["late_share"] > threshold].sort_values("late_share", ascending=False)
            s1, s2, s3 = st.columns(3)
            with s1:
                st.metric("Sellers reviewed", f"{len(frame):,}")
            with s2:
                st.metric("Above 2× network lateness", f"{len(flagged):,}", help=f"Late share > {threshold * 100:.1f}%")
            with s3:
                st.metric(
                    "GMV from flagged sellers",
                    ui.format_value(float(flagged["gmv"].sum()), "currency") if not flagged.empty else "R$ 0",
                    help="Revenue exposed to a service problem.",
                )
            left, right = st.columns([3, 2])
            with left:
                fig = go.Figure()
                fig.add_trace(
                    go.Scatter(
                        x=frame["gmv"],
                        y=frame["late_share"],
                        mode="markers",
                        marker={
                            "size": 7,
                            "color": frame["late_share"],
                            "colorscale": "RdYlGn_r",
                            "showscale": False,
                            "opacity": 0.75,
                        },
                        text=frame["seller_key"],
                        hovertemplate="%{text}<br>GMV R$ %{x:,.0f}<br>Late %{y:.1%}<extra></extra>",
                    )
                )
                fig.add_hline(y=network_late, line_dash="dot", annotation_text="network average")
                fig.update_layout(
                    **{**ui.PLOTLY_LAYOUT, "height": 380, "title": "Seller GMV vs late share"},
                )
                fig.update_xaxes(type="log", title="GMV (log scale)")
                fig.update_yaxes(tickformat=".0%", title="Late share")
                st.plotly_chart(fig, use_container_width=True)
            with right:
                show = flagged.head(15) if not flagged.empty else frame.head(15)
                table = show[["seller_key", "gmv", "orders", "late_share", "avg_days"]].copy()
                table["late_share"] = (table["late_share"] * 100).round(2)
                table["avg_days"] = table["avg_days"].round(1)
                ui.data_table(table)
                ui.download_csv(frame, "meridian_seller_performance.csv", label="Download seller table (CSV)")
            if not flagged.empty:
                head = flagged.iloc[0]
                ui.callout(
                    "Concentration of failure",
                    f"<b>{len(flagged):,}</b> of {len(frame):,} reviewed sellers run above twice the network lateness. "
                    f"The worst, <code>{head['seller_key']}</code>, is late on "
                    f"<b>{float(head['late_share']) * 100:.0f}%</b> of {int(float(head['orders'])):,} orders. "
                    f"Together they carry {ui.format_value(float(flagged['gmv'].sum()), 'currency')} of GMV — small "
                    "enough to be coachable, large enough to matter.",
                    tone="risk",
                )
        else:
            st.info("No seller reached the 20-delivered-order threshold in this window.")

        # ------------------------------------------------------------------ lifecycle + payments
        st.subheader("Order lifecycle and payment rails")
        funnel = kpi.run("status_funnel", filters, conn, store=store)
        payments = kpi.run("payment_ops", filters, conn, store=store)
        left, right = st.columns(2)
        with left:
            if funnel.ok and not funnel.frame.empty:
                frame = funnel.frame.copy()
                frame["share"] = frame["share"].astype(float)
                fig = ui.bar_chart(
                    frame, "label", "orders", title="Orders by final status", orientation="h",
                    text_format=".3s", height=330,
                )
                st.plotly_chart(fig, use_container_width=True)
                ui.data_table(frame.assign(share=(frame["share"] * 100).round(2)))
                ui.download_csv(frame, "meridian_status_funnel.csv", label="Download status funnel (CSV)")
        with right:
            if payments.ok and not payments.frame.empty:
                frame = payments.frame.copy()
                for column in ("paid_value", "avg_installments", "median_value"):
                    frame[column] = frame[column].astype(float)
                st.markdown("**Payment behaviour by rail**")
                ui.data_table(frame.round({"paid_value": 2, "avg_installments": 2, "median_value": 2}))
                ui.download_csv(frame, "meridian_payment_ops.csv", label="Download payment ops (CSV)")
                card = frame.loc[frame["label"] == "credit_card"]
                if not card.empty:
                    st.caption(
                        f"Credit cards average **{float(card.iloc[0]['avg_installments']):.1f} installments** — "
                        "settlement timing, not just chargeback, is a treasury consideration."
                    )

        # ------------------------------------------------------------------ satisfaction link
        st.subheader("What lateness costs in satisfaction")
        link = kpi.run("review_vs_delivery", filters, conn, store=store)
        comments = kpi.run("review_comments", filters, conn, store=store)
        if link.ok and not link.frame.empty:
            frame = link.frame.copy()
            frame["avg_score"] = frame["avg_score"].astype(float)
            late_row = frame.loc[frame["label"] == "late"]
            ok_row = frame.loc[frame["label"] == "on time"]
            if not late_row.empty and not ok_row.empty:
                gap = float(ok_row.iloc[0]["avg_score"]) - float(late_row.iloc[0]["avg_score"])
                l1, l2, l3 = st.columns(3)
                with l1:
                    st.metric("Late orders score", f"{float(late_row.iloc[0]['avg_score']):.2f}/5")
                with l2:
                    st.metric("On-time orders score", f"{float(ok_row.iloc[0]['avg_score']):.2f}/5")
                with l3:
                    st.metric("Satisfaction gap", f"{gap:.2f} pts", help="How much a late delivery costs in stars.")
                ui.callout(
                    "The cost of a miss",
                    f"A late delivery costs <b>{gap:.2f} stars</b> — from "
                    f"{float(ok_row.iloc[0]['avg_score']):.2f} to {float(late_row.iloc[0]['avg_score']):.2f}. "
                    f"{int(float(late_row.iloc[0]['orders'])):,} orders were late in this window, carrying "
                    f"{ui.format_value(float(late_row.iloc[0]['gmv']), 'currency')} of GMV. Since reviews drive "
                    "reputation and repeat purchase, the late tail is a revenue problem wearing an operations hat.",
                    tone="risk",
                )
            ui.download_csv(frame, "meridian_review_vs_delivery.csv", label="Download review/latency link (CSV)")
        if comments.ok and not comments.frame.empty and comments.scalar is not None:
            st.caption(
                f"**{comments.scalar * 100:.1f}%** of reviews carry a written comment (average "
                f"{float(comments.row().get('avg_comment_length') or 0):.0f} characters). A score of 1 with no "
                "text is still a signal, but it is not a diagnosis — read the comments before changing a process."
            )

        # ------------------------------------------------------------------ data quality
        st.subheader("Known gaps in the operation's own data")
        g1, g2 = st.columns(2)
        with g1:
            if service["orders_without_items"].ok and service["orders_without_items"].scalar is not None:
                st.markdown(
                    f"- **{int(service['orders_without_items'].scalar):,} orders have no item rows.** They are "
                    "counted in the order funnel but contribute no GMV — kept visible rather than dropped."
                )
            if sla.ok and not sla.frame.empty:
                st.markdown(
                    f"- **{int(float(sla.row()['late_lines'])):,} order lines** were handed to the carrier after the "
                    f"seller's shipping limit ({float(sla.row()['per_100_orders']):.0f} per 100 orders)."
                )
        with g2:
            late_orders = service["on_time_delivery_rate"].row().get("late_orders")
            if late_orders is not None:
                st.markdown(
                    f"- **{int(late_orders):,} delivered orders missed the estimate** in this window. Delivery KPIs "
                    "exclude undelivered orders, so they are not a fulfilment rate."
                )
            st.markdown(
                "- One order has no payment row; it appears as `no_payment` in the payment mix rather than being "
                "silently reassigned."
            )

        st.markdown("---")
        ui.sql_trace(service["delivery_days_percentiles"])
        st.caption(
            f"Window {filters.date_from} → {filters.date_to} · {len(HEADLINE_KPIS) + 4} KPI executions on this page · "
            "all read-only against `main_gold`."
        )
    finally:
        conn.close()


main()
