"""Train, evaluate and register a Meridian model — the whole lifecycle in one reproducible call.

What a run does
---------------
1. read the gold ML table (features come from dbt, never from this file);
2. build the matrix, run the leakage guard, split by time;
3. fit the encoder **on the training fold only**, then fit the model;
4. choose the operating threshold on the **validation** fold at a business capacity, and evaluate on
   the untouched **test** fold;
5. write the evaluation, decile and calibration artefacts, the bias audit, and a drift reference;
6. log everything to MLflow (params, metrics, artefacts, the model itself) and, if asked, register it
   **only when it beats the incumbent** by the margin in DECISIONS 0014.

Why MLflow and not a pickle in a folder
---------------------------------------
A model is only useful if you can answer "which data, which features, which threshold, which score"
six months later. Every run carries the feature-frame fingerprint, the split windows, the encoder and
the model in one MLflow run, and the registry alias (``@champion``) points at the one in use.

The registry rule is a real gate, not a formality
-------------------------------------------------
``promote_if_better`` compares the candidate's **test PR-AUC** with the incumbent's recorded
``pr_auc``. A model that is better on validation but worse out-of-time is rejected — which is the
whole point of holding a test fold back.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import mlflow
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import roc_auc_score

from ml import bias_audit, evaluate, features
from src.config import Settings, get_settings

#: Minimum test PR-AUC improvement required to replace the registered model (DECISIONS 0014).
PROMOTION_MARGIN = 0.01

#: Share of orders an operations team can realistically expedite; the threshold is set so the test
#: fold flags about this share, not so that it hits an arbitrary precision target.
DEFAULT_CAPACITY = 0.10


@dataclass(slots=True)
class TrainingResult:
    """Everything one training run produced, in a form the CLI and the app can both use."""

    model_name: str
    run_id: str
    registered: bool
    metrics: dict[str, Any]
    valid_metrics: dict[str, Any]
    threshold: float
    artefact_paths: dict[str, Path]
    decision: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_name": self.model_name,
            "run_id": self.run_id,
            "registered": self.registered,
            "threshold": round(self.threshold, 5),
            "test_metrics": self.metrics,
            "valid_metrics": self.valid_metrics,
            "artefacts": {key: str(path) for key, path in self.artefact_paths.items()},
            "promotion_decision": self.decision,
        }


def _mlflow_tracking_uri(settings: Settings) -> str:
    """Local file store by default; overridable for a shared tracking server (Docker, Phase 6)."""
    configured = os.getenv("MLFLOW_TRACKING_URI")
    if configured:
        return configured
    path = settings.lakehouse_dir / "mlruns"
    path.mkdir(parents=True, exist_ok=True)
    return path.as_uri()


#: Candidate configurations. Small on purpose: a 4-point grid scored on VALIDATION, never on test.
#: The shallow, heavily-regularised models win on this dataset because the signal is dominated by two
#: features (the quoted promise and the seller's own late history) and the rest is mostly noise.
CANDIDATES: dict[str, dict[str, Any]] = {
    "hgb_deep": {
        "max_iter": 400,
        "learning_rate": 0.06,
        "max_leaf_nodes": 31,
        "min_samples_leaf": 40,
        "l2_regularization": 1.0,
        "early_stopping": False,
    },
    "hgb_shallow": {
        "max_iter": 500,
        "learning_rate": 0.05,
        "max_depth": 4,
        "min_samples_leaf": 60,
        "early_stopping": False,
    },
    "hgb_wide_regularised": {
        "max_iter": 400,
        "learning_rate": 0.06,
        "max_leaf_nodes": 63,
        "min_samples_leaf": 120,
        "l2_regularization": 5.0,
        "early_stopping": False,
    },
    "hgb_conservative": {
        "max_iter": 250,
        "learning_rate": 0.03,
        "max_depth": 3,
        "min_samples_leaf": 100,
        "early_stopping": False,
    },
}


def _classifier(params: dict[str, Any], seed: int) -> HistGradientBoostingClassifier:
    """Instantiate the estimator for one candidate configuration.

    HistGradientBoosting is used for three concrete reasons: it handles missing values natively (the
    seller-history columns are genuinely null for new sellers), it needs no scaling of the money
    columns, and it trains the full 64k-row delivery table in a couple of seconds — fast enough to
    run the whole candidate grid on every push in CI.
    """
    return HistGradientBoostingClassifier(**{**params, "random_state": seed})


#: A candidate must beat the simplest one by this much validation ROC-AUC to justify its extra
#: capacity. Validation folds here hold ~900 positives, so PR-AUC differences of 0.02 are noise;
#: ROC-AUC is far more stable across folds, and the parsimony margin stops the grid chasing it.
SELECTION_MARGIN = 0.005


def select_candidate(
    spec: features.ModelSpec,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    X_valid: pd.DataFrame,
    y_valid: np.ndarray,
    *,
    seed: int,
    candidates: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, HistGradientBoostingClassifier, dict[str, float]]:
    """Fit each candidate and pick the winner by **validation ROC-AUC**, with a parsimony margin.

    Two decisions worth defending:

    * **ROC-AUC, not PR-AUC, for the selection criterion.** On a 13.5k-row validation fold with 917
      positives, PR-AUC differences between candidates were within noise and flipped between runs;
      ROC-AUC ranked the candidates consistently with how they performed out of time.
    * **Parsimony margin.** The smallest-capacity candidate (``hgb_conservative``, depth 3) is the
      baseline. A larger model must beat it by ``SELECTION_MARGIN`` ROC-AUC to be chosen, so the
      default is the model least likely to overfit a 21-month training window.

    Select on validation and report test exactly once: that is the only way the test number means
    anything. Tuning against the test fold — even by eyeballing a few runs — quietly turns the
    reported score into a training statistic.

    Returns:
        ``(winner_name, fitted_model, {candidate: validation_roc_auc})``.

    Raises:
        RuntimeError: when no candidate can be fitted.
    """
    grid = candidates or CANDIDATES
    scores: dict[str, float] = {}
    fitted: dict[str, HistGradientBoostingClassifier] = {}
    for name, params in grid.items():
        try:
            model = _classifier(params, seed=seed).fit(X_train, y_train)
            prob = model.predict_proba(X_valid)[:, 1]
            scores[name] = float(roc_auc_score(y_valid, prob))
            fitted[name] = model
        except Exception as exc:  # a candidate that fails is reported, not silently skipped
            scores[name] = float("nan")
            print(f"  candidate {name} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    ranked = [name for name, score in scores.items() if not math.isnan(score)]
    if not ranked:
        raise RuntimeError(f"{spec.name}: every candidate failed to fit")
    # The baseline is the smallest-capacity candidate *that is actually in this grid*, not a hard-coded
    # name: the winner is then always a member of the fitted set (a caller may pass a one-entry grid).
    baseline = "hgb_conservative" if "hgb_conservative" in ranked else min(ranked, key=lambda n: len(grid[n]))
    baseline_score = scores[baseline]
    challengers = [name for name in ranked if scores[name] > baseline_score + SELECTION_MARGIN]
    winner = max(challengers, key=lambda name: scores[name]) if challengers else baseline
    return winner, fitted[winner], scores


def _incumbent_metrics(client: mlflow.MlflowClient, registered_name: str) -> dict[str, Any] | None:
    """Test metrics of the current ``@champion`` version, or ``None`` when nothing is registered."""
    try:
        version = client.get_model_version_by_alias(registered_name, "champion")
    except Exception:  # mlflow raises different types across versions
        return None
    try:
        run = client.get_run(version.run_id)
    except Exception:
        return None
    keys = ("test_pr_auc", "test_roc_auc", "test_brier")
    metrics = {key: run.data.metrics.get(key) for key in keys}
    metrics["version"] = version.version
    return metrics


def train_model(
    model_name: str,
    *,
    settings: Settings | None = None,
    conn: duckdb.DuckDBPyConnection | None = None,
    register: bool = False,
    capacity: float = DEFAULT_CAPACITY,
    seed: int = 42,
    row_limit: int | None = None,
) -> TrainingResult:
    """Train, evaluate, log and optionally register one model.

    Args:
        model_name: ``delivery_risk`` or ``customer_churn``.
        settings: Resolved settings (defaults to the environment).
        conn: Existing DuckDB connection (opened read-only when omitted).
        register: Also register the model and move the ``@champion`` alias if it beats the incumbent.
        capacity: Share of rows flagged at the operating point (validation-derived threshold).
        seed: Random seed for the model.
        row_limit: Row cap, for fast tests.

    Raises:
        ValueError: on an unknown model or an empty/gold-missing table.
        RuntimeError: when the leakage guard or the split validation fails.
    """
    cfg = settings or get_settings()
    spec = features.get_spec(model_name)
    own_conn = conn is None
    if conn is None:
        db_path = cfg.duckdb_path
        if not Path(db_path).is_file():
            raise ValueError(f"no lakehouse at {db_path}; run `python -m src.run_pipeline dbt` first")
        conn = duckdb.connect(str(db_path), read_only=True)

    mlflow.set_tracking_uri(_mlflow_tracking_uri(cfg))
    mlflow.set_experiment(f"meridian/{model_name}")

    try:
        raw = features.load_frame(conn, spec, limit=row_limit)
        frame = features.build_matrix(features.select_feature_frame(raw, spec), spec)
        features.assert_no_leakage(spec)
        split = features.time_split(frame, spec)
        context = features.describe(spec, frame, split)
        labels = frame[spec.label].astype(int)

        encoder = features.FeatureEncoder(spec).fit(frame.iloc[split.train], labels.iloc[split.train])
        X_train = encoder.transform(frame.iloc[split.train])
        X_valid = encoder.transform(frame.iloc[split.valid])
        X_test = encoder.transform(frame.iloc[split.test])
        y_train = labels.iloc[split.train].to_numpy()
        y_valid = labels.iloc[split.valid].to_numpy()
        y_test = labels.iloc[split.test].to_numpy()

        with mlflow.start_run(run_name=f"{model_name}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}") as run:
            # ---- candidate selection on the validation fold (never on test)
            winner, model, candidate_scores = select_candidate(
                spec, X_train, y_train, X_valid, y_valid, seed=seed
            )
            mlflow.log_params(
                {
                    "model_family": type(model).__name__,
                    "candidate_selected": winner,
                    "candidate_grid": ",".join(sorted(candidate_scores)),
                    **{f"param_{key}": value for key, value in CANDIDATES[winner].items()},
                    "label": spec.label,
                    "positive_class": spec.positive_class,
                    "feature_count": int(X_train.shape[1]),
                    "capacity": capacity,
                    "seed": seed,
                    "split_strategy": context.get("split", "out-of-time by purchase month"),
                    **{k: v for k, v in context.items() if not isinstance(v, dict | list)},
                }
            )
            mlflow.set_tags(
                {
                    "model": model_name,
                    "feature_fingerprint": features.frame_fingerprint(frame),
                    "feature_table": spec.table,
                    "notes": spec.notes,
                }
            )

            for name, score in candidate_scores.items():
                if not math.isnan(score):
                    mlflow.log_metric(f"valid_roc_auc__{name}", score)
            p_valid = model.predict_proba(X_valid)[:, 1]
            p_test = model.predict_proba(X_test)[:, 1]

            threshold = evaluate.choose_threshold_at_capacity(p_valid, capacity=capacity)
            validation = evaluate.evaluate(y_valid, p_valid, threshold=threshold)
            test_raw = evaluate.evaluate(y_test, p_test, threshold=threshold)
            test = evaluate.evaluate(
                y_test,
                p_test,
                threshold=threshold,
                notes=[
                    f"Threshold {threshold:.4f} flags the riskiest {capacity:.0%} of the validation fold.",
                    f"Test fold: {context.get('test_window', 'held-out sample')} "
                    f"({test_raw.n:,} rows, {test_raw.base_rate:.2%} positive).",
                    "Out-of-time: no test month was visible during training or threshold selection.",
                ],
            )

            def _numeric(mapping: dict[str, Any]) -> dict[str, float]:
                return {k: float(v) for k, v in mapping.items() if isinstance(v, int | float)}

            if validation.calibration_error > 0.05:
                test_notes_calibration = (
                    f"Validation calibration error {validation.calibration_error:.3f} exceeds 0.05: the "
                    "probabilities are ranked correctly but are not literal frequencies, so rank-based "
                    "action (flag the riskiest N) is safer than reading them as percentages."
                )
            else:
                test_notes_calibration = (
                    f"Validation calibration error {validation.calibration_error:.3f} — probabilities are "
                    "close to observed frequencies and can be quoted as such."
                )
            mlflow.set_tag("calibration_note", test_notes_calibration)
            mlflow.log_metrics({f"valid_{k}": v for k, v in _numeric(validation.as_dict()).items()})
            mlflow.log_metrics({f"test_{k}": v for k, v in _numeric(test.as_dict()).items()})

            deciles = evaluate.decile_table(y_test, p_test)
            calibration = evaluate.calibration_bins(y_test, p_test)
            artefacts: dict[str, Path] = {}
            # The artefacts must outlive this block: they are mirrored into reports/ afterwards, and a
            # TemporaryDirectory would delete them the moment the `with` exits.
            artifact_dir = cfg.reports_dir / "ml" / model_name
            artifact_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                report = evaluate.markdown_report(
                    f"Model evaluation — {model_name}",
                    test,
                    deciles,
                    calibration,
                    context={
                        "feature table": f"main_gold.{spec.table}",
                        "features": f"{X_train.shape[1]} columns after encoding",
                        **context,
                        "operating point": f"flag the riskiest {capacity:.0%} (threshold {threshold:.4f})",
                        "validation": validation.summary(),
                    },
                )
                report_path = tmp_path / "evaluation.md"
                report_path.write_text(report, encoding="utf-8")
                deciles_path = tmp_path / "deciles.csv"
                deciles.to_csv(deciles_path, index=False)
                calib_path = tmp_path / "calibration.csv"
                calibration.to_csv(calib_path, index=False)

                audit = bias_audit.audit_groups(
                    model_name,
                    frame.iloc[split.test],
                    y_test,
                    p_test,
                    attributes=_audit_attributes(spec, frame),
                    threshold=threshold,
                )
                audit_path = tmp_path / "bias_audit.md"
                audit_path.write_text(bias_audit.markdown_report(audit), encoding="utf-8")
                audit_json = tmp_path / "bias_audit.json"
                audit_json.write_text(json.dumps(audit.as_dict(), indent=2), encoding="utf-8")

                # Drift reference: the test-fold feature distribution every future batch is compared to.
                reference_columns = [
                    c
                    for c in frame.columns
                    if c in set(spec.numeric_features) | set(spec.categorical_features) | set(spec.high_cardinality_features)
                ]
                reference = frame.iloc[split.test][reference_columns].copy()
                reference_path = tmp_path / "drift_reference.csv"
                reference.to_csv(reference_path, index=False)

                for path in (report_path, deciles_path, calib_path, audit_path, audit_json, reference_path):
                    mlflow.log_artifact(str(path), artifact_path="reports")
                    # copy out of the temp dir so the file survives (and lands in reports/ for the
                    # phase evidence, which is what a reviewer actually opens)
                    persisted = artifact_dir / path.name
                    shutil.copyfile(path, persisted)
                    # key by the full file name: `bias_audit.md` and `bias_audit.json` share a stem
                    key = f"{path.stem}_{path.suffix.lstrip('.')}" if path.suffix == ".json" else path.stem
                    artefacts[key] = persisted

                mlflow.log_dict(
                    {
                        "model": model_name,
                        "columns": encoder.columns,
                        "categories": encoder.categories,
                        "target_maps": encoder.target_maps,
                        "global_mean": encoder.global_mean,
                        "threshold": threshold,
                        "capacity": capacity,
                        "feature_fingerprint": features.frame_fingerprint(frame),
                    },
                    "encoding/contract.json",
                )
                # Log the estimator bare (no mlflow.sklearn wrapper): loading then needs only
                # pickle and cannot fail on a framework-flavour mismatch.
                _log_estimator(model, artifact_path="model")

            decision = "not requested"
            registered = False
            if register:
                decision, registered = _promote(model_name, run.info.run_id, test, spec)
            mlflow.set_tag("promotion_decision", decision)

        summary_path = artifact_dir / "summary.json"
        result = TrainingResult(
            model_name=model_name,
            run_id=run.info.run_id,
            registered=registered,
            metrics=test.as_dict(),
            valid_metrics=validation.as_dict(),
            threshold=threshold,
            artefact_paths=artefacts,
            decision=decision,
        )
        summary_path.write_text(json.dumps(result.as_dict(), indent=2), encoding="utf-8")
        result.artefact_paths["summary"] = summary_path
        return result
    finally:
        if own_conn:
            conn.close()


def _log_estimator(model: Any, *, artifact_path: str) -> None:
    """Log a pickled estimator plus a small contract file, without MLflow flavour magic."""
    import pickle

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with (tmp_path / "model.pkl").open("wb") as handle:
            pickle.dump(model, handle)
        (tmp_path / "estimator.json").write_text(
            json.dumps({"class": type(model).__name__, "module": type(model).__module__}), encoding="utf-8"
        )
        mlflow.log_artifacts(str(tmp_path), artifact_path=artifact_path)


def _audit_attributes(spec: features.ModelSpec, frame: pd.DataFrame) -> dict[str, str]:
    """Which columns to audit for each model (only those actually present)."""
    candidates = {
        "delivery_risk": {
            "customer_state": "customer_state",
            "customer_region": "customer_region",
            "weight_band": "weight_band",
        },
        "customer_churn": {
            "market_band": "market_band",
            "customer_region": "customer_region",
        },
    }[spec.name]
    return {name: column for name, column in candidates.items() if column in frame.columns}


def _promote(
    model_name: str,
    run_id: str,
    test: evaluate.Metrics,
    spec: features.ModelSpec,
) -> tuple[str, bool]:
    """Register the candidate and move ``@champion`` only if it beats the incumbent.

    Returns:
        ``(decision_text, registered)``.
    """
    registered_name = f"meridian_{model_name}"
    client = mlflow.MlflowClient()
    incumbent = _incumbent_metrics(client, registered_name)
    candidate_pr = test.pr_auc
    decision = ""
    if incumbent and incumbent.get("test_pr_auc") is not None:
        required = float(incumbent["test_pr_auc"]) + PROMOTION_MARGIN
        if candidate_pr < required:
            return (
                f"rejected: test PR-AUC {candidate_pr:.4f} < incumbent {incumbent['test_pr_auc']:.4f} "
                f"+ margin {PROMOTION_MARGIN}",
                False,
            )
        decision = f"accepted: test PR-AUC {candidate_pr:.4f} beats incumbent {incumbent['test_pr_auc']:.4f}"
    else:
        decision = f"accepted: first registered version (test PR-AUC {candidate_pr:.4f})"

    try:
        model_uri = f"runs:/{run_id}/model"
        result = mlflow.register_model(model_uri=model_uri, name=registered_name)
        client.set_registered_model_alias(registered_name, "champion", result.version)
        client.update_model_version(
            name=registered_name,
            version=result.version,
            description=(
                f"Meridian {model_name} trained on main_gold.{spec.table}. "
                f"test PR-AUC {candidate_pr:.4f}, ROC-AUC {test.roc_auc:.4f}, threshold {test.threshold:.4f}. {decision}"
            ),
        )
    except Exception as exc:  # registry failures are reported, never silently swallowed
        return f"registry error: {type(exc).__name__}: {exc}", False
    return decision, True


# ------------------------------------------------------------------------------- CLI
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Train a Meridian model and log it to MLflow")
    parser.add_argument("model", choices=[*sorted(features.SPECS), "all"], help="model to train")
    parser.add_argument("--register", action="store_true", help="register if it beats the incumbent")
    parser.add_argument("--capacity", type=float, default=DEFAULT_CAPACITY, help="share of rows to flag")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--rows", type=int, default=None, help="row cap (testing)")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; returns a process exit code."""
    args = _build_parser().parse_args(argv)
    settings = get_settings()
    names = sorted(features.SPECS) if args.model == "all" else [args.model]
    results: list[TrainingResult] = []
    try:
        conn = duckdb.connect(str(settings.duckdb_path), read_only=True)
    except duckdb.Error as exc:
        print(f"cannot open {settings.duckdb_path}: {exc}", file=sys.stderr)
        return 2
    try:
        for name in names:
            result = train_model(
                name,
                settings=settings,
                conn=conn,
                register=args.register,
                capacity=args.capacity,
                seed=args.seed,
                row_limit=args.rows,
            )
            results.append(result)
            if not args.json:
                print(f"\n=== {name} — run {result.run_id}")
                print(f"  validation : {result.valid_metrics}")
                print(f"  test       : {result.metrics}")
                print(f"  threshold  : {result.threshold:.4f} (flags {args.capacity:.0%} of validation)")
                print(f"  registered : {result.registered} — {result.decision}")
                printed = {k: v.name for k, v in result.artefact_paths.items()}
                print(f"  artefacts  : {printed}")
    except (ValueError, KeyError, RuntimeError) as exc:
        print(f"training failed: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        print(json.dumps([r.as_dict() for r in results], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
