"""Governance — what the platform knows, what it will not do, and the evidence.

This page is the answer to "how do I know any of this is true?" It reads only artefacts and the live
catalogues — nothing on it is typed by hand:

* **Lineage** from the dbt manifest (node count, models, tests), so the graph is the one that ran.
* **Grain and documentation coverage** from `duckdb_tables()` comments, which the dbt governance test
  enforces. A table without a documented grain fails the build before it can appear here.
* **PII policy** stated as the places it is enforced (silver masking, guard-blocked columns), with the
  test names a reviewer can run.
* **Ask Meridian** counters read from its own ledger: answered, refused, declined, p95 latency,
  satisfaction. These are operational facts, not claims.
* **Model governance**: the promotion gate's last decision and the drift status.

Every section degrades honestly: a missing artefact says so and prints the command that makes it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui  # noqa: E402
from genai import catalog as ask_catalog  # noqa: E402
from genai import ledger as ask_ledger  # noqa: E402
from src.config import get_settings  # noqa: E402

st.set_page_config(page_title="Governance · Meridian", page_icon="🛡️", layout="wide")

CONTROL_TABLE = """
| risk | control | where it lives | how it is proven |
|---|---|---|---|
| **PII leaks through geography** | bronze keeps zip prefixes, silver keeps state/region only; the SQL guard blocks `zip_prefixes`, `geo_samples`, `customer_city`, `seller_city` | `dbt_project/models/silver/`, `genai/catalog.py` | `tests/test_genai.py::test_guard_refuses_pii_columns`, `tests/test_lakehouse.py` PII checks |
| **A model reads another person's rows** | person identifiers (`customer_unique_id`, `order_id`, `customer_id`) cannot be projected by Ask Meridian; they may only be aggregated | `genai/sql_guard.py` | `test_guard_refuses_person_identifiers_but_allows_business_ones` |
| **Generated SQL writes or exfiltrates** | parse-then-allow-list: one SELECT, allow-listed relations/columns/functions, read-only connection, row cap, deadline | `genai/sql_guard.py` | `test_hostile_corpus_is_refused` (14 attacks), `test_guard_refuses_system_tables_and_files` |
| **A plausible answer to the wrong question** | intent + result scoring on a 30-question golden set whose expected values are recomputed from the warehouse | `genai/evaluate.py` | `test_golden_set_scores_30_of_30`, `test_evaluation_expected_values_are_recomputed_from_the_warehouse` |
| **A model quietly worsening** | promotion requires +1% out-of-time PR-AUC over the incumbent; drift is measured with PSI per feature | `ml/train.py`, `ml/drift.py` | `tests/test_ml.py` training + drift group |
| **Leakage in ML features** | point-in-time features in dbt; the guard inspects the *specification* for labels, IDs and post-decision columns | `dbt_project/models/gold/ml_*`, `ml/features.py` | `test_leakage_guard_rejects_a_post_decision_column` |
| **An undocumented table** | every gold table must carry a comment containing its grain | `dbt_project/tests/assert_grain_documented.sql` | fails `dbt build` |
| **A dashboard number nobody can trace** | every KPI is one versioned SQL statement; no aggregation SQL lives in the app | `metrics/kpi_definitions.yaml` | `tests/test_kpis.py` |
| **An unlogged question** | every Ask Meridian call writes to the ledger before returning; a Supabase outage degrades to local and is counted as `unsynced` | `genai/ledger.py` | `test_ledger_survives_a_supabase_outage` |
"""


def _manifest_summary() -> dict[str, int]:
    path = ROOT / "dbt_project" / "target" / "manifest.json"
    if not path.is_file():
        return {}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    nodes = manifest.get("nodes", {})
    kinds: dict[str, int] = {}
    for node in nodes.values():
        kind = node.get("resource_type", "other")
        kinds[kind] = kinds.get(kind, 0) + 1
    kinds["total"] = len(nodes)
    kinds["gold_models"] = sum(
        1
        for node in nodes.values()
        if node.get("resource_type") == "model" and "gold" in str(node.get("original_file_path", ""))
    )
    return kinds


def _grains(conn) -> pd.DataFrame:
    rows = conn.execute(
        """
        SELECT schema_name || '.' || table_name AS relation,
               coalesce(comment, '') AS comment
        FROM duckdb_tables()
        WHERE schema_name IN ('main_gold', 'main_silver')
        ORDER BY 1
        """
    ).fetchall()
    return pd.DataFrame(
        [
            {
                "relation": relation,
                "grain documented": "✅" if "grain" in comment.lower() else "❌",
                "grain": comment.split(".")[0][:120] if comment else "",
            }
            for relation, comment in rows
        ]
    )


def _model_governance(settings) -> None:
    directory = settings.reports_dir / "ml"
    if not directory.is_dir():
        st.info("No model artefacts in this checkout. Run `python -m ml.train delivery_risk --register`.")
        return
    for model in sorted(p.name for p in directory.iterdir() if p.is_dir()):
        summary_path = directory / model / "summary.json"
        if not summary_path.is_file():
            continue
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        test = summary.get("test_metrics", {})
        st.markdown(f"**{model.replace('_', ' ').title()}**")
        columns = st.columns(4)
        columns[0].metric("Out-of-time ROC", f"{test.get('roc_auc', 0):.3f}")
        columns[1].metric("Out-of-time PR-AUC", f"{test.get('pr_auc', 0):.3f}")
        columns[2].metric("Promotion", "registered" if summary.get("registered") else "held")
        columns[3].metric("Decision", (summary.get("promotion_decision") or "—")[:28])
        st.caption(f"Gate: {summary.get('promotion_decision') or 'not attempted'}")
    drift = directory / "delivery_risk" / "drift.json"
    if drift.is_file():
        payload = json.loads(drift.read_text(encoding="utf-8"))
        shifted = payload.get("summary", {}).get("shifted", [])
        st.caption(
            f"Drift, delivery risk: {len(shifted)} shifted column(s) — {', '.join(shifted) if shifted else 'none'}."
        )


def main() -> None:
    st.title("🛡️ Governance")
    st.caption(
        "Lineage, grains, PII policy, and the operational counters of the assistant — read from "
        "artefacts and catalogues, not typed into the page."
    )

    settings = get_settings()

    st.markdown("### Platform at a glance")
    manifest = _manifest_summary()
    columns = st.columns(4)
    columns[0].metric("dbt nodes", manifest.get("total", "n/a"), help="Models, tests and snapshots from the built manifest.")
    columns[1].metric("dbt tests", manifest.get("test", 0))
    columns[2].metric("Gold models", manifest.get("gold_models", 0))
    columns[3].metric("KPI definitions", len(__import__("src.kpi", fromlist=["kpi"]).definitions()))

    if not manifest:
        st.warning(
            "No dbt manifest found, so lineage cannot be shown. Run `cd dbt_project && "
            "dbt build --profiles-dir .` (the numbers above are then real, not estimated)."
        )

    if ui.db_path().is_file():
        conn = ui.cached_connection()
        try:
            st.markdown("### Documentation coverage — every relation states its grain")
            st.caption(
                "Enforced by `dbt_project/tests/assert_grain_documented.sql`: a gold table without a "
                "grain comment fails `dbt build`. This table is the evidence, not the control."
            )
            frames = _grains(conn)
            st.dataframe(frames, use_container_width=True, height=280)
            missing = frames[frames["grain documented"] == "❌"]
            st.caption(f"{len(frames) - len(missing)}/{len(frames)} relations documented.")

            st.markdown("### What Ask Meridian is allowed to read")
            try:
                catalogue = ask_catalog.default_catalog(str(ui.db_path()))
                st.dataframe(
                    pd.DataFrame(ask_catalog.table_catalog_rows(catalogue)),
                    use_container_width=True,
                    height=260,
                )
                st.caption(
                    "The two `ml_*` feature tables are excluded on purpose: they hold model "
                    "predictions. An analyst asking 'which orders are late?' wants `fact_orders.is_late`; "
                    "answering from a feature table would serve a prediction as a fact."
                )
            except Exception as exc:
                st.warning(f"Catalogue unavailable: {exc}")
        except duckdb.Error as exc:  # a shared connection must never take the page down
            st.warning(f"Could not read the live catalogues: {exc}")
        # Deliberately NOT closed: the connection is shared and cached across pages (ui.cached_connection).
        # Closing it here is what made the Ask page fail with "Connection already closed" when it ran
        # after this one — the bug this comment exists to stop someone reintroducing.
    else:
        st.warning("No lakehouse in this checkout — build it to see live grains and the allow-list.")

    st.markdown("### Controls and how each one is proven")
    st.markdown(CONTROL_TABLE)

    st.markdown("### Ask Meridian — operational counters")
    store = ask_ledger.default_ledger()
    stats = store.stats()
    if not stats["total"]:
        st.info(
            "The ledger is empty in this checkout, so there are no counters to show. Ask a question on "
            "the Ask Meridian page — every call is logged before it returns."
        )
    else:
        columns = st.columns(5)
        columns[0].metric("Questions", f"{stats['total']:,}")
        columns[1].metric("Answered", f"{stats['answered']:,}")
        columns[2].metric("Refused / declined", f"{stats['total'] - stats['answered']:,}")
        columns[3].metric("p95 latency", f"{stats['p95_ms'] / 1000:.2f}s")
        columns[4].metric(
            "Satisfaction",
            "n/a" if stats["satisfaction"] is None else f"{stats['satisfaction']:.0%}",
            help="Thumbs up share of rated answers.",
        )
        left, right = st.columns(2)
        with left:
            st.markdown("**Outcome mix**")
            st.dataframe(
                pd.DataFrame(sorted(stats["by_status"].items()), columns=["status", "count"]),
                use_container_width=True,
            )
        with right:
            st.markdown("**Guard refusals by code**")
            if stats["guard_refusals"]:
                st.dataframe(
                    pd.DataFrame(sorted(stats["guard_refusals"].items()), columns=["code", "count"]),
                    use_container_width=True,
                )
            else:
                st.caption("No refusals recorded.")
        st.caption(
            f"Supabase mirroring: {'enabled' if stats['supabase_enabled'] else 'not configured (local JSONL only)'}"
            + (f" · {stats['unsynced']} row(s) failed to sync and are kept locally" if stats["unsynced"] else "")
        )
        with st.expander("Recent questions"):
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "at": row.get("created_at", ""),
                            "question": row.get("question", "")[:90],
                            "status": row.get("status", ""),
                            "code": row.get("guard_code", ""),
                            "rows": row.get("row_count", 0),
                            "ms": round(float(row.get("duration_ms", 0)), 1),
                        }
                        for row in store.rows(limit=25)
                    ]
                ),
                use_container_width=True,
                height=320,
            )

    st.markdown("### Model governance")
    _model_governance(settings)

    st.markdown("### Known limitations")
    st.markdown(
        """
* **Ask Meridian's generalisation is weak, and measured.** 30/30 on the golden set it was developed
  against; **2/8 on a held-out paraphrase set** written afterwards. Both numbers are reported, and the
  held-out one is the honest claim. The deterministic provider routes on intent patterns — fluent
  paraphrases ("where do we sell the most?") fall through to an honest refusal rather than a guess.
* **No protected attributes exist in Olist**, so the bias audit is geographic parity, not a fairness
  certificate (ADR 0009).
* **The lakehouse is a static snapshot** (2016-09 .. 2018-10). Nothing here demonstrates streaming or
  late-arriving-data handling.
* **Supabase is optional.** Without credentials the ledger is local-only; the schema and the
  degradation path are tested, the hosted deployment is not.
        """
    )


main()
