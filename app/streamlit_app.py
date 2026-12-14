"""Meridian — entry point for the Streamlit app.

Run locally::

    streamlit run app/streamlit_app.py

Pages (in `app/pages/`):
    1_Executive.py    — KPI cards, trends and data-storytelling callouts written like a business review
    2_Operations.py   — delivery SLA, delays by state/seller, promise risk, payment ops
    3_Customer_360.py — RFM segments, retention cohorts, review analysis
    4_KPI_Catalogue.py — every definition, its SQL and version (the "no magic numbers" page)
    5_Models.py        — Phase 4: model skill, operating point, bias audit, drift, live scoring
    6_Ask_Meridian.py  — Phase 5: NL→SQL with the guardrail on screen, refusals included
    7_Governance.py    — Phase 5: lineage, documented grains, PII policy, assistant counters
    8_Data_Onboarding.py — Phase 8: upload, profile, confirm, publish a company's own data
    9_Workspace_Dashboard.py — Phase 9: the KPI store generated from a workspace's own data
    10_Capabilities.py — Phase 9: what a workspace's data can and cannot compute, and why

Every BI page reads `metrics/kpi_definitions.yaml` through `src.kpi`; there is no aggregation SQL in
the app. Each rendered number carries an expandable SQL trace. The Models page reads training
artefacts, and the Ask page goes through `genai.sql_guard` — neither invents a number.
"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

# The app is launched from the repo root; make `src` importable regardless of cwd.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import auth_ui, ui, workspace_ui  # noqa: E402
from src import kpi  # noqa: E402

st.set_page_config(
    page_title="Meridian · Retail Data & AI Platform",
    page_icon="🧭",
    layout="wide",
    initial_sidebar_state="expanded",
)


def _lakehouse_status() -> None:
    """Explain the missing *demo* warehouse, without blocking a deployment that has only uploads.

    Scoped to the demo workspace on purpose: a company running on uploaded data has no
    ``meridian.duckdb``, so a hard stop here would be wrong. The selected workspace's own availability
    is enforced by the session boundary, which fails with a message naming the workspace.
    """
    if ui.db_path().is_file() or auth_ui.auth_mode() == "local":
        return
    st.error(
        "**No lakehouse found.** Meridian reads a local DuckDB file built from the Olist data.\n\n"
        "```bash\npython -m src.run_pipeline ingest\npython -m src.run_pipeline dbt\n```\n\n"
        f"Expected at `{ui.db_path()}`."
    )
    st.stop()


def main() -> None:
    """Landing page: what the platform is, and the state of the data behind it."""
    user = auth_ui.current_user()
    auth_ui.ensure_demo_user()
    _lakehouse_status()
    workspace = workspace_ui.render_selector(user)
    auth_ui.logout_button()

    st.title("Meridian")
    if workspace == "olist-demo":
        st.caption("Data Intelligence Platform · workspace `olist-demo` · Olist Brazilian e-commerce 2016-09 → 2018-10")
    else:
        st.caption(f"Data Intelligence Platform · workspace `{workspace}`")

    left, right = st.columns([3, 2])
    with left:
        st.markdown(
            """
### What you are looking at

A marketplace ships ~100k orders through thousands of sellers and publishes its own delivery
promise. Meridian answers three things a retail business actually asks, from **one versioned
number source**:

1. **Are we growing profitably, or just growing?** GMV and AOV, with freight and instalments beside them.
2. **Where do we break the promise?** 8.1% of delivered orders arrive late — and not evenly.
3. **Who carries the business, and who comes back?** Seller concentration, repeat purchase, satisfaction.

Every figure on every page is a KPI from `metrics/kpi_definitions.yaml`, executed read-only against
the gold star schema. Open any **SQL trace** expander to see the statement behind the number.
            """
        )
    with right:
        st.markdown("### Data behind this app")
        if workspace != "olist-demo":
            # Phase 9: the Olist numbers must not be shown for a company's workspace. Point at the
            # pages driven by that workspace's own uploaded data instead.
            st.info(
                f"**{workspace}** is driven by its own uploaded data. Open **Workspace dashboard** or "
                "**Capabilities** in the sidebar; the curated Olist pages only apply to `olist-demo`."
            )
        else:
            conn = ui.connect_read_only()
            try:
                busy = conn.execute(
                    """
                    SELECT
                        (SELECT count(*) FROM main_gold.fact_orders) AS orders,
                        (SELECT count(*) FROM main_gold.fact_order_items) AS lines,
                        (SELECT count(*) FROM main_gold.dim_customer) AS people,
                        (SELECT count(*) FROM main_gold.dim_seller) AS sellers,
                        (SELECT count(*) FROM main_gold.dim_date WHERE is_complete_month) AS complete_days
                    """
                ).fetch_df().iloc[0]
                m1, m2 = st.columns(2)
                m1.metric("Orders", f"{int(busy['orders']):,}")
                m2.metric("Order lines", f"{int(busy['lines']):,}")
                m3, m4 = st.columns(2)
                m3.metric("Customers", f"{int(busy['people']):,}")
                m4.metric("Sellers", f"{int(busy['sellers']):,}")
                st.caption(
                    f"{int(busy['complete_days']):,} complete calendar days (2016-09-01 → 2018-08-31). "
                    "The truncated tail is flagged in `dim_date.is_complete_month` and excluded from trends."
                )
            finally:
                conn.close()

    st.markdown("---")
    st.markdown("### Platform layers")
    st.markdown(
        """
| Layer | What it is | Where |
|---|---|---|
| **Bronze** | 9 Olist CSVs landed as-is, SHA-256 verified, with ingest metadata | `data/lakehouse/bronze/` |
| **Silver** | cleaned, typed, deduplicated, PII-masked (zip → region) | dbt `models/silver/` |
| **Gold** | star schema: 2 facts + 7 dimensions, documented grains | dbt `models/gold/` |
| **KPI** | 33 versioned metric definitions, one SQL statement each | `metrics/kpi_definitions.yaml` |
| **BI** | this app: Executive · Operations · Customer 360 · KPI catalogue · Models · Ask · Governance | `app/` |
| **ML** | late-delivery risk + repurchase propensity, MLflow-tracked, bias-audited, drift-monitored | `ml/` |
| **GenAI** | Ask Meridian: NL→SQL behind a parsed guard, 30-question eval, logged to Supabase | `genai/` |
        """
    )
    if workspace == "olist-demo":
        store = kpi.load_store()
        caption = (
            f"KPI store schema v{store.get('schema_version', '?')} · "
            f"{len(kpi.definitions(store))} definitions · "
            "confidence: every number is traceable to a gold query."
        )
    else:
        from platform_core.registry import default_registry
        from platform_core.semantic import Catalogue

        catalogue = Catalogue.load(default_registry().get(workspace))
        generated = len((catalogue.kpi_store or {}).get("kpis", []))
        caption = (
            f"Workspace `{workspace}` · {generated} generated KPI definition(s) · "
            "see **Workspace dashboard** for the numbers and **Capabilities** for what is not computable."
        )
    st.caption(caption)


main()
