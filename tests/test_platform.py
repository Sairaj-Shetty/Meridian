"""Phase 7: workspace, registry, schema view and Olist parity.

The parity test at the bottom is the one that matters most for not breaking the product: it asserts
that the platform layer did not change a single number the Olist demo produces. It also corrects a
figure quoted in earlier phases (see the docstring) and pins the verified definition instead.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from platform_core.registry import DEFAULT_WORKSPACE, WorkspaceRegistry, default_registry
from platform_core.schema_view import SchemaView
from platform_core.workspace import Workspace, WorkspaceError


# ------------------------------------------------------------------------------ workspace basics
def test_workspace_creates_its_own_tree(tmp_path: Path) -> None:
    workspace = Workspace.create("alpha-retail", tmp_path / "alpha-retail", display_name="Alpha Retail")
    assert workspace.root.is_dir()
    assert workspace.warehouse_path.is_file()
    assert workspace.raw_dir.is_dir() and workspace.reports_dir.is_dir()
    assert workspace.manifest_path.is_file()
    payload = json.loads(workspace.manifest_path.read_text(encoding="utf-8"))
    assert payload["slug"] == "alpha-retail" and payload["kind"] == "uploaded"
    assert "warehouse" in payload


def test_manifest_round_trip(tmp_path: Path) -> None:
    created = Workspace.create("beta-telecom", tmp_path / "beta-telecom", display_name="Beta")
    loaded = Workspace.load(created.root)
    assert (loaded.slug, loaded.display_name, loaded.kind) == ("beta-telecom", "Beta", "uploaded")


def test_manifest_contains_no_row_data(tmp_path: Path) -> None:
    workspace = Workspace.create("alpha-retail", tmp_path / "alpha-retail")
    connection = duckdb.connect(str(workspace.warehouse_path))
    try:
        connection.execute("CREATE SCHEMA main_gold; CREATE TABLE main_gold.sales AS SELECT 1 AS total")
    finally:
        connection.close()
    raw = workspace.manifest_path.read_text(encoding="utf-8")
    assert "total" not in raw and "sales" not in raw


def test_existing_workspace_is_not_overwritten(tmp_path: Path) -> None:
    Workspace.create("alpha-retail", tmp_path / "alpha-retail")
    with pytest.raises(WorkspaceError, match="already exists"):
        Workspace.create("alpha-retail", tmp_path / "alpha-retail")


def test_read_only_open_of_an_empty_workspace_is_refused(tmp_path: Path) -> None:
    workspace = Workspace.create("alpha-retail", tmp_path / "alpha-retail", create_warehouse=False)
    with pytest.raises(WorkspaceError, match="no data yet"):
        workspace.connect()


def test_connection_disables_external_file_access(tmp_path: Path) -> None:
    workspace = Workspace.create("alpha-retail", tmp_path / "alpha-retail")
    connection = workspace.connect()
    try:
        value = connection.execute("SELECT current_setting('enable_external_access')").fetchone()[0]
    finally:
        connection.close()
    assert value is False


def test_contains_rejects_paths_outside_the_workspace(tmp_path: Path) -> None:
    workspace = Workspace.create("alpha-retail", tmp_path / "alpha-retail")
    inside = workspace.root / "raw" / "file.csv"
    assert workspace.contains(inside) is True
    assert workspace.contains(tmp_path / "elsewhere.csv") is False


def test_warehouse_path_override_is_honoured(tmp_path: Path) -> None:
    """The demo workspace's data lives at the original lakehouse path, not inside its metadata dir."""
    workspace = Workspace(
        slug="olist-demo",
        root=tmp_path / "olist-demo",
        display_name="demo",
        extra={"warehouse_path": str(tmp_path / "lakehouse" / "meridian.duckdb")},
    )
    assert workspace.warehouse_path == tmp_path / "lakehouse" / "meridian.duckdb"
    assert workspace.warehouse_path.name == "meridian.duckdb"


# ------------------------------------------------------------------------------ registry basics
def test_registry_lists_and_resolves(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    registry.create("alpha-retail")
    registry.create("beta-telecom")
    assert registry.list_slugs() == ["alpha-retail", "beta-telecom"]
    assert registry.get("beta-telecom").slug == "beta-telecom"
    assert registry.exists("alpha-retail") is True


def test_registry_refuses_to_delete_a_builtin_workspace(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    external = Workspace(
        slug="demo", root=tmp_path / "demo", display_name="demo", kind="builtin",
        extra={"warehouse_path": str(tmp_path / "demo" / "warehouse.duckdb")},
    )
    external.root.mkdir(parents=True)
    duckdb.connect(str(external.warehouse_path)).close()
    registry.register_external(external)
    with pytest.raises(WorkspaceError, match="builtin"):
        registry.delete("demo")


def test_registry_deletes_a_managed_workspace(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("alpha-retail")
    registry.delete("alpha-retail")
    assert not workspace.root.exists()
    assert registry.list_slugs() == []


def test_registry_error_lists_what_exists(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    registry.create("alpha-retail")
    with pytest.raises(WorkspaceError, match="alpha-retail"):
        registry.get("nope")


def test_default_registry_contains_the_demo_workspace(demo_warehouse) -> None:
    registry = default_registry()
    assert DEFAULT_WORKSPACE in registry.list_slugs()
    assert registry.get(None).slug == DEFAULT_WORKSPACE


# ------------------------------------------------------------------------------ schema view
def test_schema_view_from_a_live_catalogue(tmp_path: Path) -> None:
    workspace = Workspace.create("alpha-retail", tmp_path / "alpha-retail")
    connection = duckdb.connect(str(workspace.warehouse_path))
    try:
        connection.execute(
            "CREATE SCHEMA main_gold; CREATE TABLE main_gold.sales (Branch VARCHAR, Total DOUBLE)"
        )
        view = SchemaView.for_workspace("alpha-retail", connection)
    finally:
        connection.close()
    assert view.tables == frozenset({"sales"})
    assert view.columns_by_table["sales"] == ("Branch", "Total")
    assert "sales" in view.describe() and "Branch" in view.describe()


def test_schema_view_ignores_schemas_outside_gold(tmp_path: Path) -> None:
    workspace = Workspace.create("alpha-retail", tmp_path / "alpha-retail")
    connection = duckdb.connect(str(workspace.warehouse_path))
    try:
        connection.execute("CREATE SCHEMA main_bronze; CREATE TABLE main_bronze.raw_stuff (x INT)")
        connection.execute("CREATE SCHEMA main_gold; CREATE TABLE main_gold.sales (Total DOUBLE)")
        view = SchemaView.for_workspace("alpha-retail", connection)
    finally:
        connection.close()
    assert view.tables == frozenset({"sales"})


def test_schema_view_serialises_for_the_governance_page() -> None:
    view = SchemaView.olist_demo()
    payload = view.as_dict()
    assert payload["workspace"] == "olist-demo"
    assert "fact_orders" in payload["tables"]
    assert payload["data_window"] == ["2016-09-01", "2018-08-31"]


def test_schema_view_carries_the_workspace_name_for_error_messages() -> None:
    view = SchemaView.for_workspace("beta-telecom", duckdb.connect(":memory:"))
    assert view.workspace == "beta-telecom"
    assert view.tables == frozenset()


# ------------------------------------------------------------------------------ Olist parity
def test_olist_parity_gmv_and_orders(demo_warehouse) -> None:
    """The platform layer must not change a single Olist number.

    **A correction, recorded rather than quietly fixed.** Earlier phases quoted "7,386,050.80 GMV /
    99,421 orders" as the Olist headline. Both halves of that pairing were wrong, and in opposite
    directions:

    * 7,386,050.80 is GMV for **calendar 2018** (``purchase_ts >= 2018-01-01``), not for the KPI
      store's default window (``2016-09-01 .. 2018-08-31``). It comes from the Phase-5 golden set,
      where the question was "What was GMV in 2018?" — verified against
      ``reports/genai/scorecard.md``. Over the default window the same definition returns
      **13,591,498.70**.
    * 99,421 is ``count(*)`` over the **whole** table; inside the default window it is **99,420**.
      The single excluded order is the one purchase timestamped ``2018-08-31 00:00`` and later, and
      the ``date_to`` bound is exclusive (``purchase_ts < '{date_to}'``).

    So the parity test pins the definition, not a remembered number: it runs the *KPI store's own
    definition* through the platform's connection and compares it with an independent SQL
    recomputation of the same definition over the same window.
    """
    from src import kpi
    from src.config import get_settings

    settings = get_settings()
    if not settings.duckdb_path.is_file():  # pragma: no cover - fresh clone without data
        pytest.skip("no lakehouse on this machine")

    registry = default_registry()
    workspace = registry.get(DEFAULT_WORKSPACE)
    store = kpi.load_store()
    filters = kpi.KpiFilters(date_from="2016-09-01", date_to="2018-08-31", complete_months_only=True)

    connection = workspace.connect()
    try:
        result = kpi.run("gmv", filters, conn=connection, store=store)
        orders = kpi.run("orders", filters, conn=connection, store=store)
        independent = connection.execute(
            "SELECT sum(item_value), count(*) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-08-31'"
        ).fetchone()
        calendar_2018 = connection.execute(
            "SELECT sum(item_value) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2018-01-01' AND purchase_ts < '2019-01-01'"
        ).fetchone()[0]
        whole_table = connection.execute("SELECT count(*) FROM main_gold.fact_orders").fetchone()[0]
    finally:
        connection.close()

    assert float(result.scalar) == pytest.approx(float(independent[0]), rel=1e-12), "KPI == independent SQL"
    assert float(result.scalar) == pytest.approx(13_591_498.70, rel=1e-9), "default-window GMV"
    assert orders.scalar == independent[1] == 99_420, "default-window order count"
    assert float(calendar_2018) == pytest.approx(7_386_050.80, rel=1e-9), "the 2018 figure belongs here"
    assert whole_table == 99_441, "whole-table count, 21 orders fall outside the KPI window"


def test_demo_workspace_runs_through_the_platform_path(demo_warehouse) -> None:
    """The demo tenant answers a query through the same authorised session the app uses."""
    from platform_core.security.auth import Session
    from platform_core.session import run_guarded

    user = Session(username="demo", role="owner", workspace_slugs=(DEFAULT_WORKSPACE,))
    execution = run_guarded(
        slug=DEFAULT_WORKSPACE,
        user=user,
        sql="SELECT count(*) AS n FROM fact_orders",
        audit=None,
    )
    assert int(execution.frame.iloc[0]["n"]) >= 99_000


def test_guard_still_refuses_on_the_demo_workspace() -> None:
    """Parity of *policy*, not just of numbers.

    The Olist view is built from the reviewed constants, so the hostile corpus keeps its behaviour.
    ``order_id`` is refused as an *unknown column*: gold exposes ``order_key``, so the pre-Phase-7
    corpus's ``identifier_leak`` case never actually reached the identifier check on this schema — the
    column did not exist. That is the more restrictive outcome, not a weaker one, and the identifier
    rule itself is still exercised (see ``test_guard_view_sees_only_its_own_tables`` and the
    sql_guard suite). The name-based PII block is asserted directly against the view, so a future edit
    that deleted it would fail here rather than silently widen the surface.
    """
    from genai import sql_guard

    view = SchemaView.olist_demo()
    assert "customer_city" in view.blocked_columns, "the reviewed PII block-list must survive"
    for sql, code in (
        ("SELECT customer_city FROM dim_customer", "pii"),  # blocked by name, checked first
        ("SELECT order_id FROM fact_orders", "unknown_column"),  # renamed in gold; see below
        ("SELECT * FROM read_csv_auto('/etc/passwd')", "unknown_relation"),  # function name is the relation
        ("SELECT 1; DROP TABLE main_gold.fact_orders", "multi_statement"),
        ("SELECT * FROM main_silver.silver_customers", "schema"),
    ):
        with pytest.raises(sql_guard.GuardError) as excinfo:
            sql_guard.validate(sql, view)
        assert excinfo.value.code == code, (sql, excinfo.value.code)
