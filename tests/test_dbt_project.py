"""End-to-end dbt test on a *scratch* project and database.

Why a separate project: DuckDB allows one writer, so this test builds its own copy of the dbt
project inside ``tmp_path`` against a throw-away database. That makes it safe to run in CI next
to other tests, and it exercises the real acceptance criterion ("dbt build is fully green") on
real Olist data whenever ``data/raw`` is present, or on contract-valid synthetic data otherwise.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import duckdb
import pytest

from ingest.load_raw import ingest_all
from src.config import REPO_ROOT, get_settings
from tests._fixture_data import write_synthetic_csvs

pytestmark = [pytest.mark.slow]

PROJECT = REPO_ROOT / "dbt_project"
RAW_DIR = REPO_ROOT / "data" / "raw"
# Prefer whatever `dbt` is on PATH (CI installs it into the runner's environment); otherwise fall
# back to the project virtualenv, so `.venv/bin/python -m pytest` finds it without `source
# activate`. Skipping these tests silently would hide the only end-to-end proof that the SQL runs.
DBT = shutil.which("dbt") or str(REPO_ROOT / ".venv" / "bin" / "dbt")


def _copy_project(tmp_path: Path) -> Path:
    target = tmp_path / "dbt_project"
    shutil.copytree(
        PROJECT,
        target,
        ignore=shutil.ignore_patterns("target", "logs", "dbt_packages", "**/__pycache__"),
    )
    return target


@pytest.fixture(scope="module")
def scratch_environment(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """A scratch data tree + dbt project + database, ingested with whichever raw data exists."""
    if not Path(DBT).is_file():
        pytest.skip(f"dbt executable not found at {DBT} (pip install -r requirements-dev.txt)")
    root = tmp_path_factory.mktemp("dbt_e2e")
    raw = root / "data" / "raw"
    real_data = RAW_DIR.is_dir() and any(RAW_DIR.glob("*.csv"))
    if real_data:
        shutil.copytree(RAW_DIR, raw)
    else:
        # CI without Kaggle secrets still proves every model compiles and runs. The fixture is
        # contract-valid but deliberately tiny (3 rows), and the row floors in src/contracts.py
        # exist precisely to reject a file that small — so they are relaxed for this ingest only,
        # exactly as tests/conftest.py:patched_min_rows does for the unit tests. The floors
        # themselves stay covered by tests/test_ingestion.py against a truncated real file.
        write_synthetic_csvs(raw)
    settings = get_settings()
    from dataclasses import replace

    settings = replace(
        settings,
        data_dir=root / "data",
        raw_dir=raw,
        lakehouse_dir=root / "data" / "lakehouse",
        bronze_dir=root / "data" / "lakehouse" / "bronze",
        silver_dir=root / "data" / "lakehouse" / "silver",
        gold_dir=root / "data" / "lakehouse" / "gold",
        metadata_dir=root / "data" / "metadata",
        duckdb_path=root / "data" / "lakehouse" / "meridian.duckdb",
        dbt_project_dir=_copy_project(root),
    )
    settings.ensure_dirs()
    settings.ensure_dbt_profile()  # profiles.yml is gitignored; seed it from profiles.yml.ci
    if real_data:
        summary = ingest_all(settings=settings, run_id="dbt-e2e-ingest", force=True)
    else:
        from dataclasses import replace as _replace

        from ingest import load_raw
        from src import contracts

        relaxed = tuple(_replace(spec, min_rows=1) for spec in contracts.DATASETS)
        saved = (contracts.DATASETS, contracts.DATASETS_BY_NAME, load_raw.DATASETS)
        contracts.DATASETS = relaxed
        contracts.DATASETS_BY_NAME = {spec.name: spec for spec in relaxed}
        load_raw.DATASETS = relaxed
        try:
            summary = ingest_all(settings=settings, run_id="dbt-e2e-ingest", force=True)
        finally:
            contracts.DATASETS, contracts.DATASETS_BY_NAME, load_raw.DATASETS = saved
    assert summary.ok, [o.message for o in summary.failed]
    return {"root": root, "settings": settings, "project": settings.dbt_project_dir}


def _run_dbt(project: Path, db_path: Path, *args: str) -> tuple[int, str]:
    import os
    import subprocess

    # Serial threads: dbt-duckdb with concurrent threads shares one DuckDB handle, and a
    # threaded build intermittently aborts (SIGSEGV) after the incremental models run. A serial
    # build is slower (75s for the full graph) but deterministic — the property CI needs.
    env = {**os.environ, "MERIDIAN_DUCKDB_PATH": str(db_path), "DBT_THREADS": "1"}
    completed = subprocess.run(
        [str(DBT), *args, "--profiles-dir", str(project), "--project-dir", str(project)],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


def test_dbt_build_succeeds(scratch_environment: dict[str, Path]) -> None:
    """`dbt build` runs models + schema tests + custom business tests in one pass."""
    code, output = _run_dbt(scratch_environment["project"], scratch_environment["settings"].duckdb_path, "build")
    assert code == 0, output[-4000:]
    assert "Completed successfully" in output
    tail = output.strip().splitlines()[-1]
    assert "ERROR=0" in tail, tail


def test_dbt_build_is_idempotent(scratch_environment: dict[str, Path]) -> None:
    """Second build must not change row counts (incremental delete+insert on the facts)."""
    db_path = scratch_environment["settings"].duckdb_path
    build = lambda: _run_dbt(scratch_environment["project"], db_path, "build")  # noqa: E731
    code, output = build()
    assert code == 0, output[-2000:]

    def counts() -> dict[str, int]:
        conn = duckdb.connect(str(db_path), read_only=True)
        try:
            return {
                t: conn.execute(f"SELECT count(*) FROM main_gold.{t}").fetchone()[0]
                for t in ("fact_orders", "fact_order_items", "dim_customer")
            }
        finally:
            conn.close()

    before = counts()
    code, output = build()
    assert code == 0, output[-2000:]
    assert counts() == before


def test_dbt_tests_fail_loudly_on_a_broken_model(scratch_environment: dict[str, Path]) -> None:
    """Sabotage a unit-value test: the build must go red, not warn.

    This is the guard that keeps the quality gate honest — a test suite that cannot fail is
    documentation, not a control (see DECISIONS 0022).
    """
    project: Path = scratch_environment["project"]
    model = project / "models" / "gold" / "dim_geography.sql"
    original = model.read_text(encoding="utf-8")
    try:
        # Add a duplicate state row: unique(state_code) must fail.
        model.write_text(
            original.rstrip() + "\nunion all select * from (" + original.rstrip().rstrip(";") + ") limit 1\n",
            encoding="utf-8",
        )
        code, output = _run_dbt(project, scratch_environment["settings"].duckdb_path, "build", "--select", "dim_geography")
        assert code != 0, "a broken model must fail the build"
        assert "FAIL" in output or "Unique" in output or "unique" in output.lower()
    finally:
        model.write_text(original, encoding="utf-8")
