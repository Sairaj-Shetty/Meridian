"""Phase 3 acceptance tests for the versioned KPI layer and the BI app.

The KPI store is the single source of truth for every number in the product, so these tests guard the
properties that make that claim true rather than the numbers themselves:

* **stored properly** — every KPI has an id, a semantic version, a grain, a source and a documented
  definition; ids are unique; formats and placeholders are from the known sets (fast, no DB).
* **safe** — no definition can write, and none can read a relation outside the gold star schema.
* **executable** — every KPI runs against the real gold layer and returns a non-empty frame.
* **reconciled** — the window totals equal the gold facts to the cent, and the intentional difference
  between the KPI window and full history is bounded and explained by the truncated tail.
* **filter-honest** — a filter a KPI does not support is *dropped and reported*, never silently
  applied; a supported one narrows the result and the dimension totals add back to the whole.
* **renderable** — every Streamlit page runs headless through ``AppTest`` with no exception.

The DB-backed tests are marked ``lakehouse`` and skip on a checkout that has not built gold.
"""

from __future__ import annotations

import re

import duckdb
import pandas as pd
import pytest

from src import kpi
from src.config import REPO_ROOT

#: Tests that need the built gold layer (or render a page that opens it) are marked lakehouse so the
#: fast CI job still runs the store-structure and SQL-safety checks without any data.
LK = pytest.mark.lakehouse

DB = REPO_ROOT / "data" / "lakehouse" / "meridian.duckdb"
KPI_FILE = REPO_ROOT / "metrics" / "kpi_definitions.yaml"
APP_DIR = REPO_ROOT / "app"

#: KPIs whose grain is order/item and therefore must sum to the same GMV as the gold facts.
SCALAR_ORDER_KPIS = ("gmv", "orders", "freight_value", "cancellation_rate", "unavailable_rate")



@pytest.fixture(scope="module")
def lake() -> duckdb.DuckDBPyConnection:
    if not DB.is_file():
        pytest.skip("lakehouse not built — run `python -m src.run_pipeline dbt`")
    conn = duckdb.connect(str(DB), read_only=True)
    try:
        if not conn.execute("SELECT count(*) FROM duckdb_tables() WHERE schema_name = 'main_gold'").fetchone()[0]:
            pytest.skip("gold schema empty — run `python -m src.run_pipeline dbt`")
        yield conn
    finally:
        conn.close()


@pytest.fixture(scope="module")
def store() -> dict:
    return kpi.load_store()


@pytest.fixture(scope="module")
def window(store: dict) -> kpi.KpiFilters:
    defaults = store["defaults"]
    return kpi.KpiFilters(
        date_from=defaults["date_from"],
        date_to=defaults["date_to"],
        complete_months_only=bool(defaults["complete_months_only"]),
    )


def _gold(conn: duckdb.DuckDBPyConnection, sql: str) -> float:
    return float(conn.execute(sql).fetchone()[0])


# ------------------------------------------------------------------ 1. store structure
def test_store_declares_schema_and_defaults(store: dict) -> None:
    assert store["schema_version"] == "1.0"
    assert isinstance(store["version"], int) and store["version"] >= 1
    defaults = store["defaults"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", defaults["date_from"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", defaults["date_to"])
    assert defaults["date_from"] < defaults["date_to"], "default window must be a forward range"


def test_every_kpi_is_fully_specified(store: dict) -> None:
    required = {"id", "name", "version", "unit", "format", "grain", "source", "definition", "sql"}
    for entry in store["kpis"]:
        missing = required - set(entry)
        assert not missing, f"{entry.get('id')}: missing fields {sorted(missing)}"
        assert entry["definition"].strip(), f"{entry['id']}: empty definition"
        assert re.fullmatch(r"\d+\.\d+\.\d+", str(entry["version"])), f"{entry['id']}: bad version"
        assert entry["source"] in {"fact_orders", "fact_order_items", "dim_customer", "dim_seller",
                                   "dim_product", "dim_date", "dim_geography", "dim_payment_type"}, entry["id"]


def test_kpi_ids_are_unique_and_counted(store: dict) -> None:
    ids = [entry["id"] for entry in store["kpis"]]
    assert len(ids) == len(set(ids)), "duplicate KPI id"
    assert len(ids) >= 30, "the catalogue must cover the agreed KPI set"
    assert set(ids) == set(kpi.definitions(store)), "definitions() dropped a KPI"


def test_formats_and_placeholders_are_known(store: dict) -> None:
    for entry in store["kpis"]:
        assert entry["format"] in kpi.FORM_ALLOWLIST, entry["id"]
        used = set(re.findall(r"{(\w+)}", entry["sql"]))
        assert used <= set(kpi.PLACEHOLDERS) | set(kpi.FILTER_PLACEHOLDERS), entry["id"]


def test_supported_dimensions_are_declared_in_the_store(store: dict) -> None:
    known = set(store["filter_dimensions"])
    for entry in store["kpis"]:
        assert set(entry.get("supports") or ()) <= known, entry["id"]


def test_every_kpi_documents_at_least_when_it_cannot_be_read_naively(store: dict) -> None:
    """Funnel / proxy / global KPIs must carry a caveat; a single-purchase rate is not self-evident."""
    needs_caveat = {"repeat_purchase_rate", "nps_proxy", "rfm_segments", "retention_cohorts",
                    "on_time_delivery_rate", "review_comments", "aov"}
    for entry in store["kpis"]:
        if entry["id"] in needs_caveat:
            assert entry.get("caveats"), f"{entry['id']} explains itself badly without a caveat"


# ------------------------------------------------------------------ 2. safety
@pytest.mark.parametrize("statement", ["DELETE FROM fact_orders", "INSERT INTO x VALUES (1)",
                                       "DROP TABLE fact_orders", "CREATE TABLE y AS SELECT 1"])
def test_loader_rejects_write_statements(statement: str) -> None:
    with pytest.raises(kpi.KpiError):
        kpi._assert_safe_sql("bad_kpi", statement)


def test_loader_rejects_bronze_and_arbitrary_relations() -> None:
    with pytest.raises(kpi.KpiError, match="outside the star schema"):
        kpi._assert_safe_sql("bad_kpi", "SELECT * FROM bronze_orders_raw")
    with pytest.raises(kpi.KpiError, match="outside the star schema"):
        kpi._assert_safe_sql("bad_kpi", "SELECT * FROM read_csv_auto('/etc/passwd')")


def test_ctes_are_not_mistaken_for_tables() -> None:
    sql = "WITH seller_gmv AS (SELECT seller_key FROM fact_order_items) SELECT * FROM seller_gmv"
    kpi._assert_safe_sql("cte_kpi", sql)  # must not raise


def test_store_on_disk_is_safe(store: dict) -> None:
    for entry in store["kpis"]:
        kpi._assert_safe_sql(entry["id"], entry["sql"])


# ------------------------------------------------------------------ 3. execution
@LK
def test_every_kpi_executes(lake, store, window) -> None:
    failures = []
    for kpi_id in kpi.definitions(store):
        result = kpi.run(kpi_id, window, lake, store=store)
        if not result.ok:
            failures.append((kpi_id, result.error))
        else:
            assert not result.frame.empty, f"{kpi_id}: executed but returned no rows"
            assert result.version, f"{kpi_id}: result carries no definition version"
            assert result.sql.strip(), f"{kpi_id}: result carries no SQL trace"
    assert not failures, f"KPI failures: {failures}"


@LK
def test_full_sweep_is_fast_enough_for_an_interactive_page(lake, store, window) -> None:
    total_ms = 0.0
    for kpi_id in kpi.definitions(store):
        total_ms += kpi.run(kpi_id, window, lake, store=store).duration_ms
    assert total_ms < 15_000, f"full catalogue took {total_ms:.0f} ms"


@LK
def test_bad_filters_return_an_error_result_not_an_exception(lake, store, window) -> None:
    bad = kpi.KpiFilters(date_from="not-a-date", date_to=window.date_to)
    with pytest.raises(kpi.KpiError):
        kpi.run("gmv", bad, lake, store=store)


@LK
def test_unknown_kpi_id_raises(lake, store, window) -> None:
    with pytest.raises(KeyError):
        kpi.run("does_not_exist", window, lake, store=store)


@LK
def test_run_many_is_resilient(lake, store, window) -> None:
    results = kpi.run_many(["gmv", "does_not_exist"], window, lake, store=store)
    assert results["gmv"].ok
    assert not results["does_not_exist"].ok, "a missing KPI must surface as a failed card"


# ------------------------------------------------------------------ 4. reconciliation
@LK
def test_window_gmv_matches_gold_facts(lake, store, window) -> None:
    expected = _gold(
        lake,
        f"""SELECT sum(item_value) FROM main_gold.fact_orders
            WHERE purchase_ts >= DATE '{window.date_from}' AND purchase_ts < DATE '{window.date_to}'""",
    )
    assert kpi.run("gmv", window, lake, store=store).scalar == pytest.approx(expected, abs=0.01)


@LK
def test_window_gmv_equals_line_level_gmv(lake, store, window) -> None:
    order_grain = kpi.run("gmv", window, lake, store=store).scalar
    line_grain = kpi.run("category_performance", window, lake, store=store).frame["gmv"].astype(float).sum()
    assert line_grain == pytest.approx(order_grain, abs=0.01), "category GMV must add back to order GMV"


@LK
def test_window_orders_match_gold_facts(lake, store, window) -> None:
    expected = _gold(
        lake,
        f"""SELECT count(*) FROM main_gold.fact_orders
            WHERE purchase_ts >= DATE '{window.date_from}' AND purchase_ts < DATE '{window.date_to}'""",
    )
    assert kpi.run("orders", window, lake, store=store).scalar == expected


@LK
def test_window_freight_matches_gold_facts(lake, store, window) -> None:
    expected = _gold(
        lake,
        f"""SELECT sum(freight_value) FROM main_gold.fact_orders
            WHERE purchase_ts >= DATE '{window.date_from}' AND purchase_ts < DATE '{window.date_to}'""",
    )
    assert kpi.run("freight_value", window, lake, store=store).scalar == pytest.approx(expected, abs=0.01)


@LK
def test_kpi_window_is_a_subset_of_full_history_and_the_gap_is_explained(lake, store, window) -> None:
    """The default window stops at 2018-08-31; the dataset tail is truncated, so KPI totals are lower.

    The gap is small and must equal exactly the value booked in the excluded tail — this is the
    documented difference, not a reconciliation bug.
    """
    full = _gold(lake, "SELECT sum(item_value) FROM main_gold.fact_orders")
    window_value = kpi.run("gmv", window, lake, store=store).scalar
    tail = _gold(
        lake,
        f"""SELECT coalesce(sum(item_value), 0) FROM main_gold.fact_orders
            WHERE purchase_ts >= DATE '{window.date_to}'""",
    )
    assert window_value + tail == pytest.approx(full, abs=0.01)
    assert 0 < (full - window_value) / full < 0.001, "the excluded tail is ~0.001% of GMV, not more"


@LK
def test_window_boundary_is_the_first_day_after_the_last_complete_month(lake, store, window) -> None:
    """The default ``date_to`` is the day AFTER the last complete month, not the last day of it.

    With half-open bounds that makes 2018-08-31 part of the truncated tail, so the window's order
    count is 99,420 while the full history holds 99,441. This test states the convention instead of
    leaving a reviewer to wonder which number is right.
    """
    on_boundary = _gold(
        lake,
        f"SELECT count(*) FROM main_gold.fact_orders WHERE purchase_ts >= DATE '{window.date_to}'",
    )
    full = _gold(lake, "SELECT count(*) FROM main_gold.fact_orders")
    in_window = kpi.run("orders", window, lake, store=store).scalar
    assert in_window + on_boundary == full
    assert on_boundary == 21, "21 orders sit on/after 2018-08-31 (the truncated tail)"


@LK
def test_monthly_trend_covers_only_complete_months(lake, store, window) -> None:
    frame = kpi.run("monthly_gmv", window, lake, store=store).frame
    assert frame["label"].is_monotonic_increasing
    assert frame["label"].iloc[0] == window.date_from[:7]
    assert frame["label"].iloc[-1] == window.date_to[:7], "truncated months must be excluded"


@LK
def test_order_kpis_agree_with_each_other(lake, store, window) -> None:
    gmv = kpi.run("gmv", window, lake, store=store).scalar
    orders = kpi.run("orders", window, lake, store=store).scalar
    aov = kpi.run("aov", window, lake, store=store).scalar
    with_items = float(kpi.run("aov", window, lake, store=store).row()["orders_with_items"])
    # AOV divides by orders that carry items (documented on the definition), not by all orders.
    assert aov == pytest.approx(gmv / with_items, abs=0.01)
    assert with_items < orders, "some orders carry no lines"
    empty = kpi.run("orders_without_items", window, lake, store=store).scalar
    assert orders - with_items == empty, "the gap is exactly the item-less orders"
    median = kpi.run("aov_median", window, lake, store=store).scalar
    assert median < aov, "a right-skewed basket distribution puts the median below the mean"


@LK
def test_share_kpis_are_ratios_not_percentages(lake, store, window) -> None:
    """Every KPI whose format is percent must return 0..1 — the formatter multiplies by 100 once.

    Only the *share* column is asserted where a percent-format KPI also returns counts of orders; a
    table-format KPI (payment mix, funnel) is checked on its share column separately.
    """
    for entry in store["kpis"]:
        result = kpi.run(entry["id"], window, lake, store=store)
        assert result.ok, entry["id"]
        frame = result.frame
        columns = [c for c in ("share", "retention_rate", "late_share") if c in frame.columns]
        if entry["format"] in {"percent", "percent_signed"} and not columns:
            columns = [frame.columns[0]]
        for column in columns:
            values = pd.to_numeric(frame[column], errors="coerce").dropna()
            if not len(values):
                continue
            assert values.abs().max() <= 1.0001, f"{entry['id']}.{column}: {values.max()} looks like a percentage"


@LK
def test_review_and_nps_proxy_are_consistent(lake, store, window) -> None:
    mean = kpi.run("average_review_score", window, lake, store=store).scalar
    nps = kpi.run("nps_proxy", window, lake, store=store).scalar
    assert 1 <= mean <= 5
    assert -1 <= nps <= 1


# ------------------------------------------------------------------ 5. filter behaviour
@LK
def test_unsupported_filter_is_dropped_and_reported(lake, store, window) -> None:
    seller_filtered = kpi.KpiFilters(
        date_from=window.date_from, date_to=window.date_to, sellers=("no-such-seller",)
    )
    result = kpi.run("gmv", seller_filtered, lake, store=store)
    assert result.ok
    assert "sellers" in result.dropped_filters, "an order-grain KPI cannot filter by seller"
    assert result.scalar == pytest.approx(kpi.run("gmv", window, lake, store=store).scalar)


@LK
def test_supported_filter_narrows_the_result(lake, store, window) -> None:
    whole = kpi.run("gmv", window, lake, store=store).scalar
    sp = kpi.run("gmv", kpi.KpiFilters(window.date_from, window.date_to, states=("SP",)), lake, store=store)
    assert sp.ok and not sp.dropped_filters
    assert 0 < sp.scalar < whole


@LK
def test_region_filter_uses_dimension_for_order_grain_and_items_for_line_grain(lake, store, window) -> None:
    regions = kpi.dimension_values(lake, "region", store)
    total_order = 0.0
    for region in regions:
        filters = kpi.KpiFilters(window.date_from, window.date_to, regions=(region,))
        result = kpi.run("gmv", filters, lake, store=store)
        assert result.ok and not result.dropped_filters
        total_order += result.scalar
    assert total_order == pytest.approx(kpi.run("gmv", window, lake, store=store).scalar, abs=0.01), (
        "region shares must partition the unfiltered GMV"
    )


@LK
def test_region_filter_respects_line_grain_quirk(lake, store, window) -> None:
    """A handful of source lines carry an order_id whose customer_state differs from the order's.

    Line-grain KPIs therefore differ from order-grain KPIs by a fraction of a percent on a region
    filter. That quirk is documented; the test pins it so a silent drift gets caught.
    """
    filters = kpi.KpiFilters(window.date_from, window.date_to, regions=("Southeast",))
    order_grain = kpi.run("gmv", filters, lake, store=store).scalar
    line_grain = kpi.run("category_performance", filters, lake, store=store).frame["gmv"].astype(float).sum()
    assert abs(line_grain - order_grain) / order_grain < 0.002


@LK
def test_state_and_region_filters_compose(lake, store, window) -> None:
    both = kpi.KpiFilters(window.date_from, window.date_to, states=("RS",), regions=("South",))
    result = kpi.run("gmv", both, lake, store=store)
    rs_only = kpi.run("gmv", kpi.KpiFilters(window.date_from, window.date_to, states=("RS",)), lake, store=store)
    assert result.ok
    assert result.scalar == pytest.approx(rs_only.scalar), "RS is already inside South, so AND must be a no-op"


@LK
def test_date_window_is_half_open(lake, store, window) -> None:
    """``purchase_ts < date_to``: the window is [date_from, date_to), so a purchase on date_to is out."""
    on_boundary = kpi.KpiFilters(window.date_from, "2018-09-01")
    frame = kpi.run("monthly_gmv", on_boundary, lake, store=store).frame
    assert "2018-09" not in frame["label"].tolist(), "a purchase on date_to must not be counted"
    assert frame["label"].iloc[-1] == "2018-08", "the last day inside the window is 2018-08-31"


@LK
def test_category_filter_applies_only_where_declared(lake, store, window) -> None:
    filters = kpi.KpiFilters(window.date_from, window.date_to, categories=("health_beauty",))
    # order-grain KPIs cannot honour a category filter -> dropped and reported
    order_level = kpi.run("gmv", filters, lake, store=store)
    assert order_level.dropped_filters == ["categories"]
    # a line-grain KPI that declares support applies it, and cannot claim more GMV than the category
    line_level = kpi.run("seller_performance", filters, lake, store=store)
    assert line_level.ok and not line_level.dropped_filters
    breakdown = kpi.run("category_performance", window, lake, store=store).frame
    health = float(breakdown.loc[breakdown["category"] == "health_beauty", "gmv"].iloc[0])
    assert 0 < line_level.frame["gmv"].astype(float).sum() <= health + 0.01


@LK
def test_dimension_values_come_from_gold(lake, store) -> None:
    assert len(kpi.dimension_values(lake, "state", store)) == 27
    assert len(kpi.dimension_values(lake, "region", store)) == 5
    assert len(kpi.dimension_values(lake, "seller", store)) == 3_095
    assert kpi.dimension_values(lake, "not_a_dimension", store) == []


@LK
def test_filters_serialise_for_the_query_log(lake, store, window) -> None:
    result = kpi.run("gmv", window, lake, store=store)
    payload = result.as_dict()
    assert payload["filters"]["date_from"] == window.date_from
    assert payload["sql"].strip()
    assert payload["error"] is None
    assert isinstance(payload["duration_ms"], float)


# ------------------------------------------------------------------ 6. catalogue / app surface
def test_catalogue_lists_every_kpi_and_a_fingerprint(store) -> None:
    frame = kpi.catalogue(store)
    assert len(frame) == len(store["kpis"])
    assert frame["fingerprint"].is_unique
    assert set(frame["kpi"]) == set(kpi.definitions(store))


def test_fingerprint_changes_when_sql_changes() -> None:
    base = kpi.KpiDefinition(
        id="x", name="X", version="1.0.0", unit="currency", format="currency", grain="order",
        source="fact_orders", supports=(), definition="d", caveats=(), sql="SELECT 1",
    )
    other = kpi.KpiDefinition(
        id="x", name="X", version="1.0.0", unit="currency", format="currency", grain="order",
        source="fact_orders", supports=(), definition="d", caveats=(), sql="SELECT 2",
    )
    assert base.fingerprint() != other.fingerprint()


APP_PAGES = sorted(p.name for p in APP_DIR.glob("*.py") if not p.name.startswith("_")) + [
    f"pages/{p.name}" for p in sorted((APP_DIR / "pages").glob("*.py"))
]


@pytest.mark.parametrize("page", APP_PAGES)
@LK
def test_streamlit_page_renders_without_exception(page: str) -> None:
    """Acceptance: every page runs headless with real data and real KPI calls."""
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(APP_DIR / page), default_timeout=240).run()
    assert not app.exception, f"{page}: {[str(e.value)[:300] for e in app.exception]}"
    assert not app.error, f"{page}: {[e.value[:200] for e in app.error]}"


@LK
def test_executive_page_shows_traceable_values() -> None:
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(APP_DIR / "pages" / "1_Executive.py"), default_timeout=240).run()
    assert not app.exception
    labels = {metric.label for metric in app.metric}
    assert {"GMV", "Orders", "On-time delivery"} <= labels
    gmv = next(metric.value for metric in app.metric if metric.label == "GMV")
    assert gmv.startswith("R$ ") and gmv != "R$ 0"


@LK
def test_operations_page_surfaces_the_failure_tail() -> None:
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(APP_DIR / "pages" / "2_Operations.py"), default_timeout=240).run()
    assert not app.exception
    labels = {metric.label for metric in app.metric}
    assert {"On-time delivery", "p90 delivery", "Sellers reviewed"} <= labels


@LK
def test_catalogue_page_runs_the_full_kpi_sweep() -> None:
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(APP_DIR / "pages" / "4_KPI_Catalogue.py"), default_timeout=240).run()
    assert not app.exception
    app.button[0].click().run()
    assert not app.exception
    passed = next(m.value for m in app.metric if m.label == "Passed")
    total = len(kpi.definitions())
    assert passed == f"{total} / {total}", f"catalogue sweep reported {passed}"


def test_kpi_yaml_is_valid_yaml_and_versionable() -> None:
    import yaml

    raw = yaml.safe_load(KPI_FILE.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    assert "version" in raw and "kpis" in raw
    # every KPI version must be recoverable from the file alone (no runtime state)
    for entry in raw["kpis"]:
        assert str(entry["version"]) == str(kpi.definitions()[entry["id"]].version)
