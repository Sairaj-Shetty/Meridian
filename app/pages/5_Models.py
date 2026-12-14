"""Model performance — the ML review, inside the BI product.

This page exists because a model that lives only in a notebook is not part of the platform. It reads
the artefacts produced by ``python -m ml.train`` (evaluation, deciles, calibration, bias audit, drift)
and presents them next to a live scoring run, so a reviewer can see the score, the operating point and
the caveats in one place.

What it deliberately does NOT do: invent a number. If a model has not been trained in this checkout,
the page says so and prints the command — it does not fall back to a placeholder metric.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui, workspace_ui  # noqa: E402
from ml import features  # noqa: E402
from src.config import get_settings  # noqa: E402

st.set_page_config(page_title="Models · Meridian", page_icon="🤖", layout="wide")

MODEL_LABELS = {
    "delivery_risk": "Late delivery risk",
    "customer_churn": "Repurchase propensity",
}


def _artifacts_dir(model: str) -> Path:
    return get_settings().reports_dir / "ml" / model


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _read_csv(path: Path) -> pd.DataFrame:
    try:
        return pd.read_csv(path)
    except (OSError, pd.errors.ParserError):
        return pd.DataFrame()


def _metric_block(summary: dict) -> None:
    test = summary.get("test_metrics", {})
    valid = summary.get("valid_metrics", {})
    if not test:
        return
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("ROC-AUC (out of time)", f"{test.get('roc_auc', 0):.3f}", help="Ranking quality; 0.5 is a coin flip.")
    with c2:
        base = test.get("base_rate", 0) or 1e-9
        st.metric(
            "PR-AUC (out of time)",
            f"{test.get('pr_auc', 0):.3f}",
            help=f"{test.get('pr_auc', 0) / base:.1f}x the {test.get('base_rate', 0):.2%} base rate.",
        )
    with c3:
        st.metric("Calibration error", f"{test.get('calibration_error', 0):.3f}", help="Mean gap between predicted and observed.")
    with c4:
        st.metric(
            "Operating point",
            f"P {test.get('precision', 0):.2f} / R {test.get('recall', 0):.2f}",
            help="Precision and recall at the threshold chosen on validation.",
        )
    st.caption(
        f"Validation (threshold selection): ROC-AUC {valid.get('roc_auc', 0):.3f} · PR-AUC "
        f"{valid.get('pr_auc', 0):.3f} on {valid.get('n', 0):,} rows. Test is scored exactly once."
    )


def _main_view(model: str) -> None:
    directory = _artifacts_dir(model)
    summary = _read_json(directory / "summary.json")
    spec = features.get_spec(model)

    st.markdown(f"### {MODEL_LABELS[model]}")
    st.caption(spec.notes)

    if not summary:
        st.warning(
            f"No trained artefacts for **{model}** in this checkout. Build them with:\n\n"
            f"```bash\n.venv/bin/python -m ml.train {model} --register\n```"
        )
        return

    _metric_block(summary)

    deployable = model == "delivery_risk"
    if not deployable:
        st.error(
            f"**Not deployable at current skill.** Out-of-time PR-AUC "
            f"{summary.get('test_metrics', {}).get('pr_auc', 0):.3f} on a "
            f"{summary.get('test_metrics', {}).get('base_rate', 0):.2%} base rate. The target is genuinely "
            "rare and single-purchase behaviour dominates; the model is reported for honesty, not for use. "
            "A retention team acting on this would be acting on noise."
        )

    tabs = st.tabs(["Operating point", "Lift", "Calibration", "Bias audit", "Drift", "Scoring"])

    with tabs[0]:
        test = summary.get("test_metrics", {})
        cm = pd.DataFrame(
            [
                [test.get("true_positives", 0), test.get("false_negatives", 0)],
                [test.get("false_positives", 0), test.get("true_negatives", 0)],
            ],
            index=["actually positive", "actually negative"],
            columns=["flagged", "not flagged"],
        )
        st.markdown(f"**Confusion matrix at threshold {summary.get('threshold', 0):.4f}**")
        ui.data_table(cm.reset_index().rename(columns={"index": ""}))
        st.caption(
            f"Flags {test.get('true_positives', 0) + test.get('false_positives', 0):,} of "
            f"{test.get('n', 0):,} rows, catching {test.get('true_positives', 0):,} of "
            f"{test.get('positives', 0):,} positives. The threshold fills a fixed operating capacity "
            "set on validation, which is how an expedite queue actually works."
        )

    with tabs[1]:
        deciles = _read_csv(directory / "deciles.csv")
        if deciles.empty:
            st.info("No decile artefact.")
        else:
            fig = go.Figure(
                go.Bar(
                    x=deciles["decile"].astype(int).astype(str),
                    y=deciles["lift"],
                    marker_color=ui.COLORS["primary"],
                    text=[f"{v:.2f}x" for v in deciles["lift"]],
                    textposition="outside",
                )
            )
            fig.add_hline(y=1.0, line_dash="dot", annotation_text="no better than random")
            fig.update_layout(**{**ui.PLOTLY_LAYOUT, "height": 340, "title": "Lift by risk decile (1 = riskiest)"})
            fig.update_xaxes(title="decile")
            fig.update_yaxes(title="lift")
            st.plotly_chart(fig, use_container_width=True)
            ui.data_table(deciles.round(3))
            st.caption(
                f"The riskiest decile is **{deciles.iloc[0]['lift']:.2f}x** as likely to be late as the base "
                f"rate and captures **{deciles.iloc[0]['cum_capture']:.1%}** of all late orders."
            )

    with tabs[2]:
        calibration = _read_csv(directory / "calibration.csv")
        if calibration.empty:
            st.info("No calibration artefact.")
        else:
            fig = go.Figure()
            fig.add_trace(
                go.Scatter(
                    x=calibration["predicted"], y=calibration["observed"], mode="lines+markers",
                    name="observed", line={"color": ui.COLORS["primary"]},
                )
            )
            low = float(min(calibration["predicted"].min(), calibration["observed"].min()))
            high = float(max(calibration["predicted"].max(), calibration["observed"].max()))
            fig.add_trace(
                go.Scatter(x=[low, high], y=[low, high], mode="lines", name="perfect",
                           line={"dash": "dot", "color": ui.COLORS["neutral"]})
            )
            fig.update_layout(**{**ui.PLOTLY_LAYOUT, "height": 340, "title": "Reliability: predicted vs observed"})
            fig.update_xaxes(title="predicted probability")
            fig.update_yaxes(title="observed rate")
            st.plotly_chart(fig, use_container_width=True)
            st.caption(
                f"Mean absolute calibration error **{summary.get('test_metrics', {}).get('calibration_error', 0):.3f}**. "
                "Points on the dotted line mean a score can be read as a probability; points below it mean the "
                "model is over-confident and only the ranking should be used."
            )

    with tabs[3]:
        audit = _read_json(directory / "bias_audit.json")
        if not audit:
            st.info("No bias-audit artefact.")
        else:
            st.markdown("**Verdicts**")
            verdicts = audit.get("verdicts", [])
            if verdicts:
                for verdict in verdicts:
                    st.markdown(f"- ⚠️ {verdict}")
            else:
                st.success("No group fell below the parity floors — read the limitations before quoting this.")
            groups = pd.DataFrame(audit.get("groups", []))
            if not groups.empty:
                ui.data_table(groups.round(5))
            with st.expander("Limitations — what this audit cannot tell you", expanded=False):
                for limitation in audit.get("limitations", []):
                    st.markdown(f"- {limitation}")

    with tabs[4]:
        drift = _read_json(directory / "drift.json")
        if not drift:
            st.info(
                "No drift artefact. Generate it with:\n\n"
                f"```bash\n.venv/bin/python -m ml.drift {model}\n```"
            )
        else:
            st.caption(
                f"Reference **{drift['reference']['label']}** ({drift['reference']['rows']:,} rows) vs current "
                f"**{drift['current']['label']}** ({drift['current']['rows']:,} rows)."
            )
            columns = pd.DataFrame(drift.get("columns", []))
            if not columns.empty:
                view = columns.sort_values("statistic", ascending=False)
                fig = go.Figure(
                    go.Bar(
                        x=view["statistic"], y=view["column"], orientation="h",
                        marker_color=[
                            ui.COLORS["accent"] if s == "shifted" else ui.COLORS["warning"] if s == "watch" else ui.COLORS["positive"]
                            for s in view["status"]
                        ],
                    )
                )
                fig.update_layout(**{**ui.PLOTLY_LAYOUT, "height": 380, "title": "Drift by column (PSI / chi-square)"})
                fig.update_xaxes(title="statistic")
                fig.update_yaxes(autorange="reversed")
                st.plotly_chart(fig, use_container_width=True)
                ui.data_table(view)
            st.caption(
                f"Shifted: **{len(drift.get('shifted_columns', []))}** · watch: "
                f"**{len(drift.get('watch_columns', []))}**. Olist is a static export, so 'current' is a later "
                "time window of the same file — the honest analogue of live monitoring."
            )

    with tabs[5]:
        st.caption(
            "Scores the most recent rows through the registered `@champion` model. If nothing is registered, "
            "train with `--register` first."
        )
        rows = st.slider("rows to score", min_value=50, max_value=1000, value=200, step=50, key=f"score-{model}")
        if st.button("Score recent rows", key=f"score-btn-{model}"):
            try:
                from ml import predict

                scored = predict.score_latest(model, limit=rows)
                st.session_state[f"scored-{model}"] = scored
            except (RuntimeError, ValueError) as exc:
                st.error(str(exc))
        scored = st.session_state.get(f"scored-{model}")
        if scored is not None:
            if not scored.deployable:
                st.warning("Scores shown for transparency — this model is below the deployment floor.")
            for caveat in scored.caveats:
                st.caption(f"· {caveat}")
            frame = scored.frame
            columns = [c for c in ("order_id", "risk_score", "risk_flag", "risk_rank") if c in frame.columns]
            top = frame.sort_values("risk_score", ascending=False)[columns].head(25)
            ui.data_table(top)
            fig = go.Figure(go.Histogram(x=frame["risk_score"], nbinsx=40, marker_color=ui.COLORS["primary"]))
            fig.add_vline(x=scored.threshold, line_dash="dot", annotation_text="threshold")
            fig.update_layout(**{**ui.PLOTLY_LAYOUT, "height": 300, "title": "Score distribution of the scored batch"})
            st.plotly_chart(fig, use_container_width=True)


def main() -> None:
    from app.auth_ui import current_user

    workspace_ui.require_demo_workspace(current_user())
    if not ui.db_path().is_file():
        st.error("Lakehouse missing. Run `python -m src.run_pipeline ingest` then `... dbt`.")
        st.stop()

    st.title("Models")
    st.caption(
        "Two models, built on dbt feature tables, tracked in MLflow, audited for bias and monitored for drift. "
        "Every number here is read from a training artefact — nothing is recomputed for display."
    )
    model = st.radio(
        "Model",
        options=list(MODEL_LABELS),
        format_func=lambda key: MODEL_LABELS[key],
        horizontal=True,
        key="model-choice",
    )
    _main_view(model)

    st.markdown("---")
    st.markdown(
        """
        **How these models are governed**

        - **Features live in dbt** (`ml_delivery_risk_features`, `ml_customer_churn_features`), not in Python
          (DECISIONS 0013), so training and serving cannot drift apart.
        - **Point-in-time by construction**: a leakage guard rejects any label or post-decision column
          before training, and the test suite fails the build if one gets in.
        - **Time-based split**: train on earlier months, choose the operating threshold on a validation
          window, and score the test window once. The reported score is out-of-time, not a random-split fantasy.
        - **Promotion is a gate** (DECISIONS 0014): a new model replaces the champion only if its test
          PR-AUC beats the incumbent by a margin. A better validation score is not enough.
        """
    )


main()
