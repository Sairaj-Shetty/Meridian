"""Contract, config and checksum tests (fast; no lakehouse needed)."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest
from pandera import errors as pandera_errors

from ingest.checksums import (
    ChecksumError,
    ChecksumMismatchError,
    check_or_raise,
    read_sidecar,
    sha256_file,
    verify_manifest,
    write_sidecar,
)
from ingest.load_raw import read_parquet_bronze, to_bronze_frame, write_parquet_atomic
from src.config import ConfigError, get_settings
from src.contracts import (
    BRONZE_META_FIELDS,
    DATASETS,
    assert_volume_sane,
    count_declared_checks,
    get_spec,
    validate_bronze_metadata,
    validate_raw,
)
from tests._fixture_data import synthetic_value, write_synthetic_csvs


# --------------------------------------------------------------------------- registry
def test_registry_covers_all_nine_source_files() -> None:
    assert len(DATASETS) == 9
    names = {s.name for s in DATASETS}
    assert names == {
        "customers", "geolocation", "order_items", "order_payments", "order_reviews",
        "orders", "products", "sellers", "category_translation",
    }  # fmt: skip
    files = {s.filename for s in DATASETS}
    assert len(files) == 9 and all(f.endswith(".csv") for f in files)


def test_column_order_matches_real_csv_header_if_raw_available() -> None:
    """The contract column order must equal the source header (strict schema, order-insensitive)."""
    raw = Path("data/raw")
    if not raw.is_dir():
        pytest.skip("raw data not present (expected in a clean CI checkout)")
    for spec in DATASETS:
        header = pd.read_csv(raw / spec.filename, nrows=0, encoding=spec.encoding)
        assert list(header.columns) == spec.columns, f"{spec.name}: header drift"


# --------------------------------------------------------------------------- validation
def get_spec_all():
    """The registry as currently patched (row floors relaxed in synthetic tests)."""
    from src import contracts

    return contracts.DATASETS


def _frame(spec_name: str) -> pd.DataFrame:
    spec = get_spec(spec_name)
    return pd.DataFrame([{c: synthetic_value(spec, c, r) for c in spec.columns} for r in range(3)])


def test_valid_synthetic_frame_passes_every_dataset(patched_min_rows: None) -> None:
    for spec in get_spec_all():
        frame = _frame(spec.name)
        report = validate_raw(frame, spec)
        assert report.passed, f"{spec.name}: {report.message}"
        assert report.checks_total == count_declared_checks(spec.schema)
        assert report.checks_failed == 0 and report.pass_rate == 1.0


@pytest.mark.parametrize(
    ("dataset", "column", "value", "expected_rule"),
    [
        ("order_items", "price", "-5.00", "non_negative"),
        ("order_items", "order_id", "NOT-HEX", "hex32"),
        ("orders", "order_status", "teleported", "is_status"),
        ("orders", "order_purchase_timestamp", "17/10/2018", "timestamp"),
        ("customers", "customer_state", "XX", "is_uf"),
        ("customers", "customer_zip_code_prefix", "144", "zip5"),
        ("order_reviews", "review_score", "9", "score_1_5"),
        ("order_payments", "payment_type", "crypto", "is_payment_type"),
        ("products", "product_weight_g", "-1", "non_negative_or_empty"),
        ("sellers", "seller_state", "zz", "is_uf"),
    ],
)
def test_contract_rejects_bad_values(dataset: str, column: str, value: str, expected_rule: str) -> None:
    spec = get_spec(dataset)
    frame = _frame(dataset)
    frame.loc[1, column] = value
    report = validate_raw(frame, spec)
    assert not report.passed
    rules = " ".join(str(f) for f in report.failed_checks)
    assert expected_rule in rules or expected_rule in column, rules


def test_contract_reports_every_failure_not_just_the_first() -> None:
    spec = get_spec("order_items")
    frame = _frame("order_items")
    frame.loc[:, "price"] = "-1"
    frame.loc[:, "freight_value"] = "-1"
    report = validate_raw(frame, spec)
    assert report.checks_failed >= 2
    assert len(report.sample_failures) > 0


def test_strict_schema_rejects_extra_and_missing_columns() -> None:
    spec = get_spec("orders")
    extra = _frame("orders").assign(surprise_column="x")
    assert not validate_raw(extra, spec).passed
    missing = _frame("orders").drop(columns=["order_approved_at"])
    assert not validate_raw(missing, spec).passed


def test_duplicate_keys_are_rejected() -> None:
    spec = get_spec("order_items")
    frame = _frame("order_items")
    frame.loc[1, ["order_id", "order_item_id"]] = frame.loc[0, ["order_id", "order_item_id"]].values
    report = validate_raw(frame, spec)
    assert not report.passed
    assert "multiple_fields_uniqueness" in str(report.failed_checks)


def test_row_floor_guards_truncated_files() -> None:
    spec = get_spec("orders")
    report = validate_raw(_frame("orders"), spec)  # 3 rows vs a 90k floor
    assert not report.passed
    assert report.failed_checks[0]["rule"] == "row_floor"


def test_validate_raw_propagates_pandera_internal_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broken *check implementation* must raise, not masquerade as a data failure."""
    spec = get_spec("orders")

    def boom(df: pd.DataFrame, *_args: object, **_kwargs: object) -> pd.DataFrame:
        raise pandera_errors.SchemaDefinitionError("broken rule")

    monkeypatch.setattr(type(spec.schema), "validate", boom)
    with pytest.raises(pandera_errors.SchemaDefinitionError):
        validate_raw(_frame("orders"), spec)


# --------------------------------------------------------------------------- bronze metadata
def test_bronze_metadata_roundtrip(tmp_path: Path) -> None:
    spec = get_spec("orders")
    frame = _frame("orders")
    meta = {
        "run_id": "20260101T000000Z-abcdef",
        "source_file": spec.filename,
        "row_count": len(frame),
        "sha256": "a" * 64,
        "ingested_at": "2026-01-01T00:00:00Z",
        "source_dataset": "olistbr/brazilian-ecommerce",
        "source_rows": len(frame),
        "pipeline": "meridian.bronze_ingest",
    }
    bronze = to_bronze_frame(frame, meta)
    assert validate_bronze_metadata(bronze, expected_rows=len(frame)) == []
    target = tmp_path / "orders.parquet"
    write_parquet_atomic(bronze, target)
    back = read_parquet_bronze(target)
    struct = back["_ingest_metadata"].iloc[0]
    assert set(BRONZE_META_FIELDS) <= set(struct)
    assert struct["sha256"] == "a" * 64
    assert struct["row_count"] == len(frame)


def test_bronze_metadata_rejects_incomplete_struct() -> None:
    frame = _frame("sellers")
    broken = frame.assign(_ingest_metadata=[{"run_id": "x"}] * len(frame))
    problems = validate_bronze_metadata(broken, expected_rows=len(frame))
    assert problems and "missing fields" in problems[0]


def test_bronze_metadata_row_count_mismatch() -> None:
    spec = get_spec("sellers")
    frame = _frame("sellers")
    meta = {
        "run_id": "run-123456",
        "source_file": spec.filename,
        "row_count": 3,
        "sha256": "b" * 64,
        "ingested_at": "2026-01-01T00:00:00Z",
        "source_dataset": "olistbr/brazilian-ecommerce",
        "source_rows": 3,
        "pipeline": "meridian.bronze_ingest",
    }
    bronze = to_bronze_frame(frame, meta)
    assert validate_bronze_metadata(bronze, expected_rows=99)


# --------------------------------------------------------------------------- volume guard
def test_volume_guard() -> None:
    assert_volume_sane("orders", 100, None, 0.9)  # first load: no history
    assert_volume_sane("orders", 97, 100, 0.9)  # small shrink tolerated
    with pytest.raises(ValueError, match="volume guard"):
        assert_volume_sane("orders", 50, 100, 0.9)
    with pytest.raises(ValueError, match="empty"):
        assert_volume_sane("orders", 0, 100, 0.9)


# --------------------------------------------------------------------------- checksums
def test_checksum_sidecar_lifecycle(tmp_path: Path) -> None:
    f = tmp_path / "x.csv"
    f.write_bytes(b"a,b\n1,2\n")
    digest = sha256_file(f)
    assert len(digest) == 64
    write_sidecar(f, digest)
    assert read_sidecar(f) == digest
    result = check_or_raise(f)
    assert result.unchanged

    f.write_bytes(b"a,b\n1,3\n")
    with pytest.raises(ChecksumMismatchError, match="checksum mismatch"):
        check_or_raise(f)

    with pytest.raises(FileNotFoundError):
        sha256_file(tmp_path / "nope.csv")


def test_verify_manifest(tmp_path: Path) -> None:
    good = tmp_path / "good.csv"
    bad = tmp_path / "bad.csv"
    good.write_text("x\n1\n", encoding="utf-8")
    bad.write_text("y\n2\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"good.csv": sha256_file(good), "bad.csv": "0" * 64}), encoding="utf-8")
    ok, broken = verify_manifest(manifest)
    assert ok == ["good.csv"] and broken == ["bad.csv"]


def test_malformed_sidecar_is_an_error(tmp_path: Path) -> None:
    f = tmp_path / "x.csv"
    f.write_text("a\n", encoding="utf-8")
    (tmp_path / "x.csv.sha256").write_text("not-a-hash\n", encoding="utf-8")
    with pytest.raises(ChecksumError):
        read_sidecar(f)


# --------------------------------------------------------------------------- config
def test_invalid_env_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_ENV", "staging-ish")
    with pytest.raises(ConfigError, match="invalid"):
        get_settings()


def test_secrets_are_redacted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MERIDIAN_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "super-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "ai-secret")
    settings = get_settings(env_override="dev")
    rendered = json.dumps(settings.as_dict)
    assert "super-secret" not in rendered and "ai-secret" not in rendered
    assert settings.has_supabase


def test_manual_source_with_missing_files_is_explicit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    settings = get_settings(env_override="dev")
    from ingest.load_raw import SourceUnavailableError, ensure_raw_files

    with pytest.raises(SourceUnavailableError, match="missing raw files"):
        ensure_raw_files(DATASETS[:1], settings.raw_dir, settings=settings)


def test_synthetic_csvs_are_valid(tmp_path: Path, patched_min_rows: None) -> None:
    raw = write_synthetic_csvs(tmp_path / "raw")
    for spec in get_spec_all():
        frame = pd.read_csv(raw / spec.filename, dtype=str, keep_default_na=False, na_filter=False)
        report = validate_raw(frame, spec)
        assert report.passed, f"{spec.name}: {report.message}"
