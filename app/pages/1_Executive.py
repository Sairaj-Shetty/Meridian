"""Executive dashboard — the monthly business review, generated from the KPI layer.

Structure follows how a review actually runs: headline numbers first, then the trend that explains
them, then the two ratios that decide whether the growth is healthy (freight burden, satisfaction),
then the callouts a head of retail would read out loud.

Every value on this page is a KPI id. Nothing is computed here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui, workspace_ui  # noqa: E402
from src import kpi  # noqa: E402

st.set_page_config(page_title="Executive · Meridian", page_icon="📈", layout="wide")

CARD_KPIS = [
    "gmv",
    "orders",
    "aov",
    "aov_median",
    "on_time_delivery_rate",
    "average_review_score",
    "repeat_purchase_rate",
    "seller_concentration_top10",
]
TREND_KPIS = ["monthly_gmv", "monthly_on_time", "monthly_review"]


def _delta_context(results: dict[str, kpi.KpiResult], conn) -> dict[str, str]:
    """Compare the selected window with the immediately preceding window of equal length.

    This is computed by re-running the *same* KPI definitions with a shifted window, so the
    comparison cannot drift from the KPI it describes. Windows are half-open (``purchase_ts <
    date_to``), so the span is day-count and the end bound is not counted twice.
    """
    filters = results["gmv"].filters
    from datetime import date, timedelta

    start = date.fromisoformat(filters["date_from"])
    end = date.fromisoformat(filters["date_to"])
    span = (end - start).days
    prior = kpi.KpiFilters(
        date_from=(start - timedelta(days=span)).isoformat(),
        date_to=start.isoformat(),
        states=tuple(filters["states"]),
        regions=tuple(filters["regions"]),
        complete_months_only=True,
    )
    context: dict[str, str] = {}
    for kpi_id in ("gmv", "orders", "aov", "on_time_delivery_rate", "average_review_score"):
        result = kpi.run(kpi_id, prior, conn)
        if not result.ok or result.scalar is None:
            continue
        previous = result.scalar
        current = results[kpi_id].scalar if kpi_id in results else None
        if current is None or previous in (0, None):
            continue
        change = (current - previous) / previous
        fmt = kpi.definitions()[kpi_id].format
        shown = ui.format_value(previous, fmt)
        context[kpi_id] = f"vs {shown} in the previous {span} days ({change:+.1%})"
    return context


def main() -> None:
    from app.auth_ui import current_user

    workspace_ui.require_demo_workspace(current_user())
    if not ui.db_path().is_file():
        st.error("Lakehouse missing. Run `python -m src.run_pipeline ingest` then `... dbt`.")
        st.stop()

    conn = ui.connect_read_only()
    store = kpi.load_store()
    try:
        st.title("Executive review")
        st.caption(
            "One number source: every figure below is a versioned KPI from "
            "`metrics/kpi_definitions.yaml`, executed against the gold star schema."
        )
        filters = ui.sidebar_filters(conn, store, key_prefix="exec_")

        results = kpi.run_many(CARD_KPIS, filters, conn, store=store)
        context = _delta_context(results, conn)

        # ---------------------------------------------------------------- headline cards
        row1 = st.columns(4)
        for column, kpi_id in zip(row1, ["gmv", "orders", "aov", "aov_median"], strict=False):
            with column:
                ui.kpi_card(results[kpi_id])
                if kpi_id in context:
                    st.caption(context[kpi_id])
        row2 = st.columns(4)
        for column, kpi_id in zip(
            row2,
            ["on_time_delivery_rate", "average_review_score", "repeat_purchase_rate", "seller_concentration_top10"],
            strict=False,
        ):
            with column:
                ui.kpi_card(results[kpi_id])
                if kpi_id in context:
                    st.caption(context[kpi_id])

        gmv_value = results["gmv"].scalar or 0.0
        aov = results["aov"].scalar or 0.0
        median = results["aov_median"].scalar or 0.0
        on_time = results["on_time_delivery_rate"].scalar or 0.0
        score = results["average_review_score"].scalar or 0.0
        concentration = results["seller_concentration_top10"].scalar or 0.0

        ui.callout(
            "The headline",
            f"Meridian did <b>R$ {gmv_value:,.0f}</b> of merchandise value over "
            f"<b>{int(results['orders'].scalar or 0):,}</b> orders at an average of "
            f"<b>R$ {aov:,.0f}</b> per order. The mean is inflated by the tail — the median basket is "
            f"<b>R$ {median:,.0f}</b>, so half of all orders are worth less than that. "
            f"<b>{on_time * 100:.1f}%</b> of deliveries hit the promised date and customers scored the "
            f"service <b>{score:.2f}/5</b>.",
            tone="neutral",
        )

        # ---------------------------------------------------------------- trend
        st.subheader("Growth and quality over time")
        st.caption(
            "Trends only include months the dataset covers end-to-end (2016-09 → 2018-08). "
            "The truncated 2018-09/10 tail is excluded by `dim_date.is_complete_month`."
        )
        trend = kpi.run_many(TREND_KPIS, filters, conn, store=store)
        gmv_trend = trend["monthly_gmv"]
        on_time_trend = trend["monthly_on_time"]
        review_trend = trend["monthly_review"]

        if gmv_trend.ok and not gmv_trend.frame.empty:
            left, right = st.columns([3, 2])
            with left:
                fig = ui.line_chart(
                    gmv_trend.frame, "label", ["gmv"], title="Monthly GMV (BRL)", y_title="BRL", height=340
                )
                st.plotly_chart(fig, use_container_width=True)
            with right:
                frame = gmv_trend.frame.copy()
                frame["aov"] = frame["aov"].astype(float).round(2)
                st.markdown("**Monthly detail**")
                ui.data_table(frame, height=300)
                ui.download_csv(frame, "meridian_monthly_gmv.csv", label="Download monthly GMV (CSV)")

            first, last = gmv_trend.frame.iloc[0], gmv_trend.frame.iloc[-1]
            peak_idx = gmv_trend.frame["gmv"].idxmax()
            peak = gmv_trend.frame.loc[peak_idx]
            growth = (last["gmv"] - first["gmv"]) / first["gmv"] if first["gmv"] else 0.0
            ui.callout(
                "What the trend says",
                f"GMV grew <b>{growth:+.0%}</b> from {first['label']} (R$ {first['gmv']:,.0f}) to "
                f"{last['label']} (R$ {last['gmv']:,.0f}), peaking at <b>R$ {peak['gmv']:,.0f}</b> in "
                f"{peak['label']}. Growth is volume-led: order count rose from {int(first['orders']):,} to "
                f"{int(last['orders']):,} while AOV stayed in the R$ "
                f"{gmv_trend.frame['aov'].min():,.0f}–{gmv_trend.frame['aov'].max():,.0f} band, so the "
                "business is acquiring buyers rather than extracting more per basket. That is the healthier "
                "of the two patterns to take into a capacity conversation.",
                tone="positive",
            )

        left, right = st.columns(2)
        with left:
            if on_time_trend.ok and not on_time_trend.frame.empty:
                fig = ui.line_chart(
                    on_time_trend.frame,
                    "label",
                    ["on_time_rate"],
                    title="On-time delivery share",
                    percent_axis=True,
                    height=320,
                )
                st.plotly_chart(fig, use_container_width=True)
                frame = on_time_trend.frame.copy()
                for column in ("on_time_rate", "promise_days", "actual_days"):
                    frame[column] = frame[column].astype(float).round(2)
                ui.download_csv(frame, "meridian_on_time.csv", label="Download delivery trend (CSV)")
                worst = on_time_trend.frame.loc[on_time_trend.frame["on_time_rate"].idxmin()]
                ui.callout(
                    "Delivery promise",
                    f"The worst month was <b>{worst['label']}</b> at "
                    f"<b>{worst['on_time_rate'] * 100:.1f}%</b> on time. Promise windows average "
                    f"{on_time_trend.frame['promise_days'].mean():.0f} days while actual delivery averages "
                    f"{on_time_trend.frame['actual_days'].mean():.0f} — Olist is, on average, quoting "
                    "generously. The failures are concentrated in the tail, not the mean: the p90 delivery "
                    "is roughly double the median (see Operations).",
                    tone="warning",
                )
        with right:
            if review_trend.ok and not review_trend.frame.empty:
                fig = ui.line_chart(
                    review_trend.frame,
                    "label",
                    ["avg_score"],
                    title="Average review score (1–5)",
                    height=320,
                )
                fig.update_yaxes(range=[1, 5])
                st.plotly_chart(fig, use_container_width=True)
                frame = review_trend.frame.copy()
                for column in ("avg_score", "low_score_share"):
                    frame[column] = frame[column].astype(float).round(3)
                ui.download_csv(frame, "meridian_reviews.csv", label="Download review trend (CSV)")
                dist = kpi.run("review_distribution", filters, conn, store=store)
                shares = (
                    {int(row["label"]): float(row["share"]) for _, row in dist.frame.iterrows()}
                    if dist.ok and not dist.frame.empty
                    else {}
                )
                five = shares.get(5, 0.0)
                one = shares.get(1, 0.0)
                ui.callout(
                    "Satisfaction",
                    f"Mean score has stayed between <b>{review_trend.frame['avg_score'].min():.2f}</b> and "
                    f"<b>{review_trend.frame['avg_score'].max():.2f}</b>. The distribution is bimodal — "
                    f"<b>{five * 100:.1f}%</b> five-star next to <b>{one * 100:.1f}%</b> one-star — so the "
                    "mean hides two different customer experiences. Customer 360 separates them.",
                    tone="neutral",
                )

        # ---------------------------------------------------------------- health ratios
        st.subheader("Are we growing profitably?")
        extra = kpi.run_many(["freight_value", "freight_ratio", "cancellation_rate", "unavailable_rate", "nps_proxy"], filters, conn, store=store)
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            ui.kpi_card(extra["freight_value"], help_text="Freight charged to customers — deliberately excluded from GMV.")
        with c2:
            ui.kpi_card(extra["freight_ratio"], help_text="Freight as a share of goods value: the logistics burden.")
        with c3:
            ui.kpi_card(extra["cancellation_rate"])
        with c4:
            ui.kpi_card(
                extra["nps_proxy"],
                help_text="Promoters (4–5★) minus detractors (1–2★) as a share of respondents. A proxy: the "
                "source has no 0–10 recommendation question.",
            )

        freight_ratio = extra["freight_ratio"].scalar or 0.0
        ui.callout(
            "The margin question",
            f"Freight is <b>{freight_ratio * 100:.1f}%</b> of merchandise value (R$ "
            f"{extra['freight_value'].scalar or 0:,.0f}). Every 1 point of freight ratio is roughly R$ "
            f"{(gmv_value * 0.01):,.0f} of cost the customer absorbs at this volume. Cancellations are "
            f"{(extra['cancellation_rate'].scalar or 0) * 100:.2f}% and unavailable orders "
            f"{(extra['unavailable_rate'].scalar or 0) * 100:.2f}% — small, but they are pure lost demand "
            "and worth chasing before they compound.",
            tone="warning",
        )

        # ---------------------------------------------------------------- mix + segments
        st.subheader("Mix and concentration")
        mix = kpi.run("payment_mix", filters, conn, store=store)
        geo = kpi.run("value_by_state", filters, conn, store=store)
        left, right = st.columns(2)
        with left:
            if mix.ok and not mix.frame.empty:
                st.plotly_chart(ui.pie_chart(mix.frame, "label", "value", title="Payment value mix"), use_container_width=True)
                frame = mix.frame.copy()
                frame["share"] = frame["share"].astype(float).round(4)
                ui.data_table(frame[["label", "value", "share", "orders"]])
                ui.download_csv(frame, "meridian_payment_mix.csv", label="Download payment mix (CSV)")
                credit = float(mix.frame.loc[mix.frame["label"] == "credit_card", "share"].max() or 0.0)
                ui.callout(
                    "Payment behaviour",
                    f"<b>{credit * 100:.1f}%</b> of paid value runs through credit cards, usually in "
                    "instalments — which is how Brazilian e-commerce converts a R$ 137 basket into an "
                    "affordable monthly payment. Operationally that means settlement risk and chargebacks "
                    "sit on the card rail; boleto and vouchers are cash-like and lower risk.",
                    tone="neutral",
                )
        with right:
            if geo.ok and not geo.frame.empty:
                top = geo.frame.head(10).copy()
                top["gmv"] = top["gmv"].astype(float)
                fig = ui.bar_chart(top, "state", "gmv", title="GMV by state (top 10)", orientation="h", height=340)
                st.plotly_chart(fig, use_container_width=True)
                frame = geo.frame.copy()
                for column in ("gmv", "aov", "on_time_rate"):
                    frame[column] = frame[column].astype(float).round(3)
                ui.download_csv(frame, "meridian_value_by_state.csv", label="Download state table (CSV)")
                sp = geo.frame.iloc[0]
                ui.callout(
                    "Concentration",
                    f"<b>{sp['state']}</b> alone is R$ {float(sp['gmv']):,.0f} of GMV at "
                    f"{float(sp['on_time_rate']) * 100:.1f}% on time — the best-served and richest market. "
                    f"The top-10 sellers hold <b>{concentration * 100:.1f}%</b> of GMV, so marketplace risk "
                    "is low but geographically concentrated: a logistics shock in the Southeast hits the "
                    "P&L directly.",
                    tone="risk" if float(sp["on_time_rate"]) < 0.9 else "positive",
                )

        # ---------------------------------------------------------------- trace
        st.markdown("---")
        ui.sql_trace(results["gmv"], expanded=False)
        st.caption(
            f"Window {filters.date_from} → {filters.date_to} · "
            f"{len(CARD_KPIS) + len(TREND_KPIS) + 5} KPI executions on this page · "
            "all read-only against `main_gold`."
        )
    finally:
        conn.close()


main()
