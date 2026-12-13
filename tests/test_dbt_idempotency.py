"""Acceptance: `dbt build` is idempotent — including the incremental facts.

Kept in its own module because it needs an exclusive (write) lock on the DuckDB file; the
read-only module fixture used by the other lakehouse tests would block it (a real DuckDB
constraint worth knowing: one writer or many readers, never both).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import duckdb
import pytest

from src.config import REPO_ROOT

pytestmark = [pytest.mark.lakehouse, pytest.mark.slow]

DB = REPO_ROOT / "data" / "lakehouse" / "meridian.duckdb"
# Same resolution as tests/test_dbt_project.py: PATH first (CI), project virtualenv second.
DBT_BIN = shutil.which("dbt") or str(REPO_ROOT / ".venv" / "bin" / "dbt")
GOLD = "main_gold"


def _counts() -> dict[str, int]:
    conn = duckdb.connect(str(DB), read_only=True)
    try:
        return {
            table: conn.execute(f"SELECT count(*) FROM {GOLD}.{table}").fetchone()[0]
            for table in ("fact_orders", "fact_order_items", "dim_customer", "dim_date")
        }
    finally:
        conn.close()


def test_running_dbt_twice_does_not_duplicate_rows() -> None:
    if not DB.is_file():
        pytest.skip("lakehouse not built — run `python -m src.run_pipeline dbt`")
    dbt = DBT_BIN
    if not Path(dbt).is_file():
        pytest.skip(f"dbt executable not found at {dbt}")
    project = REPO_ROOT / "dbt_project"
    try:
        before = _counts()
    except duckdb.Error as exc:  # pragma: no cover - gold not built yet
        pytest.skip(f"gold not queryable: {exc}")

    result = subprocess.run(
        [str(dbt), "build", "--profiles-dir", str(project), "--select", "fact_orders fact_order_items"],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]

    after = _counts()
    assert after == before, f"row counts changed on a re-run: {before} -> {after}"


def test_full_refresh_reproduces_identical_row_counts() -> None:
    """A --full-refresh must land on exactly the same rows: no drift, no duplicates."""
    if not DB.is_file():
        pytest.skip("lakehouse not built")
    dbt = DBT_BIN
    if not Path(dbt).is_file():
        pytest.skip(f"dbt executable not found at {dbt}")
    project = REPO_ROOT / "dbt_project"
    before = _counts()
    result = subprocess.run(
        [
            str(dbt), "build", "--profiles-dir", str(project), "--full-refresh",
            "--select", "fact_orders fact_order_items",
        ],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
    assert _counts() == before
