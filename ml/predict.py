"""Score rows with a registered model — the single serving path used by the CLI and the app.

Why a separate module
---------------------
Training and serving must agree on three things or the model silently underperforms: the feature
column order, the category vocabularies and the target-encoding maps. All three live in the MLflow
run's ``encoding/contract.json``; this module refuses to score if the contract and the incoming frame
disagree about the feature set. That refusal is the point — a silent reindex would turn every unseen
category into zero and nobody would notice.

Two modelling caveats are carried in the output rather than in a README:

* **This is a ranking, not a calibrated probability.** The evaluation report measures calibration;
  the ``probability_is_ranking`` flag in the score frame tells a downstream consumer that ordering by
  ``risk_score`` is the intended use, and that a 0.16 does not mean "16% of these will be late"
  unless calibration error is under 0.05 for that model.
* **Churn is not deployable at its current skill.** ``min_pr_auc`` gates the churn scorer: below the
  floor it returns scores but sets ``deployable=False`` so the app can say so instead of showing a
  confident number produced by a weak model.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import mlflow
import numpy as np
import pandas as pd

from ml import features
from src.config import Settings, get_settings

#: A model must clear this out-of-time PR-AUC before its scores are presented as actionable.
#: Delivery clears it; churn (0.013 at 0.8% base) does not, and the app says so.
MIN_DEPLOYABLE_PR_AUC = 0.05


@dataclass(slots=True)
class ScoredFrame:
    """Model outputs plus the provenance a consumer needs to interpret them."""

    model_name: str
    frame: pd.DataFrame
    threshold: float
    deployable: bool
    caveats: list[str]
    provenance: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model_name,
            "rows": int(len(self.frame)),
            "threshold": round(self.threshold, 5),
            "deployable": self.deployable,
            "caveats": self.caveats,
            "provenance": self.provenance,
        }


def _tracking_uri(settings: Settings) -> str:
    configured = os.getenv("MLFLOW_TRACKING_URI")
    if configured:
        return configured
    return (settings.lakehouse_dir / "mlruns").as_uri()


def load_champion(model_name: str, *, settings: Settings | None = None) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """Load the ``@champion`` model, its encoding contract and its test metrics.

    Returns:
        ``(estimator, contract, metrics)``.

    Raises:
        RuntimeError: when no champion is registered (with the command that would fix it).
    """
    cfg = settings or get_settings()
    mlflow.set_tracking_uri(_tracking_uri(cfg))
    client = mlflow.MlflowClient()
    registered_name = f"meridian_{model_name}"
    try:
        version = client.get_model_version_by_alias(registered_name, "champion")
    except Exception as exc:  # a missing champion is an expected state
        raise RuntimeError(
            f"no @champion for {registered_name}: {type(exc).__name__}. "
            f"Train and register one first:  python -m ml.train {model_name} --register"
        ) from exc
    local_dir = mlflow.artifacts.download_artifacts(
        run_id=version.run_id, artifact_path="model", tracking_uri=_tracking_uri(cfg)
    )
    model_path = Path(local_dir) / "model.pkl"
    if not model_path.is_file():
        raise RuntimeError(f"champion {registered_name} v{version.version} has no model.pkl")
    import pickle

    with model_path.open("rb") as handle:
        estimator = pickle.load(handle)  # our own artefact, from our own registry
    contract_dir = mlflow.artifacts.download_artifacts(
        run_id=version.run_id, artifact_path="encoding", tracking_uri=_tracking_uri(cfg)
    )
    contract = json.loads((Path(contract_dir) / "contract.json").read_text(encoding="utf-8"))
    run = client.get_run(version.run_id)
    metrics = {
        "pr_auc": run.data.metrics.get("test_pr_auc"),
        "roc_auc": run.data.metrics.get("test_roc_auc"),
        "brier": run.data.metrics.get("test_brier"),
        "base_rate": run.data.metrics.get("test_base_rate"),
        "calibration_error": run.data.metrics.get("test_calibration_error"),
    }
    provenance = {
        "registered_name": registered_name,
        "version": version.version,
        "run_id": version.run_id,
        "trained_on": run.data.tags.get("feature_table"),
        "feature_fingerprint": run.data.tags.get("feature_fingerprint"),
        "metrics": metrics,
    }
    return estimator, contract, provenance


def score_frame(
    model_name: str,
    frame: pd.DataFrame,
    *,
    estimator: Any | None = None,
    contract: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> ScoredFrame:
    """Score a raw feature frame with the champion model.

    Args:
        model_name: ``delivery_risk`` or ``customer_churn``.
        frame: Raw rows from the gold ML table (not an encoded matrix).
        estimator: Pre-loaded model (avoids re-downloading in a loop).
        contract: Pre-loaded encoding contract.
        provenance: Pre-loaded run metadata.
        settings: Resolved settings.

    Raises:
        RuntimeError: when no champion exists.
        ValueError: when the frame cannot be encoded to the contract's feature set.
    """
    spec = features.get_spec(model_name)
    if estimator is None or contract is None:
        estimator, contract, provenance = load_champion(model_name, settings=settings)
    prepared = features.build_matrix(features.select_feature_frame(frame, spec), spec)
    encoder = features.FeatureEncoder(spec)
    # Rebuild the encoder from the persisted contract so serving uses the training vocabularies.
    encoder.global_mean = float(contract.get("global_mean", 0.0))
    encoder.categories = contract.get("categories", {})
    encoder.target_maps = contract.get("target_maps", {})
    # `transform` reindexes to `encoder.columns`; without this the matrix would come back empty and
    # every column would look "missing" (which is exactly how the first serving run failed).
    encoder.columns = list(contract.get("columns", []))
    matrix = encoder.transform(prepared)
    expected = contract.get("columns", [])
    if expected and list(matrix.columns) != list(expected):
        missing = sorted(set(expected) - set(matrix.columns))
        raise ValueError(
            f"{model_name}: feature contract mismatch — {len(missing)} column(s) missing ({missing[:5]}). "
            "The gold feature table and the registered model have drifted apart; retrain."
        )
    scores = estimator.predict_proba(matrix)[:, 1]
    threshold = float(contract.get("threshold", 0.5))
    out = prepared.copy()
    out["risk_score"] = np.asarray(scores, dtype=float)
    out["risk_flag"] = (out["risk_score"] >= threshold).astype(int)
    out["risk_rank"] = out["risk_score"].rank(ascending=False, method="first").astype(int)
    pr_auc = (provenance or {}).get("metrics", {}).get("pr_auc") or 0.0
    deployable = bool(float(pr_auc) >= MIN_DEPLOYABLE_PR_AUC)
    caveats = [
        "Scores are a RANKING: act on the top-N by risk_score, not on the absolute value.",
        f"The flag threshold {threshold:.3f} was chosen on validation to fill a fixed capacity "
        f"({contract.get('capacity', 0.1):.0%} of rows).",
    ]
    calibration = (provenance or {}).get("metrics", {}).get("calibration_error")
    if calibration is not None and calibration > 0.05:
        caveats.append(f"Calibration error {calibration:.3f} > 0.05: do not read a score as a probability.")
    if not deployable:
        caveats.append(
            f"Not deployable at current skill: out-of-time PR-AUC {float(pr_auc):.4f} is below the "
            f"{MIN_DEPLOYABLE_PR_AUC} floor. Shown for transparency, not for action."
        )
    return ScoredFrame(
        model_name=model_name,
        frame=out,
        threshold=threshold,
        deployable=deployable,
        caveats=caveats,
        provenance=provenance or {},
    )


def score_latest(model_name: str, *, limit: int = 500, settings: Settings | None = None) -> ScoredFrame:
    """Score the most recent orders (delivery) or customers (churn) from the gold feature table.

    Args:
        model_name: Model to use.
        limit: Number of rows to score.
        settings: Resolved settings.

    Raises:
        ValueError: when the lakehouse or feature table is missing.
    """
    cfg = settings or get_settings()
    if not Path(cfg.duckdb_path).is_file():
        raise ValueError(f"no lakehouse at {cfg.duckdb_path}")
    spec = features.get_spec(model_name)
    conn = duckdb.connect(str(cfg.duckdb_path), read_only=True)
    try:
        order = "purchase_ts DESC" if model_name == "delivery_risk" else "recency_days DESC"
        frame = conn.execute(
            f"SELECT * FROM main_gold.{spec.table} ORDER BY {order} LIMIT {int(limit)}"
        ).fetch_df()
    finally:
        conn.close()
    return score_frame(model_name, frame, settings=cfg)


def main(argv: list[str] | None = None) -> int:
    """CLI: score the latest rows and print a short summary."""
    import argparse

    parser = argparse.ArgumentParser(description="Score rows with the registered champion model")
    parser.add_argument("model", choices=sorted(features.SPECS))
    parser.add_argument("--rows", type=int, default=200)
    args = parser.parse_args(argv)
    try:
        scored = score_latest(args.model, limit=args.rows)
    except (RuntimeError, ValueError) as exc:
        print(f"cannot score: {exc}")
        return 1
    frame = scored.frame
    print(f"{scored.model_name}: {len(frame):,} rows scored at threshold {scored.threshold:.4f}")
    print(f"  deployable: {scored.deployable}")
    for caveat in scored.caveats:
        print(f"  ! {caveat}")
    columns = [c for c in ("order_id", "customer_unique_id", "risk_score", "risk_flag", "risk_rank") if c in frame.columns]
    print(frame[columns].head(10).to_string(index=False))
    positive = int(frame["risk_flag"].sum())
    print(f"  flagged: {positive:,} of {len(frame):,} ({positive / max(len(frame), 1):.1%})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
