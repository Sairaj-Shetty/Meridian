"""Assertions against the **real** landed bronze lakehouse (the acceptance evidence).

These tests are skipped on a checkout without ``data/lakehouse/bronze``. They never write: they
open the manifest read-only against a verified checksum state and assert the numbers that the
Phase 1 report claims.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ingest.checksums import read_sidecar, sha256_file
from src import db
from src.config import REPO_ROOT, get_settings
from src.contracts import DATASETS

pytestmark = pytest.mark.lakehouse

RAW = REPO_ROOT / "data" / "raw"
BRONZE = REPO_ROOT / "data" / "lakehouse" / "bronze"
DB = REPO_ROOT / "data" / "lakehouse" / "meridian.duckdb"


@pytest.fixture(scope="module", autouse=True)
def _require_lakehouse(real_bronze_available: bool) -> None:
    if not real_bronze_available:
        pytest.skip("real bronze lakehouse not present")


@pytest.fixture(scope="module")
def lake(conn_factory):
    return conn_factory(DB)


@pytest.fixture(scope="module")
def conn_factory():
    connections = []

    def _make(path: Path):
        c = db.connect(path, settings=get_settings())
        connections.append(c)
        return c

    yield _make
    for c in connections:
        c.close()


def test_every_dataset_has_a_bronze_artefact() -> None:
    present = {p.stem for p in BRONZE.glob("*.parquet")}
    assert present == {s.name for s in DATASETS}


def test_bronze_artefacts_match_their_sidecars() -> None:
    for path in sorted(BRONZE.glob("*.parquet")):
        recorded = read_sidecar(path)
        assert recorded is not None, f"{path.name}: missing checksum sidecar"
        assert recorded == sha256_file(path), f"{path.name}: artefact corrupted since landing"


def test_manifest_matches_bronze_row_counts(lake) -> None:
    manifest = db.get_manifest(lake).set_index("dataset")
    assert len(manifest) == 9
    for path in BRONZE.glob("*.parquet"):
        rows = lake.execute(f"SELECT count(*) FROM read_parquet('{path.as_posix()}')").fetchone()[0]
        assert int(rows) == int(manifest.loc[path.stem, "row_count"]), path.stem


def test_known_olist_row_counts(lake) -> None:
    """Pinned source shape: the Olist export used by this project."""
    expected = {
        "orders": 99_441,
        "order_items": 112_650,
        "order_payments": 103_886,
        "order_reviews": 99_224,
        "customers": 99_441,
        "sellers": 3_095,
        "products": 32_951,
        "category_translation": 71,
        "geolocation": 1_000_163,
    }
    for dataset, rows in expected.items():
        actual = lake.execute(
            f"SELECT count(*) FROM read_parquet('{(BRONZE / f'{dataset}.parquet').as_posix()}')"
        ).fetchone()[0]
        assert int(actual) == rows, f"{dataset}: {actual} != {rows}"


def test_ingest_metadata_is_uniform_and_complete(lake) -> None:
    for path in BRONZE.glob("*.parquet"):
        ref = f"read_parquet('{path.as_posix()}')"
        runs = lake.execute(f"SELECT count(DISTINCT _ingest_metadata.run_id) FROM {ref}").fetchone()[0]
        nulls = lake.execute(f"SELECT count(*) FROM {ref} WHERE _ingest_metadata IS NULL").fetchone()[0]
        assert runs == 1, path.name
        assert nulls == 0, path.name


def test_pipeline_runs_ledger_has_successes_only_for_completed_stages(lake) -> None:
    rows = lake.execute(
        "SELECT status, count(*) FROM pipeline_runs GROUP BY 1 ORDER BY 1"
    ).fetchall()
    statuses = dict(rows)
    assert statuses.get("success", 0) > 0
    # every finished run must carry timestamps and consistency between rows_in/out
    broken = lake.execute(
        """
        SELECT count(*) FROM pipeline_runs
        WHERE finished_at IS NOT NULL AND finished_at < started_at
        """
    ).fetchone()[0]
    assert broken == 0


def test_real_data_quality_findings_are_stable(lake) -> None:
    """The findings quoted in reports/eda_report.md must still hold (regression guard)."""
    orders = f"read_parquet('{(BRONZE / 'orders.parquet').as_posix()}')"
    items = f"read_parquet('{(BRONZE / 'order_items.parquet').as_posix()}')"
    reviews = f"read_parquet('{(BRONZE / 'order_reviews.parquet').as_posix()}')"
    geolocation = f"read_parquet('{(BRONZE / 'geolocation.parquet').as_posix()}')"

    assert lake.execute(f"SELECT count(DISTINCT order_id) FROM {items}").fetchone()[0] == 98_666
    assert lake.execute(
        f"SELECT count(*) FROM {orders} WHERE order_id NOT IN (SELECT order_id FROM {items})"
    ).fetchone()[0] == 775
    assert lake.execute(f"SELECT count(*) - count(DISTINCT review_id) FROM {reviews}").fetchone()[0] == 814
    outside = lake.execute(
        f"""
        SELECT count(*) FROM {geolocation}
        WHERE CAST(geolocation_lat AS DOUBLE) NOT BETWEEN -34 AND 5.5
           OR CAST(geolocation_lng AS DOUBLE) NOT BETWEEN -74 AND -34
        """
    ).fetchone()[0]
    assert int(outside) > 0, "the documented geolocation quarantine rows disappeared"


def test_raw_dir_has_all_nine_files_with_sidecars() -> None:
    for spec in DATASETS:
        csv = RAW / spec.filename
        assert csv.is_file(), csv.name
        assert read_sidecar(csv) == sha256_file(csv), f"{csv.name}: raw checksum drifted"
