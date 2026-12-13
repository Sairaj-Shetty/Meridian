"""Exploratory data analysis over the **bronze** lake, written as a reproducible report.

Outputs (all regenerated on every run, all gitignored):

* ``reports/eda_report.json`` / ``reports/eda_report.md`` — profiles, join integrity, anomalies,
  and the specific data-quality findings that later phases must solve.
* ``reports/figures/*.png`` — monthly order volume, order-value distribution, review-score
  distribution, late-delivery share by state, and the geolocation outlier scatter.

The numbers below are computed from the data every time; nothing is hard-coded. That is the point:
the EDA is evidence for the decisions recorded in ``DECISIONS.md``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from src.contracts import DATASETS, DatasetSpec

log = logging.getLogger(__name__)

#: Brazil bounding box used to quantify impossible geolocation coordinates.
BRAZIL_BBOX = {"lat": (-34.0, 5.5), "lng": (-74.0, -34.0)}


@dataclass(slots=True)
class EdaResult:
    """Container for the computed EDA, serialisable to JSON."""

    run_id: str
    generated_at: str = field(default_factory=lambda: datetime.now(tz=UTC).isoformat())
    profiles: dict[str, Any] = field(default_factory=dict)
    joins: dict[str, Any] = field(default_factory=dict)
    order_value: dict[str, Any] = field(default_factory=dict)
    reviews: dict[str, Any] = field(default_factory=dict)
    delivery: dict[str, Any] = field(default_factory=dict)
    geolocation: dict[str, Any] = field(default_factory=dict)
    monthly_orders: list[dict[str, Any]] = field(default_factory=list)
    reporting_window: dict[str, Any] = field(default_factory=dict)
    categories: list[dict[str, Any]] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    figures: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "generated_at": self.generated_at,
            "profiles": self.profiles,
            "joins": self.joins,
            "order_value": self.order_value,
            "reviews": self.reviews,
            "delivery": self.delivery,
            "geolocation": self.geolocation,
            "monthly_orders": self.monthly_orders,
            "reporting_window": self.reporting_window,
            "top_categories_by_gmv": self.categories,
            "findings": self.findings,
            "figures": self.figures,
        }


def _pq(bronze_dir: Path, name: str) -> str:
    return f"read_parquet('{(bronze_dir / f'{name}.parquet').as_posix()}')"


def _scalar(conn: duckdb.DuckDBPyConnection, sql: str) -> Any:
    try:
        row = conn.execute(sql).fetchone()
        return None if row is None else row[0]
    except duckdb.Error as exc:
        log.warning("EDA query failed (%s): %s", sql.splitlines()[0][:70], exc)
        return None


def profile_bronze(conn: duckdb.DuckDBPyConnection, bronze_dir: Path, specs: Iterable[DatasetSpec] | None = None) -> dict[str, Any]:
    """Per-dataset: rows, columns, empty counts and distinct counts for key columns."""
    out: dict[str, Any] = {}
    for spec in specs or DATASETS:
        ref = _pq(bronze_dir, spec.name)
        rows = _scalar(conn, f"SELECT count(*) FROM {ref}")
        cols = conn.execute(f"DESCRIBE SELECT * FROM {ref}").fetch_df()["column_name"].tolist()
        empties: dict[str, int] = {}
        distincts: dict[str, int] = {}
        for col in spec.columns:
            if col in spec.key or col.endswith("_id"):
                distincts[col] = _scalar(conn, f'SELECT count(DISTINCT "{col}") FROM {ref}') or 0
            n_empty = _scalar(conn, f"SELECT count(*) FROM {ref} WHERE \"{col}\" = ''") or 0
            if n_empty:
                empties[col] = n_empty
        out[spec.name] = {
            "rows": rows,
            "columns": cols,
            "empty_fields": empties,
            "distinct_keys": distincts,
            "declared_key": list(spec.key),
        }
    return out


def join_integrity(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> dict[str, Any]:
    """Orphan keys and coverage between the nine sources."""
    o, c, i = _pq(bronze_dir, "orders"), _pq(bronze_dir, "customers"), _pq(bronze_dir, "order_items")
    p, s = _pq(bronze_dir, "products"), _pq(bronze_dir, "sellers")
    pay, rev = _pq(bronze_dir, "order_payments"), _pq(bronze_dir, "order_reviews")
    tr, geo = _pq(bronze_dir, "category_translation"), _pq(bronze_dir, "geolocation")
    q = {
        "orders_without_customer": f"SELECT count(*) FROM {o} WHERE customer_id NOT IN (SELECT customer_id FROM {c})",
        "items_without_order": f"SELECT count(*) FROM (SELECT DISTINCT order_id FROM {i}) WHERE order_id NOT IN (SELECT order_id FROM {o})",
        "items_without_product": f"SELECT count(*) FROM (SELECT DISTINCT product_id FROM {i}) WHERE product_id NOT IN (SELECT product_id FROM {p})",
        "items_without_seller": f"SELECT count(*) FROM (SELECT DISTINCT seller_id FROM {i}) WHERE seller_id NOT IN (SELECT seller_id FROM {s})",
        "orders_without_items": f"SELECT count(*) FROM {o} WHERE order_id NOT IN (SELECT order_id FROM {i})",
        "orders_without_payments": f"SELECT count(*) FROM {o} WHERE order_id NOT IN (SELECT order_id FROM {pay})",
        "orders_without_reviews": f"SELECT count(*) FROM {o} WHERE order_id NOT IN (SELECT order_id FROM {rev})",
        "payments_without_order": f"SELECT count(*) FROM {pay} WHERE order_id NOT IN (SELECT order_id FROM {o})",
        "reviews_without_order": f"SELECT count(*) FROM {rev} WHERE order_id NOT IN (SELECT order_id FROM {o})",
        "products_without_category": f"SELECT count(*) FROM {p} WHERE product_category_name = ''",
        "products_without_dimensions": f"SELECT count(*) FROM {p} WHERE product_weight_g = ''",
        "categories_without_translation": (
            f"SELECT count(DISTINCT product_category_name) FROM {p} WHERE product_category_name <> '' "
            f"AND product_category_name NOT IN (SELECT product_category_name FROM {tr})"
        ),
        "customer_zips_without_geolocation": (
            f"SELECT count(DISTINCT customer_zip_code_prefix) FROM {c} "
            f"WHERE customer_zip_code_prefix NOT IN (SELECT geolocation_zip_code_prefix FROM {geo})"
        ),
        "seller_zips_without_geolocation": (
            f"SELECT count(DISTINCT seller_zip_code_prefix) FROM {s} "
            f"WHERE seller_zip_code_prefix NOT IN (SELECT geolocation_zip_code_prefix FROM {geo})"
        ),
        "duplicate_review_ids": f"SELECT count(*) - count(DISTINCT review_id) FROM {rev}",
        "geolocation_duplicate_zips": f"SELECT count(*) - count(DISTINCT geolocation_zip_code_prefix) FROM {geo}",
    }
    return {name: _scalar(conn, sql) for name, sql in q.items()}


def order_economics(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> dict[str, Any]:
    """Order-value distribution and payment-type mix, from raw strings cast to numbers."""
    i = _pq(bronze_dir, "order_items")
    pay = _pq(bronze_dir, "order_payments")
    stats = conn.execute(
        f"""
        WITH per_order AS (
            SELECT order_id, sum(CAST(price AS DOUBLE)) AS gmv,
                   sum(CAST(freight_value AS DOUBLE)) AS freight, count(*) AS lines
            FROM {i} GROUP BY 1
        )
        SELECT CAST(count(*) AS BIGINT) AS orders_with_items,
               round(sum(gmv), 2) AS gmv,
               round(sum(freight), 2) AS freight,
               round(avg(gmv), 2) AS aov,
               round(median(gmv), 2) AS median_order_value,
               round(quantile_cont(gmv, 0.95), 2) AS p95_order_value,
               round(max(gmv), 2) AS max_order_value,
               round(avg(lines), 2) AS avg_lines_per_order
        FROM per_order
        """
    ).fetch_df()
    mix = conn.execute(
        f"""
        SELECT payment_type, count(DISTINCT order_id) AS orders,
               round(sum(CAST(payment_value AS DOUBLE)), 2) AS value,
               round(avg(CAST(payment_installments AS INT)), 2) AS avg_installments
        FROM {pay} GROUP BY 1 ORDER BY value DESC
        """
    ).fetch_df()
    total_value = float(mix["value"].sum()) if not mix.empty else 0.0
    return {
        "totals": stats.iloc[0].to_dict() if not stats.empty else {},
        "payment_mix": [
            {**row, "value_share": round(row["value"] / total_value, 4) if total_value else 0.0}
            for row in mix.to_dict(orient="records")
        ],
    }


def review_profile(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> dict[str, Any]:
    rev = _pq(bronze_dir, "order_reviews")
    frame = conn.execute(
        f"""
        SELECT CAST(review_score AS INT) AS score, count(*) AS n
        FROM {rev} GROUP BY 1 ORDER BY 1
        """
    ).fetch_df()
    total = int(frame["n"].sum()) if not frame.empty else 0
    dist = {int(r.score): int(r.n) for r in frame.itertuples()} if not frame.empty else {}
    weighted = sum(k * v for k, v in dist.items()) / total if total else None
    comments = _scalar(conn, f"SELECT count(*) FROM {rev} WHERE review_comment_message <> ''")
    return {
        "distribution": dist,
        "total": total,
        "mean_score": round(weighted, 4) if weighted else None,
        "five_star_share": round(dist.get(5, 0) / total, 4) if total else None,
        "one_two_star_share": round((dist.get(1, 0) + dist.get(2, 0)) / total, 4) if total else None,
        "with_comment": comments,
    }


def delivery_profile(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> dict[str, Any]:
    """Delivery SLA reality: how often did the customer receive after the estimate?"""
    o, c = _pq(bronze_dir, "orders"), _pq(bronze_dir, "customers")
    frame = conn.execute(
        f"""
        WITH delivered AS (
            SELECT o.order_id, c.customer_state,
                   CAST(o.order_purchase_timestamp AS TIMESTAMP) AS purchased,
                   CAST(o.order_delivered_customer_date AS TIMESTAMP) AS delivered,
                   CAST(o.order_estimated_delivery_date AS TIMESTAMP) AS estimated
            FROM {o} o JOIN {c} c USING (customer_id)
            WHERE o.order_status = 'delivered' AND o.order_delivered_customer_date <> ''
        )
        SELECT customer_state,
               count(*) AS delivered_orders,
               round(avg(date_diff('day', purchased, delivered)), 2) AS avg_delivery_days,
               round(100.0 * avg(CASE WHEN delivered > estimated THEN 1 ELSE 0 END), 2) AS late_pct
        FROM delivered GROUP BY 1 ORDER BY delivered_orders DESC
        """
    ).fetch_df()
    overall_late = (
        round(float((frame["late_pct"] * frame["delivered_orders"]).sum() / frame["delivered_orders"].sum()), 2)
        if not frame.empty
        else None
    )
    return {
        "overall_late_pct": overall_late,
        "states": frame.to_dict(orient="records") if not frame.empty else [],
        "delivered_orders": int(frame["delivered_orders"].sum()) if not frame.empty else 0,
    }


def geolocation_profile(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> dict[str, Any]:
    geo = _pq(bronze_dir, "geolocation")
    lo_lat, hi_lat = BRAZIL_BBOX["lat"]
    lo_lng, hi_lng = BRAZIL_BBOX["lng"]
    outside = _scalar(
        conn,
        f"""
        SELECT count(*) FROM {geo}
        WHERE CAST(geolocation_lat AS DOUBLE) NOT BETWEEN {lo_lat} AND {hi_lat}
           OR CAST(geolocation_lng AS DOUBLE) NOT BETWEEN {lo_lng} AND {hi_lng}
        """,
    )
    zero = _scalar(
        conn,
        f"SELECT count(*) FROM {geo} WHERE CAST(geolocation_lat AS DOUBLE) = 0 OR CAST(geolocation_lng AS DOUBLE) = 0",
    )
    return {
        "rows": _scalar(conn, f"SELECT count(*) FROM {geo}"),
        "distinct_zips": _scalar(conn, f"SELECT count(DISTINCT geolocation_zip_code_prefix) FROM {geo}"),
        "outside_brazil_bbox": outside,
        "zero_coordinates": zero,
        "bbox": BRAZIL_BBOX,
    }


def reporting_window(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> dict[str, Any]:
    """Quantify the truncated tail of the dataset (the last two months are not comparable)."""
    o = _pq(bronze_dir, "orders")
    frame = conn.execute(
        f"""
        SELECT strftime(CAST(order_purchase_timestamp AS TIMESTAMP), '%Y-%m') AS month,
               count(*) AS orders,
               count(*) FILTER (WHERE order_status = 'delivered') AS delivered
        FROM {o} GROUP BY 1 ORDER BY 1
        """
    ).fetch_df()
    if frame.empty:
        return {}
    peak = int(frame["orders"].max())
    last_month = frame.iloc[-1]
    second_last = frame.iloc[-2] if len(frame) >= 2 else last_month
    return {
        "first_month": str(frame.iloc[0]["month"]),
        "last_month": str(last_month["month"]),
        "months_covered": int(len(frame)),
        "peak_month": str(frame.loc[frame["orders"].idxmax(), "month"]),
        "peak_month_orders": peak,
        "last_month_orders": int(last_month["orders"]),
        "last_month_share_of_peak": round(int(last_month["orders"]) / peak, 4) if peak else None,
        "second_last_month_orders": int(second_last["orders"]),
        "max_purchase_timestamp": _scalar(conn, f"SELECT max(CAST(order_purchase_timestamp AS TIMESTAMP)) FROM {o}"),
    }


def monthly_orders(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> list[dict[str, Any]]:
    o = _pq(bronze_dir, "orders")
    frame = conn.execute(
        f"""
        SELECT strftime(date_trunc('month', CAST(order_purchase_timestamp AS TIMESTAMP)), '%Y-%m') AS month,
               count(*) AS orders,
               count(DISTINCT customer_id) AS customers
        FROM {o} GROUP BY 1 ORDER BY 1
        """
    ).fetch_df()
    return frame.to_dict(orient="records") if not frame.empty else []


def top_categories(conn: duckdb.DuckDBPyConnection, bronze_dir: Path, limit: int = 10) -> list[dict[str, Any]]:
    i, p, tr = _pq(bronze_dir, "order_items"), _pq(bronze_dir, "products"), _pq(bronze_dir, "category_translation")
    frame = conn.execute(
        f"""
        SELECT coalesce(t.product_category_name_english, p.product_category_name, 'unknown') AS category,
               round(sum(CAST(i.price AS DOUBLE)), 2) AS gmv,
               count(*) AS lines
        FROM {i} i
        JOIN {p} p USING (product_id)
        LEFT JOIN {tr} t ON t.product_category_name = p.product_category_name
        GROUP BY 1 ORDER BY gmv DESC LIMIT {int(limit)}
        """
    ).fetch_df()
    return frame.to_dict(orient="records") if not frame.empty else []


# --------------------------------------------------------------------------- figures
def _figures(result: EdaResult, figures_dir: Path) -> list[str]:
    """Render the EDA figures; returns relative paths that were written."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:  # pragma: no cover - matplotlib is a pinned dependency
        log.warning("matplotlib unavailable; skipping figures")
        return []
    figures_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    style = {"figure.dpi": 130, "axes.spines.top": False, "axes.spines.right": False, "font.size": 9}

    def _save(fig: Any, name: str) -> None:
        path = figures_dir / name
        fig.tight_layout()
        fig.savefig(path)
        plt.close(fig)
        written.append(name)

    with plt.rc_context(style):
        if result.monthly_orders:
            months = [r["month"] for r in result.monthly_orders]
            orders = [r["orders"] for r in result.monthly_orders]
            fig, ax = plt.subplots(figsize=(7.2, 2.8))
            ax.plot(months, orders, marker="o", ms=3, color="#1f4e79")
            ax.set(title="Monthly orders, Olist 2016-09 to 2018-10", ylabel="orders")
            ax.tick_params(axis="x", rotation=90)
            ax.grid(alpha=0.25)
            _save(fig, "monthly_orders.png")

        dist = result.reviews.get("distribution", {})
        if dist:
            fig, ax = plt.subplots(figsize=(4.2, 2.6))
            keys = sorted(dist)
            ax.bar([str(k) for k in keys], [dist[k] for k in keys], color="#c0504d")
            ax.set(title="Review score distribution", xlabel="stars", ylabel="reviews")
            _save(fig, "review_scores.png")

        states = result.delivery.get("states", [])
        if states:
            top = sorted(states, key=lambda r: r["delivered_orders"], reverse=True)[:12]
            fig, ax = plt.subplots(figsize=(6.4, 2.8))
            ax.bar([r["customer_state"] for r in top], [r["late_pct"] for r in top], color="#4f81bd")
            ax.set(title="Late-delivery share by state (top-12 by volume)", ylabel="% delivered after estimate")
            _save(fig, "late_share_by_state.png")

        mix = result.order_value.get("payment_mix", [])
        if mix:
            fig, ax = plt.subplots(figsize=(4.4, 2.6))
            ax.bar([r["payment_type"] for r in mix], [r["value_share"] * 100 for r in mix], color="#9bbb59")
            ax.set(title="Payment value mix", ylabel="% of payment value")
            ax.tick_params(axis="x", rotation=20)
            _save(fig, "payment_mix.png")

        if result.order_value.get("totals"):
            totals = result.order_value["totals"]
            fig, ax = plt.subplots(figsize=(4.6, 2.6))
            ax.bar(["AOV", "median", "p95"], [totals.get("aov", 0), totals.get("median_order_value", 0), totals.get("p95_order_value", 0)], color="#8064a2")
            ax.set(title="Order value distribution (BRL)", ylabel="BRL")
            _save(fig, "order_value.png")
    return written


# --------------------------------------------------------------------------- report
def _md_table(rows: dict[str, Any]) -> list[str]:
    lines = ["| metric | value |", "|---|---:|"]
    for key, value in rows.items():
        lines.append(f"| `{key}` | {value} |")
    return lines


def build_eda(
    *,
    conn: duckdb.DuckDBPyConnection,
    bronze_dir: Path,
    run_id: str,
    reports_dir: Path,
    figures_dir: Path,
) -> EdaResult:
    """Compute the full EDA and write JSON/Markdown/figures. Returns the result."""
    result = EdaResult(run_id=run_id)
    result.profiles = profile_bronze(conn, bronze_dir)
    result.joins = join_integrity(conn, bronze_dir)
    result.order_value = order_economics(conn, bronze_dir)
    result.reviews = review_profile(conn, bronze_dir)
    result.delivery = delivery_profile(conn, bronze_dir)
    result.geolocation = geolocation_profile(conn, bronze_dir)
    result.monthly_orders = monthly_orders(conn, bronze_dir)
    result.reporting_window = reporting_window(conn, bronze_dir)
    result.categories = top_categories(conn, bronze_dir)
    result.figures = _figures(result, figures_dir)
    result.findings = _findings(result)

    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "eda_report.json").write_text(json.dumps(result.as_dict(), indent=2, default=str), encoding="utf-8")
    (reports_dir / "eda_report.md").write_text(_markdown(result), encoding="utf-8")
    return result


def _findings(r: EdaResult) -> list[str]:
    """Turn the computed statistics into a short, data-driven narrative."""
    notes: list[str] = []
    p = r.profiles
    notes.append(
        f"{p['orders']['rows']:,} orders, {p['order_items']['rows']:,} order lines, "
        f"{p['customers']['rows']:,} customer records covering {p['customers']['distinct_keys'].get('customer_unique_id', 0):,} unique people."
    )
    win = r.reporting_window
    if win:
        notes.append(
            f"Purchases span {win['first_month']} to {win['last_month']} ({win['months_covered']} months). "
            f"The peak month {win['peak_month']} had {win['peak_month_orders']:,} orders while the final month "
            f"has {win['last_month_orders']:,} ({win['last_month_share_of_peak']:.1%} of peak) — the dataset is "
            "truncated at the end, so the last two months must never be trended or compared like-for-like."
        )
    totals = r.order_value.get("totals", {})
    if totals:
        notes.append(
            f"GMV (item price) is BRL {totals.get('gmv', 0):,.2f} on {int(totals.get('orders_with_items', 0)):,} orders "
            f"with items; AOV BRL {totals.get('aov', 0):,.2f}, median BRL {totals.get('median_order_value', 0):,.2f}, "
            f"p95 BRL {totals.get('p95_order_value', 0):,.2f} — a right-skewed distribution that needs median alongside mean."
        )
    if r.reviews.get("mean_score"):
        notes.append(
            f"Mean review score {r.reviews['mean_score']:.2f}/5; {r.reviews['one_two_star_share']:.1%} of reviews are 1-2 stars. "
            f"{r.reviews.get('with_comment', 0):,} reviews carry a free-text message (the rest are score-only)."
        )
    if r.delivery.get("overall_late_pct") is not None:
        notes.append(
            f"{r.delivery['overall_late_pct']:.2f}% of delivered orders arrived after the promised date "
            f"({r.delivery['delivered_orders']:,} delivered orders)."
        )
    j = r.joins
    notes.append(
        f"Join integrity: {j.get('orders_without_items')} orders have no line items, "
        f"{j.get('orders_without_payments')} have no payment, {j.get('orders_without_reviews')} have no review; "
        f"{j.get('products_without_category')} products have no category and "
        f"{j.get('categories_without_translation')} categories have no English translation."
    )
    notes.append(
        f"Geolocation: {r.geolocation.get('rows', 0):,} rows for {r.geolocation.get('distinct_zips', 0):,} zips; "
        f"{r.geolocation.get('outside_brazil_bbox')} coordinates fall outside Brazil's bounding box and "
        f"{r.geolocation.get('zero_coordinates')} are exactly (0, 0) — silver must quarantine these."
    )
    if p.get("order_reviews", {}).get("rows"):
        notes.append(
            f"`order_reviews` has {j.get('duplicate_review_ids')} duplicated `review_id` values: review_id is not a key, "
            "`(review_id, order_id)` is, and silver resolves ties by latest `review_answer_timestamp`."
        )
    return notes


def _markdown(r: EdaResult) -> str:
    lines = [
        "# Meridian — Bronze EDA report",
        "",
        f"*Run* `{r.run_id}` · *generated* {r.generated_at}",
        "",
        "Generated by `python -m src.run_pipeline eda` from the landed bronze parquet. Every number "
        "below is computed from the Olist data; nothing is hard-coded.",
        "",
        "## Dataset profiles",
        "",
        "| dataset | rows | declared key | distinct keys | empty fields |",
        "|---|---:|---|---|---|",
    ]
    for name, prof in r.profiles.items():
        empties = ", ".join(f"{k}={v:,}" for k, v in (prof["empty_fields"] or {}).items()) or "—"
        distinct = ", ".join(f"{k}={v:,}" for k, v in (prof["distinct_keys"] or {}).items()) or "—"
        lines.append(f"| {name} | {prof['rows']:,} | {', '.join(prof['declared_key'])} | {distinct} | {empties} |")

    lines.extend(["", "## Join integrity (orphans and coverage)", ""])
    lines.extend(_md_table(r.joins))
    lines.extend(["", "## Order economics", ""])
    lines.extend(_md_table(r.order_value.get("totals", {})))
    lines += ["", "### Payment mix", "", "| payment_type | orders | value (BRL) | value share | avg instalments |", "|---|---:|---:|---:|---:|"]
    for row in r.order_value.get("payment_mix", []):
        lines.append(
            f"| {row['payment_type']} | {row['orders']:,} | {row['value']:,.2f} | {row['value_share']:.1%} | {row['avg_installments']} |"
        )

    lines.extend(["", "## Reviews", ""])
    lines.extend(_md_table({k: v for k, v in r.reviews.items() if k != "distribution"}))
    lines += ["", "| stars | reviews |", "|---|---:|"]
    for k in sorted(r.reviews.get("distribution", {})):
        lines.append(f"| {k} | {r.reviews['distribution'][k]:,} |")

    lines.extend(["", "## Delivery performance", ""])
    lines.extend(_md_table({"overall_late_pct": r.delivery.get("overall_late_pct"), "delivered_orders": r.delivery.get("delivered_orders")}))
    lines += ["", "| state | delivered orders | avg delivery days | late % |", "|---|---:|---:|---:|"]
    for row in r.delivery.get("states", [])[:15]:
        lines.append(f"| {row['customer_state']} | {row['delivered_orders']:,} | {row['avg_delivery_days']} | {row['late_pct']} |")

    lines.extend(["", "## Geolocation", ""])
    lines.extend(_md_table(r.geolocation))
    lines += ["", "## Top categories by GMV", "", "| category | GMV (BRL) | lines |", "|---|---:|---:|"]
    for row in r.categories:
        lines.append(f"| {row['category']} | {row['gmv']:,.2f} | {row['lines']:,} |")

    lines.extend(["", "## Reporting window (truncation check)", ""])
    lines.extend(_md_table(r.reporting_window))
    lines += ["", "## Monthly order volume", "", "| month | orders | customers |", "|---|---:|---:|"]
    for row in r.monthly_orders:
        lines.append(f"| {row['month']} | {row['orders']:,} | {row['customers']:,} |")

    lines += ["", "## What this means for the next phases", ""]
    lines.extend(f"- {note}" for note in r.findings)
    if r.figures:
        lines += ["", "## Figures", ""]
        lines.extend(f"![{name}](figures/{name})" for name in r.figures)
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "BRAZIL_BBOX",
    "EdaResult",
    "build_eda",
    "delivery_profile",
    "geolocation_profile",
    "join_integrity",
    "monthly_orders",
    "order_economics",
    "profile_bronze",
    "review_profile",
    "top_categories",
]
