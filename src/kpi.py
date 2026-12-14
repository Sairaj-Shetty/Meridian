"""KPI layer: load the versioned metric store and execute it against the warehouse.

The app contains **no aggregation SQL**. Every number on a dashboard is produced by
:func:`run`, which reads one KPI definition from ``metrics/kpi_definitions.yaml``, fills in the
date window and the dimension filters it declares support for, executes it against the gold
schema and returns a :class:`KpiResult` that carries the exact SQL that was run.

That last part is the point: :class:`KpiResult` is renderable as a "trace" expander in the UI, so a
reviewer can see the query behind every number (Phase 3 acceptance: "every visible KPI traces to a
gold SQL query you can show").

Safety properties
-----------------
* KPIs may only read ``fact_*`` / ``dim_*`` relations (checked at load time). A workspace-scoped
  store (Phase 9: ``platform_core.kpi_gen``) is validated against *its own* allow-list instead, via
  the optional ``allowed_relations`` / ``blocked_columns`` arguments — the Olist default is unchanged.
* Filter values are never interpolated as raw text: they are bound as DuckDB parameters, so a
  value coming from a query string cannot alter the statement.
* A KPI can only be filtered by dimensions it declares in ``supports``; unsupported filters are
  dropped *and recorded* in ``KpiResult.dropped_filters`` rather than silently ignored.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import duckdb
import pandas as pd
import yaml

from src.config import REPO_ROOT

log = logging.getLogger(__name__)

DEFAULT_KPI_FILE = REPO_ROOT / "metrics" / "kpi_definitions.yaml"

#: Render formats the app knows how to draw. ``percent`` is always a 0..1 ratio,
#: ``percent_signed`` the same with an explicit sign (the NPS proxy ranges -1..1).
FORM_ALLOWLIST = frozenset({"currency", "percent", "percent_signed", "integer", "decimal", "table"})

#: Placeholders a KPI template may use.
PLACEHOLDERS = ("date_from", "date_to", "complete_months_only")
FILTER_PLACEHOLDERS = ("states", "regions", "categories", "sellers")

#: Relations a KPI is allowed to read. Anything else is a definition bug, not a query.
ALLOWED_RELATIONS = {
    "fact_orders",
    "fact_order_items",
    "dim_customer",
    "dim_seller",
    "dim_product",
    "dim_date",
    "dim_geography",
    "dim_payment_type",
    "dim_order_status",
}

Format = Literal["currency", "percent", "integer", "decimal", "table"]


class KpiError(RuntimeError):
    """Raised for a malformed or unsafe KPI definition, or a failed execution."""


@dataclass(frozen=True, slots=True)
class KpiDefinition:
    """One versioned metric definition."""

    id: str
    name: str
    version: str
    unit: str
    format: Format
    grain: str
    source: str
    supports: tuple[str, ...]
    definition: str
    caveats: tuple[str, ...]
    sql: str

    @property
    def is_table(self) -> bool:
        """True when the KPI returns a table (chart) rather than a single row (card)."""
        return self.format == "table"

    def fingerprint(self) -> str:
        """Stable hash of the executable definition, for change detection in tests."""
        payload = f"{self.id}|{self.version}|{self.sql}".encode()
        return hashlib.sha256(payload).hexdigest()[:12]


@dataclass(slots=True)
class KpiFilters:
    """The filter state a dashboard passes to every KPI."""

    date_from: str
    date_to: str
    states: tuple[str, ...] = ()
    regions: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    sellers: tuple[str, ...] = ()
    complete_months_only: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "date_from": self.date_from,
            "date_to": self.date_to,
            "states": list(self.states),
            "regions": list(self.regions),
            "categories": list(self.categories),
            "sellers": list(self.sellers),
            "complete_months_only": self.complete_months_only,
        }


@dataclass(slots=True)
class KpiResult:
    """Outcome of running one KPI, including the SQL and timing for the trace UI."""

    kpi_id: str
    name: str
    version: str
    frame: pd.DataFrame
    sql: str
    params: list[Any]
    duration_ms: float
    filters: dict[str, Any]
    dropped_filters: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def scalar(self) -> float | None:
        """First cell of the first row (KPIs that power a card return one row)."""
        if self.frame.empty:
            return None
        value = self.frame.iloc[0, 0]
        if pd.isna(value):
            return None
        return float(value)

    def row(self) -> dict[str, Any]:
        """First row as a dict (card KPIs)."""
        if self.frame.empty:
            return {}
        return self.frame.iloc[0].to_dict()

    def as_dict(self) -> dict[str, Any]:
        return {
            "kpi_id": self.kpi_id,
            "name": self.name,
            "version": self.version,
            "sql": self.sql,
            "params": self.params,
            "duration_ms": round(self.duration_ms, 2),
            "filters": self.filters,
            "dropped_filters": self.dropped_filters,
            "rows": len(self.frame),
            "error": self.error,
        }


# ----------------------------------------------------------------------------- loading
def load_store(
    path: Path | None = None,
    *,
    allowed_relations: Iterable[str] | None = None,
    blocked_columns: Iterable[str] = (),
) -> dict[str, Any]:
    """Load and validate the YAML store.

    Args:
        path: the store file; defaults to the Olist store (``metrics/kpi_definitions.yaml``).
        allowed_relations: relations a KPI may read; defaults to the Olist gold star schema.
            A workspace-scoped store passes its own published tables instead (Phase 9).
        blocked_columns: column names a definition may not mention (workspace PII policy).

    Raises:
        KpiError: on a missing file, duplicate ids, unknown placeholders, a blocked column or a KPI
            that reads a relation outside the allow-list.
    """
    target = path or DEFAULT_KPI_FILE
    if not target.is_file():
        raise KpiError(f"KPI store not found: {target}")
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:  # pragma: no cover - malformed YAML is a developer error
        raise KpiError(f"invalid YAML in {target}: {exc}") from exc
    return validate_store(raw, allowed_relations=allowed_relations, blocked_columns=blocked_columns)


def validate_store(
    raw: Any,
    *,
    allowed_relations: Iterable[str] | None = None,
    blocked_columns: Iterable[str] = (),
) -> dict[str, Any]:
    """Validate an in-memory store document (a YAML dict or a workspace catalogue entry).

    Split out of :func:`load_store` so a workspace-scoped store — which lives in the workspace's
    semantic catalogue, not in a YAML file — is held to exactly the same rules as the Olist store,
    against its own allow-list.
    """
    if not isinstance(raw, dict) or "kpis" not in raw:
        raise KpiError("expected a mapping with a 'kpis' list")
    if not isinstance(raw["kpis"], list):
        raise KpiError("expected 'kpis' to be a list")

    seen: set[str] = set()
    for entry in raw["kpis"]:
        if not isinstance(entry, dict):
            raise KpiError(f"KPI entry must be a mapping: {entry!r}")
        kpi_id = entry.get("id")
        if not kpi_id:
            raise KpiError(f"KPI without id: {entry}")
        if kpi_id in seen:
            raise KpiError(f"duplicate KPI id: {kpi_id}")
        seen.add(kpi_id)
        sql = entry.get("sql", "")
        if not sql:
            raise KpiError(f"{kpi_id}: missing sql")
        _assert_safe_sql(kpi_id, sql, allowed_relations=allowed_relations, blocked_columns=blocked_columns)
        used = set(re.findall(r"{(\w+)}", sql))
        unknown = used - set(PLACEHOLDERS) - set(FILTER_PLACEHOLDERS)
        if unknown:
            raise KpiError(f"{kpi_id}: unknown placeholders {sorted(unknown)}")
        if entry.get("format") not in FORM_ALLOWLIST:
            raise KpiError(f"{kpi_id}: unsupported format {entry.get('format')!r}")
    return raw


def definitions(store: dict[str, Any] | None = None) -> dict[str, KpiDefinition]:
    """Return ``{kpi_id: KpiDefinition}`` from the store."""
    data = store or load_store()
    out: dict[str, KpiDefinition] = {}
    for entry in data["kpis"]:
        out[entry["id"]] = KpiDefinition(
            id=entry["id"],
            name=entry["name"],
            version=str(entry["version"]),
            unit=entry["unit"],
            format=entry["format"],
            grain=entry["grain"],
            source=entry["source"],
            supports=tuple(entry.get("supports") or ()),
            definition=(entry.get("definition") or "").strip(),
            caveats=tuple(entry.get("caveats") or ()),
            sql=entry["sql"].strip(),
        )
    return out


def _assert_safe_sql(
    kpi_id: str,
    sql: str,
    *,
    allowed_relations: Iterable[str] | None = None,
    blocked_columns: Iterable[str] = (),
) -> None:
    """Reject a definition that is not a single read-only SELECT over its allow-listed relations.

    ``allowed_relations`` defaults to the Olist gold star schema; a workspace-scoped store passes the
    workspace's own published tables so a generated KPI cannot name a table that does not exist in
    *that* workspace. ``blocked_columns`` carries the workspace's PII policy: a definition that
    mentions a blocked column is rejected even if it would only aggregate it.
    """
    allowed = ALLOWED_RELATIONS if allowed_relations is None else frozenset(allowed_relations)
    lowered = sql.lower()
    for keyword in ("insert", "update", "delete", "drop", "create", "alter", "attach", "copy", "pragma"):
        if re.search(rf"\b{keyword}\b", lowered):
            raise KpiError(f"{kpi_id}: forbidden statement keyword {keyword!r}")
    # CTE names are legitimate "relations" in a WITH clause; collect them first and allow them.
    # A quoted identifier ("sales") is matched as well as a bare one: a double-quoted relation that
    # slipped past this regex would bypass the allow-list entirely (Phase 9 hardening).
    ctes = set(re.findall(r'(?:with|,)\s*"?([a-z_][a-z0-9_]*)"?\s+as\s*\(', lowered))
    relations = set(re.findall(r'\b(?:from|join)\s+"?([a-z_][a-z0-9_]*)"?', lowered))
    unknown = {r for r in relations if r not in allowed and r not in ctes and not r.startswith("(")}
    if unknown:
        outside = "star schema" if allowed_relations is None else "this workspace's published tables"
        raise KpiError(f"{kpi_id}: reads relations outside the {outside}: {sorted(unknown)}")
    for column in blocked_columns:
        name = column.lower()
        if name and re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", lowered):
            raise KpiError(f"{kpi_id}: references blocked column {column!r}")


# ----------------------------------------------------------------------------- execution
def _build_filter_sql(
    definition: KpiDefinition,
    filters: KpiFilters,
) -> tuple[dict[str, str], list[Any], list[str]]:
    """Turn the filter state into (placeholder → SQL) plus bound parameters."""
    params: list[Any] = []
    dropped: list[str] = []

    def _in_clause(column: str, values: Iterable[str]) -> str:
        values = list(values)
        if not values:
            return ""
        params.extend(values)
        placeholders = ", ".join("?" for _ in values)
        return f"AND {column} IN ({placeholders})"

    states = regions = ""
    if filters.states:
        if "state" in definition.supports:
            states = _in_clause("customer_state", filters.states)
        else:
            dropped.append("states")
    if filters.regions:
        if "region" not in definition.supports:
            dropped.append("regions")
        elif definition.source == "fact_order_items":
            # fact_order_items carries customer_region directly.
            regions = _in_clause("customer_region", filters.regions)
        else:
            # Only fact_order_items carries customer_region, so fact_orders KPIs resolve the
            # region through a semi-join against dim_customer. A semi-join (never a JOIN) keeps
            # the order grain intact and adds no duplicate rows.
            marks = ", ".join("?" for _ in filters.regions)
            regions = (
                "AND customer_state IN (SELECT state FROM dim_customer "
                f"WHERE region IN ({marks}))"
            )
            params.extend(filters.regions)

    categories = ""
    if filters.categories:
        if "category" in definition.supports:
            categories = _in_clause("category_en", filters.categories)
        else:
            dropped.append("categories")

    sellers = ""
    if filters.sellers:
        if "seller" in definition.supports:
            sellers = _in_clause("seller_key", filters.sellers)
        else:
            dropped.append("sellers")

    # `complete_months_only` only applies to KPIs that join dim_date
    if "{complete_months_only}" in definition.sql and filters.complete_months_only:
        complete = "AND d.is_complete_month"
    else:
        complete = ""

    placeholders = {
        "date_from": filters.date_from,
        "date_to": filters.date_to,
        "states": states,
        "regions": regions,
        "categories": categories,
        "sellers": sellers,
        "complete_months_only": complete,
    }
    # date bounds are literal ISO dates; they are validated by the caller, not interpolated raw
    for key in ("date_from", "date_to"):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", placeholders[key]):
            raise KpiError(f"invalid date bound {key}={placeholders[key]!r}")
    return placeholders, params, dropped


def run(
    kpi_id: str,
    filters: KpiFilters,
    conn: duckdb.DuckDBPyConnection,
    *,
    store: dict[str, Any] | None = None,
    view: Any = None,
) -> KpiResult:
    """Execute one KPI and return the result with its SQL trace.

    Args:
        kpi_id: id from ``metrics/kpi_definitions.yaml`` (or a workspace's generated store).
        filters: dashboard filter state.
        conn: an open DuckDB connection (read-only in the app; read_write in tests).
        store: preloaded store (avoids re-reading YAML per widget).
        view: optional :class:`platform_core.schema_view.SchemaView` for a workspace-scoped store.
            When supplied, the definition must read only tables in the view and must not mention a
            blocked column — the same allow-list the SQL guard enforces for Ask Meridian (Phase 9).

    Raises:
        KeyError: unknown KPI id.
        KpiError: definition or execution failure — the caller renders it as an error card.
    """
    data = store or load_store()
    all_defs = definitions(data)
    if kpi_id not in all_defs:
        raise KeyError(f"unknown KPI {kpi_id!r}")
    definition = all_defs[kpi_id]
    if view is not None:
        tables = frozenset(getattr(view, "tables", ()))
        blocked = tuple(getattr(view, "blocked_columns", {}) or ())
        _assert_safe_sql(kpi_id, definition.sql, allowed_relations=tables, blocked_columns=blocked)
        if definition.source not in tables:
            raise KpiError(f"{kpi_id}: source {definition.source!r} is not a table of this workspace")

    placeholders, params, dropped = _build_filter_sql(definition, filters)
    sql = definition.sql.format(**placeholders)
    sql = "SELECT * FROM (" + sql + ") AS kpi_result"

    started = time.perf_counter()
    try:
        # KPI SQL is written against the gold star schema by name; resolve it via search_path so
        # the definitions stay portable (the same text runs on Snowflake/BigQuery with a schema
        # prefix) and so a definition can never reference bronze by accident.
        conn.execute("SET search_path = 'main_gold'")
        frame = conn.execute(sql, params).fetch_df()
    except duckdb.Error as exc:
        return KpiResult(
            kpi_id=kpi_id,
            name=definition.name,
            version=definition.version,
            frame=pd.DataFrame(),
            sql=sql,
            params=params,
            duration_ms=(time.perf_counter() - started) * 1000,
            filters=filters.as_dict(),
            dropped_filters=dropped,
            error=f"{type(exc).__name__}: {exc}",
        )
    return KpiResult(
        kpi_id=kpi_id,
        name=definition.name,
        version=definition.version,
        frame=frame,
        sql=sql,
        params=params,
        duration_ms=(time.perf_counter() - started) * 1000,
        filters=filters.as_dict(),
        dropped_filters=dropped,
    )


def run_many(
    kpi_ids: Iterable[str],
    filters: KpiFilters,
    conn: duckdb.DuckDBPyConnection,
    *,
    store: dict[str, Any] | None = None,
    view: Any = None,
) -> dict[str, KpiResult]:
    """Run several KPIs; a failing KPI never breaks the page."""
    data = store or load_store()
    results: dict[str, KpiResult] = {}
    for kpi_id in kpi_ids:
        try:
            results[kpi_id] = run(kpi_id, filters, conn, store=data, view=view)
        except (KeyError, KpiError) as exc:  # pragma: no cover - defensive
            log.error("KPI %s failed to resolve: %s", kpi_id, exc)
            results[kpi_id] = KpiResult(
                kpi_id=kpi_id,
                name=kpi_id,
                version="?",
                frame=pd.DataFrame(),
                sql="",
                params=[],
                duration_ms=0.0,
                filters=filters.as_dict(),
                error=str(exc),
            )
    return results


def dimension_values(conn: duckdb.DuckDBPyConnection, dimension: str, store: dict[str, Any] | None = None) -> list[str]:
    """Distinct values for a filter control, read from the gold layer."""
    data = store or load_store()
    sql = data.get("dimension_values", {}).get(dimension)
    if not sql:
        return []
    try:
        conn.execute("SET search_path = 'main_gold'")
        return [str(row[0]) for row in conn.execute(sql).fetchall() if row[0] is not None]
    except duckdb.Error as exc:  # pragma: no cover - defensive
        log.warning("cannot read dimension %s: %s", dimension, exc)
        return []


def catalogue(store: dict[str, Any] | None = None) -> pd.DataFrame:
    """All KPI definitions as a dataframe (rendered on the governance/KPI page)."""
    defs = definitions(store)
    rows = [
        {
            "kpi": d.id,
            "name": d.name,
            "version": d.version,
            "grain": d.grain,
            "source": d.source,
            "unit": d.unit,
            "format": d.format,
            "supports": ", ".join(d.supports) or "—",
            "caveats": len(d.caveats),
            "fingerprint": d.fingerprint(),
        }
        for d in defs.values()
    ]
    return pd.DataFrame(rows)


__all__ = [
    "DEFAULT_KPI_FILE",
    "validate_store",
    "KpiDefinition",
    "KpiError",
    "KpiFilters",
    "KpiResult",
    "catalogue",
    "definitions",
    "dimension_values",
    "load_store",
    "run",
    "run_many",
    "validate_store",
]
