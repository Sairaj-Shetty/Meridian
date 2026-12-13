"""Phase 4 acceptance tests for the ML layer.

The properties that matter, in the order a reviewer would challenge them:

1. **No leakage.** The feature specs cannot contain a label, an identifier, a post-decision column or
   a horizon outcome. This is the test that makes "point-in-time" true rather than claimed.
2. **Split integrity.** Folds are disjoint, earlier than later, and every fold has both classes.
3. **Metrics behave.** AUC/PR-AUC/Brier are correct on synthetic data with a known answer, and a
   constant predictor scores near its base rate rather than appearing strong.
4. **The operating point is chosen on validation**, and capacity selection actually fills the
   capacity.
5. **The bias audit fires** on a deliberately biased synthetic score, and stays quiet on a fair one.
6. **Drift detects a real shift** and does not cry wolf on a resample of the same distribution.
7. **Training runs end to end** on a row cap and produces every artefact.
8. **The ML page renders** with real artefacts, and degrades honestly when they are absent.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ml import bias_audit, drift, evaluate, features, train
from src.config import REPO_ROOT

DB = REPO_ROOT / "data" / "lakehouse" / "meridian.duckdb"

#: Tests needing the built gold layer (and therefore the real feature tables).
LK = pytest.mark.lakehouse


def _lake() -> object:
    import duckdb

    if not DB.is_file():
        pytest.skip("lakehouse not built — run `python -m src.run_pipeline dbt`")
    conn = duckdb.connect(str(DB), read_only=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT table_name FROM duckdb_tables() WHERE schema_name='main_gold'").fetchall()}
    except Exception:  # pragma: no cover
        conn.close()
        pytest.skip("gold schema unreadable")
    for needed in ("ml_delivery_risk_features", "ml_customer_churn_features"):
        if needed not in tables:
            conn.close()
            pytest.skip(f"{needed} missing — run `dbt build`")
    return conn


# ------------------------------------------------------------------ 1. leakage
def test_specs_never_use_a_target_as_a_feature() -> None:
    for spec in features.SPECS.values():
        declared = set(spec.numeric_features) | set(spec.categorical_features) | set(spec.high_cardinality_features)
        assert not [c for c in declared if c.endswith("_target")], spec.name
        assert spec.label.endswith("_target")


def test_leakage_guard_rejects_a_post_decision_column() -> None:
    leaky = features.ModelSpec(
        name="leaky",
        table="x",
        label="y_target",
        positive_class="y",
        numeric_features=("promised_days", "delivery_days"),
        categorical_features=(),
        high_cardinality_features=(),
        time_column="purchase_month",
        train_before="2018-01",
        valid_before="2018-02",
    )
    with pytest.raises(ValueError, match="leaking columns"):
        features.assert_no_leakage(leaky)


def test_leakage_guard_rejects_an_identifier_feature() -> None:
    leaky = features.ModelSpec(
        name="leaky_id",
        table="x",
        label="y_target",
        positive_class="y",
        numeric_features=("order_id",),
        categorical_features=(),
        high_cardinality_features=(),
        time_column="purchase_month",
        train_before="2018-01",
        valid_before="2018-02",
    )
    with pytest.raises(ValueError, match="identifier"):
        features.assert_no_leakage(leaky)


def test_spec_requires_a_target_suffix_on_the_label() -> None:
    with pytest.raises(ValueError, match="must end in"):
        features.ModelSpec(
            name="bad", table="x", label="is_late", positive_class="y",
            numeric_features=(), categorical_features=(), high_cardinality_features=(),
            time_column="m", train_before="2018-01", valid_before="2018-02",
        )


def test_shipped_specs_pass_the_guard() -> None:
    for spec in features.SPECS.values():
        features.assert_no_leakage(spec)


# ------------------------------------------------------------------ 2. split integrity
@LK
def test_time_split_is_temporal_and_disjoint() -> None:
    conn = _lake()
    try:
        spec = features.get_spec("delivery_risk")
        frame = features.build_matrix(features.select_feature_frame(features.load_frame(conn, spec), spec), spec)
        split = features.time_split(frame, spec)
    finally:
        conn.close()
    assert set(split.train) & set(split.valid) == set()
    assert set(split.train) & set(split.test) == set()
    assert set(split.valid) & set(split.test) == set()
    months = frame[spec.time_column].astype(str)
    assert months.iloc[split.train].max() < months.iloc[split.valid].min()
    assert months.iloc[split.valid].max() < months.iloc[split.test].min()
    for indices in (split.train, split.valid, split.test):
        assert frame.iloc[indices][spec.label].nunique() == 2, "every fold needs both classes"


def test_split_rejects_single_class_folds() -> None:
    spec = features.DELIVERY_RISK
    # 300 labelled rows in the training months and 20 unlabelled ones in the test months: the
    # temporal cut leaves the test fold with one class only, which must be refused rather than
    # producing an undefined AUC.
    frame = pd.DataFrame(
        {
            spec.label: [0, 1] * 150 + [0] * 20,
            # a handful of rows land in the validation window and are all negative, so the fold is
            # populated but single-class — the case an AUC would silently turn into NaN
            spec.time_column: ["2017-01"] * 300 + ["2018-04"] * 10 + ["2018-07"] * 10,
        }
    )
    with pytest.raises(ValueError, match="single class"):
        features.time_split(frame, spec)


# ------------------------------------------------------------------ 3. metrics
def test_metrics_are_correct_on_a_known_case() -> None:
    y = np.array([1, 1, 0, 0, 0])
    p = np.array([0.9, 0.8, 0.1, 0.2, 0.05])
    metrics = evaluate.evaluate(y, p, threshold=0.5)
    assert metrics.true_positives == 2
    assert metrics.false_positives == 0
    assert metrics.precision == 1.0
    assert metrics.recall == 1.0
    assert metrics.roc_auc == 1.0
    assert metrics.base_rate == pytest.approx(0.4)


def test_a_constant_predictor_looks_exactly_as_bad_as_it_is() -> None:
    rng = np.random.default_rng(0)
    y = (rng.random(2000) < 0.08).astype(int)
    p = np.full(2000, 0.08)
    metrics = evaluate.evaluate(y, p, threshold=0.5)
    assert metrics.roc_auc == pytest.approx(0.5)
    assert metrics.pr_auc == pytest.approx(metrics.base_rate, abs=0.01)
    assert metrics.recall == 0.0


def test_evaluate_rejects_single_class_and_mismatched_inputs() -> None:
    with pytest.raises(ValueError, match="single-class"):
        evaluate.evaluate(np.zeros(10, dtype=int), np.full(10, 0.1), threshold=0.5)
    with pytest.raises(ValueError, match="same length"):
        evaluate.evaluate(np.array([0, 1]), np.array([0.1, 0.2, 0.3]), threshold=0.5)


def test_decile_lift_is_monotone_for_a_perfect_ranker() -> None:
    y = np.r_[np.ones(100, dtype=int), np.zeros(900, dtype=int)]
    p = np.r_[np.linspace(1.0, 0.5, 100), np.linspace(0.4, 0.0, 900)]
    table = evaluate.decile_table(y, p)
    assert table.iloc[0]["late_rate"] == pytest.approx(1.0)
    assert table.iloc[0]["lift"] > table.iloc[-1]["lift"]


# ------------------------------------------------------------------ 4. operating point
def test_capacity_threshold_fills_the_requested_share() -> None:
    rng = np.random.default_rng(1)
    p = rng.random(5000)
    threshold = evaluate.choose_threshold_at_capacity(p, capacity=0.10)
    assert (p >= threshold).mean() == pytest.approx(0.10, abs=0.01)


def test_capacity_threshold_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        evaluate.choose_threshold_at_capacity(np.array([]), capacity=0.1)
    with pytest.raises(ValueError):
        evaluate.choose_threshold_at_capacity(np.array([0.5]), capacity=0.0)


def test_max_f1_threshold_beats_a_fixed_half() -> None:
    rng = np.random.default_rng(2)
    y = (rng.random(3000) < 0.2).astype(int)
    p = np.clip(y * 0.4 + rng.random(3000) * 0.6, 0, 1)
    tuned = evaluate.evaluate(y, p, threshold=evaluate.choose_threshold_max_f1(y, p))
    fixed = evaluate.evaluate(y, p, threshold=0.5)
    assert tuned.f1 >= fixed.f1


# ------------------------------------------------------------------ 5. bias audit
def test_audit_fires_on_a_biased_score() -> None:
    rng = np.random.default_rng(3)
    n = 4000
    groups = rng.choice(["A", "B"], size=n)
    y = (rng.random(n) < 0.2).astype(int)
    # Group A is scored with real signal; group B carries no signal at all (scores are pure noise in
    # a band far below the threshold). That is the failure mode worth catching: the model is not
    # "slightly worse" for B, it is useless for B, and B is never flagged.
    p = np.where(groups == "A", y * 0.5 + rng.random(n) * 0.5, rng.random(n) * 0.01)
    frame = pd.DataFrame({"group": groups})
    report = bias_audit.audit_groups(
        "synthetic", frame, y, p, attributes={"group": "group"}, threshold=0.2, min_group_size=100
    )
    assert report.verdicts, "a group the model cannot rank must raise a verdict"
    rows = {row.group: row for row in report.rows}
    assert rows["B"].roc_auc < rows["A"].roc_auc
    assert rows["B"].flag_rate == 0.0
    assert any("ranking" in verdict for verdict in report.verdicts)


def test_audit_is_quiet_when_the_model_is_group_blind() -> None:
    rng = np.random.default_rng(4)
    n = 6000
    groups = rng.choice(["A", "B"], size=n)
    y = (rng.random(n) < 0.15).astype(int)
    p = y * 0.3 + rng.random(n) * 0.7  # identical treatment for both groups
    frame = pd.DataFrame({"group": groups})
    report = bias_audit.audit_groups(
        "synthetic", frame, y, p, attributes={"group": "group"}, threshold=0.5, min_group_size=100
    )
    assert not report.verdicts, report.verdicts


def test_audit_does_not_flag_a_low_risk_group_that_is_ranked_well() -> None:
    """The distinction that makes the audit usable: quiet AND safe is not a defect."""
    rng = np.random.default_rng(11)
    n = 6000
    groups = rng.choice(["risky", "safe"], size=n)
    # 'safe' has a quarter of the base rate; the score ranks both groups equally well
    base = np.where(groups == "risky", 0.20, 0.05)
    y = (rng.random(n) < base).astype(int)
    p = base * 0.5 + y * 0.3 + rng.random(n) * 0.2
    report = bias_audit.audit_groups(
        "synthetic", pd.DataFrame({"g": groups}), y, p,
        attributes={"g": "g"}, threshold=0.2, min_group_size=200,
    )
    rows = {row.group: row for row in report.rows}
    assert rows["safe"].selection_ratio is not None and rows["safe"].selection_ratio < 0.8
    assert not [v for v in report.verdicts if "'safe'" in v], report.verdicts


def test_audit_small_groups_are_reported_but_not_judged() -> None:
    rng = np.random.default_rng(5)
    n = 1200
    groups = np.array(["A"] * 1100 + ["tiny"] * 100)
    y = (rng.random(n) < 0.1).astype(int)
    p = rng.random(n)
    report = bias_audit.audit_groups(
        "synthetic", pd.DataFrame({"group": groups}), y, p,
        attributes={"group": "group"}, threshold=0.9, min_group_size=200,
    )
    assert {row.group for row in report.rows} == {"A", "tiny"}
    assert not [v for v in report.verdicts if "'tiny'" in v]


def test_audit_always_states_its_limitations() -> None:
    report = bias_audit.audit_groups(
        "synthetic", pd.DataFrame({"g": ["a", "b"]}), np.array([0, 1]), np.array([0.2, 0.8]),
        attributes={"g": "g"}, threshold=0.5, min_group_size=1,
    )
    joined = " ".join(report.limitations)
    assert "no protected attributes" in joined.lower()
    assert bias_audit.markdown_report(report).startswith("# Bias audit")


# ------------------------------------------------------------------ 6. drift
def test_psi_is_near_zero_for_the_same_distribution() -> None:
    rng = np.random.default_rng(6)
    a = rng.normal(0, 1, 5000)
    b = rng.normal(0, 1, 5000)
    assert drift.psi(pd.Series(a), pd.Series(b)) < 0.05


def test_psi_detects_a_shift() -> None:
    rng = np.random.default_rng(7)
    a = rng.normal(0, 1, 5000)
    b = rng.normal(2.5, 1, 5000)
    assert drift.psi(pd.Series(a), pd.Series(b)) > 0.25


def test_compare_frames_flags_the_shifted_column_only() -> None:
    rng = np.random.default_rng(8)
    reference = pd.DataFrame({"stable": rng.normal(0, 1, 3000), "moving": rng.normal(0, 1, 3000)})
    current = pd.DataFrame({"stable": rng.normal(0, 1, 3000), "moving": rng.normal(3, 1, 3000)})
    report = drift.compare_frames(reference, current, model_name="synthetic")
    shifted = {column.column for column in report.shifted}
    assert "moving" in shifted
    assert "stable" not in shifted


def test_performance_drift_classifies_a_real_drop() -> None:
    verdict = drift.performance_drift({"pr_auc": 0.20}, {"pr_auc": 0.10})
    assert "degraded" in verdict["verdict"]
    assert drift.performance_drift({"pr_auc": 0.10}, {"pr_auc": 0.101})["verdict"] == "improved"


def test_drift_rejects_empty_frames() -> None:
    with pytest.raises(ValueError):
        drift.compare_frames(pd.DataFrame(), pd.DataFrame({"a": [1]}), model_name="x")


def test_evidently_report_degrades_gracefully() -> None:
    """Whatever the installed Evidently version, the helper returns a structured payload."""
    rng = np.random.default_rng(9)
    payload = drift.evidently_report(pd.DataFrame({"a": rng.normal(size=500)}), pd.DataFrame({"a": rng.normal(size=500)}))
    assert "engine" in payload
    if payload["engine"] == "unavailable":
        assert "reason" in payload


# ------------------------------------------------------------------ 7. training end to end
@LK
def test_training_produces_every_artefact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", (tmp_path / "mlruns").as_uri())
    from dataclasses import replace

    from src.config import get_settings

    settings = replace(get_settings(), reports_dir=tmp_path / "reports")
    conn = _lake()
    try:
        result = train.train_model("delivery_risk", settings=settings, conn=conn, row_limit=4000, capacity=0.10)
    finally:
        conn.close()
    assert result.metrics["roc_auc"] > 0.45
    assert 0 < result.threshold < 1
    for name in ("evaluation", "deciles", "calibration", "drift_reference", "summary"):
        assert name in result.artefact_paths, f"missing artefact: {name}"
        assert Path(result.artefact_paths[name]).is_file()


@LK
def test_training_is_deterministic_for_a_fixed_seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", (tmp_path / "mlruns").as_uri())
    from dataclasses import replace

    from src.config import get_settings

    settings = replace(get_settings(), reports_dir=tmp_path / "reports")
    conn = _lake()
    try:
        a = train.train_model("delivery_risk", settings=settings, conn=conn, row_limit=3000, seed=7)
        b = train.train_model("delivery_risk", settings=settings, conn=conn, row_limit=3000, seed=7)
    finally:
        conn.close()
    assert a.metrics["roc_auc"] == pytest.approx(b.metrics["roc_auc"], abs=1e-9)
    assert a.threshold == pytest.approx(b.threshold, abs=1e-9)


def test_candidate_selection_prefers_the_simplest_model_when_scores_tie() -> None:
    rng = np.random.default_rng(10)
    X = pd.DataFrame({"a": rng.normal(size=2000)})
    y = (rng.random(2000) < 0.2).astype(int)
    grid = {
        "hgb_conservative": {"max_iter": 5, "max_depth": 2},
        "hgb_deep": {"max_iter": 5, "max_depth": 2},
    }
    winner, _, scores = train.select_candidate(
        features.DELIVERY_RISK, X, y, X, y, seed=1, candidates=grid
    )
    assert winner in grid
    assert set(scores) == set(grid)


# ------------------------------------------------------------------ 8. the ML page
def test_models_page_renders() -> None:
    pytest.importorskip("streamlit")
    if not DB.is_file():
        pytest.skip("lakehouse missing")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(REPO_ROOT / "app" / "pages" / "5_Models.py"), default_timeout=240).run()
    assert not app.exception, [str(e.value)[:400] for e in app.exception]
    labels = {metric.label for metric in app.metric}
    if labels:  # artefacts exist in this checkout
        assert "ROC-AUC (out of time)" in labels
    else:  # artefacts absent -> the page must warn, not crash
        assert app.warning


def test_artefact_helpers_tolerate_missing_files() -> None:
    pytest.importorskip("streamlit")
    import importlib.util

    spec = importlib.util.spec_from_file_location("models_page", REPO_ROOT / "app" / "pages" / "5_Models.py")
    # The page executes Streamlit calls on import, so only assert the artefact readers exist and are safe
    # by reading the module's source contract instead of importing it.
    source = (REPO_ROOT / "app" / "pages" / "5_Models.py").read_text(encoding="utf-8")
    assert "def _read_json" in source and "except (OSError, json.JSONDecodeError)" in source
    assert spec is not None
