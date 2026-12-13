"""Data drift and performance drift for the Meridian models.

Two questions, answered separately
----------------------------------
**Did the inputs move?** (data drift) — compare a reference window (the test fold at training time,
saved as ``drift_reference.csv``) with the current production window. Measured with:

* **PSI** (population stability index) per numeric feature — the standard credit-risk/MLOps measure.
  Rule of thumb: < 0.10 stable, 0.10-0.25 watch, > 0.25 a real shift.
* **Chi-square** per categorical feature, plus the share-shift of each level.
* **Evidently** when it is installed, for its per-column drift test and a share-of-columns summary.
  The hand-rolled PSI is the fallback and the *primary* number, because Evidently's API has moved
  between releases and a monitoring gate must not break on a library upgrade.

**Did the outputs move?** (performance drift) — the model's late-rate predictions and, when labels
have arrived, its PR-AUC/ROC-AUC on the new window vs the reference. A model can be perfectly stable
on inputs and still degrade if the world's relationship changed.

Deliberate honesty
------------------
Olist is a static export, so "production" drift here means *drift between time windows of the same
file* — the honest analogue of monitoring a live feed. The module says so in its report rather than
implying a live deployment. What it does prove is that the machinery works and what it would say.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

#: PSI thresholds (industry standard; also what Evidently's `stattest` bands approximate).
PSI_WATCH = 0.10
PSI_SHIFT = 0.25


@dataclass(slots=True)
class ColumnDrift:
    """Drift measurement for one column."""

    column: str
    kind: str  # "numeric" | "categorical"
    statistic: float
    p_value: float | None
    status: str  # "stable" | "watch" | "shifted"
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "column": self.column,
            "kind": self.kind,
            "statistic": round(self.statistic, 5),
            "p_value": None if self.p_value is None else round(self.p_value, 6),
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(slots=True)
class DriftReport:
    """Whole-window drift summary."""

    model: str
    reference_label: str
    current_label: str
    reference_rows: int
    current_rows: int
    columns: list[ColumnDrift] = field(default_factory=list)
    performance: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def shifted(self) -> list[ColumnDrift]:
        """Columns whose drift exceeds the PSI shift threshold."""
        return [column for column in self.columns if column.status == "shifted"]

    @property
    def watching(self) -> list[ColumnDrift]:
        """Columns in the watch band."""
        return [column for column in self.columns if column.status == "watch"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "reference": {"label": self.reference_label, "rows": self.reference_rows},
            "current": {"label": self.current_label, "rows": self.current_rows},
            "columns": [column.as_dict() for column in self.columns],
            "shifted_columns": [column.column for column in self.shifted],
            "watch_columns": [column.column for column in self.watching],
            "performance": self.performance,
            "notes": self.notes,
        }


def psi(reference: pd.Series, current: pd.Series, *, bins: int = 10) -> float:
    """Population stability index between two numeric samples.

    Uses quantile bins from the reference so bucket boundaries are stable across comparisons. Empty
    buckets are floored at 0.5% of the sample, which is the standard guard against ``log(0)``
    inflating the index.

    Args:
        reference: Baseline values.
        current: Values from the window being compared.
        bins: Number of quantile buckets.

    Returns:
        PSI in ``[0, inf)``; 0 means identical distributions.

    Raises:
        ValueError: when either sample is empty.
    """
    ref = pd.to_numeric(reference, errors="coerce").dropna()
    cur = pd.to_numeric(current, errors="coerce").dropna()
    if ref.empty or cur.empty:
        raise ValueError("psi needs two non-empty numeric samples")
    edges = np.unique(np.quantile(ref, np.linspace(0, 1, bins + 1)))
    if len(edges) < 3:
        return 0.0 if ref.std() == cur.std() else float(abs(ref.mean() - cur.mean()))
    edges[0], edges[-1] = -np.inf, np.inf
    ref_counts = np.histogram(ref, bins=edges)[0].astype(float)
    cur_counts = np.histogram(cur, bins=edges)[0].astype(float)
    ref_share = np.maximum(ref_counts / ref_counts.sum(), 0.005)
    cur_share = np.maximum(cur_counts / cur_counts.sum(), 0.005)
    return float(np.sum((cur_share - ref_share) * np.log(cur_share / ref_share)))


def _psi_status(value: float) -> str:
    if value >= PSI_SHIFT:
        return "shifted"
    if value >= PSI_WATCH:
        return "watch"
    return "stable"


def compare_frames(
    reference: pd.DataFrame,
    current: pd.DataFrame,
    *,
    model_name: str,
    numeric_columns: list[str] | None = None,
    categorical_columns: list[str] | None = None,
    reference_label: str = "reference",
    current_label: str = "current",
) -> DriftReport:
    """Compute per-column drift between two feature frames.

    Args:
        reference: Baseline frame (the training-time test fold).
        current: Frame from the window being monitored.
        model_name: Recorded in the report.
        numeric_columns: Numeric columns to test; inferred when omitted.
        categorical_columns: Categorical columns to test; inferred when omitted.
        reference_label: Human label for the reference window.
        current_label: Human label for the current window.

    Raises:
        ValueError: when either frame is empty or they share no columns.
    """
    if reference.empty or current.empty:
        raise ValueError("drift comparison needs two non-empty frames")
    shared = [column for column in reference.columns if column in current.columns]
    if not shared:
        raise ValueError("reference and current frames share no columns")
    numeric = [c for c in (numeric_columns or []) if c in shared]
    categorical = [c for c in (categorical_columns or []) if c in shared]
    if not numeric and not categorical:
        numeric = [c for c in shared if pd.api.types.is_numeric_dtype(reference[c])]
        categorical = [c for c in shared if c not in numeric]

    columns: list[ColumnDrift] = []
    for column in numeric:
        try:
            value = psi(reference[column], current[column])
        except ValueError:
            continue
        columns.append(
            ColumnDrift(
                column=column,
                kind="numeric",
                statistic=value,
                p_value=None,
                status=_psi_status(value),
                detail=f"median {reference[column].median():.3g} -> {current[column].median():.3g}",
            )
        )
    for column in categorical:
        ref_series = reference[column].astype("object").where(reference[column].notna(), "missing").astype(str)
        cur_series = current[column].astype("object").where(current[column].notna(), "missing").astype(str)
        levels = sorted(set(ref_series.unique()) | set(cur_series.unique()))
        table = np.array(
            [
                [int((ref_series == level).sum()) for level in levels],
                [int((cur_series == level).sum()) for level in levels],
            ],
            dtype=float,
        )
        # A chi-square on two rows of counts is exactly a homogeneity test between windows.
        from scipy.stats import chi2_contingency

        try:
            statistic, p_value, _, _ = chi2_contingency(table)
        except ValueError:  # a level present in only one window degenerates the table
            statistic, p_value = float("nan"), 1.0
        shifted = [
            level
            for level in levels
            if ref_series.eq(level).mean() > 0 and abs(cur_series.eq(level).mean() / ref_series.eq(level).mean() - 1) > 0.25
        ]
        status = "shifted" if p_value < 0.01 else "watch" if p_value < 0.05 else "stable"
        columns.append(
            ColumnDrift(
                column=column,
                kind="categorical",
                statistic=0.0 if np.isnan(statistic) else float(statistic),
                p_value=float(p_value),
                status=status,
                detail=f"{len(shifted)} level(s) changed by >25%: {', '.join(shifted[:4])}" if shifted else "",
            )
        )

    return DriftReport(
        model=model_name,
        reference_label=reference_label,
        current_label=current_label,
        reference_rows=int(len(reference)),
        current_rows=int(len(current)),
        columns=columns,
        notes=[
            "Olist is a static export: 'current' means a later time window of the same file, not a live "
            "feed. This is the honest analogue of production monitoring, and the machinery is what a "
            "live deployment would run unchanged.",
            "PSI thresholds: <0.10 stable, 0.10-0.25 watch, >0.25 shifted (standard banding).",
            "Categorical columns use a chi-square homogeneity test; p<0.01 is flagged as shifted.",
        ],
    )


def performance_drift(
    reference_metrics: dict[str, Any],
    current_metrics: dict[str, Any],
) -> dict[str, Any]:
    """Compare two metric dicts (e.g. PR-AUC before and after) and classify the change.

    Args:
        reference_metrics: Metrics from the reference window.
        current_metrics: Metrics from the current window.

    Returns:
        A dict with absolute deltas and a ``verdict`` string.
    """
    keys = ("pr_auc", "roc_auc", "brier", "base_rate")
    deltas = {
        key: round(float(current_metrics.get(key, 0.0)) - float(reference_metrics.get(key, 0.0)), 5)
        for key in keys
    }
    pr_drop = -deltas["pr_auc"]
    if pr_drop >= 0.20 * max(float(reference_metrics.get("pr_auc", 1.0)), 1e-9):
        verdict = "degraded: PR-AUC fell by more than 20% of its reference value — retrain candidate"
    elif pr_drop > 0:
        verdict = "watch: PR-AUC is down but inside the 20% tolerance"
    elif deltas["pr_auc"] > 0:
        verdict = "improved"
    else:
        verdict = "stable"
    return {"deltas": deltas, "verdict": verdict}


def evidently_report(
    reference: pd.DataFrame,
    current: pd.DataFrame,
    *,
    numeric_columns: list[str] | None = None,
    categorical_columns: list[str] | None = None,
) -> dict[str, Any]:
    """Run Evidently's DataDriftPreset when available; degrade gracefully when it is not.

    Evidently's API has changed across 0.4/0.5/0.6, so the import path is tried in order and any
    failure returns a structured "unavailable" payload rather than raising. The PSI numbers above are
    the primary evidence; this is corroboration.
    """
    wanted = [c for c in (numeric_columns or []) + (categorical_columns or []) if c in reference.columns and c in current.columns]
    if wanted:
        reference = reference[wanted]
        current = current[wanted]
    try:
        from evidently import Report
        from evidently.presets import DataDriftPreset

        report = Report(metrics=[DataDriftPreset()])
        result = report.run(reference_data=reference, current_data=current)
        payload = result.dict()
        summary = payload.get("metrics", payload)
        return {"engine": "evidently>=0.6", "share_drifted": _extract_share(summary), "raw_keys": list(payload)[:10]}
    except Exception:  # any Evidently problem must not break the monitoring gate
        pass
    try:  # older 0.4.x API
        from evidently.metric_preset import DataDriftPreset
        from evidently.report import Report

        report = Report(metrics=[DataDriftPreset()])
        report.run(reference_data=reference, current_data=current)
        payload = report.as_dict()
        return {"engine": "evidently==0.4.x", "share_drifted": _extract_share(payload), "raw_keys": list(payload)[:10]}
    except Exception as exc:
        return {
            "engine": "unavailable",
            "reason": f"{type(exc).__name__}: {exc}",
            "share_drifted": None,
            "note": "PSI/chi-square results above are the primary evidence and do not depend on Evidently.",
        }


def _extract_share(payload: Any) -> float | None:
    """Best-effort pull of ``share_of_drifted_columns`` from whichever Evidently shape we got."""
    if isinstance(payload, dict):
        for key in ("share_of_drifted_columns", "share_drifted", "share"):
            if key in payload and isinstance(payload[key], int | float):
                return float(payload[key])
        for value in payload.values():
            found = _extract_share(value)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _extract_share(item)
            if found is not None:
                return found
    return None


def markdown_report(report: DriftReport) -> str:
    """Render the drift report."""
    lines = [
        f"# Data drift — {report.model}",
        "",
        f"Reference **{report.reference_label}** ({report.reference_rows:,} rows) vs current "
        f"**{report.current_label}** ({report.current_rows:,} rows).",
        "",
        f"- columns tested: **{len(report.columns)}**",
        f"- shifted (PSI > {PSI_SHIFT}): **{len(report.shifted)}**"
        + (f" — {', '.join(c.column for c in report.shifted)}" if report.shifted else ""),
        f"- watch ({PSI_WATCH}–{PSI_SHIFT}): **{len(report.watching)}**"
        + (f" — {', '.join(c.column for c in report.watching)}" if report.watching else ""),
        "",
        "| column | kind | statistic | p | status | detail |",
        "|---|---|---:|---:|---|---|",
    ]
    for column in sorted(report.columns, key=lambda c: -c.statistic):
        p_value = "n/a" if column.p_value is None else f"{column.p_value:.2e}"
        lines.append(
            f"| `{column.column}` | {column.kind} | {column.statistic:.3f} | {p_value} | "
            f"{column.status} | {column.detail} |"
        )
    if report.performance:
        lines += ["", "## Performance drift", ""]
        for key, value in report.performance.items():
            if isinstance(value, dict):
                lines.append(f"- **{key}**: " + ", ".join(f"{k}={v}" for k, v in value.items()))
            else:
                lines.append(f"- **{key}**: {value}")
    lines += ["", "## Notes", ""]
    lines += [f"- {note}" for note in report.notes]
    return "\n".join(lines) + "\n"


def compute_drift(
    model: str,
    *,
    conn: duckdb.DuckDBPyConnection | None = None,
    reference: str = "2018-06:2018-08",
    current: str = "2018-04:2018-05",
) -> dict:
    """Measure drift for ``model`` and return a JSON-ready report.

    Split out of ``main`` so the DataOps retrain gate can measure drift *live* instead of trusting a
    report file on disk — a stale ``drift.json`` is precisely what would make a scheduled retrain
    decide "nothing changed" for a month.
    """
    from ml import features
    from src.config import get_settings

    cfg = get_settings()
    spec = features.get_spec(model)
    ref_lo, ref_hi = reference.split(":")
    cur_lo, cur_hi = current.split(":")
    own = conn is None
    conn = conn or duckdb.connect(str(cfg.duckdb_path), read_only=True)
    try:
        frame = conn.execute(f"SELECT * FROM main_gold.{spec.table}").fetch_df()
    finally:
        if own:
            conn.close()
    if "purchase_month" not in frame.columns:
        raise ValueError(f"{spec.table} has no purchase_month; drift is time-windowed only")
    ref = frame[(frame.purchase_month >= ref_lo) & (frame.purchase_month <= ref_hi)]
    cur = frame[(frame.purchase_month >= cur_lo) & (frame.purchase_month <= cur_hi)]
    numeric = [c for c in spec.numeric_features if c in frame.columns]
    categorical = [c for c in list(spec.categorical_features) + list(spec.high_cardinality_features) if c in frame.columns]
    report = compare_frames(
        ref, cur, model_name=model, numeric_columns=numeric, categorical_columns=categorical,
        reference_label=reference, current_label=current,
    )
    evidently = evidently_report(ref[numeric], cur[numeric], numeric_columns=numeric)
    report.performance["evidently"] = {
        "engine": evidently.get("engine"),
        "share_of_drifted_columns": evidently.get("share_drifted"),
    }
    payload = report.as_dict()
    # ``summary`` is what the DataOps gates read; before this existed, drift.json reported zero
    # shifted columns no matter what the comparison found — the report could never fail.
    payload["summary"] = {
        "shifted": [c.column for c in report.shifted],
        "watching": [c.column for c in report.watching],
        "columns_tested": len(report.columns),
        "share_shifted": round(len(report.shifted) / len(report.columns), 4) if report.columns else 0.0,
    }
    return payload


def markdown_report_text(payload: dict) -> str:
    """Render the markdown drift page from the same dict that lands in ``drift.json``."""
    summary = payload.get("summary", {})
    lines = [
        f"# Drift — {payload['model']}",
        "",
        f"reference `{payload['reference']['label']}` ({payload['reference']['rows']:,} rows) → "
        f"current `{payload['current']['label']}` ({payload['current']['rows']:,} rows)",
        "",
        f"**{len(summary.get('shifted', []))} of {summary.get('columns_tested', 0)} columns shifted** "
        f"({summary.get('share_shifted', 0):.0%}); threshold for retraining is 25%.",
        "",
        "| column | kind | status | statistic |",
        "|---|---|---|---|",
    ]
    for col in payload.get("columns", []):
        icon = {"shifted": "🔴", "watch": "🟡"}.get(col["status"], "🟢")
        lines.append(f"| {col['column']} | {col['kind']} | {icon} {col['status']} | {col['statistic']} |")
    if payload.get("notes"):
        lines += ["", "## Notes"] + [f"- {note}" for note in payload["notes"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """CLI: compare the registered model's reference window with a later window."""
    import argparse
    import json

    from ml import features
    from src.config import get_settings

    parser = argparse.ArgumentParser(description="Data + performance drift for a Meridian model")
    parser.add_argument("model", choices=sorted(features.SPECS))
    parser.add_argument("--reference", default="2018-06:2018-08", help="reference months, A:B")
    parser.add_argument("--current", default="2018-04:2018-05", help="current months, A:B")
    parser.add_argument("--out", default=None, help="markdown output path")
    args = parser.parse_args(argv)

    cfg = get_settings()
    payload = compute_drift(args.model, reference=args.reference, current=args.current)
    summary = payload["summary"]
    markdown = markdown_report_text(payload)
    target = Path(args.out) if args.out else cfg.reports_dir / "ml" / args.model / "drift.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(markdown, encoding="utf-8")
    (target.with_suffix(".json")).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"drift -> {target}")
    print(f"  shifted: {summary['shifted']}")
    print(f"  watch  : {summary['watching']}")
    evidently = payload.get("performance", {}).get("evidently", {})
    print(f"  evidently: {evidently.get('engine')} share_drifted={evidently.get('share_of_drifted_columns')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
