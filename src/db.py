"""Database access for Meridian: DuckDB lakehouse + Supabase DataOps metadata.

Two stores, one API surface:

* **DuckDB** (``data/lakehouse/meridian.duckdb``) — the analytical store. Phase 1 only needs it
  for the metadata tables ``pipeline_runs`` and ``ingest_manifest``; dbt models read bronze
  parquet directly through views created here.
* **Supabase/Postgres** (optional) — the *same* two tables live in ``supabase/schema.sql`` and
  every run is mirrored there when ``SUPABASE_URL``/``SUPABASE_KEY`` are configured. Mirroring is
  best-effort: a missing or unreachable Supabase never fails a pipeline run (the local DuckDB
  ledger is always authoritative for CI), it only adds a warning in the logs.

The ``pipeline_runs`` schema is frozen by the platform contract:

    id, run_id, stage, started_at, finished_at, rows_in, rows_out,
    checks_passed, checks_failed, status, notes
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from src.config import Settings, get_settings

log = logging.getLogger(__name__)

PIPELINE_RUNS_DDL: str = """
CREATE SEQUENCE IF NOT EXISTS pipeline_runs_id_seq START 1;
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id             BIGINT PRIMARY KEY DEFAULT nextval('pipeline_runs_id_seq'),
    run_id         VARCHAR NOT NULL,
    stage          VARCHAR NOT NULL,
    started_at     TIMESTAMPTZ NOT NULL,
    finished_at    TIMESTAMPTZ,
    rows_in        BIGINT DEFAULT 0,
    rows_out       BIGINT DEFAULT 0,
    checks_passed  INTEGER DEFAULT 0,
    checks_failed  INTEGER DEFAULT 0,
    status         VARCHAR NOT NULL,
    notes          VARCHAR
);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_run_id ON pipeline_runs (run_id);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_stage ON pipeline_runs (stage);
"""

INGEST_MANIFEST_DDL: str = """
CREATE TABLE IF NOT EXISTS ingest_manifest (
    dataset       VARCHAR PRIMARY KEY,
    sha256        VARCHAR NOT NULL,
    row_count     BIGINT NOT NULL,
    parquet_path  VARCHAR NOT NULL,
    run_id        VARCHAR NOT NULL,
    accepted_at   TIMESTAMPTZ NOT NULL,
    source_file   VARCHAR NOT NULL
);
"""

VALID_STATUSES = ("running", "success", "failed", "skipped", "warning")


def utcnow() -> datetime:
    """Timezone-aware UTC now (the only clock the platform uses)."""
    return datetime.now(tz=UTC)


def iso(moment: datetime | None = None) -> str:
    """ISO-8601 string with second precision, UTC."""
    return (moment or utcnow()).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- connections
def connect(
    path: Path | str | None = None,
    *,
    read_only: bool = False,
    settings: Settings | None = None,
) -> duckdb.DuckDBPyConnection:
    """Open (and initialise) the DuckDB lakehouse.

    Args:
        path: Database file. Defaults to ``settings.duckdb_path``.
        read_only: Open read-only (used by the GenAI guardrails in Phase 5).
        settings: Optional pre-resolved settings (avoids re-reading env in tests).

    Returns:
        A DuckDB connection with metadata tables present.
    """
    cfg = settings or get_settings()
    db_path = Path(path) if path else cfg.duckdb_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = duckdb.connect(str(db_path), read_only=read_only)
    except duckdb.Error as exc:  # pragma: no cover - environment specific
        raise RuntimeError(f"cannot open DuckDB at {db_path}: {exc}") from exc
    if not read_only:
        init_metadata_schema(conn)
    return conn


def init_metadata_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create metadata tables/sequence/indexes if absent (idempotent)."""
    for statement in (PIPELINE_RUNS_DDL, INGEST_MANIFEST_DDL):
        for stmt in [s.strip() for s in statement.split(";") if s.strip()]:
            conn.execute(stmt)


@contextmanager
def connection(
    path: Path | str | None = None,
    *,
    read_only: bool = False,
    settings: Settings | None = None,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Context-managed connection that closes deterministically."""
    conn = connect(path, read_only=read_only, settings=settings)
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- pipeline_runs
@dataclass(slots=True)
class RunHandle:
    """Handle for one ``pipeline_runs`` row."""

    id: int
    run_id: str
    stage: str
    conn: duckdb.DuckDBPyConnection
    settings: Settings
    rows_in: int = 0

    def finish(
        self,
        *,
        status: str,
        rows_out: int = 0,
        checks_passed: int = 0,
        checks_failed: int = 0,
        notes: str = "",
        rows_in: int | None = None,
    ) -> None:
        """Close the run row and mirror it to Supabase (best-effort)."""
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid status {status!r}")
        finished = utcnow()
        self.conn.execute(
            """
            UPDATE pipeline_runs
               SET finished_at = ?, rows_in = ?, rows_out = ?,
                   checks_passed = ?, checks_failed = ?, status = ?, notes = ?
             WHERE id = ?
            """,
            [
                finished,
                self.rows_in if rows_in is None else rows_in,
                rows_out,
                checks_passed,
                checks_failed,
                status,
                notes[:4000],
                self.id,
            ],
        )
        mirror_pipeline_run(
            settings=self.settings,
            payload={
                "run_id": self.run_id,
                "stage": self.stage,
                "started_at": None,  # filled by _fetch_started in mirror helper
                "finished_at": iso(finished),
                "rows_in": self.rows_in if rows_in is None else rows_in,
                "rows_out": rows_out,
                "checks_passed": checks_passed,
                "checks_failed": checks_failed,
                "status": status,
                "notes": notes[:4000],
            },
        )


def start_run(
    conn: duckdb.DuckDBPyConnection,
    stage: str,
    run_id: str,
    *,
    rows_in: int = 0,
    notes: str = "",
    settings: Settings | None = None,
) -> RunHandle:
    """Insert a ``running`` row and return a handle for it."""
    cfg = settings or get_settings()
    started = utcnow()
    row = conn.execute(
        """
        INSERT INTO pipeline_runs (run_id, stage, started_at, rows_in, status, notes)
        VALUES (?, ?, ?, ?, 'running', ?)
        RETURNING id
        """,
        [run_id, stage, started, rows_in, notes[:4000]],
    ).fetchone()
    if row is None:  # pragma: no cover - duckdb guarantees RETURNING
        raise RuntimeError("failed to insert pipeline_runs row")
    return RunHandle(id=int(row[0]), run_id=run_id, stage=stage, conn=conn, settings=cfg, rows_in=rows_in)


@contextmanager
def run_stage(
    conn: duckdb.DuckDBPyConnection,
    stage: str,
    run_id: str,
    *,
    rows_in: int = 0,
    settings: Settings | None = None,
) -> Iterator[RunHandle]:
    """Context manager: records ``failed`` automatically if the block raises.

    The exception is re-raised after the row is closed, so failures stay loud.
    """
    handle = start_run(conn, stage, run_id, rows_in=rows_in, settings=settings)
    try:
        yield handle
    except Exception as exc:
        handle.finish(status="failed", notes=f"error: {type(exc).__name__}: {exc}")
        raise


def fetch_runs(
    conn: duckdb.DuckDBPyConnection,
    *,
    stage: str | None = None,
    limit: int = 50,
) -> pd.DataFrame:
    """Return recent ``pipeline_runs`` ordered newest-first."""
    sql = "SELECT * FROM pipeline_runs"
    params: list[Any] = []
    if stage:
        sql += " WHERE stage = ?"
        params.append(stage)
    sql += " ORDER BY started_at DESC, id DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetch_df()


def run_summary(conn: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Headline counts for reports / the observability page."""
    row = conn.execute(
        """
        SELECT count(*) AS runs,
               count(*) FILTER (WHERE status = 'success') AS successes,
               count(*) FILTER (WHERE status = 'failed') AS failures,
               coalesce(sum(checks_passed), 0) AS checks_passed,
               coalesce(sum(checks_failed), 0) AS checks_failed
          FROM pipeline_runs
        """
    ).fetchone()
    keys = ("runs", "successes", "failures", "checks_passed", "checks_failed")
    return dict(zip(keys, (int(v) for v in (row or (0,) * 5)), strict=False))


# --------------------------------------------------------------------------- manifest
def upsert_manifest(
    conn: duckdb.DuckDBPyConnection,
    *,
    dataset: str,
    sha256: str,
    row_count: int,
    parquet_path: str,
    run_id: str,
    source_file: str,
) -> None:
    """Idempotently record the accepted artefact for ``dataset``."""
    conn.execute(
        """
        INSERT INTO ingest_manifest (dataset, sha256, row_count, parquet_path, run_id, accepted_at, source_file)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (dataset) DO UPDATE SET
            sha256 = excluded.sha256,
            row_count = excluded.row_count,
            parquet_path = excluded.parquet_path,
            run_id = excluded.run_id,
            accepted_at = excluded.accepted_at,
            source_file = excluded.source_file
        """,
        [dataset, sha256, row_count, parquet_path, run_id, utcnow(), source_file],
    )


def get_manifest(conn: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Return the manifest as a dataframe indexed by dataset name."""
    return conn.execute("SELECT * FROM ingest_manifest ORDER BY dataset").fetch_df()


def get_manifest_row(conn: duckdb.DuckDBPyConnection, dataset: str) -> dict[str, Any] | None:
    """Return one manifest row as a dict, or ``None``."""
    df = conn.execute("SELECT * FROM ingest_manifest WHERE dataset = ?", [dataset]).fetch_df()
    if df.empty:
        return None
    return df.iloc[0].to_dict()


# --------------------------------------------------------------------------- bronze views
def register_bronze_views(conn: duckdb.DuckDBPyConnection, bronze_dir: Path) -> list[str]:
    """(Re)create ``bronze.<dataset>`` views over landed parquet files.

    Each view exposes only the source columns; the ingestion metadata travels separately in
    ``bronze.v_ingest_metadata`` so that dbt staging models see the raw source shape unchanged.

    Returns:
        Names of the views that were registered.
    """
    conn.execute("CREATE SCHEMA IF NOT EXISTS bronze")
    created: list[str] = []
    meta_frames: list[pd.DataFrame] = []
    for parquet in sorted(bronze_dir.glob("*.parquet")):
        name = parquet.stem
        conn.execute(
            f"CREATE OR REPLACE VIEW bronze.\"{name}\" AS "
            f"SELECT * EXCLUDE (_ingest_metadata) FROM read_parquet('{parquet.as_posix()}')"
        )
        created.append(name)
        try:
            meta = conn.execute(
                "SELECT _ingest_metadata.source_dataset AS dataset, "
                "_ingest_metadata.run_id AS run_id, _ingest_metadata.row_count AS row_count, "
                "_ingest_metadata.sha256 AS sha256, _ingest_metadata.ingested_at AS ingested_at "
                f"FROM read_parquet('{parquet.as_posix()}') LIMIT 1"
            ).fetch_df()
            if not meta.empty:
                meta_frames.append(meta)
        except duckdb.Error as exc:  # pragma: no cover - malformed metadata is caught upstream
            log.warning("could not read ingest metadata from %s: %s", parquet.name, exc)
    if meta_frames:
        meta_df = pd.concat(meta_frames, ignore_index=True)
        conn.register("_meta_tmp", meta_df)
        conn.execute("CREATE OR REPLACE TABLE bronze_ingest_metadata AS SELECT * FROM _meta_tmp")
        conn.unregister("_meta_tmp")
    return created


# --------------------------------------------------------------------------- Supabase mirror
def _supabase_request(
    url: str,
    key: str,
    table: str,
    payload: dict[str, Any],
    *,
    timeout: float = 10.0,
) -> bool:
    """POST one row to a Supabase table via PostgREST. Returns success."""
    endpoint = f"{url.rstrip('/')}/rest/v1/{table}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        log.warning("supabase mirror skipped for %s: %s", table, exc)
        return False


def mirror_pipeline_run(settings: Settings, payload: dict[str, Any]) -> bool:
    """Best-effort mirror of one pipeline run to Supabase.

    Args:
        settings: configuration carrying optional credentials.
        payload: row values; ``started_at`` may be ``None`` to have Postgres use ``now()``.
    """
    if not settings.has_supabase:
        return False
    row = dict(payload)
    if row.get("started_at") is None:
        row["started_at"] = iso()
    return _supabase_request(settings.supabase_url or "", settings.supabase_key or "", "pipeline_runs", row)


def mirror_scores(settings: Settings, rows: Sequence[dict[str, Any]]) -> bool:
    """Best-effort batch insert into ``model_scores`` (used from Phase 4 onward)."""
    if not settings.has_supabase or not rows:
        return False
    ok = True
    for row in rows:
        ok = _supabase_request(
            settings.supabase_url or "", settings.supabase_key or "", "model_scores", dict(row)
        ) and ok
    return ok


def _reset_for_tests(path: Path) -> None:  # pragma: no cover - test helper
    """Remove a scratch DuckDB file (used by the test fixtures)."""
    for suffix in ("", ".wal"):
        Path(str(path) + suffix).unlink(missing_ok=True)


__all__ = [
    "INGEST_MANIFEST_DDL",
    "PIPELINE_RUNS_DDL",
    "RunHandle",
    "VALID_STATUSES",
    "connect",
    "connection",
    "fetch_runs",
    "get_manifest",
    "get_manifest_row",
    "init_metadata_schema",
    "iso",
    "mirror_pipeline_run",
    "mirror_scores",
    "register_bronze_views",
    "run_stage",
    "run_summary",
    "start_run",
    "upsert_manifest",
    "utcnow",
]
