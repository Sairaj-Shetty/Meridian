"""Model evaluation: out-of-time metrics, calibration, decile lift and an operating point.

Why not just accuracy
---------------------
Late delivery happens on 8% of orders. A model that always says "on time" is 92% accurate and
useless. Every number here is chosen so that a constant predictor scores *badly*:

* **ROC-AUC** — ranking quality, 0.5 = coin flip.
* **PR-AUC (average precision)** — the metric that matters for the minority class; its floor is the
  base rate, not 0.5, so it is always reported next to ``base_rate``.
* **Brier score / calibration** — a probability an operations team acts on must mean something.
  We report calibration bins and the mean absolute calibration error (MACE).
* **Decile lift** — "if we intervene on the riskiest 10%, how much more late traffic do we touch than
  a random 10%?" — the only framing an ops lead can act on.
* **Operating point** — a threshold picked on the *validation* fold (never the test fold) at a chosen
  precision target, then reported on test with its confusion matrix.

Everything is a pure function over arrays/dataframes so it can be unit-tested without a model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import (
    accuracy_score,
    average_precision_score,
    brier_score_loss,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)


@dataclass(slots=True)
class Metrics:
    """Classification metrics for one threshold, plus the threshold-free ones."""

    n: int
    positives: int
    base_rate: float
    roc_auc: float
    pr_auc: float
    brier: float
    threshold: float
    precision: float
    recall: float
    f1: float
    accuracy: float
    true_positives: int
    false_positives: int
    true_negatives: int
    false_negatives: int
    calibration_error: float
    lift_at_decile: float = 0.0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """Flat dict for MLflow metrics and the JSON report."""
        return {
            "n": self.n,
            "positives": self.positives,
            "base_rate": round(self.base_rate, 5),
            "roc_auc": round(self.roc_auc, 5),
            "pr_auc": round(self.pr_auc, 5),
            "brier": round(self.brier, 5),
            "threshold": round(self.threshold, 4),
            "precision": round(self.precision, 5),
            "recall": round(self.recall, 5),
            "f1": round(self.f1, 5),
            "accuracy": round(self.accuracy, 5),
            "true_positives": self.true_positives,
            "false_positives": self.false_positives,
            "true_negatives": self.true_negatives,
            "false_negatives": self.false_negatives,
            "calibration_error": round(self.calibration_error, 5),
            "lift_at_decile": round(self.lift_at_decile, 3),
        }

    def summary(self) -> str:
        """One-line human summary for CLI output."""
        return (
            f"n={self.n:,} base={self.base_rate:.3%} roc={self.roc_auc:.3f} pr_auc={self.pr_auc:.3f} "
            f"(x{self.pr_auc / self.base_rate if self.base_rate else 0:.1f} base) brier={self.brier:.4f} "
            f"| @thr {self.threshold:.2f}: P={self.precision:.3f} R={self.recall:.3f} F1={self.f1:.3f}"
        )


def calibration_bins(y_true: np.ndarray, y_prob: np.ndarray, bins: int = 10) -> pd.DataFrame:
    """Reliability table: predicted probability vs observed rate per quantile bin.

    Raises:
        ValueError: when the inputs have different lengths.
    """
    if len(y_true) != len(y_prob):
        raise ValueError("y_true and y_prob must have the same length")
    frame = pd.DataFrame({"y": np.asarray(y_true, dtype=float), "p": np.asarray(y_prob, dtype=float)})
    # quantile edges keep the bins populated even with a skewed probability distribution
    try:
        frame["bin"] = pd.qcut(frame["p"], q=bins, duplicates="drop")
    except ValueError:  # pragma: no cover - constant predictions
        frame["bin"] = pd.cut(frame["p"], bins=bins)
    grouped = frame.groupby("bin", observed=True).agg(
        n=("y", "size"), predicted=("p", "mean"), observed=("y", "mean")
    )
    grouped["gap"] = grouped["predicted"] - grouped["observed"]
    return grouped.reset_index(drop=True)


def mean_absolute_calibration_error(y_true: np.ndarray, y_prob: np.ndarray, bins: int = 10) -> float:
    """Sample-weighted mean |predicted - observed| across probability bins."""
    table = calibration_bins(y_true, y_prob, bins=bins)
    weight = table["n"] / table["n"].sum()
    return float((table["gap"].abs() * weight).sum())


def choose_threshold_at_capacity(y_prob: np.ndarray, *, capacity: float) -> float:
    """Threshold that flags the riskiest ``capacity`` share of rows.

    This is a *capacity* operating point, and it is the honest one for the business problem. An
    operations team cannot act on an arbitrary probability cut: it has a fixed number of expedite
    slots per day. "Flag the top 10% by risk" is therefore the decision that actually gets made, and
    the model's job is to make that 10% contain as many late deliveries as possible.

    Selecting on capacity (rather than on a precision target) also degrades gracefully: when a month
    is unusually bad, the flags move up the risk ranking instead of producing zero alerts, which is
    what a fixed 0.5 probability cut does.

    Args:
        y_prob: Predicted probabilities on the *validation* fold.
        capacity: Share of rows to flag, in (0, 1].

    Returns:
        Probability threshold in ``[0, 1]`` such that ``mean(y_prob >= t) ~= capacity``.

    Raises:
        ValueError: when ``capacity`` is outside (0, 1] or the input is empty.
    """
    y_prob = np.asarray(y_prob, dtype=float)
    if y_prob.size == 0:
        raise ValueError("cannot choose a threshold from an empty fold")
    if not 0 < capacity <= 1:
        raise ValueError(f"capacity must be in (0, 1], got {capacity}")
    return float(np.quantile(y_prob, 1.0 - capacity))


def choose_threshold_max_f1(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    """F1-maximising threshold on the given fold (reported alongside the capacity point)."""
    y_true = np.asarray(y_true, dtype=int)
    y_prob = np.asarray(y_prob, dtype=float)
    candidates = np.unique(np.round(np.quantile(y_prob, np.linspace(0.5, 0.999, 200)), 6))
    best_threshold, best_f1 = float(np.median(y_prob)), -1.0
    for threshold in candidates:
        pred = (y_prob >= threshold).astype(int)
        if pred.sum() == 0:
            continue
        f1 = f1_score(y_true, pred, zero_division=0)
        if f1 > best_f1:
            best_threshold, best_f1 = float(threshold), float(f1)
    return best_threshold


def decile_table(y_true: np.ndarray, y_prob: np.ndarray, deciles: int = 10) -> pd.DataFrame:
    """Lift by risk decile (1 = riskiest). The actionable artefact for an ops review."""
    frame = pd.DataFrame({"y": np.asarray(y_true, dtype=float), "p": np.asarray(y_prob, dtype=float)})
    frame["decile"] = pd.qcut(frame["p"].rank(method="first", ascending=False), q=deciles, labels=range(1, deciles + 1))
    overall = frame["y"].mean()
    table = frame.groupby("decile", observed=True).agg(
        n=("y", "size"), positives=("y", "sum"), late_rate=("y", "mean"), mean_score=("p", "mean")
    )
    table["capture"] = table["positives"] / max(frame["y"].sum(), 1)
    table["lift"] = table["late_rate"] / overall if overall else np.nan
    table["cum_capture"] = table["capture"].cumsum()
    return table.reset_index()


def evaluate(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    *,
    threshold: float,
    notes: list[str] | None = None,
) -> Metrics:
    """Compute the full metric set at ``threshold``.

    Args:
        y_true: Binary labels.
        y_prob: Predicted probability of the positive class.
        threshold: Decision threshold (from :func:`choose_threshold`, chosen on validation).
        notes: Extra context to echo into the report (e.g. the split window).

    Raises:
        ValueError: when the inputs are empty, mismatched, or single-class (AUC undefined).
    """
    y_true = np.asarray(y_true, dtype=int)
    y_prob = np.asarray(y_prob, dtype=float)
    if len(y_true) != len(y_prob):
        raise ValueError("y_true and y_prob must have the same length")
    if len(y_true) == 0:
        raise ValueError("cannot evaluate an empty fold")
    if len(np.unique(y_true)) < 2:
        raise ValueError("cannot compute ROC/PR-AUC on a single-class fold")
    pred = (y_prob >= threshold).astype(int)
    tn, fp, fn, tp = confusion_matrix(y_true, pred, labels=[0, 1]).ravel()
    table = decile_table(y_true, y_prob)
    return Metrics(
        n=int(len(y_true)),
        positives=int(y_true.sum()),
        base_rate=float(y_true.mean()),
        roc_auc=float(roc_auc_score(y_true, y_prob)),
        pr_auc=float(average_precision_score(y_true, y_prob)),
        brier=float(brier_score_loss(y_true, y_prob)),
        threshold=float(threshold),
        precision=float(precision_score(y_true, pred, zero_division=0)),
        recall=float(recall_score(y_true, pred, zero_division=0)),
        f1=float(f1_score(y_true, pred, zero_division=0)),
        accuracy=float(accuracy_score(y_true, pred)),
        true_positives=int(tp),
        false_positives=int(fp),
        true_negatives=int(tn),
        false_negatives=int(fn),
        calibration_error=mean_absolute_calibration_error(y_true, y_prob),
        lift_at_decile=float(table.iloc[0]["lift"]),
        notes=list(notes or []),
    )


def markdown_report(
    title: str,
    metrics: Metrics,
    deciles: pd.DataFrame,
    calibration: pd.DataFrame,
    *,
    context: dict[str, Any] | None = None,
) -> str:
    """Render the evaluation report an ML review actually reads."""
    lines = [f"# {title}", ""]
    if context:
        lines += ["## Context", ""]
        for key, value in context.items():
            lines.append(f"- **{key}**: {value}")
        lines.append("")
    lines += [
        "## Headline metrics",
        "",
        "| metric | value | reading |",
        "|---|---:|---|",
        f"| rows | {metrics.n:,} | out-of-time test fold |",
        f"| positive class | {metrics.positives:,} ({metrics.base_rate:.2%}) | the rate a constant "
        f"predictor would achieve |",
        f"| ROC-AUC | {metrics.roc_auc:.3f} | ranking quality (0.5 = coin flip) |",
        f"| PR-AUC | {metrics.pr_auc:.3f} | {metrics.pr_auc / metrics.base_rate:.1f}x the base rate |",
        f"| Brier score | {metrics.brier:.4f} | lower is better; calibration included |",
        f"| calibration error | {metrics.calibration_error:.4f} | mean abs gap between predicted and observed |",
        "",
        f"## Operating point (threshold {metrics.threshold:.3f}, chosen on validation)",
        "",
        "| metric | value |",
        "|---|---:|",
        f"| precision | {metrics.precision:.3f} |",
        f"| recall | {metrics.recall:.3f} |",
        f"| F1 | {metrics.f1:.3f} |",
        f"| accuracy | {metrics.accuracy:.3f} |",
        "",
        "| | predicted late | predicted on time |",
        "|---|---:|---:|",
        f"| **actually late** | {metrics.true_positives:,} | {metrics.false_negatives:,} |",
        f"| **actually on time** | {metrics.false_positives:,} | {metrics.true_negatives:,} |",
        "",
        "## Decile lift (1 = riskiest 10%)",
        "",
        "| decile | n | late rate | lift | capture | cumulative capture |",
        "|---:|---:|---:|---:|---:|---:|",
    ]
    for _, row in deciles.iterrows():
        lines.append(
            f"| {int(row['decile'])} | {int(row['n']):,} | {row['late_rate']:.2%} | {row['lift']:.2f}x | "
            f"{row['capture']:.1%} | {row['cum_capture']:.1%} |"
        )
    lines += [
        "",
        "## Calibration",
        "",
        "| predicted | observed | n | gap |",
        "|---:|---:|---:|---:|",
    ]
    for _, row in calibration.iterrows():
        lines.append(f"| {row['predicted']:.3f} | {row['observed']:.3f} | {int(row['n']):,} | {row['gap']:+.3f} |")
    if metrics.notes:
        lines += ["", "## Notes", ""]
        lines += [f"- {note}" for note in metrics.notes]
    return "\n".join(lines) + "\n"
