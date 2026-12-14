"""Shared pytest fixtures.

The suite is split in two speeds:

* **fast** (default): pure-logic tests plus synthetic-fixture tests — no network, no full dataset.
  Synthetic files are generated into the isolated test tree and only exercise *code paths*.
* **lakehouse** (``-m lakehouse``): asserts against the *real* landed bronze artefacts; skipped
  automatically when ``data/lakehouse/bronze`` is absent, so a fresh clone never fails.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import duckdb
import pytest

from src import db
from src.config import REPO_ROOT, Settings, get_settings
from src.contracts import DATASETS, DatasetSpec
from tests._fixture_data import SYNTHETIC_ROWS, write_synthetic_csvs

REAL_BRONZE = REPO_ROOT / "data" / "lakehouse" / "bronze"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "lakehouse: needs the real landed bronze data")


# Fixtures for the real company datasets live in a helper module rather than in this file, because
# they are used by one suite (tenant isolation) and would otherwise be imported by every test run.
pytest_plugins = ["tests._company_data"]


@pytest.fixture()
def test_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """A fully isolated Settings tree under ``tmp_path`` (no shared state between tests)."""
    monkeypatch.setenv("MERIDIAN_ENV", "test")
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    monkeypatch.setenv("MERIDIAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MERIDIAN_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MERIDIAN_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MERIDIAN_DUCKDB_PATH", str(tmp_path / "data" / "lakehouse" / "test.duckdb"))
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    settings = get_settings(env_override="test")
    # The per-test tmp tree is what isolation needs; paths stay under tmp_path.
    settings = replace(
        settings,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        lakehouse_dir=tmp_path / "data" / "lakehouse",
        bronze_dir=tmp_path / "data" / "lakehouse" / "bronze",
        silver_dir=tmp_path / "data" / "lakehouse" / "silver",
        gold_dir=tmp_path / "data" / "lakehouse" / "gold",
        metadata_dir=tmp_path / "data" / "metadata",
        reports_dir=tmp_path / "reports",
        figures_dir=tmp_path / "reports" / "figures",
        logs_dir=tmp_path / "logs",
        duckdb_path=tmp_path / "data" / "lakehouse" / "test.duckdb",
    )
    settings.ensure_dirs()
    return settings


@pytest.fixture()
def conn(test_settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
    """An initialised DuckDB connection on the isolated test database."""
    connection = db.connect(settings=test_settings)
    try:
        yield connection
    finally:
        connection.close()


def _drop_row_floor(spec: DatasetSpec) -> DatasetSpec:
    """Reuse the real contract but relax the row floor (synthetic files are tiny)."""
    return replace(spec, min_rows=1)


@pytest.fixture()
def synthetic_raw(test_settings: Settings) -> Path:
    """Contract-valid CSVs for all nine datasets, written into the isolated ``raw_dir``."""
    return write_synthetic_csvs(test_settings.raw_dir)


@pytest.fixture()
def patched_min_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lower the row floors so synthetic files pass the volume checks."""
    from ingest import load_raw
    from src import contracts, quality

    relaxed = tuple(_drop_row_floor(s) for s in contracts.DATASETS)
    monkeypatch.setattr(contracts, "DATASETS", relaxed)
    monkeypatch.setattr(contracts, "DATASETS_BY_NAME", {s.name: s for s in relaxed})
    monkeypatch.setattr(load_raw, "DATASETS", relaxed)
    monkeypatch.setattr(quality, "DATASETS", relaxed)


@pytest.fixture(autouse=True)
def _release_streamlit_connections():
    """Close any read-only handle a page test opened through ``app.ui``.

    DuckDB permits many readers *or* one writer on a file, never both at once, and a read-only handle
    that outlives its test blocks the lakehouse writer with "different configuration". Streamlit's
    AppTest caches the connection per script run, so without this the GenAI page tests silently break
    whichever suite runs after them — a failure that depends on test order is the worst kind.
    """
    yield
    from app import ui

    ui.release_cached_connections()


@pytest.fixture()
def demo_warehouse() -> None:
    """Skip when the Olist lakehouse is absent (a fresh clone, or CI before the e2e job).

    The platform tests that assert *demo parity* need the real warehouse; the isolation and auth
    tests do not, and use their own throwaway workspaces. Skipping with a reason keeps a fresh clone's
    suite honest instead of red for a reason unrelated to the change.
    """
    from src.config import get_settings

    path = get_settings().duckdb_path
    if not path.is_file():
        pytest.skip(f"no lakehouse at {path} — run `python -m src.run_pipeline ingest && dbt`")


@pytest.fixture(scope="session")
def real_bronze_available() -> bool:
    """True when the real lakehouse is present on this machine."""
    return REAL_BRONZE.is_dir() and any(REAL_BRONZE.glob("*.parquet"))


@pytest.fixture()
def manifest_snapshot(tmp_path: Path) -> Path:
    """Copy of the real ingestion summary, for lakehouse-marked tests."""
    source = REPO_ROOT / "reports" / "ingestion_summary.json"
    target = tmp_path / "ingestion_summary.json"
    if source.is_file():
        shutil.copy2(source, target)
        return target
    target.write_text(json.dumps({}), encoding="utf-8")
    return target


__all__ = ["DATASETS", "REAL_BRONZE", "SYNTHETIC_ROWS"]
