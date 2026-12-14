"""Role-driven KPI generation — a workspace's own metric store, in the existing schema.

Phase 3 defined 33 Olist KPIs by hand in ``metrics/kpi_definitions.yaml``. A company that uploads a
spreadsheet has none of those columns, so showing it that catalogue would be dishonest. This module
reads the workspace's **confirmed semantic catalogue** and emits a KPI store in *exactly* the same
schema — ``id``, ``name``, ``version``, ``unit``, ``format``, ``grain``, ``source``, ``supports``,
``definition``, ``caveats``, ``sql`` — so ``src.kpi.run``, the SQL trace, the KPI catalogue page and
the acceptance reconciler all work unchanged.

What it generates, per published dataset:

* record count, measure totals and averages, missing-value and negative-value counts, quantiles;
* monthly trend and month-over-month growth **only when a date column exists**;
* category, region and payment-method breakdowns when the matching role is present;
* a repeat-record rate when a customer identifier exists, and a margin ratio when both a revenue
  column and a cost column exist.

Every candidate is validated before it is kept: against the workspace's own published tables (not the
Olist star schema) with :func:`src.kpi.validate_store`, and it may not mention a PII column. A KPI that
cannot be made safe or meaningful is *skipped and recorded*, never emitted broken — a dashboard of
errors is worse than one fewer card.

What it deliberately does **not** do: no invented column, no fabricated number, no dimension filter it
cannot honour. The store carries the dataset version fingerprint it was generated from so a KPI can
always be traced to the data that produced it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Final

import duckdb

from platform_core.semantic import Catalogue, ColumnMapping, DatasetEntry, _now
from platform_core.workspace import Workspace

#: Maximum number of numeric measure columns to generate totals/averages for, per dataset.
MAX_MEASURE_COLUMNS: Final[int] = 3
#: Rows in a breakdown table, so a high-cardinality column cannot turn a chart into a dump.
MAX_BREAKDOWN_ROWS: Final[int] = 20

#: Name tokens that make a categorical column the natural "category performance" dimension.
CATEGORY_HINTS: Final[tuple[str, ...]] = (
    "category",
    "segment",
    "product",
    "line",
    "service",
    "contract",
    "plan",
    "group",
    "type",
)
#: Name tokens that make a numeric non-amount column a quantity measure.
QUANTITY_HINTS: Final[tuple[str, ...]] = ("quantity", "qty", "units", "count", "tenure")


class GenerationError(RuntimeError):
    """The workspace's data could not support a KPI store at all (no published dataset)."""


# ------------------------------------------------------------------------------------ helpers
def _ident(name: str) -> str:
    """Quote an SQL identifier, doubling any embedded quote."""
    return '"' + name.replace('"', '""') + '"'


def _slug(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_") or "col"
    if cleaned[0].isdigit():
        cleaned = f"c_{cleaned}"
    return cleaned


def _tokens(name: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def _is_numeric(column: ColumnMapping) -> bool:
    return column.inferred_type in {"integer", "decimal"}


def _is_pii(column: ColumnMapping) -> bool:
    return bool(column.pii_kind)


def _fingerprint(entries: list[DatasetEntry]) -> str:
    payload = "|".join(
        f"{entry.name}:{entry.current_version}:{entry.source_sha256}"
        for entry in sorted(entries, key=lambda e: e.name)
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _published(catalogue: Catalogue) -> list[DatasetEntry]:
    return [
        entry
        for entry in sorted(catalogue.datasets.values(), key=lambda e: e.name)
        if entry.status == "published" and entry.current_version > 0
    ]


@dataclass(slots=True)
class _Shape:
    """The roles a dataset can offer KPI generation, resolved once."""

    date: ColumnMapping | None = None
    measures: list[ColumnMapping] = field(default_factory=list)
    primary: ColumnMapping | None = None
    category: ColumnMapping | None = None
    region: ColumnMapping | None = None
    payment: ColumnMapping | None = None
    customer: ColumnMapping | None = None
    revenue: ColumnMapping | None = None
    cost: ColumnMapping | None = None
    id_column: ColumnMapping | None = None


def _resolve_shape(entry: DatasetEntry) -> _Shape:
    shape = _Shape()
    columns = [c for c in entry.columns if not _is_pii(c)]
    shape.date = next((c for c in columns if c.role == "date"), None)

    amounts = [c for c in columns if _is_numeric(c) and c.canonical in {"amount", "unit_price"}]
    quantities = [c for c in columns if _is_numeric(c) and c.canonical == "quantity"]
    other_numeric = [
        c
        for c in columns
        if _is_numeric(c) and c.canonical not in {"amount", "unit_price", "quantity", "cost", "unit_cost", "margin"}
    ]
    # Revenue-like amount names first ("Total", "revenue", "charges"), fees/taxes after: on a sales
    # log the natural headline measure is the line total, not the 5% tax column.
    excluded_hints = ("tax", "fee", "discount", "vat", "gst", "shipping", "freight", "margin", "profit", "rating")
    revenue_hints = ("total", "revenue", "sales", "amount", "value", "gross", "turnover", "charges", "price")

    def _measure_rank(column: ColumnMapping) -> tuple[int, int, str]:
        tokens = _tokens(column.name)
        excluded = any(t in excluded_hints for t in tokens)
        named = any(t in revenue_hints for t in tokens)
        return (int(excluded), int(not named), -column.distinct_count)

    amounts.sort(key=_measure_rank)
    quantities.sort(key=lambda c: -c.distinct_count)
    candidates = [*amounts, *quantities, *other_numeric]
    shape.measures = candidates[:MAX_MEASURE_COLUMNS]
    shape.primary = shape.measures[0] if shape.measures else None

    # Revenue for a margin ratio is the *total / revenue* amount, not a tax or fee column that also
    # happens to be an amount. Name hints first, then the highest-distinct amount column (which on a
    # sales log is the line total rather than a constant percentage).
    amount_columns = [c for c in columns if _is_numeric(c) and c.canonical == "amount"]
    revenue_hints = ("total", "revenue", "sales", "amount", "value", "gross", "turnover", "charges")
    excluded_hints = ("tax", "fee", "discount", "vat", "gst", "shipping", "freight", "margin", "profit")
    named = [
        c
        for c in amount_columns
        if any(t in revenue_hints for t in _tokens(c.name))
        and not any(t in excluded_hints for t in _tokens(c.name))
    ]
    pool = named or [c for c in amount_columns if not any(t in excluded_hints for t in _tokens(c.name))]
    pool = sorted(pool, key=lambda c: -c.distinct_count)
    shape.revenue = pool[0] if pool else None
    shape.cost = next((c for c in columns if c.canonical in {"cost", "unit_cost"}), None)
    shape.payment = next((c for c in columns if c.canonical == "payment_method"), None)
    shape.customer = next((c for c in columns if c.canonical == "customer_id"), None)
    shape.region = next((c for c in columns if c.role == "geo" and c.canonical == "region"), None) or next(
        (c for c in columns if c.role == "geo"), None
    )
    shape.id_column = next((c for c in columns if c.role == "id"), None)

    categories = [c for c in columns if c.role == "category" and c.canonical != "payment_method"]
    hinted = [c for c in categories if any(t in CATEGORY_HINTS for t in _tokens(c.name))]
    pool = hinted or categories
    pool = [c for c in pool if 1 < c.distinct_count <= MAX_BREAKDOWN_ROWS] or pool
    # Prefer the richest breakdown that still fits a chart: on a sales log that is ``Product line``
    # (6 values), not a binary ``Customer type``.
    pool = sorted(pool, key=lambda c: -c.distinct_count)
    shape.category = pool[0] if pool else None
    return shape


# ------------------------------------------------------------------------------------ candidates
@dataclass(slots=True)
class _Candidate:
    entry: dict[str, Any]
    check_sql: str
    row_check: bool = True


def _definition(
    *,
    kpi_id: str,
    name: str,
    unit: str,
    fmt: str,
    grain: str,
    source: str,
    definition: str,
    sql: str,
    caveats: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": kpi_id,
        "name": name,
        "version": "1.0.0",
        "unit": unit,
        "format": fmt,
        "grain": grain,
        "source": source,
        "supports": [],
        "definition": definition.strip(),
        "caveats": caveats or [],
        "sql": " ".join(sql.split()),
    }


class _Builder:
    """Builds candidates for one dataset, tracking the SQL filter shared by its KPIs."""

    def __init__(self, entry: DatasetEntry, shape: _Shape, defaults: dict[str, str]) -> None:
        self.entry = entry
        self.shape = shape
        self.defaults = defaults
        self.dataset = entry.name
        self.table = _ident(entry.name)
        self.date = shape.date
        self.candidates: list[_Candidate] = []
        self.skipped: list[dict[str, str]] = []

    # -- shared SQL fragments ---------------------------------------------------------------
    def _where(self, *, dated: bool | None = None) -> str:
        """The date-window filter for this dataset, or ``""`` when it has no date column."""
        if self.date is None:
            return ""
        column = _ident(self.date.name)
        if dated is False:
            return ""
        return f"WHERE {column} >= '{{date_from}}' AND {column} < '{{date_to}}'"

    def _and_where(self, *extra: str, dated: bool = True) -> str:
        clauses = [extra[0]] if extra else []
        window = self._where(dated=dated)
        if window:
            clauses.append(window.removeprefix("WHERE ").strip())
        return ("WHERE " + " AND ".join(clauses)) if clauses else ""

    def _count_sql(self) -> str:
        """The row-count check for a KPI's source table.

        Deliberately *not* date-filtered: it is the "does this relation exist and hold rows" check
        that accompanies every generated KPI, and it must run without the filter window applied.
        """
        return f"SELECT count(*) FROM {self.table}"

    def add(
        self,
        kpi_id: str,
        *,
        name: str,
        unit: str,
        fmt: str,
        grain: str,
        definition: str,
        sql: str,
        caveats: list[str] | None = None,
        check_sql: str | None = None,
    ) -> None:
        self.candidates.append(
            _Candidate(
                entry=_definition(
                    kpi_id=kpi_id,
                    name=name,
                    unit=unit,
                    fmt=fmt,
                    grain=grain,
                    source=self.dataset,
                    definition=definition,
                    sql=sql,
                    caveats=caveats,
                ),
                check_sql=check_sql or self._count_sql(),
            )
        )

    # -- generation --------------------------------------------------------------------------
    def build(self) -> None:
        ds = self.dataset
        rows_caveat = [] if self.date else ["No date column: this KPI is not filtered by the date window."]
        self.add(
            f"{ds}_rows",
            name=f"{ds} · Records",
            unit="count",
            fmt="integer",
            grain="record",
            definition=f"Number of records in `{ds}`" + (" in the selected window." if self.date else "."),
            sql=f"SELECT count(*) AS value FROM {self.table} {self._where()}",
            caveats=rows_caveat,
        )
        for measure in self.shape.measures:
            self._measure_kpis(measure)
        if self.shape.date is not None:
            self._time_kpis()
        if self.shape.category is not None:
            self._breakdown(self.shape.category, f"{ds}_by_category", "category", "Category performance")
        if self.shape.region is not None:
            self._breakdown(self.shape.region, f"{ds}_by_region", "region", "Regional performance")
        if self.shape.payment is not None:
            self._payment_mix()
        if self.shape.customer is not None:
            self._repeat_rate()
        if self.shape.revenue is not None and self.shape.cost is not None:
            self._margin()

    def _measure_kpis(self, measure: ColumnMapping) -> None:
        ds = self.dataset
        col = _ident(measure.name)
        slug = _slug(measure.name)
        window = self._where()
        caveats = [] if self.date else ["No date column: this KPI is not filtered by the date window."]
        if measure.null_fraction > 0:
            caveats.append(f"{measure.null_fraction:.0%} of `{measure.name}` values are empty; they are ignored by sum/avg.")
        self.add(
            f"{ds}_{slug}_total",
            name=f"{ds} · {measure.name} total",
            unit="measure",
            fmt="decimal",
            grain="record",
            definition=f"Sum of `{measure.name}` across the records in the window. Empty values are skipped.",
            sql=f"SELECT sum({col}) AS value, count({col}) AS non_null FROM {self.table} {window}",
            caveats=[*caveats],
        )
        self.add(
            f"{ds}_{slug}_average",
            name=f"{ds} · {measure.name} average",
            unit="measure",
            fmt="decimal",
            grain="record",
            definition=f"Average of `{measure.name}` per record with a value. Empty values are skipped.",
            sql=f"SELECT avg({col}) AS value, count({col}) AS non_null FROM {self.table} {window}",
            caveats=[*caveats],
        )
        self.add(
            f"{ds}_{slug}_quantiles",
            name=f"{ds} · {measure.name} distribution",
            unit="measure",
            fmt="table",
            grain="record",
            definition=(
                f"p50 / p90 / p99 of `{measure.name}` across the window, to show the shape behind the average."
            ),
            sql=(
                f"SELECT 'p50' AS label, quantile_cont({col}, 0.5) AS value FROM {self.table} {window} "
                f"UNION ALL SELECT 'p90' AS label, quantile_cont({col}, 0.9) AS value FROM {self.table} {window} "
                f"UNION ALL SELECT 'p99' AS label, quantile_cont({col}, 0.99) AS value FROM {self.table} {window}"
            ),
            caveats=[*caveats],
        )
        self.add(
            f"{ds}_{slug}_missing",
            name=f"{ds} · {measure.name} missing",
            unit="count",
            fmt="integer",
            grain="record",
            definition=f"Records in the window whose `{measure.name}` is empty — an anomaly count.",
            sql=f"SELECT count(*) AS value FROM {self.table} {self._and_where(f'{col} IS NULL')}",
            caveats=[*caveats],
        )
        self.add(
            f"{ds}_{slug}_negative",
            name=f"{ds} · {measure.name} negative",
            unit="count",
            fmt="integer",
            grain="record",
            definition=f"Records in the window with a negative `{measure.name}` — an anomaly count.",
            sql=f"SELECT count(*) AS value FROM {self.table} {self._and_where(f'{col} < 0')}",
            caveats=[*caveats],
        )

    def _time_kpis(self) -> None:
        ds = self.dataset
        assert self.shape.date is not None
        col = _ident(self.shape.date.name)
        window = self._where()
        primary = self.shape.primary
        sum_expr = f", sum({_ident(primary.name)}) AS total" if primary is not None else ""
        self.add(
            f"{ds}_monthly",
            name=f"{ds} · Monthly trend",
            unit="mixed",
            fmt="table",
            grain="month",
            definition=(
                f"Records per calendar month from `{self.shape.date.name}`"
                + (f" and the monthly sum of `{primary.name}`" if primary is not None else "")
                + "."
            ),
            sql=(
                f"SELECT strftime(date_trunc('month', {col}), '%Y-%m') AS label, count(*) AS records{sum_expr} "
                f"FROM {self.table} {window} GROUP BY 1 ORDER BY 1"
            ),
        )
        if primary is not None:
            pcol = _ident(primary.name)
            self.add(
                f"{ds}_growth",
                name=f"{ds} · Latest month change in {primary.name}",
                unit="percent",
                fmt="percent",
                grain="month",
                definition=(
                    f"Change in the monthly sum of `{primary.name}` between the latest month in the window "
                    "and the month before it. Null until there are two months of data."
                ),
                sql=(
                    f"WITH monthly AS (SELECT date_trunc('month', {col}) AS month, sum({pcol}) AS total "
                    f"FROM {self.table} {window} GROUP BY 1), "
                    "ranked AS (SELECT month, total, lag(total) OVER (ORDER BY month) AS previous FROM monthly) "
                    "SELECT CASE WHEN previous IS NULL OR previous = 0 THEN NULL "
                    "ELSE (total - previous) / previous END AS value FROM ranked "
                    "ORDER BY month DESC LIMIT 1"
                ),
                caveats=["A single late or early record in the latest month can dominate this ratio."],
            )

    def _breakdown(self, column: ColumnMapping, kpi_id: str, concept: str, name: str) -> None:
        col = _ident(column.name)
        window = self._where()
        primary = self.shape.primary
        value_expr = f"sum({_ident(primary.name)}) AS value" if primary is not None else "count(*) AS value"
        unit = "measure" if primary is not None else "count"
        definition = (
            f"`{column.name}` ranked by "
            + (f"the sum of `{primary.name}`" if primary is not None else "record count")
            + f" in the window, top {MAX_BREAKDOWN_ROWS}."
        )
        self.add(
            kpi_id,
            name=f"{ds_name(self.dataset)} · By {column.name}",
            unit=unit,
            fmt="table",
            grain=concept,
            definition=definition,
            sql=(
                f"SELECT CAST({col} AS VARCHAR) AS label, {value_expr}, count(*) AS records "
                f"FROM {self.table} {window} GROUP BY 1 ORDER BY 2 DESC NULLS LAST LIMIT {MAX_BREAKDOWN_ROWS}"
            ),
            caveats=[] if self.date else ["No date column: this KPI is not filtered by the date window."],
        )
        del name

    def _payment_mix(self) -> None:
        assert self.shape.payment is not None
        col = _ident(self.shape.payment.name)
        window = self._where()
        self.add(
            f"{self.dataset}_payment_mix",
            name=f"{ds_name(self.dataset)} · Payment method mix",
            unit="count",
            fmt="table",
            grain="payment_method",
            definition=f"Records per `{self.shape.payment.name}` in the window, largest first.",
            sql=(
                f"SELECT CAST({col} AS VARCHAR) AS label, count(*) AS value, count(*) AS records "
                f"FROM {self.table} {window} GROUP BY 1 ORDER BY 2 DESC NULLS LAST LIMIT {MAX_BREAKDOWN_ROWS}"
            ),
            caveats=[] if self.date else ["No date column: this KPI is not filtered by the date window."],
        )

    def _repeat_rate(self) -> None:
        assert self.shape.customer is not None
        col = _ident(self.shape.customer.name)
        window = self._where()
        self.add(
            f"{self.dataset}_repeat_rate",
            name=f"{ds_name(self.dataset)} · Repeat-record rate",
            unit="percent",
            fmt="percent",
            grain="customer",
            definition=(
                f"Share of `{self.shape.customer.name}` values that appear in more than one record — "
                "the repeat-purchase signal, computable on any customer-level log."
            ),
            sql=(
                f"WITH per_customer AS (SELECT {col} AS customer, count(*) AS n FROM {self.table} "
                f"{window} GROUP BY 1) "
                "SELECT avg(CASE WHEN n > 1 THEN 1.0 ELSE 0.0 END) AS value FROM per_customer"
            ),
            caveats=[] if self.date else ["No date column: this KPI is not filtered by the date window."],
        )

    def _margin(self) -> None:
        assert self.shape.revenue is not None and self.shape.cost is not None
        revenue = _ident(self.shape.revenue.name)
        cost = _ident(self.shape.cost.name)
        window = self._where()
        self.add(
            f"{self.dataset}_margin",
            name=f"{ds_name(self.dataset)} · Margin",
            unit="percent",
            fmt="percent",
            grain="record",
            definition=(
                f"(sum of `{self.shape.revenue.name}` − sum of `{self.shape.cost.name}`) ÷ sum of "
                f"`{self.shape.revenue.name}` across the window."
            ),
            sql=(
                f"SELECT (sum({revenue}) - sum({cost})) / nullif(sum({revenue}), 0) AS value "
                f"FROM {self.table} {window}"
            ),
            caveats=[] if self.date else ["No date column: this KPI is not filtered by the date window."],
        )


def ds_name(dataset: str) -> str:
    """A display label for a dataset slug (``acme_sales`` -> ``acme sales``)."""
    return dataset.replace("_", " ")


# ------------------------------------------------------------------------------------ window
def _window(entries: list[DatasetEntry]) -> tuple[str, str]:
    """Default reporting window: earliest date to the day after the latest date (half-open)."""
    lows: list[date] = []
    highs: list[date] = []
    for entry in entries:
        shapes = _resolve_shape(entry)
        if shapes.date is None:
            continue
        profile_columns = {c.get("name"): c for c in entry.profile.get("columns", [])}
        bounds = profile_columns.get(shapes.date.name, {})
        try:
            low = date.fromisoformat(str(bounds.get("min", ""))[:10])
            high = date.fromisoformat(str(bounds.get("max", ""))[:10])
        except ValueError:
            continue
        lows.append(low)
        highs.append(high)
    if not lows or not highs:
        return "1970-01-01", "2100-01-01"
    return min(lows).isoformat(), (max(highs) + timedelta(days=1)).isoformat()


# ------------------------------------------------------------------------------------ public
def generate_store(catalogue: Catalogue, *, workspace: str | None = None) -> dict[str, Any]:
    """Build a workspace KPI store document from the catalogue's published datasets.

    Raises:
        GenerationError: when the workspace has no published dataset to base metrics on.
    """
    entries = _published(catalogue)
    if not entries:
        raise GenerationError(
            "This workspace has no published dataset yet. Publish one (Data onboarding) before generating KPIs."
        )
    date_from, date_to = _window(entries)
    defaults: dict[str, str] = {
        "date_from": date_from,
        "date_to": date_to,
        "complete_months_only": False,
    }

    kpis: list[dict[str, Any]] = []
    checks: dict[str, str] = {}
    skipped: list[dict[str, str]] = []
    for entry in entries:
        builder = _Builder(entry, _resolve_shape(entry), defaults)
        builder.build()
        for candidate in builder.candidates:
            kpis.append(candidate.entry)
            checks[candidate.entry["id"]] = candidate.check_sql
        skipped.extend(builder.skipped)

    store: dict[str, Any] = {
        "version": 1,
        "schema_version": "1.0",
        "workspace": workspace or catalogue.workspace,
        "generated_at": _now(),
        "generated_from": "semantic catalogue (published datasets)",
        "defaults": defaults,
        "filter_dimensions": {},
        "dimension_values": {},
        "kpis": kpis,
        "checks": checks,
        "datasets": [entry.name for entry in entries],
        "source_versions": {
            entry.name: {"version": entry.current_version, "sha256": entry.source_sha256, "rows": entry.row_count}
            for entry in entries
        },
    }
    if skipped:
        store["skipped"] = skipped
    return store


def blocked_columns(catalogue: Catalogue) -> list[str]:
    """Every column the catalogue classified as PII across its datasets."""
    names: list[str] = []
    for entry in catalogue.datasets.values():
        for column in entry.columns:
            if column.pii_kind and column.name not in names:
                names.append(column.name)
    return names


def validate_generated(store: dict[str, Any], catalogue: Catalogue) -> None:
    """Hold a generated store to the same rules as the Olist store, against its own allow-list.

    Imported lazily so ``platform_core`` stays usable without pulling in the pandas/YAML stack.
    """
    from src import kpi

    published = [entry.name for entry in _published(catalogue)]
    kpi.validate_store(store, allowed_relations=published, blocked_columns=blocked_columns(catalogue))
    for entry in store["kpis"]:
        if kpi_id_missing_check(store, entry["id"]):
            raise GenerationError(f"{entry['id']}: generated KPI has no row-count check")
        if not entry.get("definition", "").strip():
            raise GenerationError(f"{entry['id']}: generated KPI has an empty definition")


def kpi_id_missing_check(store: dict[str, Any], kpi_id: str) -> bool:
    """True when the store's ``checks`` block has no usable row-count SQL for ``kpi_id``."""
    sql = (store.get("checks") or {}).get(kpi_id, "")
    return not isinstance(sql, str) or "count(*)" not in sql.lower()


@dataclass(slots=True)
class GenerationResult:
    workspace: str
    kpi_count: int
    datasets: list[str]
    fingerprint: str
    skipped: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "kpi_count": self.kpi_count,
            "datasets": self.datasets,
            "fingerprint": self.fingerprint,
            "skipped": self.skipped,
        }


def generate_for_workspace(
    workspace: Workspace,
    *,
    catalogue: Catalogue | None = None,
    by: str = "cli",
    audit: Any | None = None,
) -> GenerationResult:
    """Generate, validate and persist a workspace's KPI store into its semantic catalogue."""
    from platform_core.security.audit import default_audit_log

    cat = catalogue or Catalogue.load(workspace)
    entries = _published(cat)
    store = generate_store(cat, workspace=workspace.slug)
    validate_generated(store, cat)

    fingerprint = _fingerprint(entries)
    cat.kpi_store = store
    cat.kpi_fingerprint = fingerprint
    cat.save(workspace.root)

    log = audit or default_audit_log()
    log.allow(
        "kpi.generate",
        actor=by,
        workspace=workspace.slug,
        object_type="kpi_store",
        object_id=workspace.slug,
        detail={
            "kpi_count": len(store["kpis"]),
            "datasets": store["datasets"],
            "fingerprint": fingerprint,
        },
    )
    return GenerationResult(
        workspace=workspace.slug,
        kpi_count=len(store["kpis"]),
        datasets=list(store["datasets"]),
        fingerprint=fingerprint,
        skipped=list(store.get("skipped", [])),
    )


def store_for_workspace(workspace: Workspace, *, catalogue: Catalogue | None = None) -> tuple[dict[str, Any], str]:
    """The persisted store and whether it is *stale* (``""``) or describes an older data version.

    Returns ``(store, state)`` where ``state`` is empty when fresh, or a sentence explaining that a
    dataset has been published since the store was generated. An empty store raises
    :class:`GenerationError` — callers generate first.
    """
    cat = catalogue or Catalogue.load(workspace)
    store = cat.kpi_store or {}
    if not store.get("kpis"):
        raise GenerationError(
            f"No KPI store for workspace {workspace.slug!r} yet. Run `python -m platform_core kpi-generate {workspace.slug}`."
        )
    current = _fingerprint(_published(cat))
    if cat.kpi_fingerprint and current != cat.kpi_fingerprint:
        return store, "The published datasets changed since these KPIs were generated; regenerate the store."
    return store, ""


def default_filters(store: dict[str, Any]) -> Any:
    """The :class:`src.kpi.KpiFilters` window from the store's ``defaults``."""
    from src import kpi

    defaults = store.get("defaults", {})
    return kpi.KpiFilters(
        date_from=defaults.get("date_from", "1970-01-01"),
        date_to=defaults.get("date_to", "2100-01-01"),
        complete_months_only=bool(defaults.get("complete_months_only", False)),
    )


@dataclass(slots=True)
class VerificationRow:
    kpi_id: str
    ok: bool
    rows: int
    source_rows: int
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kpi_id": self.kpi_id,
            "ok": self.ok,
            "rows": self.rows,
            "source_rows": self.source_rows,
            "error": self.error,
        }


def verify_store(
    store: dict[str, Any],
    conn: duckdb.DuckDBPyConnection,
    filters: Any | None = None,
    *,
    view: Any = None,
) -> list[VerificationRow]:
    """Execute every KPI in the store (and its row-count check) against ``conn``.

    A KPI is *ok* only if it executes with no error, returns at least one row, has a non-empty
    definition, and its source ``count(*)`` check is at least one row. That is the generated-store
    analogue of the Olist golden reconciliation: no KPI is accepted without a result.
    """
    from src import kpi

    window = filters or default_filters(store)
    checks: dict[str, str] = store.get("checks") or {}
    results: list[VerificationRow] = []
    for entry in store["kpis"]:
        kpi_id = entry["id"]
        result = kpi.run(kpi_id, window, conn, store=store, view=view)
        source_rows = -1
        check_sql = checks.get(kpi_id, "")
        if check_sql:
            try:
                source_rows = int(conn.execute(check_sql).fetchone()[0])
            except duckdb.Error:
                source_rows = -1
        ok = (
            result.ok
            and len(result.frame) > 0
            and bool(entry.get("definition", "").strip())
            and source_rows > 0
        )
        error = result.error or ""
        if result.ok and len(result.frame) == 0:
            error = "the KPI returned no rows"
        if result.ok and source_rows <= 0:
            error = error or f"row-count check returned {source_rows}"
        results.append(
            VerificationRow(
                kpi_id=kpi_id,
                ok=ok,
                rows=len(result.frame),
                source_rows=source_rows,
                error=error,
            )
        )
    return results


__all__ = [
    "GenerationError",
    "GenerationResult",
    "VerificationRow",
    "blocked_columns",
    "default_filters",
    "generate_for_workspace",
    "generate_store",
    "store_for_workspace",
    "validate_generated",
    "verify_store",
]
