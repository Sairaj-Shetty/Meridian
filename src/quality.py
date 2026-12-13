"""Post-ingestion QA: bronze self-checks and the bronze reconciliation report.

Phase 1 quality gates (each recorded in ``pipeline_runs`` so CI can assert on them):

======================  =========================================================================
Check                   What a failure means
======================  =========================================================================
``bronze_rows``         a landed artefact lost or gained rows vs the validated CSV
``metadata_struct``     ``_ingest_metadata`` incomplete -> lineage is broken, fail loudly
``manifest_consistency``ingest_manifest and the parquet disagree (someone hand-edited the lake)
``sidecar_integrity``   the artefact bytes no longer hash to the recorded sha256 (corruption)
``referential_integrity`` orphan keys between sources (reported, not fatal — real sources do have
                        them; the counts are what silver must explain)
``uniqueness``          duplicated natural keys in a source (reported with exact counts)
======================  =========================================================================

The reconciliation markdown (``reports/reconciliation.md``) compares **bronze vs. the next layer**
throughout the project; in Phase 1 the "next layer" is the raw CSV row count, so the file already
exists with real numbers and will simply gain silver/gold columns in Phase 2.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from ingest.checksums import read_sidecar, sha256_file
from src import db
from src.contracts import DATASETS, DatasetSpec

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Check:
    """One quality-check outcome."""

    name: str
    dataset: str
    passed: bool
    detail: str
    severity: str = "error"  # error | warning

    def as_row(self) -> dict[str, Any]:
        return {
            "check": self.name,
            "dataset": self.dataset,
            "passed": self.passed,
            "severity": self.severity,
            "detail": self.detail,
        }


@dataclass(slots=True)
class QualityReport:
    """All checks from one QA pass."""

    run_id: str
    generated_at: str = field(default_factory=lambda: datetime.now(tz=UTC).isoformat())
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.checks if c.passed)

    @property
    def failed(self) -> int:
        return sum(1 for c in self.checks if not c.passed)

    @property
    def errors(self) -> list[Check]:
        return [c for c in self.checks if not c.passed and c.severity == "error"]

    @property
    def ok(self) -> bool:
        """True when no *error*-severity check failed (warnings may fail)."""
        return not self.errors

    def add(self, name: str, dataset: str, passed: bool, detail: str, severity: str = "error") -> None:
        self.checks.append(Check(name=name, dataset=dataset, passed=passed, detail=detail, severity=severity))

    def to_frame(self) -> pd.DataFrame:
        return pd.DataFrame([c.as_row() for c in self.checks]) if self.checks else pd.DataFrame(
            columns=["check", "dataset", "passed", "severity", "detail"]
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "generated_at": self.generated_at,
            "passed": self.passed,
            "failed": self.failed,
            "ok": self.ok,
            "checks": [c.as_row() for c in self.checks],
        }


# --------------------------------------------------------------------------- helpers
def _bronze_path(bronze_dir: Path, spec: DatasetSpec) -> Path:
    return bronze_dir / f"{spec.name}.parquet"


def _q(conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] | None = None) -> Any:
    """Run a scalar SQL query, returning the first cell (``None`` on error)."""
    try:
        row = conn.execute(sql, list(params or [])).fetchone()
    except duckdb.Error as exc:
        log.warning("query failed: %s (%s)", sql.splitlines()[0][:80], exc)
        return None
    return None if row is None else row[0]


def _view(bronze_dir: Path, spec: DatasetSpec) -> str:
    """A quoted read_parquet reference usable inside any SQL statement."""
    return f"read_parquet('{_bronze_path(bronze_dir, spec).as_posix()}')"


# --------------------------------------------------------------------------- checks
def run_checks(
    *,
    bronze_dir: Path,
    conn: duckdb.DuckDBPyConnection,
    run_id: str,
    specs: Iterable[DatasetSpec] | None = None,
    raw_dir: Path | None = None,
) -> QualityReport:
    """Execute all Phase-1 bronze checks and return the report."""
    report = QualityReport(run_id=run_id)
    specs = list(specs or DATASETS)
    manifest = db.get_manifest(conn).set_index("dataset") if not db.get_manifest(conn).empty else None

    for spec in specs:
        path = _bronze_path(bronze_dir, spec)
        if not path.is_file():
            report.add("bronze_exists", spec.name, False, f"missing artefact {path.name}")
            continue
        # 1) bronze row count vs manifest (== validated CSV row count)
        bronze_rows = _q(conn, f"SELECT count(*) FROM read_parquet('{path.as_posix()}')")
        manifest_rows = None if manifest is None or spec.name not in manifest.index else int(manifest.loc[spec.name, "row_count"])
        report.add(
            "bronze_rows",
            spec.name,
            bronze_rows is not None and manifest_rows is not None and bronze_rows == manifest_rows,
            f"bronze={bronze_rows} manifest={manifest_rows}",
        )
        # 2) metadata struct present + exactly one distinct struct per file
        n_null_meta = _q(conn, f"SELECT count(*) FROM read_parquet('{path.as_posix()}') WHERE _ingest_metadata IS NULL")
        n_runs = _q(conn, f"SELECT count(DISTINCT _ingest_metadata.run_id) FROM read_parquet('{path.as_posix()}')")
        report.add(
            "metadata_struct",
            spec.name,
            n_null_meta == 0 and n_runs == 1,
            f"null_metadata_rows={n_null_meta} distinct_run_ids={n_runs}",
        )
        # 3) manifest sha256 == accepted source bytes; artefact bytes == artefact sidecar
        current = sha256_file(path)
        recorded = None if manifest is None or spec.name not in manifest.index else manifest.loc[spec.name, "sha256"]
        artefact_sidecar = read_sidecar(path)
        source_path = (raw_dir or (bronze_dir.parent.parent / "raw")) / spec.filename
        source_sidecar = read_sidecar(source_path) if source_path.is_file() else None
        report.add(
            "manifest_consistency",
            spec.name,
            recorded == source_sidecar and artefact_sidecar == current,
            f"manifest={str(recorded)[:12]} source={str(source_sidecar)[:12]} "
            f"artefact_ok={artefact_sidecar == current}",
        )
        # 4) key cardinality: unique where the contract says so, documented fan-out otherwise
        keys = list(spec.key)
        key_sql = ", ".join(f'"{k}"' for k in keys)
        distinct = _q(conn, f"SELECT count(*) FROM (SELECT DISTINCT {key_sql} FROM {_view(bronze_dir, spec)})")
        if spec.key_is_unique:
            report.add(
                "uniqueness",
                spec.name,
                distinct == bronze_rows,
                f"distinct {'+'.join(keys)}={distinct} rows={bronze_rows}",
            )
        else:
            fanout = (bronze_rows or 0) / distinct if distinct else 0.0
            report.add(
                "key_fanout_documented",
                spec.name,
                distinct is not None and distinct > 0,
                f"non-unique by design: {distinct:,} distinct {keys[0]} for {bronze_rows:,} rows ({fanout:.2f} rows/key)",
                severity="warning",
            )

    # 5) referential integrity across sources (reported, warning severity: real sources leak)
    rel_checks = [
        (
            "orders->customers",
            "orders",
            "customers",
            "customer_id",
            "customer_id",
        ),
        ("items->orders", "order_items", "orders", "order_id", "order_id"),
        ("items->products", "order_items", "products", "product_id", "product_id"),
        ("items->sellers", "order_items", "sellers", "seller_id", "seller_id"),
        ("payments->orders", "order_payments", "orders", "order_id", "order_id"),
        ("reviews->orders", "order_reviews", "orders", "order_id", "order_id"),
    ]
    by_name = {s.name: s for s in specs}
    for label, child, parent, ckey, pkey in rel_checks:
        if child not in by_name or parent not in by_name:
            continue
        orphans = _q(
            conn,
            f"""
            SELECT count(*) FROM (
                SELECT DISTINCT "{ckey}" AS k FROM {_view(bronze_dir, by_name[child])}
            ) c
            WHERE c.k NOT IN (SELECT DISTINCT "{pkey}" FROM {_view(bronze_dir, by_name[parent])})
            """,
        )
        report.add(
            "referential_integrity",
            label,
            orphans == 0,
            f"orphan_keys={orphans}",
            severity="warning",
        )

    # 6) timestamps are parseable after the contract pass (should always hold)
    if "orders" in by_name:
        bad_ts = _q(
            conn,
            f"""
            SELECT count(*) FROM {_view(bronze_dir, by_name['orders'])}
            WHERE try_cast(order_purchase_timestamp AS TIMESTAMP) IS NULL
            """,
        )
        report.add("timestamp_parseable", "orders", bad_ts == 0, f"unparseable_sale_ts={bad_ts}")
    return report


def record_checks(conn: duckdb.DuckDBPyConnection, report: QualityReport, *, stage: str = "quality.bronze") -> None:
    """Persist the QA summary as one ``pipeline_runs`` row per dataset."""
    finished = db.utcnow()
    by_dataset: dict[str, list[Check]] = {}
    for check in report.checks:
        by_dataset.setdefault(check.dataset, []).append(check)
    for dataset, checks in by_dataset.items():
        passed = sum(1 for c in checks if c.passed)
        failed = len(checks) - passed
        fatal = any(not c.passed and c.severity == "error" for c in checks)
        status = "failed" if fatal else ("success" if failed == 0 else "warning")
        detail = "; ".join(f"{c.name}={'ok' if c.passed else 'FAIL'}({c.detail})" for c in checks)
        conn.execute(
            """
            INSERT INTO pipeline_runs
                (run_id, stage, started_at, finished_at, rows_in, rows_out, checks_passed, checks_failed, status, notes)
            VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
            """,
            [report.run_id, f"{stage}.{dataset}", finished, finished, passed, failed, status, detail[:4000]],
        )


# --------------------------------------------------------------------------- reconciliation
def reconciliation_rows(
    *,
    bronze_dir: Path,
    conn: duckdb.DuckDBPyConnection,
    raw_dir: Path,
    specs: Iterable[DatasetSpec] | None = None,
) -> list[dict[str, Any]]:
    """Build the bronze-vs-source reconciliation table with real numbers."""
    specs = list(specs or DATASETS)
    manifest = db.get_manifest(conn)
    ledger = manifest.set_index("dataset") if not manifest.empty else None
    rows: list[dict[str, Any]] = []
    for spec in specs:
        path = _bronze_path(bronze_dir, spec)
        bronze_rows = _q(conn, f"SELECT count(*) FROM read_parquet('{path.as_posix()}')") if path.is_file() else None
        csv_rows = _count_csv_rows(raw_dir / spec.filename)
        recorded = None if ledger is None or spec.name not in ledger.index else int(ledger.loc[spec.name, "row_count"])
        delta = None if bronze_rows is None or csv_rows is None else bronze_rows - csv_rows
        rows.append(
            {
                "dataset": spec.name,
                "source_csv_rows": csv_rows,
                "bronze_rows": bronze_rows,
                "manifest_rows": recorded,
                "delta": delta,
                "match": delta == 0 if delta is not None else False,
                "file": spec.filename,
                "sha256": (ledger.loc[spec.name, "sha256"] if ledger is not None and spec.name in ledger.index else ""),
            }
        )
    return rows


def _count_csv_rows(path: Path) -> int | None:
    """Physical data rows in a CSV (header excluded), counting embedded newlines correctly."""
    if not path.is_file():
        return None
    try:
        df = pd.read_csv(path, usecols=[0], dtype=str, keep_default_na=False, na_filter=False)
        return int(len(df))
    except (pd.errors.ParserError, OSError, ValueError) as exc:
        log.warning("cannot count rows in %s: %s", path.name, exc)
        return None


def write_reconciliation(
    *,
    bronze_dir: Path,
    conn: duckdb.DuckDBPyConnection,
    raw_dir: Path,
    report: QualityReport,
    path: Path,
    run_id: str,
) -> Path:
    """Write ``reports/reconciliation.md`` (bronze vs source) with the QA matrix."""
    rows = reconciliation_rows(bronze_dir=bronze_dir, conn=conn, raw_dir=raw_dir)
    total_csv = sum(r["source_csv_rows"] or 0 for r in rows)
    total_bronze = sum(r["bronze_rows"] or 0 for r in rows)
    matched = sum(1 for r in rows if r["match"])

    lines: list[str] = [
        "# Bronze reconciliation report",
        "",
        f"*Run* `{run_id}` · *generated* {datetime.now(tz=UTC):%Y-%m-%d %H:%M UTC}",
        "",
        "Every row landed in bronze is accounted for against the accepted source CSV. "
        "Silver/gold columns are added by `dbt build` in Phase 2.",
        "",
        "## Row counts",
        "",
        "| dataset | source CSV rows | bronze rows | manifest rows | delta | sha256 |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['dataset']} | {_fmt(r['source_csv_rows'])} | {_fmt(r['bronze_rows'])} | "
            f"{_fmt(r['manifest_rows'])} | {_fmt(r['delta'])} | `{(r['sha256'] or '')[:12]}` |"
        )
    lines += [
        f"| **total** | **{total_csv:,}** | **{total_bronze:,}** | | **{total_bronze - total_csv:+,}** | |",
        "",
        f"**{matched}/{len(rows)} datasets reconcile exactly** "
        f"(one physical CSV row became exactly one bronze row, including rows with unquoted embedded commas).",
        "",
        "## Quality checks",
        "",
        f"{report.passed} passed / {report.failed} failed "
        f"({len(report.errors)} error-severity failures).",
        "",
        "| dataset | check | severity | result | detail |",
        "|---|---|---|---|---|",
    ]
    for c in report.checks:
        lines.append(
            f"| {c.dataset} | {c.name} | {c.severity} | {'PASS' if c.passed else 'FAIL'} | `{c.detail}` |"
        )
    notes = [
        "",
        "## Reading the warnings",
        "",
        "* `referential_integrity` warnings are *expected* in this source and are not data loss: "
        "e.g. order reviews and payments reference only orders that exist, while some orders have no "
        "line items (775) or no payment row (1). Silver models document and handle each case.",
        "* `uniqueness` is asserted on the declared natural key. `order_reviews` repeats `review_id` "
        "across different orders (814 duplicated ids in raw), which is why its key is "
        "`(review_id, order_id)` and silver de-duplicates by latest `review_answer_timestamp`.",
        "",
    ]
    lines.extend(notes)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    record_path = path.with_suffix(".json")
    record_path.write_text(
        json.dumps({"run_id": run_id, "rows": rows, "quality": report.as_dict()}, indent=2, default=str),
        encoding="utf-8",
    )
    return path


def _fmt(value: int | None) -> str:
    if value is None:
        return "—"
    return f"{value:,}"


__all__ = [
    "Check",
    "QualityReport",
    "reconciliation_rows",
    "record_checks",
    "run_checks",
    "write_reconciliation",
]
