"""Phase 8: safe intake, profiling, PII classification, inference — against real datasets.

These tests use the two real company datasets (supermarket sales, telco churn) and the real Excel
workbook, fetched the same way the tenant-isolation suite fetches them (see ``tests/_company_data``).
Nothing here invents a dataset to make a test pass; hand-built tables appear only where a specific
data-quality flaw (a null, a duplicate, an invalid number) has to be present, and they are labelled
as fixtures.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from platform_core import infer, semantic
from platform_core.landing import (
    LandingError,
    _parse_csv,
    land_file,
    validate_upload,
)
from platform_core.profile import classify_pii, profile_sheet
from platform_core.registry import WorkspaceRegistry
from platform_core.semantic import (
    Catalogue,
    confirm_primary_key,
    confirm_role,
    critical_unconfirmed,
    draft_from_landing,
)


# ------------------------------------------------------------------------------------ landing
def test_lands_a_real_csv_immutably(tmp_path: Path, supermarket_csv: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    landing = land_file(workspace, supermarket_csv)

    assert landing.format == "csv"
    assert landing.sheets[0].row_count == 1000
    assert landing.raw_path.is_file()
    # The raw copy is addressed by content hash and never rewritten.
    assert landing.raw_path.name.startswith(landing.sha256)
    original = supermarket_csv.read_bytes()
    import hashlib

    assert hashlib.sha256(original).hexdigest() == landing.sha256
    assert landing.raw_path.read_bytes() == original
    # The landing manifest is metadata beside it.
    record = landing.landings_dir / f"{landing.sha256}.json"
    assert record.is_file()


def test_reuploading_the_same_bytes_is_the_same_raw_file(tmp_path: Path, supermarket_csv: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    first = land_file(workspace, supermarket_csv)
    second = land_file(workspace, supermarket_csv)
    assert first.raw_path == second.raw_path
    assert first.sha256 == second.sha256


def test_refuses_a_binary_renamed_as_csv(tmp_path: Path) -> None:
    with pytest.raises(LandingError):
        validate_upload("data.csv", b"\x7fELF\x02\x01\x01" + b"\x00" * 64)


def test_refuses_an_xlsx_that_is_not_a_zip(tmp_path: Path) -> None:
    with pytest.raises(LandingError):
        validate_upload("report.xlsx", b"not a zip file at all")


def test_refuses_a_zip_renamed_as_xlsx_that_is_not_a_workbook(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("hello.txt", "not a workbook")
    with pytest.raises(LandingError):
        validate_upload("report.xlsx", buffer.getvalue())


def test_refuses_an_unsupported_extension(tmp_path: Path) -> None:
    with pytest.raises(LandingError):
        validate_upload("payload.exe", b"MZ" + b"\x00" * 100)


def test_refuses_an_oversize_upload(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("platform_core.landing.MAX_UPLOAD_BYTES", 10_000)
    with pytest.raises(LandingError):
        validate_upload("big.csv", b"a,b\n" + b"1,2\n" * 5_000)


def test_a_refused_upload_is_quarantined_not_lost(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    bad = tmp_path / "evil.csv"
    bad.write_bytes(b"\x7fELF" + b"\x00" * 128)
    with pytest.raises(LandingError):
        land_file(workspace, bad)
    quarantine = workspace.raw_dir / "quarantine"
    assert quarantine.is_dir() and any(quarantine.glob("*.reason.txt"))
    assert not (workspace.raw_dir / "uploads").exists() or not any((workspace.raw_dir / "uploads").iterdir())


def test_unsafe_filename_cannot_escape_the_workspace(tmp_path: Path, supermarket_csv: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    landing = land_file(workspace, supermarket_csv, filename="../../../etc/passwd.csv")
    assert landing.raw_path.resolve().is_relative_to(workspace.root.resolve())
    # The display name is sanitised, never used as a path.
    assert "/" not in landing.filename and ".." not in landing.filename


def test_xlsx_multi_sheet_lands_one_dataset_per_sheet(tmp_path: Path, supermarket_xlsx: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    landing = land_file(workspace, supermarket_xlsx)
    names = [sheet.name for sheet in landing.sheets]
    assert names == ["January", "February", "March"]
    assert len({sheet.columns[-1] for sheet in landing.sheets}) >= 1
    # January has 16 columns (no margin column); the others 17 — the sheets are not flattened.
    assert len(landing.sheets[0].columns) == 16
    assert len(landing.sheets[1].columns) == 17


# ------------------------------------------------------------------------------------ profiling
def test_profile_real_supermarket_sales(supermarket_csv: Path) -> None:
    sheet = _parse_csv(supermarket_csv.read_bytes(), name="sales")
    result = profile_sheet(sheet)
    assert result.row_count == 1000
    assert result.column_count == 17
    assert result.duplicate_rows == 0
    by_name = {column.name: column for column in result.columns}
    assert by_name["Date"].inferred_type == "date"
    # The day field exceeds 12, which is what proves M/D/YYYY rather than D/M/YYYY.
    assert by_name["Date"].date_format == "M/D/YYYY"
    assert by_name["Date"].date_ambiguous is False
    assert by_name["Quantity"].inferred_type == "integer"
    assert by_name["Total"].inferred_type == "decimal"
    assert by_name["Invoice ID"].inferred_type == "string"
    # No column of this file is personal data — and crucially the invoice number is NOT a phone.
    assert result.pii_columns == []


def test_profile_real_telco_churn(supermarket_csv: Path, telco_csv: Path) -> None:
    sheet = _parse_csv(telco_csv.read_bytes(), name="churn")
    result = profile_sheet(sheet)
    assert result.row_count == 7043
    by_name = {column.name: column for column in result.columns}
    # 11 blank TotalCharges cells are counted as missing, not silently dropped.
    assert by_name["TotalCharges"].null_count == 11
    assert by_name["tenure"].inferred_type == "integer"
    # PhoneService is a yes/no flag, NOT personal data.
    assert result.pii_columns == []


def test_quality_score_is_reproducible_from_its_breakdown() -> None:
    from platform_core.landing import SheetPayload

    sheet = SheetPayload(
        name="messy",
        columns=["id", "email", "amount", "qty", "when", "empty"],
        rows=[
            ["1", "a@b.com", "10.5", "1", "1/2/2020", ""],
            ["2", "c@d.com", "7.25", "2", "2/3/2020", ""],
            ["2", "c@d.com", "7.25", "2", "2/3/2020", ""],
            ["3", "", "n/a", "", "3/4/2020", ""],
            ["4", "e@f.com", "3.0", "x", "3/4/2020", ""],
        ],
    )
    result = profile_sheet(sheet)
    # Every component is a fraction in [0,1], weights sum to 1, and score = 100 * weighted sum.
    assert sum(c.weight for c in result.quality.components) == pytest.approx(1.0)
    manual = 100 * sum(c.weight * c.score for c in result.quality.components)
    assert result.quality.score == pytest.approx(manual, abs=0.05)
    # The specific facts the score reports.
    by_component = {c.name: c for c in result.quality.components}
    assert by_component["uniqueness"].detail.startswith("1 duplicate rows of 5")
    assert by_component["structure"].detail.startswith("1 of 6 columns")
    assert result.duplicate_rows == 1
    assert result.quality.grade in {"A", "B", "C", "D", "F"}


def test_invalid_values_are_counted_not_hidden() -> None:
    from platform_core.landing import SheetPayload

    sheet = SheetPayload(
        name="bad_amounts",
        columns=["qty"],
        rows=[["1"], ["2"], ["3"], ["oops"], ["5"]],
    )
    result = profile_sheet(sheet)
    quantity = result.columns[0]
    assert quantity.inferred_type == "integer"
    assert quantity.invalid_count == 1
    assert any("do not parse as integer" in warning for warning in result.warnings)


def test_ambiguous_dates_are_flagged_not_guessed() -> None:
    from platform_core.landing import SheetPayload

    # Every day field <= 12: there is no evidence which field is the day.
    sheet = SheetPayload(name="amb", columns=["when"], rows=[["1/2/2020"], ["3/4/2020"], ["5/6/2020"]])
    result = profile_sheet(sheet)
    when = result.columns[0]
    assert when.inferred_type == "date"
    assert when.date_ambiguous is True
    assert any("ambiguous" in warning for warning in result.warnings)


# ------------------------------------------------------------------------------------ PII
@pytest.mark.parametrize(
    ("column", "values", "expected"),
    [
        ("email", ["a@b.com", "c@d.org"], "email"),
        ("contact_mail", ["x@y.io", "z@w.dev"], "email"),
        ("phone", ["+1 555 010 9999", "(11) 98765-4321", "11 98765-4321"], "phone"),
        ("mobile", ["555-0101", "555-0102"], "phone"),
        ("cpf", ["123.456.789-01", "987.654.321-00"], "national_id"),
        ("full_name", ["Ana Silva", "Bruno Costa"], "person_name"),
        ("zip_code", ["01001", "10002"], "address"),
    ],
)
def test_pii_classifier_positives(column: str, values: list[str], expected: str) -> None:
    finding = classify_pii(column, values)
    assert finding is not None, f"{column} should be personal data"
    assert finding.kind == expected


@pytest.mark.parametrize(
    ("column", "values"),
    [
        ("Invoice ID", ["750-67-8428", "226-31-3081"]),  # an identifier, not a phone
        ("PhoneService", ["Yes", "No"]),  # a boolean flag, not a phone
        ("product_name", ["Widget", "Gadget"]),  # a business label, not a person
        ("company_name", ["Acme Ltd", "Globex"]),
        ("Quantity", ["1", "2", "3"]),
        ("Total", ["12.5", "3.2"]),
        ("notes", ["hello world", "some free text"]),
        ("signup_date", ["2024-01-01", "2024-01-02"]),  # an ISO date, not a phone
    ],
)
def test_pii_classifier_negatives(column: str, values: list[str]) -> None:
    """A false positive hides a legitimate column; these must NOT be flagged."""
    assert classify_pii(column, values) is None


# ------------------------------------------------------------------------------------ inference
def test_roles_and_keys_on_the_real_datasets(supermarket_csv: Path, telco_csv: Path) -> None:
    sales_profile = profile_sheet(_parse_csv(supermarket_csv.read_bytes(), name="sales"))
    sales = infer.infer_dataset("sales", sales_profile)
    roles = {role.column: role.role for role in sales.roles}
    assert roles["Date"] == "date"
    assert roles["Total"] == "amount"
    assert roles["Quantity"] == "quantity"
    assert roles["Product line"] == "category"
    assert roles["Payment"] == "category"
    assert sales.keys and sales.keys[0].column == "Invoice ID"

    churn_profile = profile_sheet(_parse_csv(telco_csv.read_bytes(), name="churn"))
    churn = infer.infer_dataset("churn", churn_profile)
    churn_roles = {role.column: role.role for role in churn.roles}
    # MonthlyCharges is a price, not a date; PaymentMethod is a category, not an amount.
    assert churn_roles["MonthlyCharges"] == "amount"
    assert churn_roles["PaymentMethod"] == "category"
    assert churn_roles["Churn"] == "flag"
    assert churn.keys and churn.keys[0].column == "customerID"


def test_relationship_detection_finds_the_real_foreign_key(airport_csv: Path, flight_csv: Path) -> None:
    airports = _parse_csv(airport_csv.read_bytes(), name="airports")
    flights = _parse_csv(flight_csv.read_bytes(), name="flights")
    tables = {"airports": airports.rows, "flights": flights.rows}
    columns = {"airports": airports.columns, "flights": flights.columns}
    profiles = {"airports": profile_sheet(airports), "flights": profile_sheet(flights)}
    relationships = infer.infer_relationships(tables, columns, profiles=profiles)
    pairs = {(r.child_table, r.child_column, r.parent_table, r.parent_column) for r in relationships}
    assert ("flights", "airport1", "airports", "iata") in pairs
    assert ("flights", "airport2", "airports", "iata") in pairs
    match = next(r for r in relationships if r.child_column == "airport1" and r.parent_column == "iata")
    assert match.overlap >= 0.8
    assert match.cardinality == "many-to-one"


def test_relationship_detection_finds_nothing_between_unrelated_files(supermarket_csv: Path, telco_csv: Path) -> None:
    sales = _parse_csv(supermarket_csv.read_bytes(), name="sales")
    churn = _parse_csv(telco_csv.read_bytes(), name="churn")
    tables = {"sales": sales.rows, "churn": churn.rows}
    columns = {"sales": sales.columns, "churn": churn.columns}
    relationships = infer.infer_relationships(tables, columns)
    # The two datasets share no joinable key; any hit would be a false positive.
    pairs = {(r.child_table, r.parent_column) for r in relationships}
    assert not any(child == "sales" and parent.startswith("customerID") for child, parent in pairs)
    unrelated = [r for r in relationships if {r.child_table, r.parent_table} == {"sales", "churn"}]
    assert unrelated == []


# ------------------------------------------------------------------------------------ catalogue
def test_draft_requires_confirmation_and_publish_gate_lists_what_is_pending(tmp_path: Path, supermarket_csv: Path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    landing = land_file(workspace, supermarket_csv)
    sheet = landing.sheets[0]
    catalogue = Catalogue.load(workspace)
    entry = draft_from_landing(
        catalogue, landing, sheet, profile_sheet(sheet), name="sales", created_by="owner"
    )
    assert entry.status == "draft"
    pending = {(p.kind, p.column) for p in critical_unconfirmed(entry)}
    assert ("role", "Date") in pending
    assert ("primary_key", "Invoice ID") in pending

    confirm_role(entry, "Date", "date", by="owner")
    confirm_primary_key(entry, "Invoice ID", by="owner")
    assert critical_unconfirmed(entry) == []
    assert entry.column("Date").role_confirmed_by == "owner"
    assert entry.primary_key_confirmed_by == "owner"


def test_confirmations_need_an_actor_and_record_who(tmp_path: Path) -> None:
    from platform_core.landing import SheetPayload

    sheet = SheetPayload(name="x", columns=["Date"], rows=[["2024-01-01"], ["2024-01-02"]])
    entry = semantic.build_entry(
        dataset_name="x",
        source_file="x.csv",
        source_sha256="abc",
        sheet=sheet,
        profile=profile_sheet(sheet),
    )
    with pytest.raises(semantic.CatalogueError):
        confirm_role(entry, "Date", "date", by="")
    with pytest.raises(semantic.CatalogueError):
        semantic.confirm_canonical(entry, "Date", "not_a_concept", by="owner")
    with pytest.raises(semantic.CatalogueError):
        confirm_primary_key(entry, "NoSuchColumn", by="owner")
