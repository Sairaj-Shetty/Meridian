"""Ingestion: Olist CSVs -> validated bronze Parquet, with checksums and run bookkeeping.

Pipeline (per dataset, and in this order)
-----------------------------------------
1. **Acquire** the CSV into ``data/raw/`` (kagglehub when available, otherwise a manual drop; both
   paths converge on the exact official filenames).
2. **Hash** the bytes (SHA-256) and compare with the sidecar + the ingested manifest.
   * identical bytes + identical schema  -> **no-op** (this is what makes re-runs safe);
   * new bytes                            -> continue, this is a genuine refresh.
3. **Volume guard** — refuse to land a file that shrank > 10 % versus the last accepted run
   (truncated downloads) or that is empty.
4. **Contract** — pandera validation of the raw frame; a failure is fatal.
5. **Land** — write ``data/lakehouse/bronze/<dataset>.parquet`` atomically, every row carrying the
   ``_ingest_metadata`` struct (run_id, source_file, row_count, sha256, ingested_at, ...).
6. **Book-keep** — ``pipeline_runs`` row (one per dataset stage) and the ``ingest_manifest`` upsert.

Run it with::

    python -m src.run_pipeline ingest            # normal, idempotent
    python -m src.run_pipeline ingest --force-refresh   # re-download and re-land
    MERIDIAN_RAW_SOURCE=manual python -m src.run_pipeline ingest   # offline / manual drop

No function in this module deletes source data; overwriting a bronze partition is the only write,
and it is atomic (``.tmp`` -> ``replace``), so a crash leaves the previous good artefact intact.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from ingest.checksums import (
    ChecksumMismatchError,
    check_or_raise,
    read_sidecar,
    sha256_file,
    verify,
    write_sidecar,
)
from src import db
from src.config import Settings, get_settings
from src.contracts import (
    BRONZE_META_FIELDS,
    DATASETS,
    DatasetSpec,
    assert_volume_sane,
    validate_bronze_metadata,
    validate_raw,
)

log = logging.getLogger(__name__)

PIPELINE_NAME = "meridian.bronze_ingest"
#: Backoff schedule (seconds) for transient download failures.
DOWNLOAD_RETRIES: tuple[float, ...] = (1.0, 3.0, 8.0)


# --------------------------------------------------------------------------- errors
class IngestionError(RuntimeError):
    """Fatal ingestion problem (missing file, contract breach, volume guard)."""


class SourceUnavailableError(IngestionError):
    """The raw CSV could not be acquired (no Kaggle access and no manual drop)."""


# --------------------------------------------------------------------------- acquisition
def _kagglehub_raw_dir() -> Path:
    """Download (or reuse the cache of) the Kaggle dataset and return its directory."""
    try:
        import kagglehub
    except ImportError as exc:  # pragma: no cover - depends on env
        raise SourceUnavailableError(
            "kagglehub is not installed. Either `pip install kagglehub` with Kaggle credentials "
            "configured, or drop the 9 CSVs into data/raw/ and run with MERIDIAN_RAW_SOURCE=manual."
        ) from exc
    try:
        path = kagglehub.dataset_download("olistbr/brazilian-ecommerce")
    except Exception as exc:
        raise SourceUnavailableError(
            f"kagglehub could not download olistbr/brazilian-ecommerce: {exc}. "
            "Manual fallback: download the dataset from Kaggle and place the 9 CSVs in data/raw/."
        ) from exc
    return Path(path)


def ensure_raw_files(
    specs: Iterable[DatasetSpec],
    raw_dir: Path,
    *,
    settings: Settings,
    force_refresh: bool = False,
    log_fn: Callable[[str], None] = log.info,
) -> dict[str, Path]:
    """Make sure every source CSV exists in ``raw_dir``; return ``{dataset: path}``.

    Args:
        specs: datasets to materialise.
        raw_dir: destination directory (``data/raw``).
        settings: configuration deciding the acquisition strategy.
        force_refresh: re-copy from the source even if a file is already present.
        log_fn: logging callback (tests pass a collector).

    Raises:
        SourceUnavailableError: when a file is missing and cannot be downloaded.
    """
    raw_dir.mkdir(parents=True, exist_ok=True)
    specs = list(specs)
    missing = [s for s in specs if force_refresh or not (raw_dir / s.filename).is_file()]
    if missing and settings.raw_source in {"auto", "kaggle"}:
        if settings.raw_source == "manual":
            raise SourceUnavailableError("MERIDIAN_RAW_SOURCE=manual but files are missing")
        try:
            source_dir = _kagglehub_raw_dir()
        except SourceUnavailableError as exc:
            if settings.raw_source == "kaggle":
                raise
            log_fn(f"kagglehub unavailable ({exc}); falling back to existing files in {raw_dir}")
        else:
            for spec in missing:
                candidate = _find_source(source_dir, spec.filename)
                if candidate is None:
                    raise SourceUnavailableError(f"{spec.filename} not found inside kagglehub cache {source_dir}")
                shutil.copy2(candidate, raw_dir / spec.filename)
                log_fn(f"acquired {spec.filename} from kagglehub cache")
    still_missing = [s.filename for s in specs if not (raw_dir / s.filename).is_file()]
    if still_missing:
        raise SourceUnavailableError(
            "missing raw files: "
            + ", ".join(still_missing)
            + f". Place them in {raw_dir} (see README 'Getting the data') or set up Kaggle credentials."
        )
    return {s.name: raw_dir / s.filename for s in specs}


def _find_source(root: Path, filename: str) -> Path | None:
    """Locate ``filename`` anywhere under ``root`` (kagglehub nests by version)."""
    direct = root / filename
    if direct.is_file():
        return direct
    matches = sorted(root.rglob(filename))
    return matches[0] if matches else None


# --------------------------------------------------------------------------- reading
def read_csv_robust(path: Path, spec: DatasetSpec) -> pd.DataFrame:
    """Read a raw CSV preserving the source's exact string representation.

    * BOM-tolerant (``utf-8-sig``);
    * everything read as ``str`` with ``keep_default_na=False`` so that empty fields stay ``""``
      — this is what the contracts describe, and it keeps ``customer_zip_code_prefix`` from
      silently becoming ``14409.0``;
    * duplicate header names or zero rows raise :class:`IngestionError`.

    Raises:
        IngestionError: unreadable/empty file or duplicated columns.
    """
    if not path.is_file():
        raise IngestionError(f"source file missing: {path}")
    try:
        df = pd.read_csv(
            path,
            dtype=str,
            keep_default_na=False,
            encoding=spec.encoding,
            na_filter=False,
            engine="c",
        )
    except pd.errors.EmptyDataError as exc:
        raise IngestionError(f"{path.name}: file is empty (no header row) — truncated or zero-byte download") from exc
    except (pd.errors.ParserError, UnicodeDecodeError, OSError, ValueError) as exc:
        raise IngestionError(f"cannot parse {path.name}: {exc}") from exc
    df.columns = [str(c).strip() for c in df.columns]
    dupes = df.columns[df.columns.duplicated()].tolist()
    if dupes:
        raise IngestionError(f"{path.name}: duplicated columns {dupes}")
    if df.empty:
        raise IngestionError(f"{path.name}: parsed zero rows")
    return df


# --------------------------------------------------------------------------- landing
def _meta_struct(run_id: str, digest: str, rows: int, source: Path) -> dict[str, str | int]:
    return {
        "run_id": run_id,
        "source_file": source.name,
        "row_count": int(rows),
        "sha256": digest,
        "ingested_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_dataset": "olistbr/brazilian-ecommerce",
        "source_rows": int(rows),
        "pipeline": PIPELINE_NAME,
    }


def to_bronze_frame(df: pd.DataFrame, meta: dict[str, Any]) -> pd.DataFrame:
    """Return a copy of ``df`` with the ``_ingest_metadata`` struct column attached."""
    out = df.copy()
    missing = [k for k in BRONZE_META_FIELDS if k not in meta]
    if missing:
        raise IngestionError(f"incomplete ingest metadata, missing {missing}")
    struct_type = pa.struct(
        [
            (k, pa.int64() if k in {"row_count", "source_rows"} else pa.string())
            for k in BRONZE_META_FIELDS
        ]
    )
    values = [tuple(meta[k] for k in BRONZE_META_FIELDS)] * len(out)
    out["_ingest_metadata"] = pd.Series(values, dtype=object).map(
        lambda t: dict(zip(BRONZE_META_FIELDS, t, strict=False))
    )
    out["_ingest_metadata"] = pa.array(out["_ingest_metadata"].tolist(), type=struct_type)
    return out


def write_parquet_atomic(frame: pd.DataFrame, target: Path, *, compression: str = "zstd") -> None:
    """Write ``frame`` to ``target`` atomically (tmp file + ``os.replace``).

    Never leaves a partially written parquet behind: readers either see the previous version or
    the new one.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".parquet.tmp", dir=target.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        table = pa.Table.from_pandas(frame, preserve_index=False)
        pq.write_table(table, tmp, compression=compression, version="2.6")
        tmp.replace(target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def read_parquet_bronze(path: Path) -> pd.DataFrame:
    """Read a bronze parquet file (used by tests and the QA checks)."""
    if not path.is_file():
        raise IngestionError(f"bronze artefact missing: {path}")
    return pq.read_table(path).to_pandas()


# --------------------------------------------------------------------------- results
@dataclass(slots=True)
class DatasetOutcome:
    """Per-dataset ingestion outcome."""

    dataset: str
    status: str  # succeeded | unchanged | failed
    rows: int = 0
    checks_passed: int = 0
    checks_failed: int = 0
    sha256: str = ""
    parquet_path: str = ""
    duration_s: float = 0.0
    message: str = ""
    contract: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """True unless the dataset failed."""
        return self.status != "failed"


@dataclass(slots=True)
class IngestionSummary:
    """Result of a whole ingestion run."""

    run_id: str
    started_at: str
    finished_at: str = ""
    outcomes: list[DatasetOutcome] = field(default_factory=list)

    @property
    def succeeded(self) -> list[DatasetOutcome]:
        return [o for o in self.outcomes if o.status == "succeeded"]

    @property
    def unchanged(self) -> list[DatasetOutcome]:
        return [o for o in self.outcomes if o.status == "unchanged"]

    @property
    def failed(self) -> list[DatasetOutcome]:
        return [o for o in self.outcomes if o.status == "failed"]

    @property
    def ok(self) -> bool:
        """True when nothing failed."""
        return not self.failed

    @property
    def rows_in(self) -> int:
        return sum(o.rows for o in self.outcomes)

    @property
    def rows_out(self) -> int:
        return sum(o.rows for o in self.succeeded)

    @property
    def checks_passed(self) -> int:
        return sum(o.checks_passed for o in self.outcomes)

    @property
    def checks_failed(self) -> int:
        return sum(o.checks_failed for o in self.outcomes)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "rows_in": self.rows_in,
            "rows_out": self.rows_out,
            "checks_passed": self.checks_passed,
            "checks_failed": self.checks_failed,
            "succeeded": [o.dataset for o in self.succeeded],
            "unchanged": [o.dataset for o in self.unchanged],
            "failed": [o.dataset for o in self.failed],
            "datasets": [asdict(o) for o in self.outcomes],
        }

    def write(self, path: Path) -> Path:
        """Persist the summary as JSON (used by CI artefacts and the EDA report)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.as_dict(), indent=2, default=str), encoding="utf-8")
        return path


# --------------------------------------------------------------------------- core step
def _schema_fingerprint(spec: DatasetSpec, columns: Sequence[str]) -> str:
    payload = json.dumps({"dataset": spec.name, "columns": list(columns), "schema": spec.schema.name})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def ingest_dataset(
    spec: DatasetSpec,
    *,
    source_path: Path,
    bronze_dir: Path,
    run_id: str,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    force: bool = False,
    accept_changed_source: bool = False,
) -> DatasetOutcome:
    """Ingest one dataset: hash -> guard -> contract -> land -> book-keep.

    ``accept_changed_source`` is the human-in-the-loop escape hatch for a *legitimate* upstream
    refresh: the new bytes are re-hashed, the contract still has to pass, and the change is
    recorded in ``pipeline_runs.notes``. Without it, changed bytes are treated as corruption and
    rejected (DECISIONS 0004).
    """
    t0 = time.perf_counter()
    target = bronze_dir / f"{spec.name}.parquet"
    outcome = DatasetOutcome(dataset=spec.name, status="failed")
    try:
        # 1) hash + sidecar comparison: raises loudly on corruption unless a refresh is
        #    explicitly accepted by the operator / CI caller.
        if accept_changed_source:
            digest = sha256_file(source_path)
            previous_source = read_sidecar(source_path)
            result_changed = previous_source is not None and previous_source != digest
            if result_changed:
                log.warning(
                    "[%s] source bytes differ from the accepted version (%s -> %s); "
                    "refreshing. The checksum only advances if this file passes validation.",
                    spec.name,
                    previous_source[:12],
                    digest[:12],
                )
        else:
            result = check_or_raise(source_path)
            digest = result.sha256
            result_changed = False
        outcome.sha256 = digest
        ledger = db.get_manifest_row(conn, spec.name)
        schema_fp = None

        # 2) idempotency: same source bytes + intact artefact + same ledger row -> nothing to do
        artefact_intact = (
            target.is_file() and read_sidecar(target) is not None and read_sidecar(target) == sha256_file(target)
        )
        if not force and ledger is not None and ledger["sha256"] == digest and artefact_intact:
            outcome.status = "unchanged"
            outcome.rows = int(ledger["row_count"])
            outcome.parquet_path = str(target)
            outcome.message = "identical bytes, artefact present: no-op"
            outcome.duration_s = round(time.perf_counter() - t0, 3)
            log.info("[%s] unchanged (%s)", spec.name, digest[:12])
            _record(
                conn,
                run_id=run_id,
                stage=f"bronze.{spec.name}",
                rows_in=outcome.rows,
                rows_out=0,
                status="success",
                notes=outcome.message,
                settings=settings,
            )
            return outcome

        # 3) volume guard against the last accepted row count
        previous_rows = int(ledger["row_count"]) if ledger else None
        df = read_csv_robust(source_path, spec)
        try:
            assert_volume_sane(spec.name, len(df), previous_rows, settings.min_rows_ratio)
        except ValueError as exc:  # volume guard -> a first-class ingestion failure
            raise IngestionError(str(exc)) from exc
        columns = list(df.columns)
        if columns != spec.columns:
            raise IngestionError(
                f"{spec.name}: schema drift. expected {spec.columns} got {columns}. "
                "Source schema changes must go through a contract PR (see DECISIONS 0002)."
            )
        schema_fp = _schema_fingerprint(spec, columns)

        # 4) contract validation (all failures collected, then raise)
        report = validate_raw(df, spec)
        outcome.contract = report.as_dict()
        outcome.checks_passed = report.checks_passed
        outcome.checks_failed = report.checks_failed
        if not report.passed:
            raise IngestionError(report.message + f" | sample: {report.sample_failures[:3]}")

        # 5) land atomically with metadata
        meta = _meta_struct(run_id, digest, len(df), source_path)
        bronze_frame = to_bronze_frame(df, meta)
        problems = validate_bronze_metadata(bronze_frame, expected_rows=len(df))
        if problems:
            raise IngestionError(f"{spec.name}: bronze metadata invalid: {problems}")
        write_parquet_atomic(bronze_frame, target)
        # The source CSV and the bronze artefact are separate byte streams: each gets its own
        # sidecar. ingest_manifest.sha256 records the *source* digest (what we accepted).
        write_sidecar(target, sha256_file(target))
        write_sidecar(source_path, digest)

        # 6) manifest + pipeline_runs
        db.upsert_manifest(
            conn,
            dataset=spec.name,
            sha256=digest,
            row_count=len(df),
            parquet_path=str(target.relative_to(settings.repo_root))
            if target.is_relative_to(settings.repo_root)
            else str(target),
            run_id=run_id,
            source_file=source_path.name,
        )
        notes = f"landed {len(df):,} rows; sha={digest[:12]}; schema_fp={schema_fp[:12] if schema_fp else ''}"
        if result_changed:
            notes += "; source bytes changed and were accepted explicitly"
        if previous_rows is not None and previous_rows != len(df):
            notes += f"; row delta {len(df) - previous_rows:+d}"
        _record(
            conn,
            run_id=run_id,
            stage=f"bronze.{spec.name}",
            rows_in=len(df),
            rows_out=len(df),
            status="success",
            notes=notes,
            settings=settings,
            checks_passed=report.checks_passed,
            checks_failed=report.checks_failed,
        )
        outcome.status = "succeeded"
        outcome.rows = len(df)
        outcome.parquet_path = str(target)
        outcome.message = report.message
        log.info("[%s] landed %s rows in %.1fs", spec.name, f"{len(df):,}", time.perf_counter() - t0)
    except (IngestionError, ChecksumMismatchError) as exc:
        outcome.status = "failed"
        outcome.message = str(exc)
        log.error("[%s] FAILED: %s", spec.name, exc)
        _record(
            conn,
            run_id=run_id,
            stage=f"bronze.{spec.name}",
            rows_in=outcome.rows,
            rows_out=0,
            status="failed",
            notes=f"{type(exc).__name__}: {exc}",
            settings=settings,
            checks_passed=outcome.checks_passed,
            checks_failed=max(outcome.checks_failed, 1),
        )
    except Exception as exc:
        outcome.status = "failed"
        outcome.message = f"unexpected {type(exc).__name__}: {exc}"
        log.exception("[%s] unexpected failure", spec.name)
        _record(
            conn,
            run_id=run_id,
            stage=f"bronze.{spec.name}",
            rows_in=0,
            rows_out=0,
            status="failed",
            notes=outcome.message,
            settings=settings,
            checks_failed=1,
        )
    finally:
        outcome.duration_s = round(time.perf_counter() - t0, 3)
        outcome.parquet_path = outcome.parquet_path or str(bronze_dir / f"{spec.name}.parquet")
    return outcome


def _record(
    conn: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    stage: str,
    rows_in: int,
    rows_out: int,
    status: str,
    notes: str,
    settings: Settings,
    checks_passed: int = 0,
    checks_failed: int = 0,
) -> None:
    """Write one finished ``pipeline_runs`` row (start == finish for atomic stages)."""
    started = db.utcnow()
    conn.execute(
        """
        INSERT INTO pipeline_runs
            (run_id, stage, started_at, finished_at, rows_in, rows_out, checks_passed, checks_failed, status, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [run_id, stage, started, started, rows_in, rows_out, checks_passed, checks_failed, status, notes[:4000]],
    )
    db.mirror_pipeline_run(
        settings,
        {
            "run_id": run_id,
            "stage": stage,
            "started_at": db.iso(started),
            "finished_at": db.iso(started),
            "rows_in": rows_in,
            "rows_out": rows_out,
            "checks_passed": checks_passed,
            "checks_failed": checks_failed,
            "status": status,
            "notes": notes[:4000],
        },
    )


# --------------------------------------------------------------------------- entry point
def ingest_all(
    *,
    settings: Settings | None = None,
    run_id: str | None = None,
    force_refresh: bool = False,
    force: bool = False,
    accept_changed_source: bool = False,
    datasets: Sequence[str] | None = None,
    conn: duckdb.DuckDBPyConnection | None = None,
) -> IngestionSummary:
    """Ingest every (or a subset of) source dataset into bronze.

    Args:
        settings: resolved configuration (defaults to :func:`get_settings`).
        run_id: override the run identifier (default ``YYYYmmddTHHMMSSZ-<6 hex>``).
        force_refresh: re-acquire the CSVs from Kaggle even if present locally.
        force: re-land bronze even when the bytes are unchanged.
        accept_changed_source: accept new bytes for an existing file (upstream refresh).
        datasets: logical dataset names to process (default: all 9).
        conn: reuse an existing DuckDB connection (tests); otherwise one is opened and closed.

    Returns:
        An :class:`IngestionSummary`; check ``summary.ok`` — a failed dataset is *not* silent.
    """
    cfg = settings or get_settings()
    cfg.ensure_dirs()
    rid = run_id or f"{datetime.now(tz=UTC):%Y%m%dT%H%M%SZ}-{os.urandom(3).hex()}"
    specs = [s for s in DATASETS if datasets is None or s.name in set(datasets)]
    if not specs:
        raise IngestionError(f"no known datasets in selection {datasets}")
    started = db.iso()
    log.info("run %s: ingesting %d dataset(s) into %s", rid, len(specs), cfg.bronze_dir)

    summary = IngestionSummary(run_id=rid, started_at=started)
    owns_conn = conn is None
    connection = conn or db.connect(settings=cfg)
    try:
        paths = ensure_raw_files(specs, cfg.raw_dir, settings=cfg, force_refresh=force_refresh)
        for spec in specs:
            summary.outcomes.append(
                ingest_dataset(
                    spec,
                    source_path=paths[spec.name],
                    bronze_dir=cfg.bronze_dir,
                    run_id=rid,
                    conn=connection,
                    settings=cfg,
                    force=force,
                    accept_changed_source=accept_changed_source or force_refresh,
                )
            )
        # Keep bronze views in sync so dbt/EDA always see the newest artefacts.
        if summary.succeeded or summary.unchanged:
            db.register_bronze_views(connection, cfg.bronze_dir)
    finally:
        if owns_conn:
            connection.close()
    summary.finished_at = db.iso()
    return summary


__all__ = [
    "DATASETS",
    "DOWNLOAD_RETRIES",
    "DatasetOutcome",
    "IngestionError",
    "IngestionSummary",
    "SourceUnavailableError",
    "ensure_raw_files",
    "ingest_all",
    "ingest_dataset",
    "read_csv_robust",
    "read_parquet_bronze",
    "sha256_file",
    "to_bronze_frame",
    "verify",
    "write_parquet_atomic",
]
