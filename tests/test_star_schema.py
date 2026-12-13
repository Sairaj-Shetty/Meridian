"""Phase 2 acceptance tests against the built star schema.

These tests are marked ``lakehouse`` because they read the real dbt output; they skip on a
checkout that has not run `python -m src.run_pipeline dbt`. They assert the properties the
business depends on, not the implementation:

* grains are exact (one row per order / per line / per person);
* GMV is conserved bronze -> silver -> gold to the cent;
* the PII policy holds in the *catalogue* (no zip prefix outside the allowed relations);
* increments are idempotent (running dbt twice does not duplicate rows);
* every gold relation states its grain in its catalogue comment.
"""

from __future__ import annotations

import duckdb
import pytest

from src.config import REPO_ROOT

pytestmark = pytest.mark.lakehouse

DB = REPO_ROOT / "data" / "lakehouse" / "meridian.duckdb"
GOLD = "main_gold"
SILVER = "main_silver"


@pytest.fixture(scope="module")
def lake() -> duckdb.DuckDBPyConnection:
    if not DB.is_file():
        pytest.skip("lakehouse not built — run `python -m src.run_pipeline dbt`")
    conn = duckdb.connect(str(DB), read_only=True)
    try:
        tables = conn.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE schema_name = ?", [GOLD]
        ).fetchone()[0]
        if not tables:
            pytest.skip("gold schema empty — run `python -m src.run_pipeline dbt`")
        yield conn
    finally:
        conn.close()


def _one(lake: duckdb.DuckDBPyConnection, sql: str) -> object:
    row = lake.execute(sql).fetchone()
    return None if row is None else row[0]


# ------------------------------------------------------------------ grains
def test_fact_orders_grain_is_one_row_per_order(lake) -> None:
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.fact_orders") == 99_441
    assert _one(lake, f"SELECT count(DISTINCT order_id) FROM {GOLD}.fact_orders") == 99_441


def test_fact_order_items_grain_is_one_row_per_line(lake) -> None:
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.fact_order_items") == 112_650
    assert (
        _one(lake, f"SELECT count(*) FROM (SELECT DISTINCT order_id, order_item_id FROM {GOLD}.fact_order_items)")
        == 112_650
    )


def test_dimension_cardinalities(lake) -> None:
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.dim_customer") == 96_096
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.dim_seller") == 3_095
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.dim_product") == 32_951
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.dim_geography") == 27
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.dim_date") == 1_461


def test_dimension_keys_are_unique_and_not_null(lake) -> None:
    for table, key in [
        ("dim_customer", "customer_key"),
        ("dim_seller", "seller_key"),
        ("dim_product", "product_key"),
        ("dim_geography", "state_code"),
        ("dim_date", "date_key"),
    ]:
        dupes = _one(lake, f"SELECT count(*) FROM (SELECT {key} FROM {GOLD}.{table} GROUP BY 1 HAVING count(*) > 1)")
        nulls = _one(lake, f"SELECT count(*) FROM {GOLD}.{table} WHERE {key} IS NULL")
        assert dupes == 0, f"{table}.{key} has duplicates"
        assert nulls == 0, f"{table}.{key} has nulls"


# ------------------------------------------------------------------ money
def test_gmv_is_conserved_across_layers(lake) -> None:
    # DECIMAL and DOUBLE will never compare equal in Python; cast both sides to float.
    bronze = float(_one(lake, "SELECT round(sum(CAST(price AS DOUBLE)), 2) FROM bronze.order_items"))
    silver = float(_one(lake, f"SELECT round(sum(price), 2) FROM {SILVER}.silver_order_items"))
    items = float(_one(lake, f"SELECT round(sum(price), 2) FROM {GOLD}.fact_order_items"))
    orders = float(_one(lake, f"SELECT round(sum(item_value), 2) FROM {GOLD}.fact_orders"))
    assert bronze == silver == items == orders == 13_591_643.70


def test_freight_is_conserved(lake) -> None:
    silver = float(_one(lake, f"SELECT round(sum(freight_value), 2) FROM {SILVER}.silver_order_items"))
    items = float(_one(lake, f"SELECT round(sum(freight_value), 2) FROM {GOLD}.fact_order_items"))
    orders = float(_one(lake, f"SELECT round(sum(freight_value), 2) FROM {GOLD}.fact_orders"))
    assert silver == items == orders == 2_251_909.54


def test_no_negative_money(lake) -> None:
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.fact_orders WHERE item_value < 0 OR freight_value < 0") == 0
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.fact_order_items WHERE price < 0 OR freight_value < 0") == 0


# ------------------------------------------------------------------ bookkeeping of reality
def test_orders_without_lines_are_kept_not_dropped(lake) -> None:
    """775 orders have no line items in the source; they must survive into the fact."""
    assert _one(lake, f"SELECT count(*) FROM {GOLD}.fact_orders WHERE item_count = 0") == 775


def test_delivery_flags_are_internally_consistent(lake) -> None:
    inconsistent = _one(
        lake,
        f"""
        SELECT count(*) FROM {GOLD}.fact_orders
        WHERE is_late IS NOT NULL AND is_late <> (days_late > 0)
        """,
    )
    assert inconsistent == 0
    # late share must match the value reported in the README (8.11% of 96,470 delivered orders)
    delivered = _one(lake, f"SELECT count(*) FROM {GOLD}.fact_orders WHERE is_delivered")
    late = _one(lake, f"SELECT count(*) FROM {GOLD}.fact_orders WHERE is_late")
    assert delivered == 96_470
    assert late == 7_826
    assert round(late / delivered * 100, 2) == 8.11


def test_review_scores_survive_deduplication(lake) -> None:
    reviewed = _one(lake, f"SELECT count(*) FROM {GOLD}.fact_orders WHERE review_score IS NOT NULL")
    assert reviewed == 98_673
    bad = _one(lake, f"SELECT count(*) FROM {GOLD}.fact_orders WHERE review_score NOT BETWEEN 1 AND 5")
    assert bad == 0


def test_month_completeness_flag_matches_the_truncation_finding(lake) -> None:
    """2018-09/10 are truncated in the source; the flag must exclude them from trends."""
    complete = _one(
        lake,
        f"SELECT count(DISTINCT year_month) FROM {GOLD}.dim_date WHERE is_complete_month",
    )
    assert complete == 24
    incomplete_months = lake.execute(
        f"""
        SELECT DISTINCT year_month FROM {GOLD}.dim_date
        WHERE NOT is_complete_month AND year_month BETWEEN '2016-09' AND '2018-10'
        ORDER BY 1
        """
    ).fetchall()
    assert [r[0] for r in incomplete_months] == ["2018-09", "2018-10"]


def test_customer_identity_resolution(lake) -> None:
    total_ids = _one(lake, f"SELECT sum(customer_ids) FROM {GOLD}.dim_customer")
    assert total_ids == 99_441
    repeat = _one(lake, f"SELECT count(*) FROM {GOLD}.dim_customer WHERE is_repeat_customer")
    assert repeat == 2_997


# ------------------------------------------------------------------ governance
def test_pii_policy_holds_in_the_catalogue(lake) -> None:
    leaked = lake.execute(
        """
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema IN ('main_silver', 'main_gold')
          AND column_name IN ('customer_zip_code_prefix', 'customer_city', 'customer_address')
          AND table_name NOT LIKE 'stg_%'
        """
    ).fetchall()
    assert leaked == [], f"PII leaked into silver/gold: {leaked}"


def test_every_gold_table_documents_its_grain(lake) -> None:
    undocumented = lake.execute(
        """
        SELECT table_name FROM duckdb_tables()
        WHERE schema_name = 'main_gold'
          AND (comment IS NULL OR NOT contains(lower(comment), 'grain'))
        """
    ).fetchall()
    assert undocumented == []


# ------------------------------------------------------------------ idempotency of the ELT
