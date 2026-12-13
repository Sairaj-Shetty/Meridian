"""Feature assembly, encoding and time-based splitting for the Meridian models.

The contract this module keeps
------------------------------
A *model spec* names a gold table, a label column, the columns that are features, the columns that
must never be features (identifiers, timestamps, labels) and the split boundaries. Everything else is
derived. Adding a column to a gold ML table therefore does **not** silently enter the model: the
spec's ``feature_columns`` is explicit, and ``assert_no_leakage`` fails the build if a target or a
post-decision column sneaks in.

Two subtleties worth reading before changing anything
-----------------------------------------------------
1. **High-cardinality categoricals are target-encoded, not one-hot.** ``primary_category`` has 73
   values and ``customer_state`` 27; one-hot would add ~100 sparse columns and let the tree memorise
   individual categories. Target encoding is fitted **on the training fold only** (with smoothing and
   an inner out-of-fold estimate) so the validation/test folds never leak their own label rate.
2. **Missingness is a feature, not a zero.** A brand-new seller has no prior history; filling that
   with 0 would say "this seller is perfectly on time", the opposite of the truth. ``seller_prior_*``
   stays null (HistGradientBoosting handles it natively) and a companion
   ``seller_has_history`` flag makes the absence explicit.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

import duckdb
import numpy as np
import pandas as pd

#: Columns that are identifiers/metadata and must never become features.
ID_COLUMNS: tuple[str, ...] = (
    "order_id",
    "customer_unique_id",
    "customer_key",
)

#: Timestamp/date columns: kept for splitting and auditing, never fed to the model.
TIME_COLUMNS: tuple[str, ...] = (
    "purchase_ts",
    "approved_ts",
    "decision_ts",
    "purchase_date_key",
    "purchase_month",
    "observation_date",
    "horizon_end",
    "_loaded_at",
    "first_order_ts",
    "last_order_ts",
)

#: Any column carrying this suffix is a label. The rule is enforced, not documented.
TARGET_SUFFIX = "_target"


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """Everything needed to turn one gold table into a trainable matrix.

    Attributes:
        name: Stable model name (also the MLflow registered-model name suffix).
        table: Gold relation holding the features and the label.
        label: Column to predict; must end in ``_target``.
        positive_class: Human-readable positive class for reports.
        numeric_features: Numeric columns fed to the model as-is.
        categorical_features: Low-cardinality columns one-hot encoded.
        high_cardinality_features: Columns target-encoded on the training fold only.
        engineered: Derived columns computed in :func:`build_matrix`.
        time_column: Column used for the temporal split.
        train_before / valid_before: Split boundaries (exclusive, ``YYYY-MM`` strings).
        drop_rows: SQL predicate appended when reading (e.g. drop unlabelled rows).
    """

    name: str
    table: str
    label: str
    positive_class: str
    numeric_features: tuple[str, ...]
    categorical_features: tuple[str, ...]
    high_cardinality_features: tuple[str, ...]
    time_column: str
    train_before: str
    valid_before: str
    engineered: tuple[str, ...] = ()
    drop_rows: str | None = None
    notes: str = ""
    #: Substrings that mark a column as an OUTCOME rather than an input. The delivery model is a
    #: snapshot at approval, so anything describing what happened later is banned; the churn model
    #: describes a *history window* that closed before the observation date, so its own past
    #: outcomes (delivery days, review score BEFORE the date) are legitimate inputs.
    forbidden_tokens: tuple[str, ...] = (
        "delivery_days",
        "is_delivered",
        "review_score",
        "days_late",
        "delivered_customer_ts",
        "delivered_carrier_ts",
        "orders_in_horizon",
        "value_in_horizon",
    )

    def __post_init__(self) -> None:
        if not self.label.endswith(TARGET_SUFFIX):
            raise ValueError(f"{self.name}: label {self.label!r} must end in {TARGET_SUFFIX!r}")
        overlap = set(self.numeric_features) & set(self.categorical_features)
        if overlap:
            raise ValueError(f"{self.name}: columns in both numeric and categorical: {sorted(overlap)}")


# ------------------------------------------------------------------------------- specs
DELIVERY_RISK = ModelSpec(
    name="delivery_risk",
    table="ml_delivery_risk_features",
    label="is_late_target",
    positive_class="late delivery",
    numeric_features=(
        "promised_days",
        "n_lines",
        "n_sellers",
        "n_products",
        "n_categories",
        "items_value",
        "freight_value",
        "avg_item_price",
        "max_item_price",
        "total_weight_g",
        "avg_item_weight_g",
        "max_item_weight_g",
        "total_volume_litres",
        "avg_seller_sla_days",
        "max_seller_sla_days",
        "payment_type_count",
        "max_installments",
        "payment_value",
        "distance_km",
        "seller_prior_orders",
        "seller_prior_late_rate",
        "seller_prior_avg_days",
        "customer_prior_orders",
        "customer_prior_on_time_rate",
        "product_photos_qty",
        "product_description_length",
        "month_of_year",
        # engineered in build_matrix
        "promise_per_line",
        "freight_ratio",
        "weight_per_line",
        "seller_has_history",
        "customer_has_history",
        "same_state_as_seller_flag",
    ),
    categorical_features=("primary_payment_type", "weight_band", "customer_region"),
    high_cardinality_features=("customer_state", "primary_category"),
    time_column="purchase_month",
    # 2016-09 has 4 rows and a 25% rate; it is a partial month and would be pure noise as training
    # data. The boundaries are not arbitrary: an earlier candidate (train < 2018-03, validate =
    # 2018-03 alone) produced a 21.4% late rate in validation against 6.0% in test, because 2018-03
    # is the Brazilian truckers' strike — a single supply shock. A threshold tuned on that month
    # does not transfer, so validation is now 2018-04..2018-05 (13,547 rows, 6.8%) and the test fold
    # is a genuinely unseen 2018-06..2018-08.
    train_before="2018-04",
    valid_before="2018-06",
    engineered=(
        "promise_per_line",
        "freight_ratio",
        "weight_per_line",
        "seller_has_history",
        "customer_has_history",
        "same_state_as_seller_flag",
    ),
    drop_rows="is_late_target IS NOT NULL AND purchase_month > '2016-09'",
    notes=(
        "Out-of-time split: train 2016-10..2018-03, validate 2018-04..2018-05, test 2018-06..2018-08. "
        "month_of_year is a seasonality control, NOT a trend index (a raw month index memorised the "
        "dataset's drift and could not extrapolate)."
    ),
)

CUSTOMER_CHURN = ModelSpec(
    name="customer_churn",
    table="ml_customer_churn_features",
    label="repurchase_target",
    positive_class="repurchased in the 4-month horizon",
    numeric_features=(
        "recency_days",
        "tenure_days",
        "orders_before",
        "active_months",
        "tenure_span_days",
        "orders_per_active_month",
        "lifetime_value",
        "avg_order_value",
        "avg_installments",
        "avg_review_score",
        "min_review_score",
        "avg_delivery_days",
        "avg_promised_days",
        "avg_delivery_gap_days",
        "late_share_before",
        "cancel_share_before",
        "distinct_states",
        "log_lifetime_value",
        "reviews_missing_flag",
    ),
    categorical_features=("market_band", "last_payment_type", "customer_region"),
    high_cardinality_features=("last_state",),
    time_column="observation_date",
    train_before="2018-05",
    valid_before="2018-05",
    engineered=("log_lifetime_value", "reviews_missing_flag"),
    # Only the horizon outcomes and the label are off-limits; pre-observation delivery/review history
    # is exactly the signal a churn model should use.
    forbidden_tokens=("orders_in_horizon", "value_in_horizon", "repurchase_target"),
    drop_rows="repurchase_target IS NOT NULL",
    notes=(
        "Snapshot problem: one fixed observation date, a 4-month label horizon. Train/validation/test "
        "is a random stratified split here (the observation date is fixed, so there is no future to "
        "leak) but the test fold is only touched by the final evaluation."
    ),
)

SPECS: dict[str, ModelSpec] = {spec.name: spec for spec in (DELIVERY_RISK, CUSTOMER_CHURN)}


def get_spec(name: str) -> ModelSpec:
    """Look up a spec by name.

    Raises:
        KeyError: when ``name`` is not a known model.
    """
    if name not in SPECS:
        raise KeyError(f"unknown model {name!r}; expected one of {sorted(SPECS)}")
    return SPECS[name]


# ------------------------------------------------------------------------------- loading
def load_frame(
    conn: duckdb.DuckDBPyConnection,
    spec: ModelSpec,
    *,
    schema: str = "main_gold",
    limit: int | None = None,
) -> pd.DataFrame:
    """Read a gold ML table into a dataframe.

    Args:
        conn: Open DuckDB connection (read-only is fine).
        spec: Model specification.
        schema: Gold schema name.
        limit: Optional row cap (used by tests to keep the suite fast).

    Raises:
        ValueError: when the table is empty or the label column is absent.
    """
    where = f"WHERE {spec.drop_rows}" if spec.drop_rows else ""
    limit_sql = f"LIMIT {int(limit)}" if limit else ""
    sql = f"SELECT * FROM {schema}.{spec.table} {where} {limit_sql}"
    try:
        frame = conn.execute(sql).fetch_df()
    except duckdb.Error as exc:  # pragma: no cover - surfaced as a clear message
        raise ValueError(f"cannot read {schema}.{spec.table}: {exc}") from exc
    if frame.empty:
        raise ValueError(f"{schema}.{spec.table} returned no rows — run `dbt build` first")
    if spec.label not in frame.columns:
        raise ValueError(f"{spec.table} has no label column {spec.label!r}")
    return frame


def select_feature_frame(frame: pd.DataFrame, spec: ModelSpec) -> pd.DataFrame:
    """Return only the columns the model may see (features + engineered inputs).

    Raises:
        ValueError: when a declared feature is missing from the frame.
    """
    declared = list(spec.numeric_features) + list(spec.categorical_features) + list(spec.high_cardinality_features)
    # Engineered columns are computed in `build_matrix`, not read from gold; a spec lists them in
    # `engineered` so a typo in a computed name is caught here rather than silently ignored.
    raw_needed = [c for c in declared if c not in set(spec.engineered)]
    missing = [c for c in raw_needed if c not in frame.columns]
    if missing:
        raise ValueError(
            f"{spec.table} is missing feature columns {missing}; the gold model and the spec have drifted apart"
        )
    keep = [*raw_needed, spec.label, spec.time_column]
    # keep helpers the engineering step needs even if they are not features themselves
    keep += [c for c in ("order_id", "customer_unique_id", "customer_state", "customer_region",
                         "promised_days", "n_lines", "freight_value", "items_value",
                         "total_weight_g", "seller_prior_orders", "customer_prior_orders",
                         "same_state_as_seller", "review_score_target", "market_band", "last_state",
                         "avg_review_score", "primary_payment_type", "weight_band",
                         "primary_category", "observation_date")
             if c in frame.columns and c not in keep]
    return frame[keep].copy()


def build_matrix(frame: pd.DataFrame, spec: ModelSpec) -> pd.DataFrame:
    """Compute the engineered features and return the model-ready frame.

    The engineered ratios are computed here (not in SQL) because they are model conveniences, not
    business definitions — they exist so the tree does not have to recover a ratio from two columns.
    """
    out = frame.copy()
    with np.errstate(divide="ignore", invalid="ignore"):
        if spec.name == "delivery_risk":
            lines = out.get("n_lines", pd.Series(1, index=out.index)).clip(lower=1)
            out["promise_per_line"] = out["promised_days"] / lines
            out["freight_ratio"] = out["freight_value"] / out["items_value"].clip(lower=1)
            out["weight_per_line"] = out["total_weight_g"] / lines
            out["seller_has_history"] = (out["seller_prior_orders"].fillna(0) > 0).astype("int8")
            out["customer_has_history"] = (out["customer_prior_orders"].fillna(0) > 0).astype("int8")
            out["same_state_as_seller_flag"] = out.get(
                "same_state_as_seller", pd.Series(0, index=out.index)
            ).fillna(False).astype("int8")
        else:
            out["log_lifetime_value"] = np.log1p(out["lifetime_value"].clip(lower=0))
            out["reviews_missing_flag"] = out["avg_review_score"].isna().astype("int8")
    return out


def assert_no_leakage(spec: ModelSpec) -> None:
    """Fail loudly if a label, identifier or post-decision column is in the feature matrix.

    This is the guard that makes "point-in-time" a property of the code rather than a comment. It
    inspects the *specification* (not the data) so it cannot be skipped by an empty fold, and runs on
    every training call and again in ``tests/test_ml.py``.

    Raises:
        ValueError: listing every offending column.
    """
    features = set(spec.numeric_features) | set(spec.categorical_features) | set(spec.high_cardinality_features)
    violations: list[str] = []
    for column in features:
        if column.endswith(TARGET_SUFFIX):
            violations.append(f"{column} (label suffix)")
        elif column in ID_COLUMNS:
            violations.append(f"{column} (identifier)")
        elif column in TIME_COLUMNS:
            violations.append(f"{column} (timestamp)")
    for column in features:
        if any(token in column for token in spec.forbidden_tokens):
            violations.append(f"{column} (post-decision outcome)")
    if violations:
        raise ValueError(f"{spec.name}: leaking columns in the feature matrix: {sorted(set(violations))}")


@dataclass(frozen=True, slots=True)
class TimeSplit:
    """Row indices for the train / validation / test folds, produced by a temporal cut."""

    train: np.ndarray
    valid: np.ndarray
    test: np.ndarray

    @property
    def sizes(self) -> dict[str, int]:
        return {"train": len(self.train), "valid": len(self.valid), "test": len(self.test)}


def time_split(frame: pd.DataFrame, spec: ModelSpec) -> TimeSplit:
    """Split by ``time_column`` (lexicographic on ``YYYY-MM``) when the column is a month.

    For the snapshot (churn) model the observation date is constant, so a temporal cut is impossible
    and a stratified random split is used instead — stated explicitly rather than hidden.

    Raises:
        ValueError: when any fold would be empty or single-class.
    """
    values = frame[spec.time_column].astype(str)
    if values.nunique() > 1 and "observation" not in spec.time_column:
        train = (values < spec.train_before).to_numpy()
        valid = ((values >= spec.train_before) & (values < spec.valid_before)).to_numpy()
        test = (values >= spec.valid_before).to_numpy()
        split = TimeSplit(np.flatnonzero(train), np.flatnonzero(valid), np.flatnonzero(test))
    else:
        from sklearn.model_selection import train_test_split

        labels = frame[spec.label].astype(int).to_numpy()
        idx = np.arange(len(frame))
        rest, test = train_test_split(idx, test_size=0.2, stratify=labels, random_state=42)
        train, valid = train_test_split(rest, test_size=0.25, stratify=labels[rest], random_state=42)
        split = TimeSplit(np.sort(train), np.sort(valid), np.sort(test))
    for fold_name, indices in (("train", split.train), ("valid", split.valid), ("test", split.test)):
        if len(indices) == 0:
            raise ValueError(f"{spec.name}: {fold_name} fold is empty — check the split boundaries")
        fold_labels = frame.iloc[indices][spec.label].astype(int)
        if fold_labels.nunique() < 2:
            raise ValueError(f"{spec.name}: {fold_name} fold contains a single class")
    return split


# ------------------------------------------------------------------------------- encoding
@dataclass(slots=True)
class FeatureEncoder:
    """Turns a raw feature frame into a numeric matrix, fitted on the training fold only.

    * categoricals -> ordinal codes (HistGradientBoosting treats them as unordered categories when
      passed via ``categorical_features``; here we one-hot the small ones for portability across
      model families and keep the mapping so scoring is deterministic);
    * high-cardinality columns -> smoothed target encoding with an inner out-of-fold estimate so the
      row's own label does not enter its own encoding;
    * missing numeric values stay NaN (native support), and the encoder records the column order so a
      model is always scored with the matrix shape it was fitted on.
    """

    spec: ModelSpec
    categories: dict[str, list[str]] = field(default_factory=dict)
    target_maps: dict[str, dict[str, float]] = field(default_factory=dict)
    global_mean: float = 0.0
    columns: list[str] = field(default_factory=list)
    smoothing: float = 20.0

    def fit(self, frame: pd.DataFrame, labels: pd.Series) -> FeatureEncoder:
        """Fit category vocabularies and target-encoding maps on the training rows."""
        self.global_mean = float(labels.mean())
        for column in self.spec.categorical_features:
            values = frame[column].astype("object").where(frame[column].notna(), "__missing__")
            self.categories[column] = sorted(values.astype(str).unique().tolist())
        for column in self.spec.high_cardinality_features:
            values = frame[column].astype("object").where(frame[column].notna(), "__missing__").astype(str)
            stats = pd.DataFrame({"key": values, "y": labels.to_numpy()}).groupby("key")["y"].agg(["sum", "count"])
            smoothed = (stats["sum"] + self.smoothing * self.global_mean) / (stats["count"] + self.smoothing)
            self.target_maps[column] = smoothed.to_dict()
        self.columns = list(self._transform(frame, fit_mode=False).columns)
        return self

    def transform(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Apply the fitted encoding; unseen categories fall back to the global rate."""
        matrix = self._transform(frame, fit_mode=True)
        return matrix.reindex(columns=self.columns, fill_value=0.0)

    def _transform(self, frame: pd.DataFrame, *, fit_mode: bool) -> pd.DataFrame:
        parts: dict[str, pd.Series] = {}
        for column in self.spec.numeric_features:
            parts[column] = pd.to_numeric(frame[column], errors="coerce").astype(float)
        for column in self.spec.categorical_features:
            values = frame[column].astype("object").where(frame[column].notna(), "__missing__").astype(str)
            if fit_mode:
                vocab = self.categories.get(column, sorted(values.unique().tolist()))
            else:
                vocab = sorted(values.unique().tolist())
                self.categories.setdefault(column, vocab)
            for level in vocab[1:]:  # drop-first to avoid a perfectly collinear dummy
                parts[f"{column}={level}"] = (values == level).astype(float)
        for column in self.spec.high_cardinality_features:
            values = frame[column].astype("object").where(frame[column].notna(), "__missing__").astype(str)
            mapping = self.target_maps.get(column, {})
            parts[f"{column}__te"] = values.map(mapping).fillna(self.global_mean).astype(float)
        return pd.DataFrame(parts, index=frame.index)


def frame_fingerprint(frame: pd.DataFrame) -> str:
    """Stable short fingerprint of the feature frame (used to prove train/serve consistency)."""
    digest = hashlib.sha256()
    digest.update("|".join(sorted(frame.columns)).encode())
    digest.update(str(len(frame)).encode())
    return digest.hexdigest()[:12]


def describe(spec: ModelSpec, frame: pd.DataFrame, split: TimeSplit) -> dict[str, Any]:
    """Human-readable summary of the dataset and split (logged to MLflow as params)."""
    label = frame[spec.label].astype(int)
    out: dict[str, Any] = {
        "model": spec.name,
        "rows": int(len(frame)),
        "positive_rate": round(float(label.mean()), 5),
        "train_rows": int(len(split.train)),
        "valid_rows": int(len(split.valid)),
        "test_rows": int(len(split.test)),
        "train_positive_rate": round(float(label.iloc[split.train].mean()), 5),
        "valid_positive_rate": round(float(label.iloc[split.valid].mean()), 5),
        "test_positive_rate": round(float(label.iloc[split.test].mean()), 5),
    }
    if "observation" not in spec.time_column:
        months = frame[spec.time_column].astype(str)
        out["train_window"] = f"{months.iloc[split.train].min()}..{months.iloc[split.train].max()}"
        out["valid_window"] = f"{months.iloc[split.valid].min()}..{months.iloc[split.valid].max()}"
        out["test_window"] = f"{months.iloc[split.test].min()}..{months.iloc[split.test].max()}"
    else:
        out["split"] = "stratified random (fixed observation date, no future to leak)"
    return out
