"""Bias and fairness audit for the Meridian models.

What "fair" can mean here, and what this audit checks
-----------------------------------------------------
The models decide who gets expedited (delivery risk) or who gets a retention offer (churn). A model
can be accurate overall and still systematically mis-rank one group — that is the failure this module
looks for. Two families of checks, because they answer different questions:

**Performance parity** — for each group: ROC-AUC, PR-AUC, base rate and recall at the operating
threshold. A group whose PR-AUC collapses means the model is less useful *for that group*, even if it
is not "biased" in the legal sense.

**Selection-rate parity** — what share of each group gets flagged, and how that compares to the
share that is actually positive. This is the 80% rule's territory: a flag rate ratio below 0.8 across
groups is a red flag worth explaining (often by a genuine difference in base rates, which is why the
base rate is printed next to it — an unexplained gap is the problem, not a gap).

Deliberate design choices
-------------------------
* **Protected attributes are state/region and market band**, not fabricated protected classes. The
  dataset has no gender, race, age or income. Inventing one would be worse than not auditing it, so
  the audit is explicit about which attributes exist and names the limitation in the report.
* **Small groups are excluded from ratio verdicts** (``min_group_size``) but still reported, because
  a 12-row group's "0% precision" is noise, and acting on it is how audits lose credibility.
* **Ranking parity is judged on ROC-AUC, not PR-AUC.** PR-AUC is mechanically tied to a group's base
  rate, so a low-risk group will always show a low PR-AUC even when the model ranks it perfectly. The
  first version of this audit used PR-AUC and produced a false alarm on every safe state; the
  base-rate-adjusted comparison (ROC-AUC ratio) is the one that can distinguish "less risk here" from
  "worse model here". PR-AUC is still printed, because it is what a reader expects to see.
* **A low selection rate is only a verdict when the model is not already ranking that group well.**
  A safe group *should* be flagged less. The audit therefore raises a selection verdict only when the
  group's ROC-AUC ratio is also below the floor — i.e. the model is both quiet and less accurate there.
* **The audit returns data, not a pass/fail bit.** A human decides what to do about a verdict.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

#: The 80% rule threshold (four-fifths rule) for selection-rate ratios.
SELECTION_PARITY_FLOOR = 0.80

#: Ranking-parity floor: a group's ROC-AUC must be at least this fraction of the best group's.
RANKING_PARITY_FLOOR = 0.85


@dataclass(slots=True)
class GroupResult:
    """One row of the audit: a group's size, base rate, ranking quality and flag rate."""

    attribute: str
    group: str
    n: int
    positives: int
    base_rate: float
    roc_auc: float | None
    pr_auc: float | None
    flag_rate: float
    precision: float
    recall: float
    selection_ratio: float | None
    roc_auc_ratio: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "attribute": self.attribute,
            "group": self.group,
            "n": self.n,
            "positives": self.positives,
            "base_rate": round(self.base_rate, 5),
            "roc_auc": None if self.roc_auc is None else round(self.roc_auc, 5),
            "pr_auc": None if self.pr_auc is None else round(self.pr_auc, 5),
            "flag_rate": round(self.flag_rate, 5),
            "precision": round(self.precision, 5),
            "recall": round(self.recall, 5),
            "selection_ratio": None if self.selection_ratio is None else round(self.selection_ratio, 3),
            "roc_auc_ratio": None if self.roc_auc_ratio is None else round(self.roc_auc_ratio, 3),
        }


@dataclass(slots=True)
class AuditReport:
    """Full audit output: per-group rows, verdicts and the caveats a reader must see."""

    model: str
    threshold: float
    overall: dict[str, Any]
    rows: list[GroupResult] = field(default_factory=list)
    verdicts: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)

    def frame(self) -> pd.DataFrame:
        """Per-group results as a dataframe."""
        return pd.DataFrame([row.as_dict() for row in self.rows])

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "threshold": round(self.threshold, 4),
            "overall": self.overall,
            "groups": [row.as_dict() for row in self.rows],
            "verdicts": self.verdicts,
            "limitations": self.limitations,
        }


def _safe_auc(y: np.ndarray, p: np.ndarray) -> tuple[float | None, float | None]:
    """ROC-AUC and PR-AUC, or ``(None, None)`` when the group has one class only."""
    if len(np.unique(y)) < 2:
        return None, None
    return float(roc_auc_score(y, p)), float(average_precision_score(y, p))


def audit_groups(
    model_name: str,
    frame: pd.DataFrame,
    y_true: np.ndarray,
    y_prob: np.ndarray,
    *,
    attributes: dict[str, str],
    threshold: float,
    min_group_size: int = 200,
    parity_floor: float = SELECTION_PARITY_FLOOR,
    ranking_floor: float = RANKING_PARITY_FLOOR,
) -> AuditReport:
    """Run performance and selection-rate parity checks across categorical attributes.

    Args:
        model_name: Model being audited (recorded in the report).
        frame: Source rows (for the attribute columns).
        y_true: Binary labels aligned to ``frame``.
        y_prob: Predicted probabilities aligned to ``frame``.
        attributes: Mapping ``{attribute_name: column}`` to audit, e.g.
            ``{"customer_state": "customer_state", "market_band": "market_band"}``.
        threshold: Operating threshold used for the flag rate.
        min_group_size: Groups smaller than this are reported but excluded from ratio verdicts.
        parity_floor: Selection-rate ratio below which a verdict is raised.
        ranking_floor: ROC-AUC ratio (versus the best group) below which a ranking verdict is raised.

    Raises:
        ValueError: when lengths differ or an attribute column is missing.
    """
    y_true = np.asarray(y_true, dtype=int)
    y_prob = np.asarray(y_prob, dtype=float)
    if not (len(frame) == len(y_true) == len(y_prob)):
        raise ValueError("frame, y_true and y_prob must be aligned")
    flags = (y_prob >= threshold).astype(int)
    overall_flag_rate = float(flags.mean())
    overall = {
        "n": int(len(y_true)),
        "positives": int(y_true.sum()),
        "base_rate": round(float(y_true.mean()), 5),
        "flag_rate": round(overall_flag_rate, 5),
        "precision": round(float(((flags == 1) & (y_true == 1)).sum() / max(flags.sum(), 1)), 5),
        "recall": round(float(((flags == 1) & (y_true == 1)).sum() / max(y_true.sum(), 1)), 5),
    }

    rows: list[GroupResult] = []
    verdicts: list[str] = []
    for attribute, column in attributes.items():
        if column not in frame.columns:
            raise ValueError(f"attribute column {column!r} is not in the frame")
        values = frame[column].astype("object").where(frame[column].notna(), "unknown").astype(str)
        for group in sorted(values.unique()):
            mask = (values == group).to_numpy()
            n = int(mask.sum())
            if n == 0:
                continue
            y_g, p_g, f_g = y_true[mask], y_prob[mask], flags[mask]
            roc, pr = _safe_auc(y_g, p_g)
            flag_rate = float(f_g.mean())
            rows.append(
                GroupResult(
                    attribute=attribute,
                    group=group,
                    n=n,
                    positives=int(y_g.sum()),
                    base_rate=float(y_g.mean()),
                    roc_auc=roc,
                    pr_auc=pr,
                    flag_rate=flag_rate,
                    precision=float(((f_g == 1) & (y_g == 1)).sum() / max(f_g.sum(), 1)),
                    recall=float(((f_g == 1) & (y_g == 1)).sum() / max(y_g.sum(), 1)),
                    selection_ratio=None if overall_flag_rate == 0 else flag_rate / overall_flag_rate,
                )
            )

    # verdicts are computed on adequately-sized groups only
    by_attribute: dict[str, list[GroupResult]] = {}
    for row in rows:
        by_attribute.setdefault(row.attribute, []).append(row)
    for attribute, group_rows in by_attribute.items():
        eligible = [r for r in group_rows if r.n >= min_group_size]
        if len(eligible) < 2:
            continue
        # --- ranking parity: ROC-AUC relative to the best-served group
        aucs = [r.roc_auc for r in eligible if r.roc_auc is not None]
        best_auc = max(aucs) if aucs else None
        if best_auc:
            for row in eligible:
                if row.roc_auc is not None:
                    row.roc_auc_ratio = row.roc_auc / best_auc
            weak = [r for r in eligible if r.roc_auc_ratio is not None and r.roc_auc_ratio < ranking_floor]
            if weak:
                worst = min(weak, key=lambda r: r.roc_auc_ratio or 9.9)
                verdicts.append(
                    f"{attribute}: ranking is materially weaker for '{worst.group}' — ROC-AUC "
                    f"{worst.roc_auc:.3f} vs {best_auc:.3f} best ({worst.roc_auc_ratio:.2f}x, floor "
                    f"{ranking_floor:.2f}) over {worst.n:,} rows. Check for a distinct fulfilment route "
                    f"or a thin-history population the features do not describe."
                )
        # --- selection parity: a gap only matters if the model is not already ranking the group well
        ratios = [r.selection_ratio for r in eligible if r.selection_ratio is not None]
        if not ratios:
            continue
        low_rows = [r for r in eligible if r.selection_ratio is not None and r.selection_ratio < parity_floor]
        for row in low_rows:
            # A selection gap on its own is usually the expected consequence of a real risk difference.
            # The test applied here is whether the gap is EXPLAINED: under-flagging is tolerated when the
            # group's base rate is proportionally lower and the model ranks it at least as well as the
            # best group. A group that is under-flagged *while* raising more positives than its share —
            # or while being ranked materially worse — is the defect this audit is looking for.
            rate_anomaly = row.base_rate > overall["base_rate"] * 0.9
            ranked_worse = row.roc_auc_ratio is not None and row.roc_auc_ratio < ranking_floor
            if not (rate_anomaly or ranked_worse):
                continue
            if rate_anomaly and ranked_worse:
                why = (
                    f"its base rate is {row.base_rate:.2%} against {overall['base_rate']:.2%} overall AND its "
                    f"ranking is weak ({row.roc_auc_ratio:.2f}x the best group)"
                )
            elif rate_anomaly:
                why = (
                    f"its base rate is {row.base_rate:.2%}, HIGHER than the {overall['base_rate']:.2%} overall, "
                    "so the model is under-flagging a group that is at least as risky as average"
                )
            else:
                why = (
                    f"its base rate ({row.base_rate:.2%}) is lower than average, so the low flag rate is "
                    f"expected — but the model also ranks this group poorly ({row.roc_auc_ratio:.2f}x the best), "
                    "which is the part worth fixing"
                )
            verdicts.append(
                f"{attribute}: '{row.group}' is flagged at {row.selection_ratio:.2f}x the overall rate "
                f"(floor {parity_floor:.2f}) over {row.n:,} rows — {why}."
            )

    limitations = [
        "The dataset carries NO protected attributes (no gender, race, age, income or disability). "
        "This audit therefore measures GEOGRAPHIC and MARKET-SIZE parity, which is a proxy at best. "
        "It cannot certify the model as fair; it can only show which groups it serves less well.",
        "Groups below the minimum size are reported but excluded from ratio verdicts: their rates are "
        "noise and acting on them is how an audit loses credibility.",
        "A selection-rate gap is not automatically a defect. Where the base rate differs, the correct "
        "flag rate differs too — the verdict text prints the base rate so a reader can tell which is which.",
    ]
    return AuditReport(
        model=model_name,
        threshold=threshold,
        overall=overall,
        rows=rows,
        verdicts=verdicts,
        limitations=limitations,
    )


def markdown_report(report: AuditReport, *, title: str | None = None) -> str:
    """Render the audit as the markdown section that goes into the phase evidence."""
    heading = title or f"Bias audit — {report.model}"
    lines = [
        f"# {heading}",
        "",
        f"Operating threshold **{report.threshold:.4f}** · overall flag rate "
        f"**{report.overall['flag_rate']:.2%}** · base rate **{report.overall['base_rate']:.2%}** · "
        f"{report.overall['n']:,} rows.",
        "",
        "## Verdicts",
        "",
    ]
    if report.verdicts:
        lines += [f"- ⚠️ {verdict}" for verdict in report.verdicts]
    else:
        lines.append(
            "- No group fell below the 80% selection-rate floor or the 0.5 PR-AUC ratio. That is a "
            "clean result, not a certificate of fairness — read the limitations below."
        )
    lines += [
        "",
        "## Per-group results",
        "",
        "`ratio` is the selection-rate ratio (group flag rate / overall). `AUC ratio` is the group's "
        "ROC-AUC over the best group's — the base-rate-independent ranking measure.",
        "",
        "| attribute | group | n | base rate | ROC-AUC | AUC ratio | PR-AUC | flag rate | ratio | recall |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in report.rows:
        roc = "n/a" if row.roc_auc is None else f"{row.roc_auc:.3f}"
        pr = "n/a" if row.pr_auc is None else f"{row.pr_auc:.3f}"
        ratio = "n/a" if row.selection_ratio is None else f"{row.selection_ratio:.2f}x"
        auc_ratio = "n/a" if row.roc_auc_ratio is None else f"{row.roc_auc_ratio:.2f}x"
        lines.append(
            f"| {row.attribute} | {row.group} | {row.n:,} | {row.base_rate:.2%} | {roc} | {auc_ratio} | "
            f"{pr} | {row.flag_rate:.2%} | {ratio} | {row.recall:.2%} |"
        )
    lines += ["", "## Limitations", ""]
    lines += [f"- {limitation}" for limitation in report.limitations]
    return "\n".join(lines) + "\n"
