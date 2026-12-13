"""Data contracts for the Olist ``brazilian-ecommerce`` source.

Everything Meridian ingests is validated against a **pandera** schema before it is allowed into
the bronze lake. Contracts encode what the source *actually* contains — they were derived from a
full profile of the nine CSVs (see ``reports/eda_report.json``) and they deliberately encode the
known messiness of the source instead of pretending it is clean:

=========================  ==========================================================================
Known source quirk          Contract decision
=========================  ==========================================================================
``review_id`` repeats        814 duplicated ids in raw -> uniqueness is on ``(review_id, order_id)``;
                             silver de-duplicates deterministically (latest ``review_answer_timestamp``)
610 products have no         column is *nullable*: ``^[a-z_]+$`` or empty
category
2 products miss weight       measurement columns nullable, non-negative when present
Geolocation has ~1M rows    no natural key; zip must be a 5-digit prefix, coordinates numeric and
and duplicated zips         globally plausible (Brazil bbox is enforced in silver, not raw)
``geolocation_lat/lng`` has  raw contract bounds are global; 40 rows fall outside the Brazil bbox and
40 clearly impossible rows   are quarantined in silver (see DECISIONS 0003)
Money columns (price,       non-negative; zero is valid, negative is a contract breach
freight, payment)
Timestamps are              strict ``YYYY-MM-DD HH:MM:SS`` when present, nullable when the source is
nullable before delivery    (orders.order_approved_at etc.)
=========================  ==========================================================================

A contract failure is **fatal**: ingestion refuses to land the file, the run is recorded as
``failed`` in ``pipeline_runs`` and the process exits non-zero. Corrupted or schema-changed files
therefore fail loudly rather than poisoning the lakehouse.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import pandas as pd
import pandera as pa

UFS: Final[frozenset[str]] = frozenset(
    {
        "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA",
        "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO",
    }
)  # fmt: skip
#: Rows the bronze layer must contain at minimum (sanity floor, not the exact count).
MIN_ROWS: Final[dict[str, int]] = {
    "customers": 90_000,
    "geolocation": 900_000,
    "order_items": 100_000,
    "order_payments": 95_000,
    "order_reviews": 90_000,
    "orders": 90_000,
    "products": 30_000,
    "sellers": 2_500,
    "category_translation": 60,
}

_HEX32 = r"^[0-9a-f]{32}$"
_TS = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"
_ZIP = r"^\d{5}$"
_TS_RE = re.compile(_TS)


def _is_timestamp(series: pd.Series) -> pd.Series:
    """Vectorised strict timestamp-format check (``YYYY-MM-DD HH:MM:SS``)."""
    return series.str.fullmatch(_TS_RE.pattern)


def _is_numeric(series: pd.Series) -> pd.Series:
    """True where the string parses as a finite number."""
    parsed = pd.to_numeric(series, errors="coerce")
    return parsed.notna() & ~parsed.isin([float("inf"), float("-inf")])


def _numeric_between(lo: float, hi: float) -> Callable[[pd.Series], pd.Series]:
    """Build a check callable asserting numeric values within ``[lo, hi]``."""

    def _check(series: pd.Series) -> pd.Series:
        parsed = pd.to_numeric(series, errors="coerce")
        return parsed.between(lo, hi, inclusive="both")

    return _check


def _or_empty(check: Callable[[pd.Series], pd.Series]) -> Callable[[pd.Series], pd.Series]:
    """Allow the empty string (raw CSV null encoding) in addition to ``check``."""

    def _wrapped(series: pd.Series) -> pd.Series:
        return series.eq("") | check(series)

    return _wrapped


def _col(
    name: str,
    checks: list[pa.Check],
    *,
    unique: bool = False,
    nullable: bool = False,
) -> pa.Column:
    """Convenience constructor for a ``str`` column contract."""
    return pa.Column(
        dtype=str,
        checks=checks,
        unique=unique,
        nullable=nullable,
        required=True,
        name=name,
    )


def _chk(fn: Callable[[pd.Series], pd.Series], name: str) -> pa.Check:
    return pa.Check(fn, name=name, element_wise=False)


def _id_col(name: str = "id") -> pa.Column:
    return _col(name, [_chk(lambda s: s.str.fullmatch(_HEX32), "hex32")])


# --------------------------------------------------------------------------- raw schemas
def _customers_schema() -> pa.DataFrameSchema:
    return pa.DataFrameSchema(
        {
            "customer_id": _id_col("customer_id"),
            "customer_unique_id": _id_col("customer_unique_id"),
            "customer_zip_code_prefix": _col("customer_zip_code_prefix", [_chk(lambda s: s.str.fullmatch(_ZIP), "zip5")]),
            "customer_city": _col("customer_city", [_chk(lambda s: s.ne(""), "non_empty")]),
            "customer_state": _col(
                "customer_state",
                [_chk(lambda s: s.isin(UFS), "is_uf")],
            ),
        },
        strict=True,
        unique=["customer_id"],
        name="raw_customers",
    )


def _geolocation_schema() -> pa.DataFrameSchema:
    return pa.DataFrameSchema(
        {
            "geolocation_zip_code_prefix": _col(
                "geolocation_zip_code_prefix", [_chk(lambda s: s.str.fullmatch(_ZIP), "zip5")]
            ),
            "geolocation_lat": _col("geolocation_lat", [_chk(_numeric_between(-90, 90), "lat_bounds")]),
            "geolocation_lng": _col("geolocation_lng", [_chk(_numeric_between(-180, 180), "lng_bounds")]),
            "geolocation_city": _col("geolocation_city", [_chk(lambda s: s.ne(""), "non_empty")]),
            "geolocation_state": _col("geolocation_state", [_chk(lambda s: s.isin(UFS), "is_uf")]),
        },
        strict=True,
        name="raw_geolocation",
    )


def _order_items_schema() -> pa.DataFrameSchema:
    return pa.DataFrameSchema(
        {
            "order_id": _id_col("order_id"),
            "order_item_id": _col(
                "order_item_id", [_chk(_numeric_between(1, 99), "line_number_1_99")]
            ),
            "product_id": _id_col("product_id"),
            "seller_id": _id_col("seller_id"),
            "shipping_limit_date": _col(
                "shipping_limit_date", [_chk(_is_timestamp, "timestamp")]
            ),
            "price": _col("price", [_chk(_numeric_between(0, 1_000_000), "non_negative")]),
            "freight_value": _col("freight_value", [_chk(_numeric_between(0, 1_000_000), "non_negative")]),
        },
        strict=True,
        unique=["order_id", "order_item_id"],
        name="raw_order_items",
    )


def _order_payments_schema() -> pa.DataFrameSchema:
    payment_types = {"credit_card", "boleto", "voucher", "debit_card", "not_defined"}
    return pa.DataFrameSchema(
        {
            "order_id": _id_col("order_id"),
            "payment_sequential": _col(
                "payment_sequential", [_chk(_numeric_between(1, 99), "sequence_1_99")]
            ),
            "payment_type": _col(
                "payment_type", [_chk(lambda s: s.isin(payment_types), "is_payment_type")]
            ),
            "payment_installments": _col(
                "payment_installments", [_chk(_numeric_between(0, 48), "installments_0_48")]
            ),
            "payment_value": _col(
                "payment_value", [_chk(_numeric_between(0, 1_000_000), "non_negative")]
            ),
        },
        strict=True,
        unique=["order_id", "payment_sequential"],
        name="raw_order_payments",
    )


def _order_reviews_schema() -> pa.DataFrameSchema:
    return pa.DataFrameSchema(
        {
            "review_id": _id_col("review_id"),
            "order_id": _id_col("order_id"),
            "review_score": _col(
                "review_score", [_chk(_numeric_between(1, 5), "score_1_5")]
            ),
            "review_comment_title": _col(
                "review_comment_title", [], nullable=True
            ),
            "review_comment_message": _col("review_comment_message", [], nullable=True),
            "review_creation_date": _col("review_creation_date", [_chk(_is_timestamp, "timestamp")]),
            "review_answer_timestamp": _col(
                "review_answer_timestamp", [_chk(_is_timestamp, "timestamp")]
            ),
        },
        strict=True,
        unique=["review_id", "order_id"],
        name="raw_order_reviews",
    )


def _orders_schema() -> pa.DataFrameSchema:
    statuses = {
        "delivered", "shipped", "canceled", "unavailable", "invoiced",
        "processing", "created", "approved",
    }  # fmt: skip
    return pa.DataFrameSchema(
        {
            "order_id": _id_col("order_id"),
            "customer_id": _id_col("customer_id"),
            "order_status": _col(
                "order_status", [_chk(lambda s: s.isin(statuses), "is_status")]
            ),
            "order_purchase_timestamp": _col(
                "order_purchase_timestamp", [_chk(_is_timestamp, "timestamp")]
            ),
            "order_approved_at": _col(
                "order_approved_at",
                [_chk(_or_empty(_is_timestamp), "timestamp_or_empty")],
                nullable=True,
            ),
            "order_delivered_carrier_date": _col(
                "order_delivered_carrier_date",
                [_chk(_or_empty(_is_timestamp), "timestamp_or_empty")],
                nullable=True,
            ),
            "order_delivered_customer_date": _col(
                "order_delivered_customer_date",
                [_chk(_or_empty(_is_timestamp), "timestamp_or_empty")],
                nullable=True,
            ),
            "order_estimated_delivery_date": _col(
                "order_estimated_delivery_date", [_chk(_is_timestamp, "timestamp")]
            ),
        },
        strict=True,
        unique=["order_id"],
        name="raw_orders",
    )


def _products_schema() -> pa.DataFrameSchema:
    positive_int = _numeric_between(0, 1_000_000)
    return pa.DataFrameSchema(
        {
            "product_id": _id_col("product_id"),
            "product_category_name": _col(
                "product_category_name",
                [_chk(_or_empty(lambda s: s.str.fullmatch(r"^[a-z0-9_]+$")), "category_slug_or_empty")],
                nullable=True,
            ),
            "product_name_lenght": _col(
                "product_name_lenght", [_chk(_or_empty(positive_int), "non_negative_or_empty")], nullable=True
            ),
            "product_description_lenght": _col(
                "product_description_lenght",
                [_chk(_or_empty(positive_int), "non_negative_or_empty")],
                nullable=True,
            ),
            "product_photos_qty": _col(
                "product_photos_qty", [_chk(_or_empty(positive_int), "non_negative_or_empty")], nullable=True
            ),
            "product_weight_g": _col(
                "product_weight_g", [_chk(_or_empty(positive_int), "non_negative_or_empty")], nullable=True
            ),
            "product_length_cm": _col(
                "product_length_cm", [_chk(_or_empty(positive_int), "non_negative_or_empty")], nullable=True
            ),
            "product_height_cm": _col(
                "product_height_cm", [_chk(_or_empty(positive_int), "non_negative_or_empty")], nullable=True
            ),
            "product_width_cm": _col(
                "product_width_cm", [_chk(_or_empty(positive_int), "non_negative_or_empty")], nullable=True
            ),
        },
        strict=True,
        name="raw_products",
    )


def _sellers_schema() -> pa.DataFrameSchema:
    return pa.DataFrameSchema(
        {
            "seller_id": _id_col("seller_id"),
            "seller_zip_code_prefix": _col(
                "seller_zip_code_prefix", [_chk(lambda s: s.str.fullmatch(_ZIP), "zip5")]
            ),
            "seller_city": _col("seller_city", [_chk(lambda s: s.ne(""), "non_empty")]),
            "seller_state": _col("seller_state", [_chk(lambda s: s.isin(UFS), "is_uf")]),
        },
        strict=True,
        unique=["seller_id"],
        name="raw_sellers",
    )


def _category_translation_schema() -> pa.DataFrameSchema:
    return pa.DataFrameSchema(
        {
            "product_category_name": _col(
                "product_category_name", [_chk(lambda s: s.str.fullmatch(r"^[a-z0-9_]+$"), "slug")]
            ),
            "product_category_name_english": _col(
                "product_category_name_english", [_chk(lambda s: s.str.fullmatch(r"^[a-z0-9_]+$"), "slug")]
            ),
        },
        strict=True,
        unique=["product_category_name"],
        name="raw_category_translation",
    )


# --------------------------------------------------------------------------- registry
@dataclass(frozen=True, slots=True)
class DatasetSpec:
    """Everything needed to land and validate one source file."""

    name: str
    filename: str
    key: tuple[str, ...]
    schema: pa.DataFrameSchema
    description: str
    encoding: str = "utf-8-sig"
    min_rows: int = 1

    @property
    def columns(self) -> list[str]:
        """Expected raw columns, in schema order."""
        return list(self.schema.columns.keys())

    @property
    def key_is_unique(self) -> bool:
        """True when the declared natural key must be unique in the source.

        ``geolocation`` declares ``geolocation_zip_code_prefix`` as its *join* key, but the file
        legitimately holds ~50 coordinate samples per zip, so uniqueness cannot be asserted.
        """
        return self.name != "geolocation"


def _spec(
    name: str,
    filename: str,
    key: tuple[str, ...],
    builder: Callable[[], pa.DataFrameSchema],
    description: str,
) -> DatasetSpec:
    return DatasetSpec(
        name=name,
        filename=filename,
        key=key,
        schema=builder(),
        description=description,
        min_rows=MIN_ROWS[name],
    )


DATASETS: Final[tuple[DatasetSpec, ...]] = (
    _spec(
        "customers",
        "olist_customers_dataset.csv",
        ("customer_id",),
        _customers_schema,
        "One row per order-level customer id; customer_unique_id is the true person.",
    ),
    _spec(
        "geolocation",
        "olist_geolocation_dataset.csv",
        ("geolocation_zip_code_prefix",),
        _geolocation_schema,
        "Zip-prefix -> lat/lng/city/state. Many rows per zip (no natural key).",
    ),
    _spec(
        "order_items",
        "olist_order_items_dataset.csv",
        ("order_id", "order_item_id"),
        _order_items_schema,
        "Order line grain: one product/seller/price/freight per line.",
    ),
    _spec(
        "order_payments",
        "olist_order_payments_dataset.csv",
        ("order_id", "payment_sequential"),
        _order_payments_schema,
        "Payment instalments per order (an order can be split across payment types).",
    ),
    _spec(
        "order_reviews",
        "olist_order_reviews_dataset.csv",
        ("review_id", "order_id"),
        _order_reviews_schema,
        "Customer satisfaction surveys; review_id repeats in raw (see module docstring).",
    ),
    _spec(
        "orders",
        "olist_orders_dataset.csv",
        ("order_id",),
        _orders_schema,
        "Order header with the five lifecycle timestamps.",
    ),
    _spec(
        "products",
        "olist_products_dataset.csv",
        ("product_id",),
        _products_schema,
        "Product catalogue; 610 rows have no category, 2 miss dimensions.",
    ),
    _spec(
        "sellers",
        "olist_sellers_dataset.csv",
        ("seller_id",),
        _sellers_schema,
        "Seller directory with zip prefix and state.",
    ),
    _spec(
        "category_translation",
        "product_category_name_translation.csv",
        ("product_category_name",),
        _category_translation_schema,
        "Portuguese -> English category names (71 of 73 observed categories).",
    ),
)

DATASETS_BY_NAME: Final[dict[str, DatasetSpec]] = {s.name: s for s in DATASETS}
FILENAMES: Final[dict[str, str]] = {s.filename: s.name for s in DATASETS}


def get_spec(name_or_file: str) -> DatasetSpec:
    """Look a dataset up by logical name or by file name.

    Raises:
        KeyError: when unknown.
    """
    if name_or_file in DATASETS_BY_NAME:
        return DATASETS_BY_NAME[name_or_file]
    stem = Path(name_or_file).name
    if stem in FILENAMES:
        return DATASETS_BY_NAME[FILENAMES[stem]]
    raise KeyError(f"unknown dataset {name_or_file!r}; known: {sorted(DATASETS_BY_NAME)}")


# --------------------------------------------------------------------------- reports
@dataclass(slots=True)
class ValidationReport:
    """Structured outcome of :func:`validate_raw`, persisted next to every contract run."""

    dataset: str
    passed: bool
    row_count: int
    checks_total: int
    checks_passed: int
    checks_failed: int
    failed_checks: list[dict[str, object]] = field(default_factory=list)
    sample_failures: list[dict[str, object]] = field(default_factory=list)
    message: str = ""

    @property
    def pass_rate(self) -> float:
        """Share of declared checks that passed (1.0 for an empty rule set)."""
        return 1.0 if self.checks_total == 0 else self.checks_passed / self.checks_total

    def as_dict(self) -> dict[str, object]:
        """JSON-serialisable view."""
        return {
            "dataset": self.dataset,
            "passed": self.passed,
            "row_count": self.row_count,
            "checks_total": self.checks_total,
            "checks_passed": self.checks_passed,
            "checks_failed": self.checks_failed,
            "pass_rate": round(self.pass_rate, 4),
            "failed_checks": self.failed_checks,
            "sample_failures": self.sample_failures,
            "message": self.message,
        }


def count_declared_checks(schema: pa.DataFrameSchema) -> int:
    """Number of independently evaluated quality rules in ``schema``.

    Counted as: one ``not_null`` rule per non-nullable column, one ``unique`` rule per unique
    column, every explicit column check, and every dataframe-level check.
    """
    total = 0
    for col in schema.columns.values():
        if not col.nullable:
            total += 1
        if col.unique:
            total += 1
        total += len(col.checks)
    total += len(schema.checks)
    return total


def validate_raw(df: pd.DataFrame, spec: DatasetSpec) -> ValidationReport:
    """Validate a raw dataframe against its contract, collecting *all* failures.

    The function never raises for data problems — it returns a :class:`ValidationReport` whose
    ``passed`` flag the caller must honour. Programming errors (wrong type) still raise.
    """
    total = count_declared_checks(spec.schema)
    rows = int(len(df))
    try:
        spec.schema.validate(df, lazy=True)
    except pa.errors.SchemaErrors as exc:  # data problems: collected, not raised
        cases = exc.failure_cases.copy()
        pairs = (
            cases[["column", "check"]]
            .fillna("<frame>")
            .astype(str)
            .drop_duplicates()
            .apply(tuple, axis=1)
            .tolist()
        )
        failed = sorted({f"{c}:{chk}" for c, chk in pairs})
        sample = cases.head(25).astype(str).to_dict(orient="records")
        return ValidationReport(
            dataset=spec.name,
            passed=False,
            row_count=rows,
            checks_total=total,
            checks_passed=max(total - len(failed), 0),
            checks_failed=len(failed),
            failed_checks=[{"rule": r} for r in failed],
            sample_failures=sample,
            message=f"contract '{spec.schema.name}' failed with {len(failed)} rule(s): {failed[:6]}",
        )
    # Row floor: guards against silently truncated files that still parse.
    if rows < spec.min_rows:
        return ValidationReport(
            dataset=spec.name,
            passed=False,
            row_count=rows,
            checks_total=total + 1,
            checks_passed=total,
            checks_failed=1,
            failed_checks=[{"rule": "row_floor", "expected_min": spec.min_rows, "actual": rows}],
            message=f"{spec.name}: {rows} rows < declared floor {spec.min_rows}",
        )
    return ValidationReport(
        dataset=spec.name,
        passed=True,
        row_count=rows,
        checks_total=total,
        checks_passed=total,
        checks_failed=0,
        message=f"contract '{spec.schema.name}' passed on {rows:,} rows",
    )


# --------------------------------------------------------------------------- bronze
BRONZE_META_FIELDS: Final[tuple[str, ...]] = (
    "run_id",
    "source_file",
    "row_count",
    "sha256",
    "ingested_at",
    "source_dataset",
    "source_rows",
    "pipeline",
)

BRONZE_META_SCHEMA: Final[pa.DataFrameSchema] = pa.DataFrameSchema(
    {
        # Default ids look like 20261213T034126Z-518b4c; anything log-safe and >= 6 chars is
        # accepted so operators can pass a readable --run-id.
        "run_id": pa.Column(
            str,
            checks=[pa.Check.str_matches(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{5,63}$")],
            nullable=False,
        ),
        "source_file": pa.Column(str, checks=[pa.Check.str_length(min_value=3)], nullable=False),
        "row_count": pa.Column("int64", checks=[pa.Check.ge(0)], nullable=False),
        "sha256": pa.Column(str, checks=[pa.Check.str_matches(r"^[0-9a-f]{64}$")], nullable=False),
        "ingested_at": pa.Column(str, nullable=False),
        "source_dataset": pa.Column(str, nullable=False),
        "source_rows": pa.Column("int64", checks=[pa.Check.ge(0)], nullable=False),
        "pipeline": pa.Column(str, nullable=False),
    },
    strict=True,
    name="bronze_ingest_metadata",
)


def validate_bronze_metadata(frame: pd.DataFrame, *, expected_rows: int) -> list[str]:
    """Check the ``_ingest_metadata`` struct of a bronze dataframe.

    Args:
        frame: bronze dataframe containing an ``_ingest_metadata`` struct column.
        expected_rows: number of rows the bronze table should have.

    Returns:
        List of human-readable problems (empty means valid).
    """
    problems: list[str] = []
    if "_ingest_metadata" not in frame.columns:
        return ["missing _ingest_metadata column"]
    if len(frame) != expected_rows:
        problems.append(f"row count {len(frame)} != expected {expected_rows}")
    meta = pd.json_normalize(frame["_ingest_metadata"].head(5).tolist())
    missing = [c for c in BRONZE_META_FIELDS if c not in meta.columns]
    if missing:
        problems.append(f"_ingest_metadata missing fields: {missing}")
        return problems
    try:
        BRONZE_META_SCHEMA.validate(meta, lazy=True)
    except pa.errors.SchemaErrors as exc:
        problems.append(f"_ingest_metadata contract failed: {exc.failure_cases.head(5).to_dict('records')}")
    return problems


def assert_volume_sane(dataset: str, current: int, previous: int | None, ratio: float) -> None:
    """Raise when a dataset shrank by more than ``1 - ratio`` versus the last accepted run.

    Args:
        dataset: logical dataset name (for the error message).
        current: rows seen now.
        previous: rows accepted last time (``None`` on first load).
        ratio: minimum acceptable ``current / previous`` (e.g. 0.90).

    Raises:
        ValueError: when the drop is larger than allowed or the file is empty.
    """
    if current <= 0:
        raise ValueError(f"{dataset}: refusing to land an empty file")
    if previous and current < previous * ratio:
        raise ValueError(
            f"{dataset}: volume guard tripped — {current:,} rows now vs {previous:,} last run "
            f"({current / previous:.1%} < {ratio:.0%}). Likely truncation or a partial download."
        )


__all__ = [
    "BRONZE_META_FIELDS",
    "BRONZE_META_SCHEMA",
    "DATASETS",
    "DATASETS_BY_NAME",
    "DatasetSpec",
    "FILENAMES",
    "MIN_ROWS",
    "UFS",
    "ValidationReport",
    "assert_volume_sane",
    "count_declared_checks",
    "get_spec",
    "validate_bronze_metadata",
    "validate_raw",
]
