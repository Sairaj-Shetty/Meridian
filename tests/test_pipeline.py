"""CLI and orchestration tests: argument parsing, exit codes, report writing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.run_pipeline import build_parser, main

pytestmark = pytest.mark.usefixtures("patched_min_rows")


def test_parser_requires_a_command() -> None:
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([])
    args = parser.parse_args(["ingest", "--datasets", "orders", "--force-refresh"])
    assert args.command == "ingest" and args.datasets == ["orders"] and args.force_refresh


def test_ingest_command_writes_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synthetic_raw: Path
) -> None:
    monkeypatch.setenv("MERIDIAN_ENV", "test")
    monkeypatch.setenv("MERIDIAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MERIDIAN_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MERIDIAN_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MERIDIAN_DUCKDB_PATH", str(tmp_path / "data" / "lakehouse" / "cli.duckdb"))
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    # synthetic files live in the plan's default raw dir for this run
    monkeypatch.setenv("MERIDIAN_RAW_DIR", str(synthetic_raw))

    code = main(["ingest", "--run-id", "cli-run-0001"])
    assert code == 0
    summary = json.loads((tmp_path / "reports" / "ingestion_summary.json").read_text())
    assert summary["run_id"] == "cli-run-0001"
    assert len(summary["succeeded"]) == 9
    assert summary["rows_out"] == summary["rows_in"]


def test_ingest_returns_nonzero_when_contract_breached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synthetic_raw: Path
) -> None:
    monkeypatch.setenv("MERIDIAN_ENV", "test")
    monkeypatch.setenv("MERIDIAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MERIDIAN_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MERIDIAN_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MERIDIAN_DUCKDB_PATH", str(tmp_path / "data" / "lakehouse" / "cli.duckdb"))
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    monkeypatch.setenv("MERIDIAN_RAW_DIR", str(synthetic_raw))

    victim = synthetic_raw / "olist_order_items_dataset.csv"
    victim.write_text(victim.read_text(encoding="utf-8").replace("10.50", "-3.00", 1), encoding="utf-8")
    assert main(["ingest", "--run-id", "cli-run-bad", "--datasets", "order_items"]) == 1


def test_status_command_runs(capsys: pytest.CaptureFixture[str], test_settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_ENV", "test")
    monkeypatch.setenv("MERIDIAN_DUCKDB_PATH", str(test_settings.duckdb_path))
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "lakehouse:" in out and "runs=" in out


def test_ingestion_summary_helpers(synthetic_raw: Path, test_settings) -> None:
    from ingest.load_raw import ingest_all

    summary = ingest_all(settings=test_settings, run_id="summary-0001")
    assert summary.ok and summary.rows_in == summary.rows_out
    payload = summary.as_dict()
    assert payload["succeeded"] and not payload["failed"]
    assert {d["dataset"] for d in payload["datasets"]} == {
        "customers", "geolocation", "order_items", "order_payments", "order_reviews",
        "orders", "products", "sellers", "category_translation",
    }  # fmt: skip
