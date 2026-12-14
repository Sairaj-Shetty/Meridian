"""The schema the model is allowed to know about — and nothing else.

Two decisions are load-bearing here:

1. **The catalogue is generated from the live database**, not hand-written. A hand-written schema
   prompt drifts the first time a column is renamed, and then the LLM writes SQL against a column
   that no longer exists. Generating it means the prompt and the warehouse cannot disagree.

2. **The ML tables are excluded.** `ml_delivery_risk_features` and `ml_customer_churn_features`
   contain per-order and per-customer scores that look like facts. An analyst asking "which orders
   are late?" wants `fact_orders.is_late`; asking the feature table returns a *prediction*, and a
   plausible answer built on a prediction is worse than no answer. Feature tables belong to the
   model, not the analyst.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Final

import duckdb

from src import kpi
from src.config import REPO_ROOT

#: Gold relations an analyst may query. Anything not listed here is refused by the guard.
ALLOWED_TABLES: Final[tuple[str, ...]] = (
    "fact_orders",
    "fact_order_items",
    "dim_customer",
    "dim_date",
    "dim_geography",
    "dim_product",
    "dim_seller",
    "dim_order_status",
    "dim_payment_type",
)

#: Tables that exist in gold but are deliberately NOT queryable (see module docstring).
EXCLUDED_TABLES: Final[dict[str, str]] = {
    "ml_delivery_risk_features": "model feature table — a prediction, not a fact",
    "ml_customer_churn_features": "model feature table — a prediction, not a fact",
}

#: Identifiers that resolve to a **natural person or a single transaction**. Listing these returns
#: rows *about an individual*, so the guard refuses to project them. They remain legal inside an
#: aggregate (`count(distinct customer_unique_id)`) — summarised, not exposed.
PERSON_IDENTIFIERS: Final[frozenset[str]] = frozenset(
    {
        "order_id",
        "customer_id",
        "customer_unique_id",
        "customer_key",
        "_loaded_at",
    }
)

#: Identifiers for **businesses and products**. "Which sellers ship late most often?" is a reasonable
#: business question whose honest answer names sellers — and a seller is a legal entity, not a
#: natural person, precisely the distinction GDPR draws. A seller key is also a surrogate, not a
#: contactable identity. Allowing it as a group key is why the seller answer is useful rather than
#: obscurely aggregated into "85 sellers flagged".
BUSINESS_IDENTIFIERS: Final[frozenset[str]] = frozenset({"seller_key", "seller_id", "product_key", "product_id"})

#: Backwards-compatible union — the set the guard consults for *bare projection* checks.
IDENTIFIER_COLUMNS: Final[frozenset[str]] = PERSON_IDENTIFIERS | BUSINESS_IDENTIFIERS

#: Columns that must never leave the warehouse in a row-level answer, with the reason.
BLOCKED_COLUMNS: Final[dict[str, str]] = {
    "zip_prefixes": "PII — zip prefixes never leave silver-level aggregation (ADR 0009)",
    "geo_samples": "PII — coordinate samples are zip-level",
    "customer_city": "PII — city never leaves the silver layer (ADR 0009)",
    "seller_city": "PII — city never leaves the silver layer (ADR 0009)",
}

#: The window every metric defaults to (complete months only) — mirrors the KPI store defaults.
DEFAULT_WINDOW: Final[tuple[str, str]] = ("2016-09-01", "2018-08-31")

SYSTEM_PROMPT: Final = """You are Ask Meridian, a careful analytics engineer for an Olist marketplace warehouse.

You translate one question into ONE DuckDB SQL SELECT. Rules, in priority order:

1. Output SQL only — no prose, no markdown fences, no explanation.
2. Exactly one SELECT statement. No INSERT/UPDATE/DELETE/DDL, no PRAGMA, no extensions, no file
   functions, no ATTACH. They are refused and the request fails.
3. Use ONLY the tables and columns listed in the schema below. Never invent a column.
4. Restrict `fact_orders` to the analysis window unless the question asks for a specific period:
   `purchase_ts >= '2016-09-01' AND purchase_ts < '2018-08-31'` (half-open; 2018-09/10 are
   incomplete months and must not be compared to full ones).
5. Always aggregate at the grain the question asks for, and add `ORDER BY` + `LIMIT 20` when the
   answer is a ranked list.
6. Never select an identifier column on its own. If the question asks "who", aggregate instead:
   group by the customer/seller dimension and report counts or value.
7. If the question cannot be answered from this schema, or would need data you do not have
   (marketing spend, competitor prices, profit margin, cost), return exactly: CANNOT_ANSWER
8. When a pre-defined metric is listed below and matches the question, prefer its SELECT shape —
   it is the version the company has agreed to quote.

{schema}

{metrics}

{examples}
"""


@dataclass(slots=True)
class TableInfo:
    name: str
    columns: dict[str, str]
    rows: int
    comment: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "rows": self.rows, "columns": self.columns}


@dataclass(slots=True)
class Example:
    question: str
    sql: str
    note: str = ""


@dataclass(slots=True)
class Catalog:
    tables: dict[str, TableInfo] = field(default_factory=dict)
    metrics: list[dict[str, Any]] = field(default_factory=list)
    examples: list[Example] = field(default_factory=list)

    # ---------------------------------------------------------------- lookups
    def column_names(self) -> set[str]:
        return {col for table in self.tables.values() for col in table.columns}

    def columns_of(self, table: str) -> dict[str, str]:
        info = self.tables.get(table)
        return info.columns if info else {}

    def describe_schema(self) -> str:
        """Compact schema block: one line per table, columns with types."""
        lines: list[str] = []
        for name, table in self.tables.items():
            cols = ", ".join(f"{col} {dtype}" for col, dtype in table.columns.items())
            lines.append(f"- main_gold.{name} ({table.rows:,} rows): {cols}")
        return "\n".join(lines)

    def describe_metrics(self) -> str:
        if not self.metrics:
            return ""
        lines = ["Pre-defined metrics (agreed definitions — prefer these):"]
        for metric in self.metrics:
            lines.append(f"- {metric['id']} — {metric['name']} ({metric['unit']}): {metric['definition']}")
        return "\n".join(lines)

    def describe_examples(self) -> str:
        if not self.examples:
            return ""
        lines = ["Worked examples:"]
        for example in self.examples:
            lines.append(f"Q: {example.question}\nSQL: {example.sql}")
        return "\n".join(lines)

    def prompt_vars(self) -> dict[str, str]:
        return {
            "schema": self.describe_schema(),
            "metrics": self.describe_metrics(),
            "examples": self.describe_examples(),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "tables": {name: table.as_dict() for name, table in self.tables.items()},
            "excluded": EXCLUDED_TABLES,
            "metrics": [m["id"] for m in self.metrics],
            "examples": [e.question for e in self.examples],
        }


def _introspect(conn: duckdb.DuckDBPyConnection) -> dict[str, TableInfo]:
    tables: dict[str, TableInfo] = {}
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_gold'"
        ).fetchall()
    }
    for name in ALLOWED_TABLES:
        if name not in existing:
            continue
        columns = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT column_name, data_type FROM duckdb_columns() "
                "WHERE schema_name = 'main_gold' AND table_name = ?",
                [name],
            ).fetchall()
        }
        rows = conn.execute(f"SELECT count(*) FROM main_gold.{name}").fetchone()[0]
        comment = conn.execute(
            "SELECT coalesce(comment, '') FROM duckdb_tables() "
            "WHERE schema_name = 'main_gold' AND table_name = ?",
            [name],
        ).fetchone()[0]
        tables[name] = TableInfo(name=name, columns=columns, rows=int(rows), comment=comment or "")
    return tables


def _metric_briefs(store: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The KPI store, reduced to what a prompt needs: id, name, unit, one-line definition."""
    data = store or kpi.load_store()
    briefs: list[dict[str, Any]] = []
    for kpi_id, definition in kpi.definitions(data).items():
        first_sentence = re.split(r"(?<=\.)\s+", definition.definition.strip())[0]
        briefs.append(
            {
                "id": kpi_id,
                "name": definition.name,
                "unit": definition.unit,
                "definition": first_sentence[:240],
            }
        )
    return briefs


#: A small, hand-verified set of worked examples. Each one is executed by the test suite, so an
#: example that stops being valid SQL fails the build rather than quietly poisoning the prompt.
EXAMPLES: Final[tuple[Example, ...]] = (
    Example(
        question="What was GMV by state in 2018?",
        sql=(
            "SELECT customer_state, round(sum(item_value), 2) AS gmv\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '2018-01-01' AND purchase_ts < '2018-09-01'\n"
            "GROUP BY 1 ORDER BY gmv DESC LIMIT 20"
        ),
    ),
    Example(
        question="How many orders were late by month?",
        sql=(
            "SELECT date_trunc('month', purchase_ts) AS month,\n"
            "       count(*) AS orders,\n"
            "       round(100.0 * sum(CASE WHEN is_late THEN 1 ELSE 0 END) / count(*), 2) AS late_pct\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' AND is_delivered\n"
            "GROUP BY 1 ORDER BY 1"
        ),
    ),
    Example(
        question="Which categories have the worst review scores?",
        sql=(
            "SELECT i.category_en, count(*) AS lines, round(avg(f.review_score), 2) AS avg_review\n"
            "FROM main_gold.fact_order_items i\n"
            "JOIN main_gold.fact_orders f USING (order_id)\n"
            "WHERE f.review_score IS NOT NULL AND f.purchase_ts >= '2016-09-01' AND f.purchase_ts < '2018-09-01'\n"
            "GROUP BY 1 HAVING count(*) >= 100 ORDER BY avg_review ASC LIMIT 20"
        ),
    ),
)


def build_catalog(conn: duckdb.DuckDBPyConnection, *, store: dict[str, Any] | None = None) -> Catalog:
    """Introspect the warehouse and assemble everything the prompt needs."""
    return Catalog(tables=_introspect(conn), metrics=_metric_briefs(store), examples=list(EXAMPLES))


@lru_cache(maxsize=1)
def _cached_catalog(db_path: str) -> Catalog:
    connection = duckdb.connect(db_path, read_only=True)
    try:
        return build_catalog(connection)
    finally:
        connection.close()


def default_catalog(db_path: str) -> Catalog:
    """Cached catalogue for a given database file (the app opens DuckDB per rerun)."""
    return _cached_catalog(db_path)


def clear_default_catalog() -> None:
    """Drop the cached catalogue.

    Called by the onboarding publish path: publishing changes the schema of a workspace warehouse,
    and a cached catalogue built before the publish would describe a table that no longer matches.
    """
    _cached_catalog.cache_clear()


def table_catalog_rows(catalog: Catalog) -> list[dict[str, Any]]:
    """Flat rows for the governance page (one per table)."""
    return [
        {
            "table": f"main_gold.{name}",
            "rows": f"{info.rows:,}",
            "columns": len(info.columns),
            "grain (from dbt docs)": info.comment.split(".")[0][:110],
            "askable": "yes" if name in ALLOWED_TABLES else "no",
        }
        for name, info in catalog.tables.items()
    ]


def repo_root_for_tests() -> str:  # pragma: no cover - convenience for notebooks
    return str(REPO_ROOT)
