"""Fixture loading for the multi-workspace tests.

Two company datasets, both **real** and both structurally unlike Olist, fetched from
``plotly/datasets`` through the GitHub API (the only network host this sandbox can reach; the raw CDN
is not resolvable). Each test run reads a small file once and caches it under ``data/_test/_fixtures``.

Why bother: an isolation test against two copies of the same schema proves very little. These two have
different columns, different row counts, different business vocabulary (a supermarket chain in Myanmar
vs a telecom churn table), so a query that "works" against the wrong workspace is visibly wrong.

* ``supermarket_Sales.csv`` — 1,000 rows, 17 columns: ``Invoice ID``, ``Branch``, ``City``,
  ``Customer type``, ``Product line``, ``Unit price``, ``Quantity``, ``Total``, ``Cost of goods sold``,
  ``Gross income``, ``Date``, ``Payment`` …
* ``telco-customer-churn-by-IBM.csv`` — 7,043 rows, 21 columns: ``customerID``, ``tenure``,
  ``Contract``, ``MonthlyCharges``, ``Churn`` …

If the network is unavailable the tests that need a real file **skip with a clear reason** rather than
inventing data — a skipped isolation test is honest, a synthetic one is not.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = "plotly/datasets"

DATASETS = {
    "supermarket": {
        "path": "supermarket_Sales.csv",
        "filename": "supermarket_sales.csv",
        "rows": 1000,
        "key_columns": ["Branch", "Product line", "Total", "Quantity", "Date"],
    },
    "telco": {
        "path": "telco-customer-churn-by-IBM.csv",
        "filename": "telco_churn.csv",
        "rows": 7043,
        "key_columns": ["customerID", "tenure", "Contract", "MonthlyCharges", "Churn"],
    },
    # Phase 8: real Excel workbook (three sheets, one with a different column count) and a real
    # related pair (airport traffic + flight paths) whose shared key is the IATA code.
    "supermarket_xlsx": {
        "path": "supermarket_sales.xlsx",
        "filename": "supermarket_sales.xlsx",
        "rows": 1000,
        "key_columns": ["Invoice ID", "Total", "Date"],
    },
    "airports": {
        "path": "2011_february_us_airport_traffic.csv",
        "filename": "airports.csv",
        "rows": 221,
        "key_columns": ["iata", "city", "cnt"],
    },
    "flights": {
        "path": "2011_february_aa_flight_paths.csv",
        "filename": "flights.csv",
        "rows": 178,
        "key_columns": ["airport1", "airport2", "cnt"],
    },
}


def _fixture_dir() -> Path:
    from src.config import get_settings

    directory = get_settings().data_dir / "_fixtures"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _https_api_bytes(dataset_path: str) -> bytes:
    """Fetch one file's bytes straight from the GitHub contents API over HTTPS.

    This is the path that works on a normal machine and on a CI runner: the host is reachable and no
    local ``gh`` CLI is required. ``GITHUB_TOKEN`` (present on GitHub Actions) is sent when set, which
    lifts the anonymous rate limit; the datasets are public, so its absence is not an error.
    """
    import urllib.error
    import urllib.request

    url = f"https://api.github.com/repos/{REPO}/contents/{dataset_path}"
    headers = {"Accept": "application/vnd.github.raw", "User-Agent": "meridian-tests"}
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as exc:  # pragma: no cover - network
        raise RuntimeError(f"HTTP {exc.code} from {url}") from exc


def _gh_api_bytes(dataset_path: str) -> bytes:
    """Fetch one file's bytes through the ``gh`` CLI.

    Kept as the fallback for environments where the HTTPS host is unreachable but the CLI is
    authenticated (this is the case in the sandbox the tests were written in, where
    ``api.github.com`` is not resolvable but ``gh api`` works).
    """
    result = subprocess.run(
        ["gh", "api", "-H", "Accept: application/vnd.github.raw", f"repos/{REPO}/contents/{dataset_path}"],
        capture_output=True,
        check=False,
        timeout=90,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", "ignore")[:300])
    return result.stdout


def _download_bytes(dataset_path: str) -> bytes:
    """Try HTTPS first (CI, ordinary machines), then the ``gh`` CLI (sandboxed networks)."""
    errors: list[str] = []
    for fetcher in (_https_api_bytes, _gh_api_bytes):
        try:
            return fetcher(dataset_path)
        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
            errors.append(f"{fetcher.__name__}: {exc}")
    raise RuntimeError("; ".join(errors)[:600])


def fetch_dataset(name: str) -> Path:
    """Return a local path to the named real dataset, downloading it once."""
    spec = DATASETS[name]
    target = _fixture_dir() / spec["filename"]
    if target.is_file() and target.stat().st_size > 0:
        return target
    if os.getenv("MERIDIAN_OFFLINE_TESTS", "").strip() == "1":
        pytest.skip("MERIDIAN_OFFLINE_TESTS=1: real fixture data not fetched")
    try:
        payload = _download_bytes(spec["path"])
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:  # pragma: no cover - network
        pytest.skip(f"could not fetch {spec['path']} from {REPO}: {exc}")
    target.write_bytes(payload)
    return target


@pytest.fixture(scope="session")
def supermarket_csv() -> Path:
    return fetch_dataset("supermarket")


@pytest.fixture(scope="session")
def telco_csv() -> Path:
    return fetch_dataset("telco")


@pytest.fixture(scope="session")
def supermarket_xlsx() -> Path:
    return fetch_dataset("supermarket_xlsx")


@pytest.fixture(scope="session")
def airport_csv() -> Path:
    return fetch_dataset("airports")


@pytest.fixture(scope="session")
def flight_csv() -> Path:
    return fetch_dataset("flights")


#: Fixtures live in a non-test module, so they are registered as a plugin by conftest.py.
company_data_fixtures = [supermarket_csv, telco_csv, supermarket_xlsx, airport_csv, flight_csv]


def load_into_workspace(workspace, csv_path: Path, table: str) -> int:
    """Load a CSV into a workspace warehouse verbatim and return the row count.

    This is a *test fixture helper*, not the Phase-8 onboarding path: no type inference, no quality
    scoring, no confirmations — just ``read_csv_auto`` into ``main_gold`` so the isolation tests have
    two genuinely different warehouses to attack. Column names are preserved exactly as published.
    """
    # A plain DuckDB connection, not ``workspace.connect()``: the fixture loader *is* the trusted
    # bootstrap (it stands in for Phase 8's onboarding writer), and the hardened analytics connection
    # deliberately disables file scanning. Opening the file directly keeps the loader honest about
    # being outside the analytics path — if a test ever used this helper to read another tenant, the
    # isolation tests below would still catch it at the guard, the ATTACH and the RBAC layers.
    import duckdb

    connection = duckdb.connect(str(workspace.warehouse_path))
    try:
        connection.execute("CREATE SCHEMA IF NOT EXISTS main_gold")
        connection.execute(
            # as_posix(): backslashes in a Windows path are escape characters inside a SQL string
            # literal; forward slashes resolve on both platforms.
            f"CREATE OR REPLACE TABLE main_gold.{table} AS SELECT * FROM read_csv_auto('{csv_path.as_posix()}')"
        )
        return int(connection.execute(f"SELECT count(*) FROM main_gold.{table}").fetchone()[0])
    finally:
        connection.close()


def workspace_columns(workspace, table: str) -> list[str]:
    connection = workspace.connect()
    try:
        return [
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM duckdb_columns() WHERE table_name = ? ORDER BY column_index",
                [table],
            ).fetchall()
        ]
    finally:
        connection.close()


def describe(workspace) -> dict:
    """A small JSON description of a workspace, used to record evidence in reports/.

    The warehouse is reported as its path *relative to the workspace directory* rather than the
    absolute path. The evidence file is committed, and an absolute path under pytest's
    ``/tmp/pytest-of-<user>/pytest-N`` changes on every run — which would leave the working tree
    dirty after every test run for no informational gain.
    """
    connection = workspace.connect()
    try:
        tables = {
            row[0]: int(connection.execute(f"SELECT count(*) FROM main_gold.{row[0]}").fetchone()[0])
            for row in connection.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_gold'"
            ).fetchall()
        }
    finally:
        connection.close()
    warehouse = workspace.warehouse_path
    try:
        warehouse = warehouse.relative_to(workspace.warehouse_path.parent.parent)
    except ValueError:  # pragma: no cover - defensive: an unexpected layout falls back to the name
        warehouse = warehouse.name
    return {"workspace": workspace.slug, "warehouse": warehouse.as_posix(), "tables": tables}


def dump(payload: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # newline="\n": the evidence file is committed; Windows' default text translation would write
    # CRLF and leave the working tree dirty after every local test run.
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(payload, indent=2))


__all__ = [
    "DATASETS",
    "describe",
    "dump",
    "fetch_dataset",
    "load_into_workspace",
    "workspace_columns",
]
