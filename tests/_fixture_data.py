"""Contract-valid synthetic CSV generation used by the fast unit tests.

These files exist to exercise *code paths* (idempotency, corruption handling, contracts).
They are never used to compute any reported metric — every number in ``reports/`` comes from
the real Olist data in ``data/raw``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd

from src.contracts import DATASETS, DatasetSpec

SYNTHETIC_ROWS = 3


def _hex(seed: str) -> str:
    """Deterministic 32-char lowercase hex id from a seed string."""
    return hashlib.md5(seed.encode()).hexdigest()


def synthetic_value(spec: DatasetSpec, column: str, row: int, *, parent: int = 0) -> str:
    """One contract-valid synthetic value for any of the nine datasets' columns."""
    id_cols = {
        "customer_id": "customer",
        "customer_unique_id": "person",
        "order_id": "order",
        "product_id": "product",
        "seller_id": "seller",
        "review_id": "review",
    }
    if column in id_cols:
        # Children point at parent row 0; each parent table keys on its own row index.
        points_at_parent = (
            (spec.name in {"order_items", "order_payments", "order_reviews"} and column in {"order_id", "product_id", "seller_id"})
            or (spec.name == "orders" and column == "customer_id")
        )
        index = parent if points_at_parent else row
        return _hex(f"{id_cols[column]}-{index}")
    if column == "geolocation_zip_code_prefix" or column.endswith("_zip_code_prefix"):
        return f"{1000 + row:05d}"
    if column.endswith("_state"):
        return "SP"
    if column.endswith("_city"):
        return "sao paulo"
    if column == "order_status":
        return "delivered"
    if column == "payment_type":
        return "credit_card"
    if column == "review_score":
        return "5"
    if column in {"order_item_id", "payment_sequential"}:
        return str(row + 1)
    if column == "payment_installments":
        return "1"
    if column == "product_photos_qty":
        return "2"
    if column == "geolocation_lat":
        return "-23.550520"
    if column == "geolocation_lng":
        return "-46.633308"
    if column in {
        "price", "freight_value", "payment_value", "product_weight_g", "product_length_cm",
        "product_height_cm", "product_width_cm", "product_name_lenght", "product_description_lenght",
    }:
        return "10.50"
    if (
        column.endswith(("_date", "_timestamp", "_at"))
        or column == "shipping_limit_date"
    ):
        return "2018-01-05 00:00:00" if "estimated" in column else "2018-01-01 00:00:00"
    if column == "product_category_name":
        return f"cat_{row}" if spec.name == "category_translation" else "beleza_saude"
    if column == "product_category_name_english":
        return f"cat_{row}_en" if spec.name == "category_translation" else "health_beauty"
    if column.endswith("_comment_title") or column.endswith("_message"):
        return "ok"
    return "x"


def write_synthetic_csvs(raw_dir: Path, rows: int = SYNTHETIC_ROWS) -> Path:
    """Write small, contract-valid CSVs for all nine datasets into ``raw_dir``."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    for spec in DATASETS:
        records = [{c: synthetic_value(spec, c, r) for c in spec.columns} for r in range(rows)]
        if spec.name == "order_reviews":
            for r, record in enumerate(records):
                record["review_id"] = _hex(f"review-{r}")
        if spec.name == "category_translation":
            for r, record in enumerate(records):
                record["product_category_name_english"] = f"cat_{r}_en"
        pd.DataFrame(records, columns=spec.columns).to_csv(raw_dir / spec.filename, index=False)
    return raw_dir


__all__ = ["SYNTHETIC_ROWS", "synthetic_value", "write_synthetic_csvs"]
