"""Phase 9: semantic layer → generated KPI store, capability matrix, chart specs.

The acceptance criteria for this phase:

* for both Phase-8 datasets (``supermarket_sales.csv`` and ``telco_churn.csv``) the generated KPI
  count is > 0 and **every KPI executes** against the workspace's own warehouse;
* the capability matrix lists both available and unavailable analytics, with a reason naming the
  missing column (e.g. "margin unavailable: no cost or unit-cost column");
* a deliberately crippled dataset (no date column) correctly loses **every** time-series KPI.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from platform_core import capability, dashboard, kpi_gen, onboarding
from platform_core.registry import WorkspaceRegistry
from platform_core.semantic import Catalogue, critical_unconfirmed
from platform_core.workspace import Workspace
from src import kpi


# ------------------------------------------------------------------------------------ fixtures
def _workspace(tmp_path: Path, slug: str = "acme-retail") -> tuple[WorkspaceRegistry, Workspace]:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    return registry, registry.create(slug, display_name="Acme Retail")


def _publish(workspace: Workspace, csv_path: Path, dataset: str, by: str = "owner") -> None:
    """Upload, confirm the critical mappings, and publish one dataset into ``workspace``."""
    drafts = onboarding.upload_file(workspace, csv_path, dataset=dataset, by=by)
    assert drafts, f"{csv_path.name} did not produce a draft"
    entry = Catalogue.load(workspace).datasets[dataset]
    for pending in critical_unconfirmed(entry):
        if pending.kind == "role":
            onboarding.confirm(workspace, dataset, column=pending.column, role="date", by=by)
        else:
            onboarding.confirm_key(workspace, dataset, column=pending.column, by=by)
    onboarding.publish(workspace, dataset, by=by)


def _verify_all(workspace: Workspace, store: dict) -> list[kpi_gen.VerificationRow]:
    connection = workspace.connect()
    try:
        return kpi_gen.verify_store(store, connection)
    finally:
        connection.close()


# ------------------------------------------------------------------------------------ kpi_gen
def test_generated_store_schema_matches_the_olist_kpi_schema(tmp_path: Path, supermarket_csv: Path) -> None:
    """The generated store must be the *existing* schema so src.kpi + the catalogue page work unchanged."""
    _, workspace = _workspace(tmp_path)
    _publish(workspace, supermarket_csv, "sales")
    result = kpi_gen.generate_for_workspace(workspace, by="owner")
    assert result.kpi_count > 0

    catalogue = Catalogue.load(workspace)
    store = catalogue.kpi_store
    assert store["schema_version"] == "1.0"
    assert store["workspace"] == "acme-retail"
    assert store["datasets"] == ["sales"]
    for entry in store["kpis"]:
        assert set(entry) >= {
            "id", "name", "version", "unit", "format", "grain", "source", "supports", "definition", "caveats", "sql"
        }
        assert entry["format"] in kpi.FORM_ALLOWLIST, entry
        assert entry["version"] == "1.0.0"
        assert entry["source"] == "sales"
        assert entry["definition"].strip()
    # The store loads into src.kpi and exposes its definitions.
    defs = kpi.definitions(store)
    assert len(defs) == result.kpi_count
    for kpi_id in defs:
        assert kpi_id in {entry["id"] for entry in store["kpis"]}


def test_every_generated_kpi_executes_and_verifies_on_supermarket_sales(
    tmp_path: Path, supermarket_csv: Path
) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, supermarket_csv, "sales")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    rows = _verify_all(workspace, store)
    assert rows, "no KPIs were generated"
    assert len(rows) == len(store["kpis"])
    failed = [row.as_dict() for row in rows if not row.ok]
    assert not failed, f"generated KPIs did not execute: {failed}"
    assert all(row.rows > 0 for row in rows)
    assert all(row.source_rows == 1000 for row in rows)


def test_every_generated_kpi_executes_and_verifies_on_telco_churn(
    tmp_path: Path, telco_csv: Path
) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, telco_csv, "churn")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    assert store["kpis"], "churn produced no KPIs"
    rows = _verify_all(workspace, store)
    failed = [row.as_dict() for row in rows if not row.ok]
    assert not failed, f"generated KPIs did not execute: {failed}"
    assert all(row.source_rows == 7043 for row in rows)


def test_generated_values_reconcile_against_independent_sql(tmp_path: Path, supermarket_csv: Path) -> None:
    """The revenue total, record count, and margin match SQL written by hand, not by the generator."""
    _, workspace = _workspace(tmp_path)
    _publish(workspace, supermarket_csv, "sales")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    filters = kpi_gen.default_filters(store)

    connection = workspace.connect()
    try:
        rows = kpi.run("sales_rows", filters, connection, store=store)
        total = kpi.run("sales_total_total", filters, connection, store=store)
        margin = kpi.run("sales_margin", filters, connection, store=store)
        independent = connection.execute(
            'SELECT count(*), sum("Total"), (sum("Total") - sum("Cost of goods sold")) / sum("Total") '
            'FROM main_gold."sales"'
        ).fetchone()
    finally:
        connection.close()

    assert rows.ok and total.ok and margin.ok
    assert rows.scalar == pytest.approx(independent[0])
    assert total.scalar == pytest.approx(independent[1], rel=1e-9)
    assert margin.scalar == pytest.approx(independent[2], rel=1e-9)


def test_no_cost_column_means_no_margin_kpi_and_the_matrix_names_what_is_missing(
    tmp_path: Path, telco_csv: Path
) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, telco_csv, "churn")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    ids = {entry["id"] for entry in store["kpis"]}
    assert not any("margin" in kpi_id for kpi_id in ids), "churn has no cost column, so margin must not exist"

    matrix = capability.matrix_for(workspace)
    margin = matrix.get("margin")
    assert not margin.available
    assert "no cost or unit-cost column" in margin.reason
    assert "margin unavailable" in margin.reason


def test_generated_definitions_pass_the_safe_sql_and_guard_against_their_own_view(
    tmp_path: Path, supermarket_csv: Path, telco_csv: Path
) -> None:
    """Each definition must pass the store validator *and* the SQL guard for its own workspace."""
    _, workspace = _workspace(tmp_path, slug="acme-retail")
    _publish(workspace, supermarket_csv, "sales")
    _publish(workspace, telco_csv, "churn")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    catalogue = Catalogue.load(workspace)
    store = catalogue.kpi_store
    published = [e.name for e in catalogue.datasets.values() if e.status == "published"]

    # The generator's own validation is part of generate_for_workspace; repeat it explicitly.
    kpi_gen.validate_generated(store, catalogue)

    # Project each definition onto the workspace's SchemaView with the shared guard.
    from genai import sql_guard
    from platform_core.schema_view import SchemaView

    connection = workspace.connect()
    try:
        view = SchemaView.for_workspace(workspace, connection)
        for entry in store["kpis"]:
            kpi._assert_safe_sql(
                entry["id"],
                entry["sql"],
                allowed_relations=published,
                blocked_columns=tuple(view.blocked_columns),
            )
            guarded = sql_guard.validate(entry["sql"], view)
            assert guarded.sql
            assert "main_gold" not in guarded.sql.lower()
            assert entry["source"] in guarded.tables
    finally:
        connection.close()


def test_generated_kpis_never_reference_versions_or_illegal_tables(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, supermarket_csv, "sales")
    result = kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    sql_text = "\n".join(entry["sql"] for entry in store["kpis"]).lower()
    assert "main_versions" not in sql_text
    assert "bronze" not in sql_text and "bronze" not in result.datasets
    for forbidden in ("fact_orders", "dim_customer", "dim_seller", "main_silver"):
        assert forbidden not in sql_text, f"generated SQL must not mention the Olist relation {forbidden}"


def test_generated_kpis_quote_identifiers_with_spaces_and_percent(tmp_path: Path, supermarket_csv: Path) -> None:
    """supermarket_sales.csv has columns like ``Date`` and ``Cost of goods sold`` — quoting must be exact."""
    _, workspace = _workspace(tmp_path)
    _publish(workspace, supermarket_csv, "sales")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    sql_text = "\n".join(entry["sql"] for entry in store["kpis"])
    assert '"Cost of goods sold"' in sql_text
    assert '"Total"' in sql_text
    assert '"Product line"' in sql_text
    rows = _verify_all(workspace, store)
    assert all(row.ok for row in rows), [row.as_dict() for row in rows if not row.ok]


def test_a_measure_column_with_a_percent_in_its_name_is_quoted_exactly(tmp_path: Path) -> None:
    """Force ``Tax 5%`` to be the measure (it is ranked after ``Total`` normally) by offering it alone."""
    path = tmp_path / "tax_only.csv"
    with path.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(
            [
                ["Invoice ID", "Date", "Tax 5%", "Payment"],
                ["A-1", "2019-01-05", "1.25", "Cash"],
                ["A-2", "2019-02-07", "2.50", "Card"],
                ["A-3", "2019-03-09", "0.75", "Cash"],
            ]
        )
    _, workspace = _workspace(tmp_path)
    _publish(workspace, path, "taxes")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    assert any('"Tax 5%"' in entry["sql"] for entry in store["kpis"]), [
        entry["sql"] for entry in store["kpis"]
    ]
    rows = _verify_all(workspace, store)
    assert all(row.ok for row in rows), [row.as_dict() for row in rows if not row.ok]


def test_regenerating_after_a_new_publish_marks_the_store_stale(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, supermarket_csv, "sales")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    cat = Catalogue.load(workspace)
    store, state = kpi_gen.store_for_workspace(workspace, catalogue=cat)
    assert store and state == ""
    # A second dataset changes the parsed fingerprint: the store should be flagged stale.
    _publish(workspace, supermarket_csv, "sales_b")
    cat = Catalogue.load(workspace)
    _, state = kpi_gen.store_for_workspace(workspace, catalogue=cat)
    assert state, "a new published dataset must mark the previous KPI store stale"


def test_generate_refuses_a_workspace_with_no_published_dataset(tmp_path: Path) -> None:
    _, workspace = _workspace(tmp_path)
    with pytest.raises(kpi_gen.GenerationError) as excinfo:
        kpi_gen.generate_for_workspace(workspace, by="owner")
    assert "no published dataset" in str(excinfo.value)


def test_workspace_scoped_store_can_use_a_different_schema_than_olist(tmp_path: Path, telco_csv: Path) -> None:
    """src.kpi.run with a workspace store must succeed on a dataset with none of Olist's relations."""
    _, workspace = _workspace(tmp_path)
    _publish(workspace, telco_csv, "churn")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    catalogue = Catalogue.load(workspace)
    store = catalogue.kpi_store
    connection = workspace.connect()
    try:
        from platform_core.schema_view import SchemaView

        view = SchemaView.for_workspace(workspace, connection)
        result = kpi.run("churn_rows", kpi_gen.default_filters(store), connection, store=store, view=view)
        assert result.ok and result.scalar == 7043
        # A store validated against the *workspace* view must refuse an Olist table.
        hostile = {
            **store,
            "kpis": [
                {**store["kpis"][0], "id": "bad", "sql": "SELECT count(*) AS value FROM fact_orders"}
            ],
        }
        with pytest.raises(kpi.KpiError):
            kpi.validate_store(
                hostile,
                allowed_relations=tuple(view.tables),
                blocked_columns=tuple(view.blocked_columns),
            )
    finally:
        connection.close()


# ------------------------------------------------------------------------------------ capability
def test_capability_matrix_reports_available_and_unavailable_with_reasons(
    tmp_path: Path, supermarket_csv: Path, telco_csv: Path
) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, supermarket_csv, "sales")
    _publish(workspace, telco_csv, "churn")
    matrix = capability.matrix_for(workspace)
    available = {c.id for c in matrix.available()}
    unavailable = {c.id for c in matrix.unavailable()}

    assert {"row_counts", "measures", "time_series", "category_performance", "payment_mix", "margin"} <= available
    # Neither fixture has a promised/actual delivery pair, so late-delivery prediction is impossible.
    assert "late_delivery" in unavailable
    assert "no promised-delivery date column" in matrix.reason("late_delivery")
    # The two fixtures together span 3 months, below the forecast threshold.
    assert matrix.reason("forecast") == "forecasting unavailable: fewer than 6 months of history (3 months)"
    for capability_item in matrix.unavailable():
        assert "unavailable:" in capability_item.reason
    # Every row carries either evidence (available) or a reason (unavailable).
    for row in capability.rows(matrix):
        assert row["status"] in {"available", "unavailable"}
        assert (row["why"] != "—") == (row["status"] == "unavailable")


def test_capability_matrix_on_churn_alone_has_no_time_series(tmp_path: Path, telco_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, telco_csv, "churn")
    matrix = capability.matrix_for(workspace)
    assert not matrix.get("time_series").available
    assert matrix.reason("time_series") == "time series unavailable: no date column"
    assert not matrix.get("growth").available
    assert matrix.reason("growth").startswith("period-over-period growth unavailable: no date column")
    # The things a customer-level table *can* support are still available.
    for expected in ("row_counts", "measures", "retention", "churn"):
        assert matrix.get(expected).available, expected


def test_capability_matrix_names_the_missing_column_exactly() -> None:
    """A workspace with amounts but no cost column gets the exact sentence the roadmap asks for."""
    from platform_core.semantic import ColumnMapping, DatasetEntry

    entry = DatasetEntry(
        name="orders",
        source_file="orders.csv",
        source_sha256="a" * 64,
        sheet="",
        row_count=10,
        duplicate_rows=0,
        status="published",
        current_version=1,
        columns=[
            ColumnMapping(
                name="amount",
                inferred_type="decimal",
                role="amount",
                canonical="amount",
                confidence=0.9,
            ),
            ColumnMapping(
                name="ordered_at",
                inferred_type="date",
                role="date",
                canonical="event_date",
                confidence=0.9,
            ),
        ],
        profile={"row_count": 10, "columns": []},
    )
    cart = Catalogue(workspace="x", datasets={"orders": entry})
    matrix = capability.build_matrix(cart)
    assert matrix.reason("margin") == "margin unavailable: no cost or unit-cost column"
    assert matrix.get("time_series").available
    assert matrix.get("margin").missing[0].key == "cost"


# ------------------------------------------------------------------------------------ crippled
def _write_crippled_csv(path: Path) -> Path:
    """A copy of the supermarket sales columns with the date column removed — no dates, no time series."""
    rows = [
        ["Invoice ID", "Branch", "Product line", "Unit price", "Quantity", "Total", "Payment"],
        ["A-1", "A", "Health and beauty", "10.0", "2", "20.0", "Cash"],
        ["A-2", "B", "Electronic accessories", "5.0", "3", "15.0", "Ewallet"],
        ["A-3", "C", "Home and lifestyle", "8.0", "1", "8.0", "Credit card"],
        ["A-4", "A", "Health and beauty", "12.0", "1", "12.0", "Cash"],
    ]
    with path.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(rows)
    return path


def test_crippled_dataset_without_a_date_loses_every_time_series_kpi(tmp_path: Path) -> None:
    crippled = _write_crippled_csv(tmp_path / "crippled.csv")
    _, workspace = _workspace(tmp_path)
    _publish(workspace, crippled, "sales")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    ids = {entry["id"] for entry in store["kpis"]}
    assert ids, "the crippled dataset must still generate some KPIs"
    for time_kpi in ("sales_monthly", "sales_growth"):
        assert time_kpi not in ids, f"{time_kpi} must not exist without a date column"
    assert not any(kpi_id.endswith(("_monthly", "_growth")) for kpi_id in ids)
    # Every remaining KPI executes (including the no-date-window ones).
    rows = _verify_all(workspace, store)
    assert all(row.ok for row in rows), [row.as_dict() for row in rows if not row.ok]
    # And the matrix says so.
    matrix = capability.matrix_for(workspace)
    assert not matrix.get("time_series").available
    assert "no date column" in matrix.reason("time_series")


def test_churn_with_no_date_column_has_zero_time_series_kpis_but_some_kpis(
    tmp_path: Path, telco_csv: Path
) -> None:
    _, workspace = _workspace(tmp_path)
    _publish(workspace, telco_csv, "churn")
    kpi_gen.generate_for_workspace(workspace, by="owner")
    store = Catalogue.load(workspace).kpi_store
    ids = {entry["id"] for entry in store["kpis"]}
    assert len(ids) > 0
    assert not any(kpi_id.endswith(("_monthly", "_growth")) for kpi_id in ids)
    # ``churn_monthlycharges_*`` is the MonthlyCharges *column*, not a monthly trend — the trend KPI
    # is named ``<dataset>_monthly`` and must be absent.
    assert "churn_monthly" not in ids and "churn_growth" not in ids
    # Every generated KPI still declares honestly that it is not date-filtered where it matters.
    dated = [entry for entry in store["kpis"] if entry["source"] == "churn"]
    assert dated
    assert all("date" not in entry["sql"].lower() for entry in dated)


# ------------------------------------------------------------------------------------ dashboard
def test_dashboard_chooses_chart_shapes_by_result_shape_not_a_fixed_template() -> None:
    import pandas as pd

    metric = dashboard.spec_for(
        name="records", frame=pd.DataFrame({"value": [1000]}), ok=True, grain="record", fmt="integer"
    )
    assert metric.kind == "metric"

    monthly = dashboard.spec_for(
        name="monthly",
        frame=pd.DataFrame({"label": ["2019-01", "2019-02", "2019-03"], "records": [10, 12, 11]}),
        ok=True,
        grain="month",
        fmt="table",
    )
    assert monthly.kind == "time_series" and monthly.x == "label" and monthly.y == "records"

    breakdown = dashboard.spec_for(
        name="by category",
        frame=pd.DataFrame({"label": ["A", "B"], "value": [5, 3]}),
        ok=True,
        grain="category",
        fmt="table",
    )
    assert breakdown.kind == "bar" and breakdown.y == "value"

    quantiles = dashboard.spec_for(
        name="distribution",
        frame=pd.DataFrame({"label": ["p50", "p90", "p99"], "value": [1.0, 2.0, 3.0]}),
        ok=True,
        grain="record",
        fmt="table",
    )
    assert quantiles.kind == "distribution"

    empty = dashboard.spec_for(name="failed", frame=pd.DataFrame(), ok=False, error="boom")
    assert empty.kind == "empty" and "boom" in empty.reason

    table = dashboard.spec_for(
        name="opaque", frame=pd.DataFrame({"a": [1], "b": [2]}), ok=True, grain="", fmt="table"
    )
    assert table.kind == "table"


def test_dashboard_figures_render_for_plot_shapes() -> None:
    import pandas as pd

    monthly = pd.DataFrame({"label": ["2019-01", "2019-02"], "records": [10, 12]})
    spec = dashboard.spec_for(name="monthly", frame=monthly, ok=True, grain="month", fmt="table")
    figure = dashboard.figure_for(spec, monthly)
    assert figure is not None and figure.data[0].type == "scatter"

    breakdown = pd.DataFrame({"label": ["A", "B"], "value": [5, 3]})
    spec = dashboard.spec_for(name="by cat", frame=breakdown, ok=True, grain="category", fmt="table")
    figure = dashboard.figure_for(spec, breakdown)
    assert figure is not None and figure.data[0].type == "bar"
    assert dashboard.figure_for(dashboard.spec_for(name="m", frame=pd.DataFrame({"value": [1]}), ok=True), monthly) is None


# ------------------------------------------------------------------------------------ guard + CLI
def test_quoted_relation_cannot_bypass_the_store_allow_list() -> None:
    """A double-quoted table name used to slip past the relation regex in ``src.kpi``."""
    with pytest.raises(kpi.KpiError) as excinfo:
        kpi._assert_safe_sql("bad", 'SELECT count(*) AS value FROM "bronze_orders_raw"')
    assert "bronze_orders_raw" in str(excinfo.value)
    # The legitimate quoted form still passes.
    kpi._assert_safe_sql("ok", 'SELECT count(*) AS value FROM "fact_orders"')


def test_sql_guard_allows_a_cte_defined_in_the_same_query() -> None:
    """The workspace guard must accept ``WITH x AS (...) SELECT * FROM x`` without weakening the allow-list."""
    from genai import sql_guard
    from platform_core.schema_view import SchemaView

    view = SchemaView(
        workspace="t",
        tables=frozenset({"sales"}),
        columns_by_table={"sales": ("Date", "Total")},
        allowed_schemas=frozenset({"main_gold", ""}),
    )
    guarded = sql_guard.validate(
        'WITH per_month AS (SELECT "Date", sum("Total") AS total FROM "sales" GROUP BY 1) '
        "SELECT * FROM per_month",
        view,
    )
    assert guarded.tables == ("sales",)
    # An unknown relation is still refused.
    with pytest.raises(sql_guard.GuardError) as excinfo:
        sql_guard.validate("WITH x AS (SELECT 1) SELECT * FROM other_table", view)
    assert excinfo.value.code == "unknown_relation"


def test_cli_kpi_generate_capabilities_and_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supermarket_csv: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from platform_core import cli

    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail", display_name="Acme Retail")
    _publish(workspace, supermarket_csv, "sales")
    monkeypatch.setenv("MERIDIAN_WORKSPACES_DIR", str(tmp_path / "workspaces"))
    monkeypatch.setenv("MERIDIAN_ENV", "dev")

    assert cli.main(["kpi-generate", "acme-retail", "--by", "owner"]) == 0
    out = capsys.readouterr().out
    assert "generated  :" in out and "verified   :" in out
    assert cli.main(["verify", "acme-retail"]) == 0
    assert "executed and reconciled" in capsys.readouterr().out
    assert cli.main(["capabilities", "acme-retail"]) == 0
    caps = capsys.readouterr().out
    assert "VERDICT:" in caps and "unavailable" in caps.lower()
    assert cli.main(["capabilities", "acme-retail", "--json"]) == 0
    import json

    payload = json.loads(capsys.readouterr().out)
    assert "available" in payload and "unavailable" in payload
    assert payload["kpi_count"] > 0


def test_curated_olist_pages_refuse_a_company_workspace() -> None:
    """Pages 1–5 must not show the Olist dashboards when a company workspace is selected."""
    from app import workspace_ui

    source = workspace_ui.require_demo_workspace.__doc__ or ""
    assert "olist" in source.lower()
    for page in ("1_Executive", "2_Operations", "3_Customer_360", "4_KPI_Catalogue", "5_Models"):
        text = (Path(__file__).resolve().parents[1] / "app" / "pages" / f"{page}.py").read_text(encoding="utf-8")
        assert "require_demo_workspace" in text, f"{page} is not guarded against a company workspace"
