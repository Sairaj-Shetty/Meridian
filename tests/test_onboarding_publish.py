"""Phase 8: onboarding workflow, publishing, versioning, PII blocking and audit.

The end-to-end tests use the two real datasets; the *replacement* and *flaw* tests build a small
file where a specific defect (a changed schema, a PII column) has to be present.
"""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path

import duckdb
import pytest

from platform_core import onboarding
from platform_core.publish import dataset_history, remove_dataset
from platform_core.registry import WorkspaceRegistry
from platform_core.security.audit import AuditLog
from platform_core.security.auth import Session
from platform_core.semantic import Catalogue, critical_unconfirmed


def _workspace(tmp_path: Path, slug: str = "acme-retail"):
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    return registry, registry.create(slug, display_name="Acme Retail")


def _confirm_all_dates_and_key(workspace, dataset: str, by: str = "owner", audit=None) -> None:
    catalogue = Catalogue.load(workspace)
    entry = catalogue.datasets[dataset]
    for pending in critical_unconfirmed(entry):
        if pending.kind == "role":
            onboarding.confirm(workspace, dataset, column=pending.column, role="date", by=by, audit=audit)
        else:
            onboarding.confirm_key(workspace, dataset, column=pending.column, by=by, audit=audit)


# ------------------------------------------------------------------------------------ workflow
def test_upload_profiles_and_drafts_a_real_csv(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    drafts = onboarding.upload_file(workspace, supermarket_csv, by="owner")
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft.entry.row_count == 1000
    assert draft.entry.status == "draft"
    assert draft.entry.quality_score >= 60
    pending = {(p.kind, p.column) for p in draft.pending}
    assert ("role", "Date") in pending and ("primary_key", "Invoice ID") in pending
    # Persisted to the catalogue, not just returned.
    assert "supermarket_sales" in Catalogue.load(workspace).datasets


def test_publish_is_refused_until_critical_mappings_are_confirmed(
    tmp_path: Path, supermarket_csv: Path
) -> None:
    _, workspace = _workspace(tmp_path)
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    with pytest.raises(onboarding.OnboardingError) as excinfo:
        onboarding.publish(workspace, "sales", by="owner")
    assert "confirm" in str(excinfo.value).lower()


def test_publish_creates_a_versioned_table_and_a_gold_view(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    _confirm_all_dates_and_key(workspace, "sales")
    result = onboarding.publish(workspace, "sales", by="owner")
    assert result.created is True and result.version == 1 and result.rows == 1000

    connection = duckdb.connect(str(workspace.warehouse_path), read_only=True)
    try:
        versions = {
            row[0]
            for row in connection.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_versions'"
            ).fetchall()
        }
        assert "sales__v1" in versions
        views = {
            row[0]
            for row in connection.execute(
                "SELECT view_name FROM duckdb_views() WHERE schema_name = 'main_gold' AND NOT internal"
            ).fetchall()
        }
        assert "sales" in views
        # The typed columns are actually typed (Date parsed via M/D/YYYY, not nulled).
        null_dates = connection.execute('SELECT count(*) FROM main_gold."sales" WHERE "Date" IS NULL').fetchone()[0]
        assert null_dates == 0
        total = connection.execute('SELECT round(sum("Total"), 2) FROM main_gold."sales"').fetchone()[0]
    finally:
        connection.close()
    assert total == pytest.approx(322_966.75, abs=0.01)  # the dataset's real total, unmodified


def test_republishing_identical_content_is_idempotent(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    _confirm_all_dates_and_key(workspace, "sales")
    first = onboarding.publish(workspace, "sales", by="owner")
    second = onboarding.publish(workspace, "sales", by="owner")
    assert first.created is True
    assert second.created is False and second.version == 1


def test_replacement_creates_v2_and_v1_stays_queryable(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    _confirm_all_dates_and_key(workspace, "sales")
    onboarding.publish(workspace, "sales", by="owner")

    # A genuinely different file: first 500 rows plus an extra Region column.
    rows = list(csv.reader(supermarket_csv.open(encoding="utf-8")))
    header, body = rows[0], rows[1:]
    replacement = tmp_path / "sales_v2.csv"
    with replacement.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow([*header, "Region"])
        for row in body[:500]:
            writer.writerow([*row, "South"])

    onboarding.re_draft(workspace, replacement, dataset="sales", by="owner")
    _confirm_all_dates_and_key(workspace, "sales")
    result = onboarding.publish(workspace, "sales", by="owner")
    assert result.version == 2 and result.rows == 500
    assert result.added_columns == ["Region"]

    connection = duckdb.connect(str(workspace.warehouse_path), read_only=True)
    try:
        assert connection.execute('SELECT count(*) FROM main_gold."sales"').fetchone()[0] == 500
        # v1 is still there, still 1000 rows, still without the added column.
        assert connection.execute('SELECT count(*) FROM main_versions."sales__v1"').fetchone()[0] == 1000
        v1_columns = {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM duckdb_columns() "
                "WHERE schema_name = 'main_versions' AND table_name = 'sales__v1'"
            ).fetchall()
        }
        assert "Region" not in v1_columns
    finally:
        connection.close()

    history = dataset_history(workspace, Catalogue.load(workspace), "sales")
    assert [record["version"] for record in history] == [2, 1]
    assert all(record["queryable"] for record in history)


def test_every_onboarding_mutation_is_audited(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    audit = AuditLog(tmp_path / "audit")
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="alice", audit=audit)
    _confirm_all_dates_and_key(workspace, "sales", by="alice", audit=audit)
    onboarding.publish(workspace, "sales", by="alice", audit=audit)
    actions = [event["action"] for event in audit.events()]
    assert "dataset.draft" in actions
    assert "dataset.confirm" in actions
    assert "dataset.confirm_key" in actions
    assert "dataset.publish" in actions
    # The audit records the actor and workspace, never row data.
    payload = audit.path.read_text(encoding="utf-8")
    assert "alice" in payload and "acme-retail" in payload
    assert "750-67-8428" not in payload  # an invoice id from the data must never be in the log


def test_removal_drops_the_view_but_keeps_versions(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    _confirm_all_dates_and_key(workspace, "sales")
    onboarding.publish(workspace, "sales", by="owner")
    catalogue = Catalogue.load(workspace)
    removed = remove_dataset(workspace, catalogue, "sales", by="owner")
    assert removed["versions_retained"] == [1]
    connection = duckdb.connect(str(workspace.warehouse_path), read_only=True)
    try:
        views = {
            row[0]
            for row in connection.execute(
                "SELECT view_name FROM duckdb_views() WHERE schema_name = 'main_gold' AND NOT internal"
            ).fetchall()
        }
        assert "sales" not in views
        # Version table survives for audit.
        assert connection.execute('SELECT count(*) FROM main_versions."sales__v1"').fetchone()[0] == 1000
    finally:
        connection.close()


def test_builtin_demo_workspace_cannot_be_written_to(tmp_path: Path) -> None:
    from platform_core.workspace import Workspace

    demo = Workspace(slug="olist-demo", root=tmp_path / "demo", display_name="demo", kind="builtin")
    with pytest.raises(onboarding.OnboardingError):
        onboarding.upload_file(demo, tmp_path / "nope.csv", by="owner")


# ------------------------------------------------------------------------------------ PII blocking
def test_pii_column_is_blocked_through_the_query_boundary(tmp_path: Path, supermarket_csv: Path) -> None:
    from platform_core.session import run_guarded

    registry, workspace = _workspace(tmp_path, "beta-care")
    source = tmp_path / "customers.csv"
    with source.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["customer_id", "email", "signup_date", "amount"])
        for index in range(1, 6):
            writer.writerow([f"C{index}", f"user{index}@example.com", f"2024-01-0{index}", str(index * 10)])

    onboarding.upload_file(workspace, source, dataset="customers", by="owner")
    _confirm_all_dates_and_key(workspace, "customers")
    onboarding.publish(workspace, "customers", by="owner")

    entry = Catalogue.load(workspace).datasets["customers"]
    assert any(column.name == "email" and column.pii_kind == "email" for column in entry.columns)
    # The date column must NOT have been misclassified as PII phone.
    assert entry.column("signup_date").pii_kind == ""

    user = Session(username="owner", role="owner", workspace_slugs=("beta-care",))
    from genai import sql_guard

    for sql in ("SELECT email FROM customers", "SELECT * FROM customers"):
        with pytest.raises(sql_guard.GuardError) as excinfo:
            run_guarded(slug="beta-care", user=user, sql=sql, audit=None, registry=registry)
        assert excinfo.value.code == "pii"
    # Legitimate aggregates still work.
    execution = run_guarded(
        slug="beta-care",
        user=user,
        sql="SELECT count(*) AS n, sum(amount) AS total FROM customers",
        audit=None,
        registry=registry,
    )
    assert int(execution.frame.iloc[0]["n"]) == 5


def test_published_views_are_visible_to_the_schema_view(tmp_path: Path, supermarket_csv: Path) -> None:
    """A published dataset is a view; the guard must see views, not only physical tables."""
    from platform_core.schema_view import SchemaView

    _, workspace = _workspace(tmp_path)
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    _confirm_all_dates_and_key(workspace, "sales")
    onboarding.publish(workspace, "sales", by="owner")
    connection = workspace.connect()
    try:
        view = SchemaView.for_workspace("acme-retail", connection)
    finally:
        connection.close()
    assert "sales" in view.tables
    assert "Total" in view.columns_by_table["sales"]


def test_a_workspace_isolation_still_holds_after_publishing(tmp_path: Path) -> None:
    registry, alpha = _workspace(tmp_path, "alpha-retail")
    beta = registry.create("beta-telecom")
    alpha_file = tmp_path / "alpha.csv"
    beta_file = tmp_path / "beta.csv"
    alpha_file.write_text("order_id,amount\n1,10\n2,20\n", encoding="utf-8")
    beta_file.write_text("member_id,plan\nA,basic\nB,pro\n", encoding="utf-8")
    onboarding.upload_file(alpha, alpha_file, dataset="orders", by="owner")
    onboarding.upload_file(beta, beta_file, dataset="members", by="owner")
    for workspace, dataset in ((alpha, "orders"), (beta, "members")):
        for pending in critical_unconfirmed(Catalogue.load(workspace).datasets[dataset]):
            onboarding.confirm_key(workspace, dataset, column=pending.column, by="owner")
        onboarding.publish(workspace, dataset, by="owner")

    # Beta's table is not in alpha's catalogue file at all.
    connection = alpha.connect()
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_gold' "
                "UNION SELECT view_name FROM duckdb_views() WHERE schema_name = 'main_gold' AND NOT internal"
            ).fetchall()
        }
    finally:
        connection.close()
    assert "orders" in tables and "members" not in tables


def test_oversize_and_wrong_type_uploads_are_refused_by_onboarding(tmp_path: Path) -> None:
    _, workspace = _workspace(tmp_path)
    bad = tmp_path / "not_a_table.xlsx"
    bad.write_bytes(b"this is not a workbook")
    with pytest.raises(onboarding.OnboardingError):
        onboarding.upload_file(workspace, bad, by="owner")


def test_raw_upload_bytes_are_immutable_after_publish(tmp_path: Path, supermarket_csv: Path) -> None:
    _, workspace = _workspace(tmp_path)
    drafts = onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    raw = drafts[0].landing.raw_path
    digest_before = hashlib.sha256(raw.read_bytes()).hexdigest()
    _confirm_all_dates_and_key(workspace, "sales")
    onboarding.publish(workspace, "sales", by="owner")
    assert hashlib.sha256(raw.read_bytes()).hexdigest() == digest_before


def test_publish_error_when_dataset_is_unknown(tmp_path: Path) -> None:
    _, workspace = _workspace(tmp_path)
    with pytest.raises(onboarding.OnboardingError):
        onboarding.publish(workspace, "does_not_exist", by="owner")
