"""The capability matrix — what a workspace's data *can* support, and what it cannot.

Phase 7 made every company's data isolated. Phase 8 made it trustworthy and queryable. Phase 9 is
where the product stops pretending everyone has Olist's data: a telecom churn table has no delivery
dates, an order log may have no cost column, and a dataset with no date column cannot support a single
time series. Pretending otherwise produces a dashboard of zeros, which is worse than saying no.

Every capability is a named question ("time series", "margin", "regional analysis") with explicit
*requirements* — a date column, a numeric measure, a cost column — that are checked against the
**confirmed semantic catalogue** of the workspace's published datasets. A missing requirement is
reported with a reason that names what is absent, e.g.::

    margin unavailable: no cost or unit-cost column
    time series unavailable: no date column

The matrix only considers datasets whose status is ``published``: a draft is not queryable, so
claiming a capability from it would be a promise the database cannot keep.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from platform_core.semantic import Catalogue, ColumnMapping, DatasetEntry

#: Month-span threshold below which forecasting is not offered (Phase 11 consumes this).
MIN_FORECAST_MONTHS: Final[int] = 6


@dataclass(frozen=True, slots=True)
class Requirement:
    """One condition a capability needs, and whether the catalogue satisfies it."""

    key: str
    description: str
    missing_reason: str
    satisfied: bool
    found_in: tuple[str, ...] = ()

    @property
    def witnesses(self) -> tuple[str, ...]:
        """Column-level matches (``dataset.column``) for this requirement."""
        return tuple(item for item in self.found_in if "." in item)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "description": self.description,
            "missing_reason": self.missing_reason,
            "satisfied": self.satisfied,
            "found_in": list(self.found_in),
        }


@dataclass(frozen=True, slots=True)
class Capability:
    """One question the data can answer — or a named reason it cannot."""

    id: str
    name: str
    kind: str  # "metric" | "analysis" | "ml" | "page"
    description: str
    requirements: tuple[Requirement, ...]
    unlocks_pages: tuple[str, ...] = ()
    unlocks_ml: tuple[str, ...] = ()

    @property
    def available(self) -> bool:
        return bool(self.requirements) and all(r.satisfied for r in self.requirements)

    @property
    def missing(self) -> tuple[Requirement, ...]:
        return tuple(r for r in self.requirements if not r.satisfied)

    @property
    def evidence(self) -> str:
        """The column(s) that satisfy each content requirement, e.g. ``date: sales.Date; cost: sales.Cost``.

        Showing one witness per requirement is what makes a capability claim checkable: a reviewer
        sees *which* column unlocked "margin" without the matrix turning into a wall of text. The
        "a published dataset exists" precondition is a separate fact (``datasets``) and is not
        repeated as evidence on every row.
        """
        if not self.available:
            return ""
        parts: list[str] = []
        for requirement in self.requirements:
            if requirement.key == "published_dataset":
                continue
            witnesses = [item for item in requirement.found_in if "." in item]
            if witnesses:
                parts.append(f"{requirement.key}: {', '.join(witnesses[:2])}" + ("…" if len(witnesses) > 2 else ""))
            else:
                parts.append(f"{requirement.key}: {', '.join(requirement.found_in[:3])}")
        if not parts:
            return "published dataset"
        return "; ".join(parts)

    @property
    def reason(self) -> str:
        """Empty when available; otherwise ``"<subject> unavailable: <what is missing>"``."""
        if self.available:
            return ""
        subject = self.name.lower()
        reasons: list[str] = []
        for requirement in self.missing:
            if requirement.missing_reason not in reasons:
                reasons.append(requirement.missing_reason)
        return f"{subject} unavailable: " + "; ".join(reasons)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "description": self.description,
            "available": self.available,
            "reason": self.reason,
            "evidence": self.evidence,
            "requirements": [r.as_dict() for r in self.requirements],
            "unlocks_pages": list(self.unlocks_pages),
            "unlocks_ml": list(self.unlocks_ml),
        }


@dataclass(frozen=True, slots=True)
class CapabilityMatrix:
    """The full matrix for one workspace, evaluated at a point in time."""

    workspace: str
    datasets: tuple[str, ...]
    capabilities: tuple[Capability, ...]
    kpi_count: int = 0

    def get(self, capability_id: str) -> Capability:
        for capability in self.capabilities:
            if capability.id == capability_id:
                return capability
        raise KeyError(f"unknown capability {capability_id!r}")

    def reason(self, capability_id: str) -> str:
        return self.get(capability_id).reason

    def available(self) -> tuple[Capability, ...]:
        return tuple(c for c in self.capabilities if c.available)

    def unavailable(self) -> tuple[Capability, ...]:
        return tuple(c for c in self.capabilities if not c.available)

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "datasets": list(self.datasets),
            "kpi_count": self.kpi_count,
            "available": [c.id for c in self.available()],
            "unavailable": [{"id": c.id, "reason": c.reason} for c in self.unavailable()],
            "capabilities": [c.as_dict() for c in self.capabilities],
        }


def _published(catalogue: Catalogue) -> list[DatasetEntry]:
    return [
        entry
        for entry in catalogue.datasets.values()
        if entry.status == "published" and entry.current_version > 0
    ]


def _is_numeric(column: ColumnMapping) -> bool:
    return column.inferred_type in {"integer", "decimal"}


def _tokens(name: str) -> list[str]:
    import re

    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def _columns_where(
    entries: list[DatasetEntry], predicate
) -> tuple[str, ...]:
    found: list[str] = []
    for entry in entries:
        for column in entry.columns:
            if predicate(column):
                found.append(f"{entry.name}.{column.name}")
    return tuple(found)


def _any_measure(column: ColumnMapping) -> bool:
    return (
        (column.role in {"amount", "quantity"} or column.canonical in {"amount", "unit_price", "cost", "margin"})
        and _is_numeric(column)
    )


def _revenue(column: ColumnMapping) -> bool:
    if not _is_numeric(column) or column.canonical == "cost":
        return False
    if column.canonical == "amount":
        return True
    return column.role == "amount"


def _revenue_rank(column: ColumnMapping) -> tuple[int, int, str]:
    """Order revenue witnesses so the natural one (a line total) is listed first."""
    tokens = _tokens(column.name)
    excluded = any(t in ("tax", "fee", "discount", "vat", "gst", "shipping", "freight", "margin", "rating") for t in tokens)
    total_like = any(t in ("total", "revenue", "turnover", "charges", "sales") for t in tokens)
    amount_like = any(t in ("amount", "value", "gross") for t in tokens)
    return (int(excluded), int(not total_like), int(not amount_like), column.name)


def _cost(column: ColumnMapping) -> bool:
    return column.canonical in {"cost", "unit_cost"}


def _category(column: ColumnMapping) -> bool:
    return column.role == "category" and column.canonical != "payment_method"


def _region(column: ColumnMapping) -> bool:
    return column.role == "geo"


def _payment_method(column: ColumnMapping) -> bool:
    return column.canonical == "payment_method"


def _customer_id(column: ColumnMapping) -> bool:
    return column.canonical == "customer_id"


def _flag_or_status(column: ColumnMapping) -> bool:
    return column.role in {"flag", "status"} or column.canonical in {"flag", "status"}


def _date(column: ColumnMapping) -> bool:
    return column.role == "date"


def _promise_date(column: ColumnMapping) -> bool:
    tokens = _tokens(column.name)
    return column.role == "date" and any(
        hint in tokens for hint in ("estimated", "promised", "promise", "expected", "due", "scheduled", "target", "deadline")
    )


def _actual_date(column: ColumnMapping) -> bool:
    tokens = _tokens(column.name)
    return column.role == "date" and any(
        hint in tokens for hint in ("delivered", "actual", "completed", "shipped", "fulfilled", "arrived")
    )


def _ranked(requirement: Requirement, entries: list[DatasetEntry], rank) -> Requirement:
    """Re-order a requirement's witnesses so the most natural column is listed first."""
    lookup = {(entry.name, column.name): column for entry in entries for column in entry.columns}
    ordered = sorted(
        requirement.found_in,
        key=lambda item: rank(lookup[(item.split(".", 1)[0], item.split(".", 1)[1])]) if "." in item else (9, 9, item),
    )
    return Requirement(
        key=requirement.key,
        description=requirement.description,
        missing_reason=requirement.missing_reason,
        satisfied=requirement.satisfied,
        found_in=tuple(ordered),
    )


def _requirement(
    key: str,
    description: str,
    missing_reason: str,
    column_predicate=None,
    entries: list[DatasetEntry] | None = None,
) -> Requirement:
    if column_predicate is None:
        satisfied = bool(entries)
        found = tuple(entry.name for entry in (entries or []))
    else:
        found = _columns_where(entries or [], column_predicate)
        satisfied = bool(found)
    return Requirement(
        key=key,
        description=description,
        missing_reason=missing_reason,
        satisfied=satisfied,
        found_in=found,
    )


def _month_span(entries: list[DatasetEntry]) -> int:
    """Longest month span between the earliest and latest date across published datasets.

    The bounds are read from the stored profile (``min`` / ``max`` per column), which is where the
    profiler recorded the parsed date range; ``ColumnMapping`` itself carries only the type and role.
    """
    date_columns = {(entry.name, column.name) for entry in entries for column in entry.columns if column.role == "date"}
    best = 0
    for entry in entries:
        for column in entry.profile.get("columns", []):
            if (entry.name, column.get("name")) not in date_columns:
                continue
            low, high = column.get("min") or "", column.get("max") or ""
            if not low or not high:
                continue
            try:
                start = int(low[:4]) * 12 + int(low[5:7])
                end = int(high[:4]) * 12 + int(high[5:7])
            except (ValueError, IndexError):  # pragma: no cover - malformed profile bound
                continue
            best = max(best, end - start + 1)
    return best


def _forecast_periods(entries: list[DatasetEntry]) -> Requirement:
    span = _month_span(entries)
    satisfied = span >= MIN_FORECAST_MONTHS
    found = tuple(
        f"{entry.name}.{column.name}"
        for entry in entries
        for column in entry.columns
        if column.role == "date"
    )
    missing = (
        f"fewer than {MIN_FORECAST_MONTHS} months of history ({span} month"
        f"{'' if span == 1 else 's'})"
        if found
        else "no date column"
    )
    return Requirement(
        key="periods",
        description=f"at least {MIN_FORECAST_MONTHS} months of history",
        missing_reason=missing,
        satisfied=satisfied,
        found_in=found,
    )


def build_matrix(catalogue: Catalogue, *, workspace: str | None = None, kpi_count: int | None = None) -> CapabilityMatrix:
    """Evaluate every capability against the catalogue's **published** datasets."""
    entries = _published(catalogue)
    names = tuple(sorted(entry.name for entry in entries))

    any_published = Requirement(
        key="published_dataset",
        description="at least one published dataset",
        missing_reason="no published dataset",
        satisfied=bool(entries),
        found_in=names,
    )

    has_date = _requirement("date", "a date column", "no date column", _date, entries)
    has_measure = _requirement(
        "measure",
        "a numeric measure column (amount or quantity)",
        "no numeric measure column",
        _any_measure,
        entries,
    )
    has_revenue = _requirement("revenue", "a revenue / amount column", "no revenue or amount column", _revenue, entries)
    has_revenue = _ranked(has_revenue, entries, _revenue_rank)
    has_cost = _requirement("cost", "a cost or unit-cost column", "no cost or unit-cost column", _cost, entries)
    has_category = _requirement("category", "a category column", "no category column", _category, entries)
    has_region = _requirement("region", "a region or geography column", "no region or geography column", _region, entries)
    has_payment = _requirement(
        "payment_method", "a payment-method column", "no payment-method column", _payment_method, entries
    )
    has_customer = _requirement(
        "customer_id", "a customer identifier column", "no customer identifier column", _customer_id, entries
    )
    has_flag = _requirement(
        "flag", "a boolean flag or status column", "no boolean flag or status column", _flag_or_status, entries
    )
    has_promise = _requirement(
        "promise_date",
        "a promised-delivery date column",
        "no promised-delivery date column",
        _promise_date,
        entries,
    )
    has_actual = _requirement(
        "actual_date",
        "an actual-delivery date column",
        "no actual-delivery date column",
        _actual_date,
        entries,
    )

    capabilities: list[Capability] = [
        Capability(
            id="row_counts",
            name="Row counts",
            kind="metric",
            description="Count the records in a published dataset.",
            requirements=(any_published,),
            unlocks_pages=("workspace_dashboard", "kpi_catalogue"),
        ),
        Capability(
            id="measures",
            name="Measure totals",
            kind="metric",
            description="Sum a numeric measure such as revenue, charges or quantity.",
            requirements=(any_published, has_measure),
            unlocks_pages=("workspace_dashboard",),
        ),
        Capability(
            id="averages",
            name="Per-record averages",
            kind="metric",
            description="Average a measure per record (an order-value style ratio).",
            requirements=(any_published, has_measure),
            unlocks_pages=("workspace_dashboard",),
        ),
        Capability(
            id="time_series",
            name="Time series",
            kind="analysis",
            description="Break measures or record counts down by month.",
            requirements=(any_published, has_date),
            unlocks_pages=("workspace_dashboard",),
            unlocks_ml=("forecast",),
        ),
        Capability(
            id="growth",
            name="Period-over-period growth",
            kind="analysis",
            description="Compare the latest month with the month before it.",
            requirements=(any_published, has_date, has_measure),
            unlocks_pages=("workspace_dashboard",),
        ),
        Capability(
            id="category_performance",
            name="Category performance",
            kind="analysis",
            description="Rank categories by a measure and report the top category's share.",
            requirements=(any_published, has_category, has_measure),
            unlocks_pages=("workspace_dashboard",),
        ),
        Capability(
            id="regional_analysis",
            name="Regional analysis",
            kind="analysis",
            description="Rank regions / branches by a measure.",
            requirements=(any_published, has_region, has_measure),
            unlocks_pages=("workspace_dashboard",),
        ),
        Capability(
            id="payment_mix",
            name="Payment-method mix",
            kind="analysis",
            description="Share of records by payment method.",
            requirements=(any_published, has_payment),
            unlocks_pages=("workspace_dashboard",),
        ),
        Capability(
            id="retention",
            name="Repeat-purchase rate",
            kind="analysis",
            description="Share of customers with more than one record.",
            requirements=(any_published, has_customer),
            unlocks_pages=(),
            unlocks_ml=("churn",),
        ),
        Capability(
            id="margin",
            name="Margin",
            kind="analysis",
            description="Profitability from a cost or unit-cost column against revenue.",
            requirements=(any_published, has_revenue, has_cost),
            unlocks_pages=(),
        ),
        Capability(
            id="anomalies",
            name="Anomaly counts",
            kind="metric",
            description="Count missing or negative values in a measure.",
            requirements=(any_published, has_measure),
            unlocks_pages=("workspace_dashboard",),
            unlocks_ml=("anomaly",),
        ),
        Capability(
            id="distribution",
            name="Value distribution",
            kind="analysis",
            description="Quantiles (p10/p50/p90/p99) of a measure.",
            requirements=(any_published, has_measure),
            unlocks_pages=("workspace_dashboard",),
        ),
        Capability(
            id="forecast",
            name="Forecasting",
            kind="ml",
            description="Forecast a monthly measure from history.",
            requirements=(any_published, has_date, has_measure, _forecast_periods(entries)),
            unlocks_pages=(),
            unlocks_ml=("forecast",),
        ),
        Capability(
            id="churn",
            name="Churn prediction",
            kind="ml",
            description="Predict a flag (churn, cancellation) per customer.",
            requirements=(any_published, has_customer, has_flag),
            unlocks_pages=(),
            unlocks_ml=("churn",),
        ),
        Capability(
            id="late_delivery",
            name="Late-delivery prediction",
            kind="ml",
            description="Predict whether an order arrives after its promised date.",
            requirements=(any_published, has_promise, has_actual),
            unlocks_pages=(),
            unlocks_ml=("late_delivery",),
        ),
    ]
    count = catalogue.kpi_store.get("kpis") if isinstance(catalogue.kpi_store, dict) else None
    resolved_kpis = kpi_count if kpi_count is not None else (len(count) if isinstance(count, list) else 0)
    return CapabilityMatrix(
        workspace=workspace or catalogue.workspace,
        datasets=names,
        capabilities=tuple(capabilities),
        kpi_count=resolved_kpis,
    )


def matrix_for(workspace, *, catalogue: Catalogue | None = None) -> CapabilityMatrix:
    """Build the matrix for a :class:`platform_core.workspace.Workspace`."""
    loaded = catalogue or Catalogue.load(workspace)
    return build_matrix(loaded, workspace=workspace.slug)


def rows(matrix: CapabilityMatrix) -> list[dict[str, Any]]:
    """Flat rows for a table: one per capability."""
    return [
        {
            "capability": capability.name,
            "status": "available" if capability.available else "unavailable",
            "why": capability.reason or "—",
            "columns": capability.evidence or "—",
            "unlocks": ", ".join([*capability.unlocks_pages, *capability.unlocks_ml]) or "—",
        }
        for capability in matrix.capabilities
    ]


__all__ = [
    "MIN_FORECAST_MONTHS",
    "Capability",
    "CapabilityMatrix",
    "Requirement",
    "build_matrix",
    "matrix_for",
    "rows",
]
