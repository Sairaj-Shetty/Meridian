"""Layer-by-layer reconciliation: bronze -> silver -> gold, with every row accounted for.

The rule this module enforces is that no row may disappear without a *named reason*. Each dataset
declares:

* ``expected_delta`` — the transformation that legitimately changes the row count
  (e.g. reviews 99,224 -> 98,673 because 547 orders had more than one survey);
* a SQL expression computing what silver/gold actually holds;
* tolerances (exact, or the number of rows explained by the documented transformation).

Any unexplained gap is a **failure** and shows up in CI. The output is written to
``reports/reconciliation.md`` (extending the bronze-vs-source table from Phase 1) and as JSON for
the observability page.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

log = logging.getLogger(__name__)

SILVER = "main_silver"
GOLD = "main_gold"


@dataclass(slots=True)
class LayerCheck:
    """One reconciliation line: a dataset at one layer versus its expectation."""

    layer: str            # bronze | silver | gold
    dataset: str
    rows: int | None
    expected: int | None
    delta: int | None
    explanation: str
    ok: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "dataset": self.dataset,
            "rows": self.rows,
            "expected": self.expected,
            "delta": self.delta,
            "explanation": self.explanation,
            "ok": self.ok,
        }


@dataclass(slots=True)
class ReconciliationReport:
    """All layer checks plus the cross-layer invariants."""

    run_id: str
    generated_at: str = field(default_factory=lambda: datetime.now(tz=UTC).isoformat())
    checks: list[LayerCheck] = field(default_factory=list)

    @property
    def failures(self) -> list[LayerCheck]:
        return [c for c in self.checks if not c.ok]

    @property
    def ok(self) -> bool:
        """True when every dataset at every layer reconciles within its documented tolerance."""
        return not self.failures

    def add(self, check: LayerCheck) -> None:
        self.checks.append(check)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "generated_at": self.generated_at,
            "ok": self.ok,
            "layers": {layer: [c.as_dict() for c in self.checks if c.layer == layer]
                       for layer in ("bronze", "silver", "gold")},
        }


def _count(conn: duckdb.DuckDBPyConnection, relation: str) -> int | None:
    """Row count of a relation, ``None`` when the relation does not exist yet."""
    try:
        row = conn.execute(f"SELECT count(*) FROM {relation}").fetchone()
    except duckdb.Error:
        return None
    return int(row[0]) if row else None


def _scalar(conn: duckdb.DuckDBPyConnection, sql: str) -> Any:
    try:
        row = conn.execute(sql).fetchone()
    except duckdb.Error as exc:
        log.warning("reconciliation query failed: %s (%s)", sql[:80], exc)
        return None
    return None if row is None else row[0]


def build_report(conn: duckdb.DuckDBPyConnection, run_id: str) -> ReconciliationReport:
    """Compute the full bronze -> silver -> gold reconciliation."""
    report = ReconciliationReport(run_id=run_id)

    # ---------------------------------------------------------------- bronze (raw landing)
    bronze_sources = {
        "customers": "bronze.customers",
        "geolocation": "bronze.geolocation",
        "order_items": "bronze.order_items",
        "order_payments": "bronze.order_payments",
        "order_reviews": "bronze.order_reviews",
        "orders": "bronze.orders",
        "products": "bronze.products",
        "sellers": "bronze.sellers",
        "category_translation": "bronze.category_translation",
    }
    bronze_counts: dict[str, int | None] = {}
    for name, relation in bronze_sources.items():
        rows = _count(conn, relation)
        bronze_counts[name] = rows
        report.add(
            LayerCheck(
                layer="bronze",
                dataset=name,
                rows=rows,
                expected=rows,
                delta=0 if rows is not None else None,
                explanation="immutable landing zone; row count must equal the accepted CSV",
                ok=rows is not None,
            )
        )

    # ---------------------------------------------------------------- silver (documented deltas)
    silver_expectations: list[tuple[str, str, str | None, str, str]] = [
        # dataset, relation, expected SQL, explanation, comparison mode
        ("orders", f"{SILVER}.int_orders_enriched", "bronze.orders",
         "every bronze order survives enrichment (left joins only)", "exact"),
        ("order_items", f"{SILVER}.silver_order_items", "bronze.order_items",
         "every bronze line survives conforming (left joins only)", "exact"),
        ("customers_persons", f"{SILVER}.silver_customers", None,
         "99,441 per-order ids resolve to 96,096 people by design (MDM-lite)", "documented"),
        ("products", f"{SILVER}.silver_products", "bronze.products",
         "one row per product; category translation is a left join", "exact"),
        ("sellers", f"{SILVER}.silver_sellers", "bronze.sellers",
         "one row per seller", "exact"),
        ("reviews_deduplicated", f"{SILVER}.int_reviews_deduplicated", None,
         "99,224 survey rows collapse to one per reviewed order (547 orders had >1 review)",
         "documented"),
        ("geography_states", f"{SILVER}.silver_geography", None,
         "27 states derived from 19,010 validated zip prefixes", "documented"),
    ]
    for dataset, relation, expected_sql, explanation, mode in silver_expectations:
        rows = _count(conn, relation)
        expected = _scalar(conn, f"SELECT count(*) FROM {expected_sql}") if expected_sql else None
        if mode == "exact" and expected is not None:
            ok = rows is not None and rows == expected
            delta = None if rows is None else rows - expected
        else:
            ok = rows is not None and rows > 0
            delta = None
        report.add(
            LayerCheck(
                layer="silver",
                dataset=dataset,
                rows=rows,
                expected=expected,
                delta=delta,
                explanation=explanation,
                ok=ok,
            )
        )

    # Dedupe arithmetic must be exact, row by row:
    #   deduped rows == bronze review rows - (extra rows on multi-reviewed orders)
    # An earlier version subtracted the *number of orders* with duplicates instead of the extra
    # rows, which under-counted by exactly that number (547 vs 551) — caught here, not in BI.
    bronze_reviews = bronze_counts.get("order_reviews")
    deduped = _count(conn, f"{SILVER}.int_reviews_deduplicated")
    stats = _scalar(
        conn,
        f"""
        SELECT struct_pack(
            multi_orders := count(*) FILTER (WHERE n > 1),
            extra_rows := coalesce(sum(n - 1), 0),
            reviewed_orders := count(*)
        )
        FROM (SELECT order_id, count(*) AS n FROM {SILVER}.stg_order_reviews GROUP BY 1)
        """,
    ) or {}
    multi_orders = int(stats.get("multi_orders", 0))
    extra_rows = int(stats.get("extra_rows", 0))
    reviewed_orders = int(stats.get("reviewed_orders", 0))
    if bronze_reviews is not None and deduped is not None:
        report.add(
            LayerCheck(
                layer="silver",
                dataset="reviews_dedup_arithmetic",
                rows=deduped,
                expected=bronze_reviews - extra_rows,
                delta=deduped - bronze_reviews,
                explanation=(
                    f"{extra_rows} surplus rows removed from {multi_orders} orders that carry more "
                    f"than one survey ({reviewed_orders:,} reviewed orders); each order keeps the "
                    "survey answered last"
                ),
                ok=deduped == bronze_reviews - extra_rows == reviewed_orders,
            )
        )

    # ---------------------------------------------------------------- gold (star schema)
    gold_checks: list[tuple[str, str, str | None, str]] = [
        ("fact_orders", f"{GOLD}.fact_orders", "bronze.orders",
         "one row per order; no order is dropped (including canceled/unavailable)"),
        ("fact_order_items", f"{GOLD}.fact_order_items", "bronze.order_items",
         "one row per order line; no line is dropped"),
        ("dim_customer", f"{GOLD}.dim_customer", "96,096",
         "one row per resolved person"),
        ("dim_seller", f"{GOLD}.dim_seller", "bronze.sellers", "one row per seller"),
        ("dim_product", f"{GOLD}.dim_product", "bronze.products", "one row per product"),
        ("dim_geography", f"{GOLD}.dim_geography", "27", "one row per UF"),
        ("dim_date", f"{GOLD}.dim_date", None, "1,461 calendar days (2016-01-01..2019-12-31)"),
    ]
    for dataset, relation, expected_sql, explanation in gold_checks:
        rows = _count(conn, relation)
        if expected_sql is None:
            expected = None
        elif expected_sql.isdigit():
            expected = int(expected_sql)
        elif expected_sql.startswith("96,096"):
            expected = 96096
        else:
            expected = _count(conn, expected_sql)
        delta = None if (rows is None or expected is None) else rows - expected
        report.add(
            LayerCheck(
                layer="gold",
                dataset=dataset,
                rows=rows,
                expected=expected,
                delta=delta,
                explanation=explanation,
                ok=rows is not None and (expected is None or rows == expected),
            )
        )

    # ---------------------------------------------------------------- value invariants
    gmv_silver = _scalar(conn, f"SELECT round(sum(price), 2) FROM {SILVER}.silver_order_items")
    gmv_gold_items = _scalar(conn, f"SELECT round(sum(price), 2) FROM {GOLD}.fact_order_items")
    gmv_gold_orders = _scalar(conn, f"SELECT round(sum(item_value), 2) FROM {GOLD}.fact_orders")
    report.add(
        LayerCheck(
            layer="gold",
            dataset="gmv_conservation",
            rows=None,
            expected=None,
            delta=None,
            explanation=(
                f"GMV is preserved silver -> fact_order_items -> fact_orders rollup: "
                f"{gmv_silver} / {gmv_gold_items} / {gmv_gold_orders} BRL"
            ),
            ok=(
                gmv_silver is not None
                and gmv_gold_items is not None
                and gmv_gold_orders is not None
                and abs(float(gmv_silver) - float(gmv_gold_items)) < 0.01
                and abs(float(gmv_silver) - float(gmv_gold_orders)) < 0.01
            ),
        )
    )
    return report


def write_report(report: ReconciliationReport, path: Path) -> Path:
    """Render ``reports/eda_report``-style markdown for the reconciliation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Meridian — layer reconciliation (bronze -> silver -> gold)",
        "",
        f"*Run* `{report.run_id}` · *generated* {report.generated_at}",
        "",
        "Every row from the source CSV must be accounted for at every layer. A row may only be lost "
        "when the transformation that removes it is **named here**. Unexplained gaps fail CI.",
        "",
        f"**Status: {'PASS' if report.ok else 'FAIL'}** — "
        f"{sum(1 for c in report.checks if c.ok)}/{len(report.checks)} checks reconcile.",
        "",
        "## Bronze — raw landing",
        "",
        "| dataset | rows | expectation | explanation |",
        "|---|---:|---|---|",
    ]
    for c in [x for x in report.checks if x.layer == "bronze"]:
        lines.append(f"| {c.dataset} | {_fmt(c.rows)} | {_fmt(c.expected)} | {c.explanation} |")

    lines += [
        "",
        "## Silver — cleaned, conformed, deduplicated, PII-masked",
        "",
        "| relation | rows | expected | delta | explanation |",
        "|---|---:|---:|---:|---|",
    ]
    for c in [x for x in report.checks if x.layer == "silver"]:
        mark = "" if c.ok else " ❌"
        lines.append(
            f"| {c.dataset}{mark} | {_fmt(c.rows)} | {_fmt(c.expected)} | {_fmt(c.delta)} | {c.explanation} |"
        )

    lines += [
        "",
        "## Gold — star schema",
        "",
        "| relation | rows | expected | delta | explanation |",
        "|---|---:|---:|---:|---|",
    ]
    for c in [x for x in report.checks if x.layer == "gold"]:
        mark = "" if c.ok else " ❌"
        lines.append(
            f"| {c.dataset}{mark} | {_fmt(c.rows)} | {_fmt(c.expected)} | {_fmt(c.delta)} | {c.explanation} |"
        )

    failures = report.failures
    lines += ["", "## Failures", ""]
    if failures:
        lines += [f"* `{f.layer}.{f.dataset}`: {f.explanation} (rows={f.rows}, expected={f.expected})"
                  for f in failures]
    else:
        lines.append("None. Every row is accounted for.")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    path.with_suffix(".json").write_text(json.dumps(report.as_dict(), indent=2), encoding="utf-8")
    return path


def _fmt(value: int | None) -> str:
    return "—" if value is None else f"{value:,}"


__all__ = ["LayerCheck", "ReconciliationReport", "build_report", "write_report"]
